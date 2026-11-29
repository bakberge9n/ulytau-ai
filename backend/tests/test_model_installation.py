"""Installation integrity and selection tests with inert fixture bytes, no model execution."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import zipfile

import pytest

from scripts.install_ocr_model import install, sha256
from scripts.run_service import load_env


def artifact(tmp_path, *, mutate=None, extra=None, model_file='kz.onnx'):
    files = {model_file: b'inert candidate fixture', 'plate.yaml': b'fixture: config\n',
             'baseline/model.onnx': b'inert baseline fixture', 'baseline/plate.yaml': b'fixture: baseline\n'}
    manifest = {'schema': 1, 'artifact_id': 'kz-test-v1', 'model_file': model_file,
                'config_file': 'plate.yaml', 'baseline_model_file': 'baseline/model.onnx',
                'baseline_config_file': 'baseline/plate.yaml',
                'files': {name: {'sha256': hashlib.sha256(content).hexdigest(), 'bytes': len(content)}
                          for name, content in files.items()}}
    manifest['model_sha256'] = manifest['files'][model_file]['sha256']
    manifest['config_sha256'] = manifest['files']['plate.yaml']['sha256']
    if mutate:
        mutate(manifest)
    bundle = tmp_path / 'fixture.zip'
    with zipfile.ZipFile(bundle, 'w') as archive:
        archive.writestr('manifest.json', json.dumps(manifest))
        for name, content in files.items():
            archive.writestr(name, content)
        if extra:
            archive.writestr(*extra)
    return bundle


def test_verified_install_and_rollback_preserve_secrets(tmp_path, monkeypatch):
    bundle = artifact(tmp_path)
    instance = tmp_path / 'instance'
    instance.mkdir()
    environment = instance / '.env'
    environment.write_text('# private\nULYTAU_SECRET=synthetic-only\nOTHER_VALUE=keep-this\n', encoding='utf-8')
    result = install(bundle, instance, sha256(bundle), select='candidate')
    assert result['verified_files'] == 4 and result['restart_worker_required'] is True
    monkeypatch.setenv('ULYTAU_SECRET', 'before')
    monkeypatch.setenv('OTHER_VALUE', 'before')
    monkeypatch.setenv('ULYTAU_OCR_MODEL_PATH', '')
    monkeypatch.setenv('ULYTAU_OCR_CONFIG_PATH', '')
    load_env(environment)
    import os
    assert os.environ['ULYTAU_SECRET'] == 'synthetic-only'
    assert os.environ['OTHER_VALUE'] == 'keep-this'
    assert os.environ['ULYTAU_OCR_MODEL_PATH'] == 'models/kz-test-v1/kz.onnx'
    # Reinstalling identical bytes is idempotent and enables a reversible baseline selection.
    baseline = install(bundle, instance, sha256(bundle), select='baseline')
    assert baseline['selected_model_sha256'] == hashlib.sha256(b'inert baseline fixture').hexdigest()
    assert baseline['selected_config_sha256'] == hashlib.sha256(b'fixture: baseline\n').hexdigest()
    assert result['selected_model_sha256'] == hashlib.sha256(b'inert candidate fixture').hexdigest()
    load_env(environment)
    assert os.environ['ULYTAU_OCR_MODEL_PATH'] == 'models/kz-test-v1/baseline/model.onnx'
    assert os.environ['ULYTAU_OCR_CONFIG_PATH'] == 'models/kz-test-v1/baseline/plate.yaml'
    assert '# private' in environment.read_text(encoding='utf-8')


def test_wrong_published_hash_cannot_modify_instance(tmp_path):
    bundle = artifact(tmp_path)
    instance = tmp_path / 'instance'
    with pytest.raises(ValueError, match='checksum'):
        install(bundle, instance, '0' * 64)
    assert not instance.exists()


@pytest.mark.parametrize('name', ['../escape', '/absolute', 'dir/../../escape', 'dir\\escape'])
def test_archive_path_escape_rejected(tmp_path, name):
    bundle = artifact(tmp_path, extra=(name, b'not a model'))
    with pytest.raises(ValueError):
        install(bundle, tmp_path / 'instance', sha256(bundle))
    assert not (tmp_path / 'escape').exists()
    assert not (tmp_path / 'instance/models/kz-test-v1').exists()


def test_bad_member_checksum_leaves_no_partial_version(tmp_path):
    def mutate(manifest):
        manifest['files']['baseline/model.onnx']['sha256'] = '0' * 64
    bundle = artifact(tmp_path, mutate=mutate)
    with pytest.raises(ValueError, match='checksum'):
        install(bundle, tmp_path / 'instance', sha256(bundle))
    assert list((tmp_path / 'instance/models').iterdir()) == []


def test_changed_existing_model_is_never_replaced(tmp_path):
    bundle = artifact(tmp_path)
    instance = tmp_path / 'instance'
    install(bundle, instance, sha256(bundle))
    model = instance / 'models/kz-test-v1/kz.onnx'
    model.write_bytes(b'local file must survive')
    with pytest.raises(ValueError, match='not be overwritten'):
        install(bundle, instance, sha256(bundle))
    assert model.read_bytes() == b'local file must survive'


def test_unlisted_archive_file_rejected(tmp_path):
    bundle = artifact(tmp_path, extra=('surprise.py', b'not executed'))
    with pytest.raises(ValueError, match='file lists differ'):
        install(bundle, tmp_path / 'instance', sha256(bundle))


@pytest.mark.parametrize('model_file', [
    'model.onnx\nULYTAU_VEHICLE_IMGSZ=1280', 'model\r.onnx', 'model\t.onnx',
    '${ULYTAU_SECRET}.onnx', 'NUL.onnx', 'aux', 'nested/COM1.txt', 'model.onnx.',
])
def test_unsafe_portable_path_cannot_change_environment(tmp_path, model_file):
    bundle = artifact(tmp_path, model_file=model_file)
    instance = tmp_path / 'instance'
    instance.mkdir()
    environment = instance / '.env'
    before = b'ULYTAU_ENV=production\n'
    environment.write_bytes(before)
    with pytest.raises(ValueError):
        install(bundle, instance, sha256(bundle), select='candidate')
    assert environment.read_bytes() == before
    assert not (instance / 'models/kz-test-v1').exists()


def test_model_root_symlink_cannot_write_outside_instance(tmp_path):
    bundle = artifact(tmp_path)
    instance, outside = tmp_path / 'instance', tmp_path / 'outside'
    instance.mkdir()
    outside.mkdir()
    (instance / 'models').symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        install(bundle, instance, sha256(bundle))
    assert list(outside.iterdir()) == []


@pytest.mark.skipif(os.name != 'nt', reason='Windows junction semantics require a Windows filesystem')
def test_model_root_junction_cannot_write_outside_instance(tmp_path):
    bundle = artifact(tmp_path)
    instance, outside = tmp_path / 'instance', tmp_path / 'outside'
    instance.mkdir()
    outside.mkdir()
    command = Path(os.environ['SystemRoot']) / 'System32' / 'cmd.exe'
    subprocess.run([str(command), '/c', 'mklink', '/J', str(instance / 'models'), str(outside)],
                   check=True, capture_output=True)
    with pytest.raises(ValueError):
        install(bundle, instance, sha256(bundle))
    assert list(outside.iterdir()) == []
