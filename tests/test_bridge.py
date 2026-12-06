import json
from unittest.mock import patch

import pytest
import yaml

from app.frigate_transport import FrigateTransportError
from integrations.bridge import (
    post_event,
    post_health_event,
    post_observation_event,
)

BRIDGE_CONFIG = {
    "enabled": True,
    "events_url": "http://bridge.test/api/events",
    "timeout_seconds": 0.75,
}


def test_post_event_uses_configured_url_timeout_and_accepts_2xx():
    with patch(
        "integrations.bridge.read_request",
        return_value=201,
    ) as mock_post:
        result = post_event(
            BRIDGE_CONFIG,
            category="system",
            level="warning",
            title="WAMF health degraded",
            details="MQTT offline",
        )

    assert result is True
    mock_post.assert_called_once_with(
        "POST", "http://bridge.test/api/events",
        data=json.dumps({
            "source": "WAMF",
            "category": "system",
            "level": "warning",
            "title": "WAMF health degraded",
            "details": "MQTT offline",
        }),
        headers={"Content-Type": "application/json"}, timeout=0.75,
        max_bytes=None, accepted_statuses=range(200, 300), allow_encoded_status=True,
    )


def test_health_wrapper_uses_system_category_without_none_values():
    with patch(
        "integrations.bridge.read_request",
        return_value=200,
    ) as mock_post:
        assert (
            post_health_event(
                BRIDGE_CONFIG,
                level="info",
                title="WAMF health recovered",
                details=None,
            )
            is True
        )

    payload = json.loads(mock_post.call_args.kwargs["data"])
    assert payload["category"] == "system"
    assert payload["details"] == ""
    assert "None" not in str(payload)


def test_disabled_bridge_makes_no_request():
    with patch("integrations.bridge.read_request") as mock_post:
        assert post_observation_event({"enabled": False}) is False
    mock_post.assert_not_called()


def test_enabled_bridge_posts_expected_payload_and_timeout():
    response = 204

    with patch(
        "integrations.bridge.read_request",
        return_value=response,
    ) as mock_post:
        result = post_observation_event(
            BRIDGE_CONFIG,
            common_name="American Robin",
            scientific_name="Turdus migratorius",
            confidence=0.9234,
            camera="birdcam",
            frigate_event="evt-001",
        )

    assert result is True
    mock_post.assert_called_once_with(
        "POST", "http://bridge.test/api/events",
        data=json.dumps({
            "source": "WAMF",
            "category": "observation",
            "level": "info",
            "title": "American Robin observed",
            "details": (
                "Camera: birdcam | Scientific: Turdus migratorius | "
                "Confidence: 92.3% | Frigate event: evt-001"
            ),
        }),
        headers={"Content-Type": "application/json"}, timeout=0.75,
        max_bytes=None, accepted_statuses=range(200, 300), allow_encoded_status=True,
    )


def test_missing_optional_fields_do_not_render_none():
    response = 200

    with patch(
        "integrations.bridge.read_request",
        return_value=response,
    ) as mock_post:
        assert post_observation_event(BRIDGE_CONFIG) is True

    payload = json.loads(mock_post.call_args.kwargs["data"])
    assert payload["title"] == "Observation recorded"
    assert payload["details"] == ""
    assert "None" not in str(payload)


def test_connection_failure_does_not_raise():
    with patch(
        "integrations.bridge.read_request",
        side_effect=FrigateTransportError("connection_error"),
    ):
        assert post_observation_event(BRIDGE_CONFIG) is False


def test_timeout_does_not_raise():
    with patch(
        "integrations.bridge.read_request",
        side_effect=FrigateTransportError("timeout"),
    ):
        assert post_observation_event(BRIDGE_CONFIG) is False


def test_non_2xx_response_does_not_raise():
    with patch(
        "integrations.bridge.read_request",
        return_value=503,
    ):
        assert post_observation_event(BRIDGE_CONFIG) is False


def test_invalid_response_does_not_raise():
    with patch(
        "integrations.bridge.read_request",
        return_value=object(),
    ):
        assert post_observation_event(BRIDGE_CONFIG) is False


INVALID_TIMEOUTS = [None, True, False, '1', '', [], {}, 0, -1, 10.01,
                    float('inf'), float('-inf'), float('nan'), 10**400]


@pytest.mark.parametrize('timeout', INVALID_TIMEOUTS)
def test_invalid_runtime_timeout_never_starts_network(timeout):
    with patch('integrations.bridge.read_request') as send:
        assert not post_event({**BRIDGE_CONFIG, 'timeout_seconds': timeout}, '', '', '')
    send.assert_not_called()


@pytest.mark.parametrize('version', [1, 2])
@pytest.mark.parametrize('timeout', INVALID_TIMEOUTS)
def test_loader_and_validation_reject_same_timeout(tmp_path, version, timeout):
    from app.config_loader import load_runtime_config
    from app.config_validation import validate_config

    config = {'config_version': version, 'bridge': {'timeout_seconds': timeout}}
    path = tmp_path / 'config.yml'
    path.write_text(yaml.safe_dump(config))
    path.with_name('secrets.yml').write_text('secrets_version: 1\n')
    before = path.read_bytes()
    with pytest.raises(ValueError, match='bridge.timeout_seconds'):
        load_runtime_config(path)
    assert any(issue.field == 'bridge.timeout_seconds'
               for issue in validate_config(config).errors)
    assert path.read_bytes() == before


@pytest.mark.parametrize('version', [1, 2])
@pytest.mark.parametrize('settings,expected', [({}, 1), ({'timeout_seconds': .01}, .01),
                                            ({'timeout_seconds': 1}, 1),
                                            ({'timeout_seconds': 10}, 10)])
def test_missing_and_valid_timeouts_survive_loading_and_migration(tmp_path, version, settings, expected):
    from app.config_loader import load_runtime_config
    from app.config_validation import validate_config

    config = {'config_version': version, 'bridge': settings}
    path = tmp_path / 'config.yml'
    path.write_text(yaml.safe_dump(config))
    path.with_name('secrets.yml').write_text('secrets_version: 1\n')
    loaded = load_runtime_config(path)
    assert loaded == {**config, 'config_version': 2}
    assert validate_config(loaded).is_valid
    with patch('integrations.bridge.read_request', return_value=204) as send:
        assert post_event({'enabled': True, 'events_url': BRIDGE_CONFIG['events_url'],
                           **settings}, '', '', '')
    assert send.call_args.kwargs['timeout'] == expected


@pytest.mark.parametrize('status', [200, 201, 202, 204, 299])
def test_all_2xx_statuses_are_success(status):
    with patch('integrations.bridge.read_request', return_value=status):
        assert post_observation_event(BRIDGE_CONFIG)


def test_unexpected_exception_cannot_disclose_url_or_credentials(caplog, monkeypatch):
    monkeypatch.setattr('integrations.bridge._last_warning_at', 0)
    with patch('integrations.bridge.read_request', side_effect=ValueError('PRIVATE-URL')):
        assert not post_observation_event(BRIDGE_CONFIG)
    assert 'PRIVATE-URL' not in caplog.text


@pytest.mark.parametrize('status', [201, 204])
@pytest.mark.parametrize('encoding', ['gzip', 'identity'])
def test_status_only_never_reads_encoded_or_large_body(monkeypatch, status, encoding):
    from tests.frigate_http_mock import make_wire

    offline = make_wire(monkeypatch)
    mocked, body, sent = offline(status=status, content=b'do not read', headers={
        'Content-Encoding': encoding, 'Content-Length': str(32 * 1024**2)}, fail=True)
    with mocked:
        assert post_observation_event(BRIDGE_CONFIG)
    assert len(sent) == 1
    assert body.reads == 0 and body.was_closed
    assert all(session.closed for session in offline.sessions)
