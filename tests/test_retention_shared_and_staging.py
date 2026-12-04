"""Reference-aware deletion and conservative cleanup of owned archive staging."""

import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app import retention_service
from app.archive_storage import STAGING_MAX_AGE_SECONDS
from tests.test_retention_service import (
    insert_detection,
    media_values,
    retention_config,
)


@pytest.mark.parametrize('kind', ['snapshot', 'clip'])
@pytest.mark.parametrize('relative', [False, True])
def test_shared_media_survives_until_last_reference_expires(tmp_path, kind, relative):
    config = retention_config(tmp_path, orphan_scan_enabled=False)
    root = Path(config['media']['snapshots_path' if kind == 'snapshot' else 'clips_path'])
    media = root / ('shared.jpg' if kind == 'snapshot' else 'shared.mp4')
    media.write_bytes(b'shared complete media')
    now = datetime.now()
    old = insert_detection(config, detection_time=now - timedelta(days=120), **{kind: media})
    fresh = insert_detection(config, detection_time=now, **{kind: media.name if relative else media})
    result = retention_service.run_retention('test', config=config, now=now)
    index = 0 if kind == 'snapshot' else 1
    assert result.outcome == 'success'
    assert media.exists()
    assert media_values(config, old)[index] is None
    assert media_values(config, fresh)[index] == (media.name if relative else str(media))
    assert getattr(result, 'deleted_' + kind + '_count') == 0
    with sqlite3.connect(config['storage']['database_path']) as conn:
        conn.execute('UPDATE detections SET detection_time=? WHERE id=?', ((now-timedelta(days=120)).isoformat(), fresh))
    result = retention_service.run_retention('test', config=config, now=now)
    assert not media.exists()
    assert media_values(config, fresh)[index] is None
    assert getattr(result, 'deleted_' + kind + '_count') == 1


@pytest.mark.parametrize('kind', ['snapshot', 'clip'])
def test_shared_media_with_different_species_policies(tmp_path, kind):
    policy_key = 'snapshots_days' if kind == 'snapshot' else 'clips_days'
    config = retention_config(tmp_path, orphan_scan_enabled=False,
                              species_overrides={'Long lived': {policy_key: 180}})
    root = Path(config['media']['snapshots_path' if kind == 'snapshot' else 'clips_path'])
    media = root / 'shared'
    media.write_bytes(b'shared complete media')
    old_time = datetime.now() - timedelta(days=120)
    old = insert_detection(config, detection_time=old_time, **{kind: media})
    kept = insert_detection(config, detection_time=old_time, species='Long lived', **{kind: media})
    result = retention_service.run_retention('test', config=config)
    index = 0 if kind == 'snapshot' else 1
    assert result.outcome == 'success' and media.exists()
    assert media_values(config, old)[index] is None
    assert media_values(config, kept)[index] == str(media)


def test_reference_query_failure_never_unlinks_media(tmp_path, monkeypatch):
    config = retention_config(tmp_path, orphan_scan_enabled=False)
    media = Path(config['media']['snapshots_path']) / 'e1.jpg'
    media.write_bytes(b'complete')
    row = insert_detection(config, detection_time=datetime.now()-timedelta(days=120), snapshot=media)

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError('synthetic reference query failure')

    monkeypatch.setattr(retention_service, 'unreferenced_archive_paths', fail)
    result = retention_service.run_retention('test', config=config)
    assert result.outcome == 'partial'
    assert media.read_bytes() == b'complete'
    assert media_values(config, row)[0] == str(media)


@pytest.mark.parametrize('controls', [{}, {'enabled': False}, {'delete_media': False},
                                     {'delete_orphaned_media': False}, {'orphan_scan_enabled': False}])
def test_only_old_owned_staging_is_cleaned_with_all_controls(tmp_path, controls):
    config = retention_config(tmp_path, delete_orphaned_media=True, **controls) if 'delete_orphaned_media' not in controls else retention_config(tmp_path, **controls)
    root = Path(config['media']['snapshots_path'])
    staging = root / ('.wamf-archive-' + 'a' * 32 + '.jpg.part')
    recent = root / ('.wamf-archive-' + 'b' * 32 + '.mp4.part')
    historical = root / 'e1.jpg.pending'
    malformed = root / '.wamf-archive-not-a-token.jpg.part'
    for path in (staging, recent, historical, malformed):
        path.write_bytes(b'preserve unless old owned staging')
        path.chmod(0o600)
    # ctime is intentionally considered as well as mtime. Advance the injected
    # retention clock rather than modifying process-global time or pretending a
    # fresh inode is old merely by backdating its mtime.
    now = datetime.now() + timedelta(seconds=STAGING_MAX_AGE_SECONDS+60)
    future = now.timestamp()
    os.utime(recent, (future, future))
    retention_service.run_retention('test', config=config, now=now)
    assert staging.exists() is bool(controls)
    assert recent.exists() and historical.exists() and malformed.exists()


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'directory', 'fifo'])
def test_staging_cleanup_rejects_unsafe_entries(tmp_path, kind):
    config = retention_config(tmp_path, delete_orphaned_media=True)
    root = Path(config['media']['snapshots_path'])
    staging = root / ('.wamf-archive-' + 'c' * 32 + '.jpg.part')
    victim = tmp_path / 'untouched'
    victim.write_bytes(b'outside media')
    if kind == 'symlink':
        staging.symlink_to(victim)
    elif kind == 'hardlink':
        os.link(victim, staging)
    elif kind == 'directory':
        staging.mkdir()
    else:
        os.mkfifo(staging)
    retention_service.run_retention('test', config=config, now=datetime.now()+timedelta(days=2))
    assert staging.lstat()
    assert victim.read_bytes() == b'outside media'


@pytest.mark.parametrize('kind', ['snapshot', 'clip'])
def test_shared_reference_report_only_preserves_both_rows(tmp_path, kind):
    config = retention_config(tmp_path, delete_media=False, orphan_scan_enabled=False)
    root = Path(config['media']['snapshots_path' if kind == 'snapshot' else 'clips_path'])
    media = root / 'shared'
    media.write_bytes(b'complete')
    old = insert_detection(config, detection_time=datetime.now()-timedelta(days=120), **{kind: media})
    kept = insert_detection(config, detection_time=datetime.now(), **{kind: media})
    result = retention_service.run_retention('test', config=config)
    index = 0 if kind == 'snapshot' else 1
    assert result.outcome == 'success' and media.exists()
    assert media_values(config, old)[index] == media_values(config, kept)[index] == str(media)


def test_shared_path_between_media_columns_is_protected(tmp_path):
    config = retention_config(tmp_path, orphan_scan_enabled=False)
    config['media']['clips_path'] = config['media']['snapshots_path']
    media = Path(config['media']['snapshots_path']) / 'shared'
    media.write_bytes(b'complete')
    old = insert_detection(config, detection_time=datetime.now()-timedelta(days=120), snapshot=media)
    kept = insert_detection(config, detection_time=datetime.now(), clip=media)
    result = retention_service.run_retention('test', config=config)
    assert result.outcome == 'success' and media.exists()
    assert media_values(config, old)[0] is None
    assert media_values(config, kept)[1] == str(media)


def test_staging_cleanup_requires_current_owner(tmp_path, monkeypatch):
    config = retention_config(tmp_path, delete_orphaned_media=True)
    stage = Path(config['media']['snapshots_path']) / ('.wamf-archive-'+'d'*32+'.jpg.part')
    stage.write_bytes(b'abandoned by another owner')
    stage.chmod(0o600)
    actual = os.geteuid()
    monkeypatch.setattr('app.archive_storage.os.geteuid', lambda: actual+1)
    retention_service.run_retention('test', config=config, now=datetime.now()+timedelta(days=2))
    assert stage.read_bytes() == b'abandoned by another owner'


def test_staging_cleanup_does_not_claim_shared_writable_files(tmp_path):
    config = retention_config(tmp_path, delete_orphaned_media=True)
    stage = Path(config['media']['snapshots_path']) / ('.wamf-archive-'+'e'*32+'.jpg.part')
    stage.write_bytes(b'not a private WAMF staging entry')
    stage.chmod(0o666)
    retention_service.run_retention('test', config=config, now=datetime.now()+timedelta(days=2))
    assert stage.read_bytes() == b'not a private WAMF staging entry'
