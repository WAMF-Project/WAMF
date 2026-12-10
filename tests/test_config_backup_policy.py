"""No routine history; preserve private migration and historical recovery data."""
import json
from copy import deepcopy

import pytest
import yaml

from app import bootstrap, config_editor, config_migration
from app import config_persistence as persistence


@pytest.mark.parametrize('name', ['config.yml', 'secrets.yml'])
def test_ordinary_and_identical_writes_preserve_history_without_new_backups(tmp_path, name):
    path = tmp_path / name
    path.write_text('value: old\n')
    old = tmp_path / (name + '.20200101-000000.bak')
    old.write_bytes(b'synthetic historical material')
    old.chmod(0o400)
    before = old.stat()
    # Even an unsafe historical entry cannot make normal writes enumerate it.
    (tmp_path / (name + '.19990101-000000.bak')).mkdir()
    for _ in range(3):
        persistence.persist_config({'value': 'new'}, path)
    after = old.stat()
    assert old.read_bytes() == b'synthetic historical material'
    assert (before.st_mode, before.st_uid, before.st_ino, before.st_mtime_ns) == (
        after.st_mode, after.st_uid, after.st_ino, after.st_mtime_ns,
    )
    assert len(list(tmp_path.glob(name + '.*.bak'))) == 2
    assert not (tmp_path / 'recovery').exists()


@pytest.mark.parametrize('failure', ['temporary', 'replacement'])
def test_failed_writes_preserve_active_and_historical_material(tmp_path, monkeypatch, failure):
    path = tmp_path / 'config.yml'
    path.write_bytes(b'value: old\n')
    old = tmp_path / 'config.yml.20200101-000000.bak'
    old.write_bytes(b'synthetic old history')
    old.chmod(0o600)
    before = old.stat()
    def fail(*args, **kwargs):
        raise OSError('synthetic')
    if failure == 'replacement':
        monkeypatch.setattr(persistence.os, 'replace', fail)
    else:
        monkeypatch.setattr(persistence.os, 'fsync', fail)
    with pytest.raises(persistence.ConfigWriteError):
        persistence.persist_config({'value': 'new'}, path)
    assert path.read_bytes() == b'value: old\n'
    assert old.read_bytes() == b'synthetic old history'
    assert old.stat().st_mtime_ns == before.st_mtime_ns
    assert not list(tmp_path.glob('.config.yml.*.tmp'))


@pytest.mark.parametrize('version', [None, 2])
def test_obsolete_field_removed_without_schema_bump_or_unknown_field_loss(version):
    config = {'retention': {'config_backups_max_files': 'obsolete', 'snapshots_days': 7,
                            'custom_policy': {'keep': True}}, 'custom': ['preserved']}
    if version is not None:
        config['config_version'] = version
    original = deepcopy(config)
    result = config_migration.migrate_config(config)
    assert result.config['config_version'] == 2
    assert result.migrated
    assert result.config['retention'] == {'snapshots_days': 7, 'custom_policy': {'keep': True}}
    assert result.config['custom'] == ['preserved']
    assert config == original
    assert not config_migration.migrate_config(result.config).migrated


def test_cleanup_migration_preserves_original_pair_and_history_then_ordinary_writes(tmp_path, monkeypatch):
    path = tmp_path / 'config.yml'
    config = b'# original\nconfig_version: 2\nadmin: {auth_enabled: false}\nretention: {config_backups_max_files: 0, snapshots_days: 7}\ncustom: retained\n'
    secrets = b'# original\nsecrets_version: 1\nadmin: {session_secret: synthetic-only}\n'
    path.write_bytes(config)
    path.with_name('secrets.yml').write_bytes(secrets)
    history = []
    for name in ['config.yml.backup', 'config.yml.bak', 'config.yml.20200101-000000.bak',
                 'secrets.yml.20200101-000000.bak']:
        old = tmp_path / name
        old.write_bytes(b'synthetic historic bytes')
        old.chmod(0o600)
        history.append(old)
    before = {old: (old.read_bytes(), old.stat().st_mtime_ns) for old in history}
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(path))
    runtime = bootstrap.bootstrap_config()
    assert runtime['custom'] == 'retained'
    assert runtime['retention'] == {'snapshots_days': 7}
    point, = (tmp_path / 'recovery').glob('migration-*')
    assert (point / 'config.yml').read_bytes() == config
    assert (point / 'secrets.yml').read_bytes() == secrets
    manifest = json.loads((point / 'manifest.json').read_text())
    assert manifest['context']['source_version'] == manifest['context']['target_version'] == 2
    original = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in point.iterdir()}
    for _ in range(3):
        config_editor.write_config_preserving_admin(path.read_text())
    bootstrap.bootstrap_config()
    assert original == {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in point.iterdir()}
    assert before == {old: (old.read_bytes(), old.stat().st_mtime_ns) for old in history}
    assert set(tmp_path.glob('*.bak')) == {old for old in history if old.suffix == '.bak'}
    assert len(list((tmp_path / 'recovery').glob('migration-*'))) == 1
    assert yaml.safe_load(path.read_text())['custom'] == 'retained'
