"""Canonical clip policy, migration compatibility and offline archive enforcement."""

from copy import deepcopy

import pytest

from app import archive_media
from app.config_migration import migrate_config
from app.config_validation import validate_config
from app.frigate_client import FrigateClient, FrigateError
from app.frigate_settings import clip_download_limit_bytes
from tests import test_archive_media as archive_fixtures
from tests import test_frigate_client_transport as transport_fixtures

archive_paths = archive_fixtures.archive_paths
wire = transport_fixtures.wire


@pytest.fixture
def unavailable_snapshot(monkeypatch):
    original = FrigateClient.stream_event_media

    def clip_only(self, event_id, media_name, **kwargs):
        if media_name == 'snapshot.jpg':
            raise FrigateError('snapshot reacquisition unavailable', status_code=404)
        return original(self, event_id, media_name, **kwargs)

    monkeypatch.setattr(FrigateClient, 'stream_event_media', clip_only)


@pytest.mark.parametrize('section,expected', [({}, 64), ({'clip_download_limit_mib': 1}, 1),
                                            ({'clip_download_limit_mib': 128}, 128),
                                            ({'clip_download_limit_mib': 512}, 512)])
def test_validated_policy(section, expected):
    assert clip_download_limit_bytes(section) == expected * 1024 * 1024
    assert validate_config({'frigate': section}).is_valid


@pytest.mark.parametrize('value', [None, True, False, '64', 0, -1, 1.5, 64.0, 513, [], {}])
def test_invalid_policy_rejected_before_client_can_request(value):
    section = {'clip_download_limit_mib': value}
    result = validate_config({'frigate': section})
    assert not result.is_valid
    assert any(issue.field == 'frigate.clip_download_limit_mib' and '1 to 512' in issue.message
               for issue in result.errors)
    with pytest.raises(ValueError, match='frigate.clip_download_limit_mib'):
        FrigateClient('https://fixture.invalid', frigate_config=section)


@pytest.mark.parametrize('section', [{}, {'clip_download_limit_mib': 200}])
def test_migration_is_repeatable_and_does_not_materialize_defaults(section):
    source = {'frigate': {**section, 'frigate_url': 'http://fixture', 'mqtt_server': 'broker'}}
    before = deepcopy(source)
    migrated = migrate_config(source).config
    assert source == before
    assert migrate_config(migrated).config == migrated
    assert migrated['frigate'].get('clip_download_limit_mib') == section.get('clip_download_limit_mib')
    assert clip_download_limit_bytes(migrated['frigate']) == clip_download_limit_bytes(section)


@pytest.mark.parametrize('mode', ['legacy', 'representative'])
@pytest.mark.parametrize('extra', [0, 1])
@pytest.mark.parametrize('headers', [{}, {'Content-Length': '1'}, {'Transfer-Encoding': 'chunked'}])
def test_both_archive_paths_use_custom_limit(archive_paths, wire, unavailable_snapshot, mode, extra, headers):
    import threading

    snapshots, clips, _, _ = archive_paths
    snapshot = snapshots / 'e1.jpg'
    snapshot.write_bytes(b'existing snapshot')
    limit = 1024 * 1024
    mocked, body, sent = wire(content=b'x' * (limit + extra), headers=headers)
    section = {'clip_download_limit_mib': 1}
    with mocked:
        if mode == 'legacy':
            result = archive_media.archive_clip('https://fixture.invalid', 'e1', frigate_config=section)
        else:
            result = archive_media.archive_representative(
                FrigateClient('https://fixture.invalid', frigate_config=section), 'e1', threading.Event(), existing=(str(snapshot), None))[1]
    # A declared length of one is inconsistent even when the actual size fits.
    success = not extra and not headers.get('Content-Length')
    assert result == (str(clips / 'e1.mp4') if success else None)
    if success:
        assert (clips / 'e1.mp4').stat().st_size == limit
    else:
        assert not (clips / 'e1.mp4').exists()
    assert snapshot.read_bytes() == b'existing snapshot'
    assert not list(clips.glob('*.pending'))
    assert len(sent) == 1 and body.was_closed and wire.sessions[-1].closed


def test_snapshot_limit_is_independent_of_clip_setting(wire):
    mocked, body, _ = wire(content=b'x' * (2 * 1024 * 1024))
    with mocked:
        assert len(FrigateClient('https://fixture.invalid', frigate_config={
            'clip_download_limit_mib': 1}).get_event_snapshot('e1')) == 2 * 1024 * 1024
    assert body.was_closed


@pytest.mark.parametrize('mode', ['legacy', 'representative'])
def test_custom_limit_above_old_ceiling_is_not_capped_at_64_mib(archive_paths, wire, unavailable_snapshot, mode):
    import threading

    snapshots, clips, _, _ = archive_paths
    (snapshots / 'e1.jpg').write_bytes(b'existing snapshot')
    limit = 65 * 1024 * 1024
    section = {'clip_download_limit_mib': 65}
    mocked, body, _ = wire(content=b'x' * limit, headers={'Content-Length': str(limit)})
    with mocked:
        if mode == 'legacy':
            result = archive_media.archive_clip('https://fixture.invalid', 'e1', frigate_config=section)
        else:
            result = archive_media.archive_representative(
                FrigateClient('https://fixture.invalid', frigate_config=section), 'e1', threading.Event(), existing=(str(snapshots / 'e1.jpg'), None))[1]
    assert result == str(clips / 'e1.mp4')
    assert (clips / 'e1.mp4').stat().st_size == limit
    assert body.was_closed and wire.sessions[-1].closed


def test_supervised_worker_client_receives_clip_policy(wire, monkeypatch, tmp_path):
    from unittest.mock import Mock

    import speciesid
    import webui
    from app.frigate_client import FrigateError

    monkeypatch.setattr(webui, 'configure_runtime', Mock())
    speciesid.configure_worker_runtime({'frigate': {
        'frigate_url': 'https://fixture.invalid', 'clip_download_limit_mib': 2,
    }}, tmp_path / 'unused.db')
    mocked, body, _ = wire(headers={'Content-Length': str(2 * 1024 * 1024 + 1)})
    with (mocked, pytest.raises(FrigateError) as caught,
          speciesid.frigate_client.stream_event_media('e1', 'clip.mp4')):
        pytest.fail('worker must use the configured ceiling')
    assert caught.value.status_code == 413
    assert body.reads == 0 and body.was_closed and wire.sessions[-1].closed
