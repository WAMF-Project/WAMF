import json
import sqlite3
import threading
from contextlib import ExitStack, closing, contextmanager, nullcontext
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from PIL import Image

import speciesid
from tests.worker_subprocess import run_worker_scenario

REPO_ROOT = Path(__file__).resolve().parent.parent
MODEL_PATH = REPO_ROOT / 'model.tflite'


@pytest.fixture
def synthetic_snapshot():
    """Portable, non-square RGB input; no camera or local media required."""
    rows, columns = np.indices((120, 320))
    pixels = np.stack(
        (columns % 256, rows % 256, (rows + columns) % 256), axis=-1
    ).astype(np.uint8)
    snapshot = BytesIO()
    Image.fromarray(pixels).save(snapshot, format='PNG')
    return snapshot.getvalue()


@pytest.fixture(autouse=True)
def restore_classifier_state():
    """Release each test's interpreter, including its native XNNPACK threads.

    Native deployment initializes the classifier only in the MQTT child.
    Keeping this test's interpreter in speciesid globals instead leaks its
    native threads into later supervisor/manager tests in the pytest parent.
    """
    names = (
        'classifier', 'classifier_input', 'classifier_output',
        'classifier_display_names', 'classifier_category_names',
        'classifier_background_index',
    )
    previous = {name: getattr(speciesid, name) for name in names}
    try:
        yield
    finally:
        for name, value in previous.items():
            setattr(speciesid, name, value)


class FakeInterpreter:
    def __init__(self, *, model_path, num_threads):
        self.model_path = model_path
        self.num_threads = num_threads
        self.allocate_calls = 0
        self.invoke_calls = 0
        self.input = None
        self.output = np.zeros((1, 965), dtype=np.uint8)
        self.output[0, 665] = 22

    def allocate_tensors(self):
        self.allocate_calls += 1

    def get_input_details(self):
        return [{
            'index': 170,
            'shape': np.array([1, 224, 224, 3]),
            'dtype': np.uint8,
            'quantization': (0.0078125, 128),
        }]

    def get_output_details(self):
        return [{
            'index': 171,
            'shape': np.array([1, 965]),
            'dtype': np.uint8,
            'quantization': (0.00390625, 0),
        }]

    def set_tensor(self, index, value):
        assert index == 170
        self.input = value

    def invoke(self):
        self.invoke_calls += 1

    def get_tensor(self, index):
        assert index == 171
        return self.output


def test_litert_initialization_and_category_compatibility():
    with patch('speciesid.Interpreter', FakeInterpreter):
        interpreter = speciesid.initialize_classifier(MODEL_PATH)

    image = np.zeros((224, 224, 3), dtype=np.uint8)
    categories = speciesid.classify(image)

    assert interpreter.model_path == str(MODEL_PATH)
    assert interpreter.num_threads == 4
    assert interpreter.allocate_calls == 1
    assert interpreter.invoke_calls == 1
    assert interpreter.input.shape == (1, 224, 224, 3)
    assert interpreter.input.flags.c_contiguous
    assert categories == [speciesid.Category(
        index=665,
        score=0.0859375,
        display_name='Cyanistes caeruleus',
        category_name='/m/01kvvt',
    )]
    with patch('app.queries.NAMEDBPATH', str(REPO_ROOT / 'birdnames.db')):
        assert speciesid.get_common_name(categories[0].display_name) == 'Eurasian Blue Tit'


def test_classifier_filters_sorts_and_limits_results():
    with patch('speciesid.Interpreter', FakeInterpreter):
        interpreter = speciesid.initialize_classifier(MODEL_PATH)

    interpreter.output.fill(0)
    interpreter.output[0, 10] = 12  # Below the 0.05 threshold.
    interpreter.output[0, 20] = 13
    interpreter.output[0, 30] = 14
    interpreter.output[0, 40] = 15
    interpreter.output[0, 50] = 16
    interpreter.output[0, 60] = 17
    interpreter.output[0, 70] = 18

    categories = speciesid.classify(
        np.zeros((224, 224, 3), dtype=np.uint8)
    )

    assert [category.index for category in categories] == [70, 60, 50, 40, 30]
    assert len(categories) == speciesid.CLASSIFIER_MAX_RESULTS
    assert all(
        category.score >= speciesid.CLASSIFIER_SCORE_THRESHOLD
        for category in categories
    )
    assert [category.score for category in categories] == sorted(
        (category.score for category in categories), reverse=True
    )
    assert 10 not in [category.index for category in categories]


def test_event_pipeline_directly_resizes_snapshot(tmp_path, synthetic_snapshot):
    frigate_client = MagicMock()
    frigate_client.get_event_snapshot.return_value = (
        synthetic_snapshot
    )
    message = MagicMock(
        retain=False,
        topic='frigate/events',
        payload=json.dumps({
            'type': 'new',
            'after': {
                'camera': 'birdcam',
                'label': 'bird',
                'id': 'golden-preprocessing',
                'start_time': 1700000000.0,
            },
        }),
    )
    background = speciesid.Category(
        index=964,
        score=0.82421875,
        display_name='None',
        category_name='__background__',
    )
    config = {
        'frigate': {
            'camera': ['birdcam'],
            'frigate_url': 'http://localhost:5000',
        },
        'mqtt': {'topic_prefix': 'frigate'},
        'classification': {'threshold': 0.7},
    }

    with patch.object(speciesid, 'config', config), patch.object(
        speciesid, 'DBPATH', tmp_path / 'speciesid.db'
    ), patch.object(
        speciesid, 'frigate_client', frigate_client
    ), patch(
        'speciesid.classify', return_value=[background]
    ) as classify:
        speciesid._on_message_inner(MagicMock(), None, message)

    frigate_client.get_event_snapshot.assert_called_once_with(
        'golden-preprocessing',
        crop=True,
        quality=95,
    )

    classified_image = classify.call_args.args[0]
    source = Image.open(BytesIO(synthetic_snapshot)).convert('RGB')
    expected = np.ascontiguousarray(
        np.array(source.resize((224, 224)), dtype=np.uint8)
    )

    thumbnail = source.copy()
    thumbnail.thumbnail((224, 224))
    letterboxed = Image.new('RGB', (224, 224), (0, 0, 0))
    letterboxed.paste(
        thumbnail,
        ((224 - thumbnail.width) // 2, (224 - thumbnail.height) // 2),
    )
    letterboxed = np.ascontiguousarray(
        np.array(letterboxed, dtype=np.uint8)
    )

    assert classified_image.shape == (224, 224, 3)
    assert classified_image.dtype == np.uint8
    assert classified_image.flags.c_contiguous
    assert np.array_equal(classified_image, expected)
    assert not np.array_equal(classified_image, letterboxed)


def test_synthetic_image_runs_bundled_model(synthetic_snapshot):
    speciesid.initialize_classifier(MODEL_PATH)
    image = Image.open(
        BytesIO(synthetic_snapshot)
    ).convert('RGB').resize((224, 224))

    categories = speciesid.classify(np.asarray(image, dtype=np.uint8))

    assert categories == [speciesid.Category(
        index=964,
        score=0.92578125,
        display_name='None',
        category_name='__background__',
    )]


def test_failed_preparation_preserves_all_live_globals(monkeypatch):
    names = ('classifier', 'classifier_input', 'classifier_output',
             'classifier_display_names', 'classifier_category_names', 'classifier_background_index')
    previous = {name: getattr(speciesid, name) for name in names}
    class InvalidInterpreter(FakeInterpreter):
        def get_input_details(self):
            return [{**super().get_input_details()[0], 'dtype': np.float32}]
    monkeypatch.setattr(speciesid, 'Interpreter', InvalidInterpreter)
    with pytest.raises(ValueError, match='uint8'):
        speciesid.initialize_classifier(MODEL_PATH)
    assert all(getattr(speciesid, name) is value for name, value in previous.items())


def test_managed_worker_loads_validated_bundled_model_before_mqtt_loop(monkeypatch):
    monkeypatch.setattr(speciesid, 'config', {
        'classification': {'model_id': 'bird', 'model_version': 'bundled-1'},
        'mqtt': {'host': 'fixture-broker'},
    })
    monkeypatch.setattr(speciesid, 'log_system_event', MagicMock())
    with patch('speciesid.mqtt.Client') as factory:
        def loop():
            assert speciesid.classifier is not None
            assert speciesid.classifier_background_index == 964
            assert len(speciesid.classifier_display_names) == 965
        factory.return_value.loop_forever.side_effect = loop
        speciesid.run_mqtt_client()
        factory.return_value.connect.assert_called_once_with('fixture-broker', 1883)
        factory.return_value.loop_forever.assert_called_once_with()


def test_managed_validation_failure_preserves_working_classifier(monkeypatch):
    from app.model_catalogue import load_catalogue
    from app.model_validation import ModelValidationResult

    speciesid.initialize_classifier(MODEL_PATH)
    names = ('classifier', 'classifier_input', 'classifier_output',
             'classifier_display_names', 'classifier_category_names', 'classifier_background_index')
    previous = {name: getattr(speciesid, name) for name in names}
    monkeypatch.setattr(speciesid, 'validate_model_artifact', lambda *args, **kwargs:
                        ModelValidationResult(False, 'checksum_mismatch', 'Checksum mismatch'))
    with pytest.raises(ValueError, match='checksum_mismatch'):
        speciesid.initialize_classifier(MODEL_PATH, artifact=load_catalogue().default_artifact)
    assert all(getattr(speciesid, name) is value for name, value in previous.items())


@pytest.mark.parametrize('index,score,background,expected', [
    (None, 0, 964, False), (964, 0.95, 964, False),
    (42, 0.95, 42, False), (665, 0.6, 964, False), (665, 0.95, 964, True),
])
def test_empty_background_and_threshold_results(index, score, background, expected, synthetic_snapshot, monkeypatch):
    client = MagicMock()
    frigate = MagicMock()
    frigate.get_event_snapshot.return_value = synthetic_snapshot
    monkeypatch.setattr(speciesid, 'frigate_client', frigate)
    monkeypatch.setattr(speciesid, 'classifier_background_index', background)
    monkeypatch.setattr(speciesid, 'config', {
        'frigate': {'camera': ['birdcam'], 'frigate_url': 'http://frigate'},
        'mqtt': {'topic_prefix': 'frigate'}, 'classification': {'threshold': 0.7},
    })
    categories = [] if index is None else [speciesid.Category(index, score, 'Cyanistes caeruleus', '/m/01kvvt')]
    monkeypatch.setattr(speciesid, 'classify', lambda image: categories)
    monkeypatch.setattr(speciesid, 'get_common_name', lambda name: name)
    process = MagicMock()
    monkeypatch.setattr(speciesid, '_process_qualifying_detection', process)
    message = MagicMock(retain=False, topic='frigate/events', payload=json.dumps({
        'type': 'new', 'after': {'camera': 'birdcam', 'label': 'bird', 'id': 'empty-result', 'start_time': 1700000000},
    }))
    speciesid._on_message_inner(client, None, message)
    assert process.called is expected
    assert client.publish.called is expected


def _qualifying_message(event_id):
    return MagicMock(
        retain=False,
        topic="frigate/events",
        payload=json.dumps({
            "type": "new",
            "after": {
                "camera": "birdcam",
                "label": "bird",
                "id": event_id,
                "start_time": 1700000000.0,
            },
        }),
    )


def _qualifying_category(score=0.92):
    return speciesid.Category(
        index=42,
        score=score,
        display_name="Turdus migratorius",
        category_name="bird",
    )


def test_live_archive_guard_starts_after_classification_and_ends_at_commit(tmp_path, synthetic_snapshot):
    fresh_db = tmp_path / "speciesid.db"
    speciesid.ensure_schema(fresh_db)
    events = []
    guard_active = False
    event_id = "evt-guard-scope"
    client = MagicMock()
    frigate = MagicMock()

    def get_snapshot(*args, **kwargs):
        events.append("classification_snapshot")
        return synthetic_snapshot

    def classify(image):
        events.append("classify")
        return [_qualifying_category()]

    def get_common_name(scientific_name):
        events.append("name_lookup")
        return "American Robin"

    def publish(topic, *args, **kwargs):
        assert not guard_active
        assert topic == "whosatmyfeeder/detections"
        events.append("detection_publish")

    @contextmanager
    def guard(database_path):
        nonlocal guard_active
        assert events == [
            "classification_snapshot",
            "classify",
            "name_lookup",
            "detection_publish",
        ]
        assert database_path == fresh_db
        guard_active = True
        events.append("guard_enter")
        try:
            yield
        finally:
            with sqlite3.connect(fresh_db) as conn:
                row = conn.execute(
                    "SELECT wamf_snapshot_path, wamf_clip_path "
                    "FROM detections WHERE frigate_event = ?",
                    (event_id,),
                ).fetchone()
            assert row == ("snapshot.jpg", "clip.mp4")
            guard_active = False
            events.append("guard_exit")

    def archive_snapshot(*args):
        assert guard_active
        events.append("archive_snapshot")
        return "snapshot.jpg"

    def archive_clip(*args, **kwargs):
        assert guard_active
        events.append("archive_clip")
        return "clip.mp4"

    def post_commit(name):
        def record(*args, **kwargs):
            assert not guard_active
            events.append(name)
        return record

    frigate.get_event_snapshot.side_effect = get_snapshot
    client.publish.side_effect = publish
    config = {
        "frigate": {
            "camera": ["birdcam"],
            "frigate_url": "http://localhost:5000",
        },
        "classification": {"threshold": 0.7},
        "bridge": {},
    }

    with patch.object(speciesid, "config", config), patch.object(
        speciesid, "DBPATH", fresh_db
    ), patch.object(
        speciesid, "frigate_client", frigate
    ), patch.object(
        speciesid, "classify", side_effect=classify
    ), patch.object(
        speciesid, "get_common_name", side_effect=get_common_name
    ), patch.object(
        speciesid, "media_activity_guard", guard
    ), patch.object(
        speciesid, "archive_snapshot", side_effect=archive_snapshot
    ), patch.object(
        speciesid, "archive_clip", side_effect=archive_clip
    ), patch.object(
        speciesid, "set_sublabel", side_effect=post_commit("sublabel")
    ), patch.object(
        speciesid,
        "publish_new_species",
        side_effect=post_commit("new_species"),
    ), patch.object(
        speciesid,
        "post_observation_event",
        side_effect=post_commit("bridge"),
    ):
        speciesid._on_message_inner(client, None, _qualifying_message(event_id))

    assert events == [
        "classification_snapshot",
        "classify",
        "name_lookup",
        "detection_publish",
        "guard_enter",
        "archive_snapshot",
        "archive_clip",
        "guard_exit",
        "sublabel",
        "new_species",
        "bridge",
    ]


def test_qualifying_detection_rechecks_existing_row_after_guard_acquisition(tmp_path):
    fresh_db = tmp_path / "speciesid.db"
    speciesid.ensure_schema(fresh_db)
    event_id = "evt-created-while-waiting"

    @contextmanager
    def guard(database_path):
        with sqlite3.connect(fresh_db) as conn:
            conn.execute(
                """
                INSERT INTO detections (
                    detection_time, detection_index, score, display_name,
                    category_name, frigate_event, camera_name
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "2023-11-14 22:13:20",
                    42,
                    0.95,
                    "Turdus migratorius",
                    "bird",
                    event_id,
                    "birdcam",
                ),
            )
        yield

    after_data = {"camera": "birdcam"}
    with patch.object(speciesid, "DBPATH", fresh_db), patch.object(
        speciesid, "media_activity_guard", guard
    ), patch.object(speciesid, "archive_snapshot") as snapshot, patch.object(
        speciesid, "archive_clip"
    ) as clip, patch.object(speciesid, "set_sublabel") as sublabel:
        speciesid._process_qualifying_detection(
            MagicMock(),
            after_data,
            event_id,
            "http://localhost:5000",
            "2023-11-14 22:13:20",
            42,
            0.92,
            "Turdus migratorius",
            "bird",
            "American Robin",
        )

    snapshot.assert_not_called()
    clip.assert_not_called()
    sublabel.assert_not_called()
    with sqlite3.connect(fresh_db) as conn:
        rows = conn.execute(
            "SELECT score FROM detections WHERE frigate_event = ?",
            (event_id,),
        ).fetchall()
    assert rows == [(0.95,)]


def test_media_guard_blocks_scan_until_archive_reference_commit(tmp_path):
    run_worker_scenario(_media_guard_archive_contention, tmp_path)


def test_archive_contention_releases_workers_before_restoring_patches_on_failure(tmp_path):
    run_worker_scenario(_media_guard_archive_contention, tmp_path, "fail")


def _media_guard_archive_contention(directory, fail_before_release=None):
    tmp_path = Path(directory)
    fresh_db = tmp_path / "speciesid.db"
    speciesid.ensure_schema(fresh_db)
    event_id = "evt-precommit-window"
    snapshot_path = tmp_path / "snapshots" / f"{event_id}.jpg"
    snapshot_path.parent.mkdir()
    archive_created = threading.Event()
    commit_waiting = threading.Event()
    allow_commit = threading.Event()
    scan_attempted = threading.Event()
    scan_entered = threading.Event()
    errors = []
    observed_rows = []
    real_connect_db = speciesid.connect_db

    class PausingConnection:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def commit(self):
            commit_waiting.set()
            if not allow_commit.wait(2):
                raise AssertionError("test did not release the paused commit")
            assert speciesid.DBPATH == fresh_db
            assert speciesid.connect_db is connect_with_paused_commit
            self.connection.commit()

    def connect_with_paused_commit(database_path, row_factory=False):
        return PausingConnection(
            real_connect_db(database_path, row_factory=row_factory)
        )

    def archive_snapshot(*args):
        snapshot_path.write_bytes(b"snapshot")
        archive_created.set()
        return str(snapshot_path)

    def writer():
        try:
            speciesid._process_qualifying_detection(
                MagicMock(),
                {"camera": "birdcam"},
                event_id,
                "http://localhost:5000",
                "2023-11-14 22:13:20",
                42,
                0.92,
                "Turdus migratorius",
                "bird",
                "American Robin",
            )
        except BaseException as exc:
            errors.append(exc)
            raise

    def scanner():
        try:
            scan_attempted.set()
            with speciesid.media_activity_guard(fresh_db):
                assert speciesid.DBPATH == fresh_db
                scan_entered.set()
                with closing(sqlite3.connect(fresh_db)) as conn:
                    observed_rows.extend(conn.execute(
                        "SELECT wamf_snapshot_path FROM detections "
                        "WHERE frigate_event = ?",
                        (event_id,),
                    ).fetchall())
        except BaseException as exc:
            errors.append(exc)
            raise

    original_db = speciesid.DBPATH
    failure = "synthetic assertion before releasing archive commit"
    outcome = pytest.raises(AssertionError, match=failure) if fail_before_release else nullcontext()
    with ExitStack() as patches:
        patches.enter_context(patch.multiple(
            speciesid, DBPATH=fresh_db, config={"bridge": {}},
            connect_db=connect_with_paused_commit, archive_snapshot=archive_snapshot,
            archive_clip=MagicMock(return_value=None), set_sublabel=MagicMock(),
            publish_new_species=MagicMock(), post_observation_event=MagicMock(),
        ))
        started = []
        with outcome:
            try:
                writer_thread = threading.Thread(target=writer, name="archive-writer")
                writer_thread.start()
                started.append(writer_thread)
                assert archive_created.wait(1)
                assert commit_waiting.wait(1)

                scanner_thread = threading.Thread(target=scanner, name="archive-scanner")
                scanner_thread.start()
                started.append(scanner_thread)
                assert scan_attempted.wait(1)
                assert not scan_entered.wait(0.05)
                assert not fail_before_release, failure
            finally:
                allow_commit.set()
                try:
                    for worker in started:
                        worker.join(2)
                    running = [worker.name for worker in started if worker.is_alive()]
                    assert not running, f"Archive contention workers did not exit: {running}"
                except BaseException:
                    # Keep the stubs installed until this disposable process exits.
                    patches.pop_all()
                    raise
                if errors:
                    raise BaseExceptionGroup("Archive contention worker failures", errors)

    assert speciesid.DBPATH is original_db
    assert speciesid.connect_db is real_connect_db
    assert scan_entered.is_set()
    assert observed_rows == [(str(snapshot_path),)]


def test_commit_failure_releases_media_guard_and_skips_post_commit_work(tmp_path):
    fresh_db = tmp_path / "speciesid.db"
    speciesid.ensure_schema(fresh_db)
    event_id = "evt-commit-failure"
    events = []
    real_connect_db = speciesid.connect_db

    class FailingCommitConnection:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def commit(self):
            raise sqlite3.OperationalError("controlled commit failure")

    @contextmanager
    def guard(database_path):
        events.append("guard_enter")
        try:
            yield
        finally:
            events.append("guard_exit")

    def failing_connection(database_path, row_factory=False):
        return FailingCommitConnection(
            real_connect_db(database_path, row_factory=row_factory)
        )

    with patch.object(speciesid, "DBPATH", fresh_db), patch.object(
        speciesid, "media_activity_guard", guard
    ), patch.object(
        speciesid, "connect_db", side_effect=failing_connection
    ), patch.object(
        speciesid, "archive_snapshot", return_value="snapshot.jpg"
    ), patch.object(
        speciesid, "archive_clip", return_value="clip.mp4"
    ), patch.object(speciesid, "set_sublabel") as sublabel, patch.object(
        speciesid, "publish_new_species"
    ) as new_species, patch.object(
        speciesid, "post_observation_event"
    ) as bridge, pytest.raises(sqlite3.OperationalError, match="controlled"):
        speciesid._process_qualifying_detection(
            MagicMock(),
            {"camera": "birdcam"},
            event_id,
            "http://localhost:5000",
            "2023-11-14 22:13:20",
            42,
            0.92,
            "Turdus migratorius",
            "bird",
            "American Robin",
        )

    assert events == ["guard_enter", "guard_exit"]
    sublabel.assert_not_called()
    new_species.assert_not_called()
    bridge.assert_not_called()
    with sqlite3.connect(fresh_db) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM detections WHERE frigate_event = ?",
            (event_id,),
        ).fetchone()[0] == 0
