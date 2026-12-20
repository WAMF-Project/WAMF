"""
Tests for the MQTT new-species-ever notification feature.
"""

import inspect
import json
import signal
import sqlite3
import threading
from copy import deepcopy
from unittest.mock import MagicMock, patch

import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

import speciesid
from tests import test_classifier as classifier_fixtures

synthetic_snapshot = classifier_fixtures.synthetic_snapshot


@pytest.fixture(autouse=True)
def preserve_health_worker_state(monkeypatch, tmp_path):
    from app import health
    path = tmp_path / 'config.yml'
    path.write_text('config_version: 2\n', encoding='utf-8')
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(path))
    monkeypatch.setattr(health, '_detection_worker_enabled', None)
    monkeypatch.setattr(speciesid, 'initialize_worker', lambda *args: None)


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------


def test_load_config_uses_shared_config_path(monkeypatch, tmp_path):
    config_path = tmp_path / "mounted-config.yml"
    config_path.write_text("frigate:\n  frigate_url: http://frigate:5000\n")
    monkeypatch.setenv("WHOSATMYFEEDER_CONFIG", str(config_path))

    with patch("speciesid.FrigateClient") as client_factory:
        speciesid.load_config()

    assert speciesid.config == {
        "config_version": 2,
        "frigate": {"frigate_url": "http://frigate:5000"},
    }
    client_factory.assert_called_once_with("http://frigate:5000", frigate_config=speciesid.config['frigate'])
    assert speciesid.frigate_client is client_factory.return_value


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_det_db(path: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE detections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            detection_time TEXT NOT NULL,
            detection_index INTEGER,
            score REAL,
            display_name TEXT,
            category_name TEXT,
            frigate_event TEXT UNIQUE,
            camera_name TEXT,
            wamf_snapshot_path TEXT,
            wamf_clip_path TEXT
        )
    """)
    conn.commit()
    conn.close()


def _insert(
    path: str, display_name: str, frigate_event: str, score: float = 0.9
) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        """INSERT INTO detections
               (detection_time, detection_index, score, display_name, category_name, frigate_event, camera_name, wamf_snapshot_path, wamf_clip_path)
           VALUES ('2024-06-01 08:00:00', 1, ?, ?, 'bird', ?, 'birdcam', NULL, NULL)""",
        (score, display_name, frigate_event),
    )
    conn.commit()
    conn.close()


@pytest.fixture()
def fresh_db(tmp_path):
    db = str(tmp_path / "fresh.db")
    _make_det_db(db)
    return db


# ---------------------------------------------------------------------------
# publish_new_species helper
# ---------------------------------------------------------------------------


def test_publish_new_species_publishes_all_six_topics():
    client = MagicMock()
    speciesid.publish_new_species(
        client,
        common_name="American Robin",
        scientific_name="Turdus migratorius",
        score=0.9234,
        camera_name="birdcam",
        frigate_event="evt-001",
    )
    assert client.publish.call_count == 6


def test_publish_new_species_correct_topics():
    client = MagicMock()
    speciesid.publish_new_species(
        client, "American Robin", "Turdus migratorius", 0.9234, "birdcam", "evt-001"
    )
    published_topics = {c.args[0] for c in client.publish.call_args_list}
    assert published_topics == {
        "whosatmyfeeder/new_species/common_name",
        "whosatmyfeeder/new_species/scientific_name",
        "whosatmyfeeder/new_species/score",
        "whosatmyfeeder/new_species/camera",
        "whosatmyfeeder/new_species/frigate_event",
        "whosatmyfeeder/new_species",
    }


def test_publish_new_species_all_retained():
    client = MagicMock()
    speciesid.publish_new_species(
        client, "American Robin", "Turdus migratorius", 0.9234, "birdcam", "evt-001"
    )
    for c in client.publish.call_args_list:
        assert c.kwargs.get("retain") is True, f"retain not set on {c.args[0]}"


def test_publish_new_species_correct_payloads():
    client = MagicMock()
    speciesid.publish_new_species(
        client, "American Robin", "Turdus migratorius", 0.9234, "birdcam", "evt-001"
    )
    payloads = {c.args[0]: c.args[1] for c in client.publish.call_args_list}
    assert payloads["whosatmyfeeder/new_species/common_name"] == "American Robin"
    assert (
        payloads["whosatmyfeeder/new_species/scientific_name"] == "Turdus migratorius"
    )
    assert payloads["whosatmyfeeder/new_species/score"] == "0.92"
    assert payloads["whosatmyfeeder/new_species/camera"] == "birdcam"
    assert payloads["whosatmyfeeder/new_species/frigate_event"] == "evt-001"


def test_publish_new_species_score_is_2dp():
    client = MagicMock()
    speciesid.publish_new_species(
        client, "Robin", "Turdus migratorius", 0.123456789, "birdcam", "evt-001"
    )
    payloads = {c.args[0]: c.args[1] for c in client.publish.call_args_list}
    assert payloads["whosatmyfeeder/new_species/score"] == "0.12"


def test_publish_new_species_json_topic_payload():
    client = MagicMock()
    speciesid.publish_new_species(
        client, "American Robin", "Turdus migratorius", 0.9234, "birdcam", "evt-001"
    )
    calls = {c.args[0]: c for c in client.publish.call_args_list}
    assert "whosatmyfeeder/new_species" in calls
    call = calls["whosatmyfeeder/new_species"]
    payload = json.loads(call.args[1])
    assert payload["common_name"] == "American Robin"
    assert payload["scientific_name"] == "Turdus migratorius"
    assert payload["score"] == "0.92"
    assert payload["camera"] == "birdcam"
    assert payload["frigate_event"] == "evt-001"
    assert call.kwargs.get("qos") == 1
    assert call.kwargs.get("retain") is True


# ---------------------------------------------------------------------------
# First-ever detection DB logic
# ---------------------------------------------------------------------------


def test_new_species_fires_when_count_is_one(fresh_db):
    """After inserting the first row for a species, count==1 → publish should fire."""
    _insert(fresh_db, "Turdus migratorius", "evt-001")

    conn = sqlite3.connect(fresh_db)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT COUNT(*) FROM detections WHERE display_name = ?",
        ("Turdus migratorius",),
    )
    count = cursor.fetchone()[0]
    conn.close()

    assert count == 1


def test_new_species_does_not_fire_on_second_detection(fresh_db):
    """After a second detection of the same species, count > 1 → no publish."""
    _insert(fresh_db, "Turdus migratorius", "evt-001")
    _insert(fresh_db, "Turdus migratorius", "evt-002")

    conn = sqlite3.connect(fresh_db)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT COUNT(*) FROM detections WHERE display_name = ?",
        ("Turdus migratorius",),
    )
    count = cursor.fetchone()[0]
    conn.close()

    assert count == 2


def test_different_species_each_trigger_independently(fresh_db):
    """Two different species both show count==1 after their first detection."""
    _insert(fresh_db, "Turdus migratorius", "evt-001")
    _insert(fresh_db, "Cyanocitta cristata", "evt-002")

    conn = sqlite3.connect(fresh_db)
    cursor = conn.cursor()

    cursor.execute(
        "SELECT COUNT(*) FROM detections WHERE display_name = ?",
        ("Turdus migratorius",),
    )
    assert cursor.fetchone()[0] == 1

    cursor.execute(
        "SELECT COUNT(*) FROM detections WHERE display_name = ?",
        ("Cyanocitta cristata",),
    )
    assert cursor.fetchone()[0] == 1

    conn.close()


def test_score_update_does_not_add_row(fresh_db):
    """An UPDATE to the same frigate_event doesn't add a second row — no new-species fire."""
    _insert(fresh_db, "Turdus migratorius", "evt-001", score=0.75)

    conn = sqlite3.connect(fresh_db)
    conn.execute(
        "UPDATE detections SET score = ? WHERE frigate_event = ?", (0.92, "evt-001")
    )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(fresh_db)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT COUNT(*) FROM detections WHERE display_name = ?",
        ("Turdus migratorius",),
    )
    count = cursor.fetchone()[0]
    conn.close()

    assert count == 1


def test_bridge_notification_runs_after_successful_commit():
    conn = MagicMock()

    with patch("speciesid.post_observation_event") as mock_bridge:
        mock_bridge.side_effect = lambda *args, **kwargs: (
            conn.commit.assert_called_once_with()
        )
        speciesid.config = {"bridge": {"enabled": True}}
        speciesid.commit_detection(conn, {"common_name": "American Robin"})

    mock_bridge.assert_called_once()


def test_bridge_notification_not_run_when_commit_fails():
    conn = MagicMock()
    conn.commit.side_effect = sqlite3.OperationalError("commit failed")

    with patch("speciesid.post_observation_event") as mock_bridge, pytest.raises(
        sqlite3.OperationalError
    ):
        speciesid.commit_detection(conn, {"common_name": "American Robin"})

    mock_bridge.assert_not_called()


def test_observation_commits_and_continues_after_bridge_timeout(monkeypatch):
    from app.frigate_transport import FrigateTransportError

    monkeypatch.setattr(speciesid, 'config', {'bridge': {
        'enabled': True, 'events_url': 'http://synthetic.invalid/events'}})
    with sqlite3.connect(':memory:') as conn:
        conn.execute('CREATE TABLE observations (name TEXT)')
        completed = []

        def send(*args, **kwargs):
            assert not conn.in_transaction
            completed.append(conn.execute('SELECT COUNT(*) FROM observations').fetchone()[0])
            if len(completed) == 1:
                raise FrigateTransportError('timeout')
            return 204

        with patch('integrations.bridge.read_request', side_effect=send):
            for name in ('first', 'second'):
                conn.execute('INSERT INTO observations VALUES (?)', (name,))
                speciesid.commit_detection(conn, {'common_name': name})
        assert completed == [1, 2]


def test_health_monitor_starts_in_flask_process(monkeypatch):
    from tests.worker_subprocess import mock_web_listener

    monkeypatch.setattr(speciesid, 'config', {"webui": {"host": "127.0.0.1", "port": 7766}})
    monkeypatch.setattr('app.metadata_tasks.stop_metadata_worker', lambda: None)
    serve = MagicMock()
    with patch("speciesid.start_health_monitor") as monitor, mock_web_listener(serve):
        speciesid.run_webui()
    monitor.assert_called_once()
    assert monitor.call_args.kwargs['stop_event'].is_set()
    serve.assert_called_once_with(speciesid.app, '127.0.0.1', 7766)


# ---------------------------------------------------------------------------
# Threshold gating
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "score,threshold,expect_write",
    [
        (0.13, 0.7, False),  # below threshold (real-world: Night Heron scored 0.13)
        (0.70, 0.7, False),  # exactly at threshold — strict > means no write
        (0.92, 0.7, True),  # above threshold — should write to DB
    ],
)
def test_threshold_gating(fresh_db, score, threshold, expect_write, synthetic_snapshot):
    """score must be strictly > threshold for a detection to be written to the DB."""
    speciesid.config = {
        "frigate": {
            "camera": ["birdcam"],
            "frigate_url": "http://localhost:5000",
        },
        "classification": {"threshold": threshold},
    }

    message = MagicMock()
    message.retain = False
    message.topic = "frigate/events"
    message.payload = json.dumps(
        {
            "type": "new",
            "after": {
                "camera": "birdcam",
                "label": "bird",
                "id": "evt-threshold-test",
                "start_time": 1700000000.0,
            },
        }
    )

    mock_frigate = MagicMock()
    mock_frigate.get_event_snapshot.return_value = synthetic_snapshot

    fake_category = MagicMock()
    fake_category.index = 42  # not 964 (background)
    fake_category.score = score
    fake_category.display_name = "Turdus migratorius"
    fake_category.category_name = "bird"

    client = MagicMock()

    with patch.object(speciesid, "DBPATH", fresh_db), patch.object(
        speciesid, "frigate_client", mock_frigate
    ), patch(
        "speciesid.classify", return_value=[fake_category]
    ) as mock_classify, patch(
        "speciesid.get_common_name", return_value="American Robin"
    ), patch(
        "speciesid.archive_snapshot", return_value=None
    ), patch(
        "speciesid.archive_clip", return_value=None
    ), patch(
        "speciesid.set_sublabel"
    ) as mock_set_sublabel:
        speciesid.on_message(client, None, message)

    mock_frigate.get_event_snapshot.assert_called_once_with(
        "evt-threshold-test", crop=True, quality=95
    )
    mock_classify.assert_called_once()
    classified_image = mock_classify.call_args.args[0]
    assert classified_image.shape == (224, 224, 3)
    assert str(classified_image.dtype) == 'uint8' and classified_image.flags.c_contiguous

    conn = sqlite3.connect(fresh_db)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM detections")
    count = cursor.fetchone()[0]
    conn.close()

    if expect_write:
        assert count == 1
        mock_set_sublabel.assert_called_once_with(
            mock_frigate, "evt-threshold-test", "American Robin"
        )
    else:
        assert count == 0
        client.publish.assert_not_called()
        mock_set_sublabel.assert_not_called()


def test_snapshot_frigate_error_skips_classification(fresh_db, caplog):
    speciesid.config = {
        "frigate": {
            "camera": ["birdcam"],
            "frigate_url": "http://frigate:5000",
        },
        "classification": {"threshold": 0.7},
    }
    message = MagicMock(
        retain=False,
        topic="frigate/events",
        payload=json.dumps(
            {
                "type": "new",
                "after": {
                    "camera": "birdcam",
                    "label": "bird",
                    "id": "evt-snapshot-error",
                    "start_time": 1700000000.0,
                },
            }
        ),
    )
    mock_frigate = MagicMock()
    mock_frigate.get_event_snapshot.side_effect = speciesid.FrigateError(
        "snapshot unavailable"
    )

    with patch.object(speciesid, "DBPATH", fresh_db), patch.object(
        speciesid, "frigate_client", mock_frigate
    ), patch("speciesid.classify") as classify:
        speciesid.on_message(MagicMock(), None, message)

    mock_frigate.get_event_snapshot.assert_called_once_with(
        "evt-snapshot-error", crop=True, quality=95
    )
    classify.assert_not_called()
    assert "Could not retrieve image due to request error" in caplog.text


def test_set_sublabel_uses_frigate_client_and_logs_success(caplog):
    caplog.set_level("INFO")
    client = MagicMock()

    speciesid.set_sublabel(client, "evt-001", "Black-capped Chickadee")

    client.set_event_sub_label.assert_called_once_with(
        "evt-001", "Black-capped Chickadee"
    )
    assert "Sublabel set successfully to: Black-capped Chickad" in caplog.text


def test_set_sublabel_frigate_error_is_logged_and_suppressed(caplog):
    client = MagicMock()
    client.set_event_sub_label.side_effect = speciesid.FrigateError(
        "sublabel unavailable"
    )

    speciesid.set_sublabel(client, "evt-001", "American Robin")

    client.set_event_sub_label.assert_called_once_with(
        "evt-001", "American Robin"
    )
    assert "Failed to set sublabel due to request error" in caplog.text


def test_webui_default_port_is_7767(monkeypatch):
    monkeypatch.setattr(speciesid, 'config', {})
    from tests.worker_subprocess import mock_web_listener

    monkeypatch.setattr('app.metadata_tasks.stop_metadata_worker', lambda: None)
    serve = MagicMock()
    with patch('speciesid.start_health_monitor'), mock_web_listener(serve):
        speciesid.run_webui()
    serve.assert_called_once_with(speciesid.app, '0.0.0.0', 7767)


def test_mqtt_connect_precedes_classifier_and_review_startup(monkeypatch, tmp_path):
    model = tmp_path / 'model.tflite'
    model.write_bytes(b'synthetic model identity')
    monkeypatch.setattr(speciesid, 'config', {
        'classification': {'model': str(model)},
        'mqtt': {
            'host': 'localhost',
            'authentication': {'enabled': True, 'username': 'test-user', 'password': 'test-password'},
            'tls': {'enabled': True, 'ca_certs': '/certs/test-ca.pem', 'insecure': False},
        },
        'frigate': {'camera': ['test-camera']},
    })
    monkeypatch.setattr(speciesid, 'DBPATH', tmp_path / 'test.db')
    monkeypatch.setattr(speciesid, 'frigate_client', MagicMock())
    writer = MagicMock()
    with (patch('speciesid.initialize_classifier') as initialize,
          patch('speciesid.mqtt.Client') as factory,
          patch.object(speciesid.ReviewReconciler, '__enter__', autospec=True) as enter_review,
          patch.object(speciesid.ReviewReconciler, '__exit__', autospec=True) as exit_review):
        client = factory.return_value
        context = None

        def connected(*args):
            nonlocal context
            initialize.assert_not_called()
            enter_review.assert_not_called()
            assert client.on_connect is speciesid.on_connect
            assert client.on_message is speciesid.on_message
            assert client.on_subscribe is speciesid.on_subscribe
            assert client.on_disconnect is speciesid.on_disconnect
            context = client.user_data_set.call_args.args[0]
            assert context.settings.host == 'localhost'
            assert context.runtime is writer
            client.username_pw_set.assert_called_once_with('test-user', 'test-password')
            client.tls_set.assert_called_once_with(ca_certs='/certs/test-ca.pem')
            client.tls_insecure_set.assert_called_once_with(False)

        def start_review(reconciler):
            initialize.assert_called_once_with(model)
            loaded = writer.record_classifier.call_args.args[0]
            assert loaded.state == 'ready'
            assert reconciler.terminal_classifier.model_id == f'custom:sha256:{loaded.sha256}'
            client.loop_forever.assert_not_called()
            client.subscribe.assert_not_called()
            return reconciler

        def loop():
            enter_review.assert_called_once_with(context.reconciler)
            exit_review.assert_not_called()

        client.connect.side_effect = connected
        enter_review.side_effect = start_review
        client.loop_forever.side_effect = loop
        speciesid.run_mqtt_client(writer)
        client.connect.assert_called_once_with('localhost', 1883)
        client.loop_forever.assert_called_once()
        exit_review.assert_called_once_with(context.reconciler, None, None, None)
        assert factory.call_args.kwargs['callback_api_version'] is speciesid.mqtt.CallbackAPIVersion.VERSION2
        assert factory.call_args.kwargs['client_id'].startswith('birdspeciesid')


@pytest.mark.parametrize('connection_fails', [True, False], ids=['connect-fails', 'classifier-fails'])
def test_mqtt_startup_failure_unwinds_worker(monkeypatch, tmp_path, connection_fails):
    monkeypatch.setattr(speciesid, 'config', {
        'classification': {'model': str(tmp_path / 'model.tflite')},
        'mqtt': {'host': 'fixture-broker'},
        'frigate': {'camera': ['test-camera']},
    })
    monkeypatch.setattr(speciesid, 'DBPATH', tmp_path / 'test.db')
    monkeypatch.setattr(speciesid, 'frigate_client', MagicMock())
    client = MagicMock()
    connect_error = ConnectionRefusedError('synthetic connection failure')
    classifier_error = ValueError('synthetic classifier failure')
    if connection_fails:
        client.connect.side_effect = connect_error
    writer, diagnostic = MagicMock(), MagicMock()
    publishers = []

    def publish(endpoint, runtime, stop):
        publishers.append((threading.current_thread(), endpoint, runtime, stop))
        stop.wait(timeout=2)

    previous_term = signal.getsignal(signal.SIGTERM)
    with (patch('speciesid.mqtt.Client', return_value=client),
          patch('speciesid.initialize_classifier', side_effect=classifier_error) as initialize,
          patch.object(speciesid.ReviewReconciler, '__init__',
                       side_effect=AssertionError('review started during failed startup')) as review,
          patch('speciesid.publish_mqtt', side_effect=publish),
          pytest.raises((ConnectionRefusedError, ValueError)) as failure):
        speciesid.run_mqtt_client(writer, diagnostic=diagnostic)

    assert failure.value is (connect_error if connection_fails else classifier_error)
    client.connect.assert_called_once_with('fixture-broker', 1883)
    review.assert_not_called()
    client.loop_forever.assert_not_called()
    writer.record.assert_called_once_with('started')
    if connection_fails:
        initialize.assert_not_called()
        client.socket.assert_not_called()
        writer.record_classifier.assert_not_called()
    else:
        initialize.assert_called_once()
        client.socket.return_value.close.assert_called_once_with()
        assert writer.record_classifier.call_args.args[0].state == 'failed'
    [(publisher, endpoint, runtime, stop)] = publishers
    assert endpoint is diagnostic and runtime is writer
    assert stop.is_set() and not publisher.is_alive()
    assert signal.getsignal(signal.SIGTERM) is previous_term


def test_runtime_ignores_legacy_aliases_beside_canonical_mqtt(monkeypatch):
    source = {
        "classification": {"model": "model.tflite"},
        "mqtt": {
            "host": "canonical-broker",
            "port": 2883,
            "topic_prefix": "kingfisher",
        },
        "frigate": {
            "mqtt_server": "legacy-broker",
            "mqtt_port": 1884,
            "main_topic": "legacy-topic",
        },
    }
    original = deepcopy(source)
    monkeypatch.setattr(speciesid, "config", source)

    with patch("speciesid.initialize_classifier"), patch(
        "speciesid.mqtt.Client"
    ) as factory, patch("speciesid.log_system_event"):
        client = factory.return_value
        client.subscribe.return_value = (0, 17)
        speciesid.run_mqtt_client()
        settings = client.user_data_set.call_args.args[0]
        speciesid.on_connect(client, settings, speciesid.mqtt.ConnectFlags(False),
                             ReasonCode(PacketTypes.CONNACK, "Success"), Properties(PacketTypes.CONNACK))

    client.connect.assert_called_once_with("canonical-broker", 2883)
    assert [item.args for item in client.subscribe.call_args_list] == [('kingfisher/events',), ('kingfisher/reviews',)]
    client.username_pw_set.assert_not_called()
    client.tls_set.assert_not_called()
    client.tls_insecure_set.assert_not_called()
    assert source == original


def test_mqtt_authentication_is_applied_only_when_enabled(monkeypatch):
    monkeypatch.setattr(speciesid, "config", {
        "classification": {"model": "model.tflite"},
        "mqtt": {
            "host": "secure-broker",
            "authentication": {
                "enabled": True,
                "username": "bird-user",
                "password": "secret-password",
            },
        },
    })

    with patch("speciesid.initialize_classifier"), patch(
        "speciesid.mqtt.Client"
    ) as factory:
        speciesid.run_mqtt_client()

    factory.return_value.username_pw_set.assert_called_once_with(
        "bird-user", "secret-password"
    )


@pytest.mark.parametrize("insecure", [True, False])
def test_mqtt_tls_configuration_preserves_insecure_setting(monkeypatch, insecure):
    monkeypatch.setattr(speciesid, "config", {
        "classification": {"model": "model.tflite"},
        "mqtt": {
            "host": "tls-broker",
            "tls": {
                "enabled": True,
                "ca_certs": "/certs/ca.pem",
                "insecure": insecure,
            },
        },
    })

    with patch("speciesid.initialize_classifier"), patch(
        "speciesid.mqtt.Client"
    ) as factory:
        speciesid.run_mqtt_client()

    client = factory.return_value
    client.tls_set.assert_called_once_with(ca_certs="/certs/ca.pem")
    client.tls_insecure_set.assert_called_once_with(insecure)


def test_speciesid_mqtt_setup_contains_no_legacy_alias_resolution():
    source = "\n".join(
        inspect.getsource(function)
        for function in (
            speciesid._mqtt_runtime_settings,
            speciesid.run_mqtt_client,
            speciesid.on_connect,
            speciesid._on_message_inner,
        )
    )

    for legacy_key in (
        "mqtt_server",
        "mqtt_port",
        "mqtt_auth",
        "mqtt_username",
        "mqtt_password",
        "mqtt_use_tls",
        "mqtt_tls_ca_certs",
        "mqtt_tls_insecure",
        "main_topic",
    ):
        assert legacy_key not in source


def test_refused_mqtt_connection_is_not_reported_as_connected():
    client = MagicMock()
    with patch('speciesid.log_system_event') as event:
        speciesid.on_connect(client, None, speciesid.mqtt.ConnectFlags(False),
                             ReasonCode(PacketTypes.CONNACK, "Not authorized"), Properties(PacketTypes.CONNACK))
    client.subscribe.assert_not_called()
    event.assert_not_called()


def test_successful_mqtt_connection_subscribes_to_configured_topic(monkeypatch):
    monkeypatch.setattr(speciesid, 'config', {'mqtt': {'topic_prefix': 'custom'}})
    client = MagicMock()
    with patch('speciesid.log_system_event'):
        speciesid.on_connect(client, None, speciesid.mqtt.ConnectFlags(False),
                             ReasonCode(PacketTypes.CONNACK, "Success"), Properties(PacketTypes.CONNACK))
    assert [item.args for item in client.subscribe.call_args_list] == [('custom/events',), ('custom/reviews',)]


@pytest.mark.usefixtures('standalone_startup_storage')
def test_parent_initializes_config_and_schema_before_spawning_workers(monkeypatch):
    calls = []
    monkeypatch.setattr(speciesid, 'config', {
        'frigate': {'frigate_url': 'http://frigate', 'camera': ['birdcam']},
        'mqtt': {'host': 'mqtt', 'topic_prefix': 'frigate'},
        'classification': {'model': 'model.tflite', 'threshold': 0.7},
    })
    monkeypatch.setattr(speciesid, 'load_config', lambda: calls.append('config'))
    monkeypatch.setattr(speciesid, 'ensure_schema', lambda path: calls.append('schema'))
    from tests.worker_subprocess import mock_worker_start

    def process(*args, **kwargs):
        assert calls == ['config', 'schema']
        return MagicMock(poll=lambda: 0, wait=lambda **kw: 0, returncode=0)
    factory = MagicMock(side_effect=process)
    with mock_worker_start(factory), patch('speciesid.log_system_event'):
        speciesid.main()
    assert factory.call_count == 2


@pytest.mark.parametrize('granted_qos,ready', [
    ([0], True), ([1], True), ([2], True), ([0, 1, 2], True),
    ([128], False), ([0, 128], False), ([135], False), ([], False),
])
def test_subscription_readiness_requires_successful_ack(granted_qos, ready):
    with patch.object(speciesid.logger, 'info') as info, patch.object(speciesid.logger, 'warning') as warning:
        speciesid.on_subscribe(
            MagicMock(), None, 1,
            [ReasonCode(PacketTypes.SUBACK, identifier=qos) for qos in granted_qos],
            Properties(PacketTypes.SUBACK),
        )
    assert info.called is ready
    assert warning.called is not ready


@pytest.mark.parametrize('reason,expected_reconnects', [
    ('Success', 0), ('Unspecified error', 3), ('Keep alive timeout', 3),
])
def test_v2_disconnect_preserves_reconnect_retries_and_timing(reason, expected_reconnects):
    client = MagicMock()
    client.reconnect.side_effect = [OSError('offline'), RuntimeError('offline'), None]
    with patch.object(speciesid.time, 'sleep') as sleep:
        speciesid.on_disconnect(
            client, None, speciesid.mqtt.DisconnectFlags(False),
            ReasonCode(PacketTypes.DISCONNECT, reason), Properties(PacketTypes.DISCONNECT),
        )
    assert client.reconnect.call_count == expected_reconnects
    assert sleep.call_args_list == ([((60,), {})] * 2 if expected_reconnects else [])


@pytest.mark.parametrize('wire_code,connected', [(0, True), (2, False), (3, False), (4, False), (5, False)])
def test_production_receives_real_paho_connack_dispatch(monkeypatch, wire_code, connected):
    monkeypatch.setattr(speciesid, 'config', {'mqtt': {'topic_prefix': 'custom'}})
    client = speciesid.mqtt.Client(
        speciesid.mqtt.CallbackAPIVersion.VERSION2, client_id='test-production',
    )
    client.on_connect = speciesid.on_connect
    client._in_packet.update(remaining_length=2, packet=bytes([0, wire_code]))
    with patch.object(client, 'subscribe') as subscribe, patch('speciesid.log_system_event') as event:
        client._handle_connack()
    if connected:
        assert [item.args for item in subscribe.call_args_list] == [('custom/events',), ('custom/reviews',)]
        event.assert_called_once()
    else:
        subscribe.assert_not_called()
        event.assert_not_called()


@pytest.mark.parametrize('wire_codes,ready', [(b'\x00', True), (b'\x80', False)])
def test_production_receives_real_paho_suback_dispatch(wire_codes, ready):
    client = speciesid.mqtt.Client(speciesid.mqtt.CallbackAPIVersion.VERSION2)
    client.on_subscribe = speciesid.on_subscribe
    client._in_packet['packet'] = b'\x00\x01' + wire_codes
    with patch.object(speciesid.logger, 'info') as info, patch.object(speciesid.logger, 'warning') as warning:
        client._handle_suback()
    assert info.called is ready
    assert warning.called is not ready
