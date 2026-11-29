"""Installation integrity and selection tests with inert fixture bytes, no model execution."""
import hashlib
import json
from pathlib import Path
import zipfile

import pytest

from scripts.install_ocr_model import install, sha256
from scripts.run_service import load_env


def artifact(tmp_path, *, mutate=None, extra=None):
    files = {'kz.onnx': b'inert candidate fixture', 'plate.yaml': b'fixture: config\n',
             'baseline/model.onnx': b'inert baseline fixture', 'baseline/plate.yaml': b'fixture: baseline\n'}
    manifest = {'schema': 1, 'artifact_id': 'kz-test-v1', 'model_file': 'kz.onnx',
                'config_file': 'plate.yaml', 'baseline_model_file': 'baseline/model.onnx',
                'baseline_config_file': 'baseline/plate.yaml',
                'files': {name: {'sha256': hashlib.sha256(content).hexdigest(), 'bytes': len(content)}
                          for name, content in files.items()}}
    manifest['model_sha256'] = manifest['files']['kz.onnx']['sha256']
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
    install(bundle, instance, sha256(bundle), select='baseline')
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
