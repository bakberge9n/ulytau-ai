"""Verify a versioned OCR ZIP, install it atomically, optionally select its model.

The published ZIP SHA-256 is required. Manifest hashes check file integrity, not
an author's identity. This tool does not execute model files or contact a server.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.init_instance import create_env

MAX_ZIP_BYTES = 50 * 1024 * 1024
MAX_CONTENT_BYTES = 100 * 1024 * 1024
MAX_FILES = 200
DIGEST = re.compile(r'[a-f0-9]{64}')
PORTABLE_PATH = re.compile(r'[A-Za-z0-9._/-]+')
WINDOWS_DEVICE = re.compile(r'(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])', re.IGNORECASE)


def sha256(path: Path) -> str:
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def relative_name(name: str) -> str:
    # These paths are later written as literal KEY=VALUE values. Portable ASCII
    # excludes newlines/control characters, shell interpolation and Windows
    # alternate streams/device names, even when verifying a ZIP on Linux.
    if not isinstance(name, str) or not PORTABLE_PATH.fullmatch(name):
        raise ValueError('Invalid artifact filename')
    path = PurePosixPath(name)
    if path.is_absolute() or '..' in path.parts or '.' in name.split('/') or '' in name.split('/'):
        raise ValueError('Artifact paths must stay inside their directory')
    if any(part.endswith('.') or WINDOWS_DEVICE.fullmatch(part.split('.')[0]) for part in path.parts):
        raise ValueError('Artifact filename is not portable to Windows')
    return name


def is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def regular_member(directory: Path, name: str) -> Path:
    """Reject links in an existing version, including parent junctions."""
    current = directory
    for part in PurePosixPath(relative_name(name)).parts:
        current /= part
        if is_link(current):
            raise ValueError('Existing model version contains a link; it will not be overwritten')
    if not current.resolve().is_relative_to(directory.resolve()) or not current.is_file():
        raise ValueError('Existing model version is not a regular file tree; it will not be overwritten')
    return current


def read_manifest(archive: zipfile.ZipFile) -> tuple[dict, bytes]:
    entries = archive.infolist()
    if len(entries) > MAX_FILES or sum(e.file_size for e in entries) > MAX_CONTENT_BYTES:
        raise ValueError('Artifact exceeds the supported size or file count')
    names, portable_names = set(), set()
    for entry in entries:
        name = entry.filename.rstrip('/') if entry.is_dir() else entry.filename
        relative_name(name)
        if name.casefold() in portable_names or stat.S_ISLNK(entry.external_attr >> 16):
            raise ValueError('Duplicate archive name or symbolic link')
        names.add(entry.filename)
        portable_names.add(name.casefold())
    if 'manifest.json' not in names or archive.getinfo('manifest.json').file_size > 1024 * 1024:
        raise ValueError('A bounded root manifest.json is required')
    raw = archive.read('manifest.json')
    manifest = json.loads(raw)
    if not isinstance(manifest, dict):
        raise ValueError('Artifact manifest must be an object')
    identifier = manifest.get('artifact_id', '')
    if manifest.get('schema') != 1 or not re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,79}', identifier):
        raise ValueError('Unsupported artifact schema or identifier')
    relative_name(identifier)
    files = manifest.get('files')
    if not isinstance(files, dict) or not files:
        raise ValueError('Manifest has no file checksums')
    actual = {entry.filename for entry in entries if not entry.is_dir()} - {'manifest.json'}
    if set(files) != actual:
        raise ValueError('Archive and manifest file lists differ')
    for name, meta in files.items():
        relative_name(name)
        if (not isinstance(meta, dict) or not DIGEST.fullmatch(str(meta.get('sha256', '')))
                or type(meta.get('bytes')) is not int or meta['bytes'] < 0
                or archive.getinfo(name).file_size != meta['bytes']):
            raise ValueError('Invalid manifest checksum or file size')
    for key in ('model_file', 'config_file'):
        if manifest.get(key) not in files:
            raise ValueError('Manifest does not identify its model and configuration')
    for key, checksum in (('model_file', 'model_sha256'), ('config_file', 'config_sha256')):
        if manifest.get(checksum) != files[manifest[key]]['sha256']:
            raise ValueError('Model identity differs from file checksums')
    return manifest, raw


def verify_installed(directory: Path, manifest: dict, manifest_bytes: bytes) -> None:
    if is_link(directory) or not directory.is_dir():
        raise ValueError('Existing model version is not a regular directory')
    if regular_member(directory, 'manifest.json').read_bytes() != manifest_bytes:
        raise ValueError('Existing model version differs; it will not be overwritten')
    for name, meta in manifest['files'].items():
        path = regular_member(directory, name)
        if (path.stat().st_size != meta['bytes']
                or sha256(path) != meta['sha256']):
            raise ValueError('Existing model version failed verification; it will not be overwritten')


def activate(instance: Path, directory: Path, manifest: dict, selection: str) -> None:
    prefix = 'baseline_' if selection == 'baseline' else ''
    model = manifest.get(prefix + 'model_file')
    config = manifest.get(prefix + 'config_file')
    if model not in manifest['files'] or config not in manifest['files']:
        raise ValueError('Requested model selection is absent from the artifact')
    relative_name(model)
    relative_name(config)
    environment = instance / '.env'
    if is_link(environment) or not environment.is_file() or environment.stat().st_size > 1024 * 1024:
        raise ValueError('Initialize a regular private .env before activating a model')
    before = environment.read_bytes()
    content = before.decode('utf-8-sig')
    keys = {'ULYTAU_OCR_MODEL_PATH', 'ULYTAU_OCR_CONFIG_PATH'}
    kept = [line for line in content.splitlines()
            if line.strip().partition('=')[0].strip() not in keys]
    values = {
        'ULYTAU_OCR_MODEL_PATH': (directory / model).relative_to(instance).as_posix(),
        'ULYTAU_OCR_CONFIG_PATH': (directory / config).relative_to(instance).as_posix(),
    }
    text = '\n'.join(kept) + '\n' + '\n'.join(f'{key}={value}' for key, value in values.items()) + '\n'
    fd, temporary_name = tempfile.mkstemp(prefix='.model-select-', dir=instance)
    os.close(fd)
    temporary = Path(temporary_name)
    temporary.unlink()  # create_env requires O_EXCL and restricts Windows ACL before writing.
    try:
        create_env(temporary, text)
        if environment.read_bytes() != before:
            raise ValueError('Environment file changed concurrently; activation was not applied')
        temporary.replace(environment)
    finally:
        temporary.unlink(missing_ok=True)


def install(bundle: Path, instance: Path, expected_sha256: str, *, select: str | None = None) -> dict:
    if not DIGEST.fullmatch(expected_sha256.lower()):
        raise ValueError('A complete published SHA-256 is required')
    if bundle.stat().st_size > MAX_ZIP_BYTES or sha256(bundle) != expected_sha256.lower():
        raise ValueError('ZIP checksum or size does not match the published artifact')
    instance = instance.expanduser().resolve()
    models = instance / 'models'
    if is_link(models):
        raise ValueError('The model directory must not be a symbolic link or junction')
    models.mkdir(parents=True, exist_ok=True)
    if is_link(models) or not models.resolve().is_relative_to(instance):
        raise ValueError('The model directory must stay inside the selected instance')
    with zipfile.ZipFile(bundle) as archive:
        manifest, raw = read_manifest(archive)
        destination = models / manifest['artifact_id']
        if destination.exists() or is_link(destination):
            verify_installed(destination, manifest, raw)
        else:
            with tempfile.TemporaryDirectory(prefix='.ocr-install-', dir=models) as temporary:
                staged = Path(temporary) / 'version'
                staged.mkdir()
                for name, meta in manifest['files'].items():
                    target = staged / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(name) as source, target.open('xb') as output:
                        shutil.copyfileobj(source, output, length=1024 * 1024)
                    if target.stat().st_size != meta['bytes'] or sha256(target) != meta['sha256']:
                        raise ValueError('Extracted file checksum mismatch')
                (staged / 'manifest.json').write_bytes(raw)
                if destination.exists() or is_link(destination):
                    raise ValueError('Model version appeared concurrently; nothing was replaced')
                staged.rename(destination)
    if select is not None:
        if select not in {'candidate', 'baseline'}:
            raise ValueError('Unsupported model selection')
        activate(instance, destination, manifest, select)
    prefix = 'baseline_' if select == 'baseline' else ''
    return {'artifact_id': manifest['artifact_id'], 'directory': str(destination),
            'verified_files': len(manifest['files']), 'selected': select,
            'model_sha256': manifest['model_sha256'],
            'selected_model_sha256': manifest['files'][manifest[prefix + 'model_file']]['sha256'] if select else None,
            'selected_config_sha256': manifest['files'][manifest[prefix + 'config_file']]['sha256'] if select else None,
            'restart_worker_required': select is not None,
            'customer_deployment_validated': False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, required=True)
    parser.add_argument('--sha256', required=True, help='ZIP SHA-256 from the published release report')
    parser.add_argument('--instance', type=Path, default=Path('.'))
    parser.add_argument('--activate', action='store_true', help='Atomically select the model in instance/.env')
    parser.add_argument('--selection', choices=['candidate', 'baseline'], default='candidate')
    args = parser.parse_args(argv)
    try:
        result = install(args.bundle, args.instance, args.sha256,
                         select=args.selection if args.activate else None)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, json.JSONDecodeError) as error:
        # Avoid echoing configuration contents or arbitrary filesystem errors.
        print(f'OCR installation failed ({type(error).__name__}). Check the published hash, bundle and instance path.', file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
