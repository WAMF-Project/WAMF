"""Default test configuration must not inherit deployment credentials or paths."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from app.config_loader import load_runtime_config
from app.config_secrets import get_secrets_path
from app.security import get_admin_session_secret
from tests.conftest import _create_synthetic_default_config

ROOT = Path(__file__).resolve().parents[1]


def test_unbound_default_config_is_synthetic(
    synthetic_default_configuration, shared_storage_sandbox, tmp_path_factory,
):
    import wamf_paths

    config_path = Path(os.environ['WHOSATMYFEEDER_CONFIG']).resolve(strict=True)
    root = config_path.parent
    assert config_path == synthetic_default_configuration.resolve(strict=True)
    assert config_path.is_relative_to(root)
    assert root.is_relative_to(tmp_path_factory.getbasetemp().resolve())
    assert 'WAMF_SECRET_KEY' not in os.environ

    config = load_runtime_config()
    assert get_admin_session_secret(config) == 'synthetic-test-session-secret'
    assert Path(get_secrets_path(config_path)).resolve(strict=True).is_relative_to(root)
    for path in (
        wamf_paths.get_database_path(config),
        wamf_paths.get_models_path(config),
        wamf_paths.get_snapshots_path(config),
        wamf_paths.get_clips_path(config),
    ):
        assert Path(path).resolve().is_relative_to(root)
    for path in (
        wamf_paths.get_database_backup_root(),
        wamf_paths.get_database_restore_root(),
    ):
        assert Path(path).resolve().is_relative_to(shared_storage_sandbox.resolve())
    assert config['frigate']['frigate_url'] == 'http://127.0.0.1:9'
    assert config['mqtt']['host'] == '127.0.0.1'
    assert config['mqtt']['port'] == 9


def test_explicit_synthetic_config_and_signing_override_are_restored(
    synthetic_default_configuration, tmp_path,
):
    override_root = tmp_path / 'explicit-override'
    override_path = _create_synthetic_default_config(override_root)
    secrets_path = Path(get_secrets_path(override_path))
    secrets_path.write_text(yaml.safe_dump({
        'secrets_version': 1,
        'admin': {'session_secret': 'explicit-config-secret'},
    }), encoding='utf-8')

    with (
        pytest.raises(RuntimeError, match='controlled override failure'),
        pytest.MonkeyPatch.context() as patches,
    ):
        patches.setenv('WHOSATMYFEEDER_CONFIG', str(override_path))
        patches.setenv('WAMF_SECRET_KEY', 'explicit-environment-secret')
        config = load_runtime_config()
        assert Path(os.environ['WHOSATMYFEEDER_CONFIG']) == override_path
        assert get_admin_session_secret(config) == 'explicit-environment-secret'
        raise RuntimeError('controlled override failure')

    assert os.environ['WHOSATMYFEEDER_CONFIG'] == str(synthetic_default_configuration)
    assert 'WAMF_SECRET_KEY' not in os.environ
    assert get_admin_session_secret(load_runtime_config()) == 'synthetic-test-session-secret'


def test_inherited_external_config_is_replaced_in_fresh_pytest_process(tmp_path):
    external_root = tmp_path / 'external-synthetic-deployment'
    external_config = _create_synthetic_default_config(external_root)
    external = yaml.safe_load(external_config.read_text(encoding='utf-8'))
    external['storage']['database_path'] = str(external_root / 'external.db')
    external['storage']['models_path'] = str(external_root / 'external-models')
    external['media']['snapshots_path'] = str(external_root / 'external-snapshots')
    external['media']['clips_path'] = str(external_root / 'external-clips')
    external_config.write_text(yaml.safe_dump(external), encoding='utf-8')
    (external_root / 'secrets.yml').write_text(yaml.safe_dump({
        'secrets_version': 1,
        'admin': {'session_secret': 'external-synthetic-secret'},
    }), encoding='utf-8')
    before = {
        path.relative_to(external_root): path.read_bytes()
        for path in external_root.rglob('*')
        if path.is_file()
    }
    environment = dict(os.environ)
    environment['WHOSATMYFEEDER_CONFIG'] = str(external_config)
    environment['WAMF_SECRET_KEY'] = 'external-synthetic-environment-secret'

    result = subprocess.run(
        [
            sys.executable, '-B', '-m', 'pytest', '-q',
            f'{Path(__file__).relative_to(ROOT)}::test_unbound_default_config_is_synthetic',
            '--basetemp', str(tmp_path / 'nested-pytest'),
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert '1 passed' in result.stdout
    after = {
        path.relative_to(external_root): path.read_bytes()
        for path in external_root.rglob('*')
        if path.is_file()
    }
    assert after == before
    assert {path.relative_to(external_root) for path in external_root.rglob('*')} == {
        Path('config.yml'), Path('secrets.yml'),
    }
