import json
import logging
import signal
import sqlite3
import sys
import threading
import time
import warnings
from contextlib import ExitStack, closing, nullcontext, suppress
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from io import BytesIO

import numpy as np
import paho.mqtt.client as mqtt
from ai_edge_litert.interpreter import Interpreter
from PIL import Image, WebPImagePlugin

from app.archive_media import (
    archive_clip,
    archive_representative,
    archive_snapshot,
    cleanup_unreferenced_archive,
)
from app.bootstrap import DEFAULT_PORT, REPO_ROOT, preflight, prepare_native_startup
from app.classifier_model import (
    LEGACY_BACKGROUND_INDEX,
    ModelValidationError,
    prepare_classifier,
)
from app.classifier_runtime import terminal_model_identity
from app.config_loader import load_runtime_config
from app.config_normalization import normalize_config
from app.database_lifecycle import maintenance_access
from app.database_restore_application import database_startup
from app.db import DatabaseNewerError, SchemaMigrationError, connect_db, ensure_schema
from app.frigate_client import FrigateClient, FrigateError
from app.health import set_detection_worker_enabled, start_health_monitor
from app.media_coordination import media_activity_guard
from app.model_registry import resolve_classifier_model
from app.model_validation import validate_model_artifact
from app.mqtt_connection import configure_mqtt_client
from app.mqtt_runtime import (
    MqttRuntimeDiagnostics,
    MqttRuntimeSnapshot,
    get_mqtt_runtime_status,
    publish_mqtt,
)
from app.mqtt_settings import MqttSettings, mqtt_settings_from_config
from app.process_control import WorkerSupervisor, initialize_worker, reexec_application
from app.queries import get_common_name, get_scientific_name
from app.retention_schedule import parse_retention_schedule
from app.retention_scheduler import (
    SHUTDOWN_GRACE_SECONDS as RETENTION_SCHEDULER_SHUTDOWN_GRACE_SECONDS,
)
from app.retention_scheduler import build_scheduler_config_snapshot
from app.review_aggregation import ReviewAggregator
from app.review_ingestion import (
    ReviewInputError,
    decode_payload,
    ingest_event,
    ingest_review,
    write_failure_details,
)
from app.review_reconciliation import ReviewReconciler
from app.system_events import log_system_event
from app.terminal_classification import TerminalClassifier
from integrations.bridge import post_observation_event
from version import VERSION
from wamf_paths import ensure_storage_paths, get_database_path, get_models_path
from webui import app

classifier = None
classifier_input = None
classifier_output = None
classifier_display_names = None
classifier_category_names = None
classifier_background_index = LEGACY_BACKGROUND_INDEX
config = None
frigate_client = None
logger = logging.getLogger(__name__)

# Optional test/explicit override. None keeps config resolution dynamic.
DBPATH = None
CLASSIFIER_MAX_RESULTS = 5
CLASSIFIER_SCORE_THRESHOLD = 0.05
CLASSIFIER_LOCK = threading.RLock()
MAX_SNAPSHOT_BYTES = 4 * 1024 * 1024
MAX_SNAPSHOT_PIXELS = 16_777_216
MAX_SNAPSHOT_DIMENSION = 8192

# Fixed process policy, installed during module initialization before worker
# threads start. Never swap Pillow limits or warning filters around a request.
# Pillow's hard threshold is twice this value; WebP needs the stricter header
# preflight below because it allocates a canvas before emitting its warning.
Image.MAX_IMAGE_PIXELS = MAX_SNAPSHOT_PIXELS
warnings.filterwarnings('error', category=Image.DecompressionBombWarning)
MQTT_RESTART_INITIAL_SECONDS = 1.0
MQTT_RESTART_MAX_SECONDS = 30.0
MQTT_RESTART_STABLE_SECONDS = 60.0
SCHEDULER_RESTART_INITIAL_SECONDS = 5.0
SCHEDULER_RESTART_MAX_SECONDS = 60.0
SCHEDULER_RESTART_STABLE_SECONDS = 300.0
WEBUI_SHUTDOWN_GRACE_SECONDS = 30.0
SCHEDULER_PARENT_SHUTDOWN_GRACE_SECONDS = (
    RETENTION_SCHEDULER_SHUTDOWN_GRACE_SECONDS + 2.0
)


@dataclass(frozen=True)
class Category:
    index: int
    score: float
    display_name: str
    category_name: str


@dataclass
class SchedulerWorkerState:
    config_snapshot: dict
    process: object = None
    started_at: float | None = None
    restart_at: float | None = None
    restart_delay: float = SCHEDULER_RESTART_INITIAL_SECONDS


@dataclass
class MqttConsumerContext:
    settings: MqttSettings = field(repr=False)
    runtime: object = field(repr=False)
    subscription_mid: int | None = None
    review_subscription_mid: int | None = None
    reconciler: object = field(default=None, repr=False)


def _record_mqtt_runtime(userdata, action, reason=None):
    if isinstance(userdata, MqttConsumerContext) and userdata.runtime is not None:
        userdata.runtime.record(action, reason)


def _review_issue(userdata, code, *, message_type=None, error=None):
    if isinstance(userdata, MqttConsumerContext) and userdata.runtime is not None:
        userdata.runtime.review_issue(code)
    if error is None:
        logger.warning('Review ingestion diagnostic: %s', code)
        return
    details = 'details=unavailable'
    with suppress(Exception):
        details = write_failure_details(error)
    with suppress(Exception):
        logger.warning('Review ingestion diagnostic: %s message_type=%s %s', code, message_type, details)


def _wake_reviews(userdata):
    if isinstance(userdata, MqttConsumerContext) and userdata.reconciler is not None:
        userdata.reconciler.wake()


def _start_mqtt_worker(workers, runtime):
    if workers.stopping:
        return None
    generation, peer = runtime.begin_worker()
    mqtt_config = {key: config[key] for key in (
        'mqtt', 'frigate', 'classification', 'storage', 'media', 'bridge', 'perch',
    ) if key in config}
    with peer if peer is not None else nullcontext():
        process = workers.start('mqtt', mqtt_config, DBPATH, diagnostics=peer, generation=generation)
    if process is None:
        runtime.stop_worker()
    return process


def _start_scheduler_worker(workers, state, *, monotonic=time.monotonic):
    state.process = workers.start(
        'retention', state.config_snapshot, DBPATH, grace=SCHEDULER_PARENT_SHUTDOWN_GRACE_SECONDS,
    )
    state.started_at = monotonic()
    state.restart_at = None
    return state.process


def _monitor_scheduler_worker(workers, state, *, monotonic=time.monotonic):
    """Restart an exited scheduler with capped exponential backoff."""

    now = monotonic()
    if state.process is not None:
        if state.process.poll() is None:
            if (
                state.started_at is not None
                and now - state.started_at >= SCHEDULER_RESTART_STABLE_SECONDS
            ):
                state.restart_delay = SCHEDULER_RESTART_INITIAL_SECONDS
            return state.process

        exitcode = state.process.returncode
        workers.reap(state.process)
        delay = state.restart_delay
        state.process = None
        state.started_at = None
        state.restart_at = now + delay
        state.restart_delay = min(
            delay * 2,
            SCHEDULER_RESTART_MAX_SECONDS,
        )
        logger.error(
            "Retention scheduler subprocess exited unexpectedly with code %s; "
            "restarting in %.1f seconds",
            exitcode,
            delay,
        )
        return None

    if state.restart_at is not None and now >= state.restart_at:
        logger.warning("Restarting retention scheduler subprocess")
        return _start_scheduler_worker(workers, state, monotonic=monotonic)
    return None


def configure_logging():
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s [%(name)s] %(message)s'
    )


def classify(image):
    # Legacy MQTT and terminal review work share this one loaded interpreter.
    with CLASSIFIER_LOCK:
        return _classify_locked(image)


def _classify_locked(image):
    expected_shape = tuple(int(size) for size in classifier_input['shape'][1:])
    image = np.asarray(image, dtype=np.uint8)
    if image.shape != expected_shape:
        raise ValueError(
            f"Classifier image must have shape {expected_shape}, got {image.shape}"
        )

    input_tensor = np.ascontiguousarray(image[np.newaxis, ...])
    classifier.set_tensor(classifier_input['index'], input_tensor)
    classifier.invoke()

    raw_scores = classifier.get_tensor(classifier_output['index']).reshape(-1)
    scale, zero_point = classifier_output['quantization']
    if scale <= 0:
        raise ValueError("Classifier output tensor has no valid quantization scale")
    scores = (raw_scores.astype(np.float32) - zero_point) * scale

    ranked_indexes = np.argsort(-scores, kind='stable')
    return [
        Category(
            index=int(index),
            score=float(scores[index]),
            display_name=classifier_display_names[index],
            category_name=classifier_category_names[index],
        )
        for index in ranked_indexes
        if scores[index] >= CLASSIFIER_SCORE_THRESHOLD
    ][:CLASSIFIER_MAX_RESULTS]


def classify_snapshot(snapshot):
    """Shared crop preprocessing; inference still uses the worker's model."""
    # Reentrancy preserves classify() as the synchronized inference entry point.
    # Terminal cancellation is checked by its owner before committing results.
    with CLASSIFIER_LOCK:
        np_arr = _snapshot_array(snapshot)
        logger.debug('Image shape: %s dtype: %s', np_arr.shape, np_arr.dtype)
        return classify(np_arr)


def _snapshot_dimensions(size):
    width, height = size
    if (not 0 < width <= MAX_SNAPSHOT_DIMENSION
            or not 0 < height <= MAX_SNAPSHOT_DIMENSION
            or width * height > MAX_SNAPSHOT_PIXELS):
        raise OSError('Invalid snapshot')


def _snapshot_array(snapshot):
    if not snapshot or len(snapshot) > MAX_SNAPSHOT_BYTES:
        raise OSError('Invalid snapshot')
    try:
        header = snapshot[:30]
        if WebPImagePlugin._accept(header):
            # Reuse the pinned Pillow plugin's own VP8/VP8L/VP8X size reader.
            # Its normal hard-error-only preflight allows twice our pixel limit
            # and does not enforce our per-axis bounds before allocating.
            size = WebPImagePlugin._get_size(header)
            if size is None:
                raise OSError('Invalid snapshot')
            _snapshot_dimensions(size)
        with BytesIO(snapshot) as source, closing(Image.open(source)) as image:
            _snapshot_dimensions(image.size)
            with closing(image.convert('RGB')) as rgb, closing(rgb.resize((224, 224))) as resized:
                return np.ascontiguousarray(np.array(resized, dtype=np.uint8))
    except (OSError, ValueError, SyntaxError, EOFError, OverflowError, MemoryError,
            Image.DecompressionBombWarning, Image.DecompressionBombError):
        raise OSError('Invalid snapshot') from None


def initialize_classifier(model_path, *, artifact=None, allowed_root=None):
    global classifier
    global classifier_input
    global classifier_output
    global classifier_display_names
    global classifier_category_names
    global classifier_background_index

    if artifact is not None:
        result = validate_model_artifact(model_path, artifact, allowed_root=allowed_root)
        if not result.valid:
            raise ModelValidationError(result.code)
    prepared = prepare_classifier(model_path, artifact=artifact, interpreter_factory=Interpreter)
    classifier = prepared.interpreter
    classifier_input = prepared.input_details
    classifier_output = prepared.output_details
    classifier_display_names = prepared.display_labels
    classifier_category_names = prepared.category_labels
    classifier_background_index = prepared.background_index
    return classifier


def on_connect(client, userdata, flags, reason_code, properties):
    if isinstance(userdata, MqttConsumerContext):
        userdata.subscription_mid = None
        userdata.review_subscription_mid = None
    if reason_code != 0:
        _record_mqtt_runtime(userdata, "connack_rejected", reason_code)
        logger.warning("MQTT connection refused: %s", reason_code)
        return
    _record_mqtt_runtime(userdata, "connack_accepted", reason_code)
    logger.info("MQTT connected")

    log_system_event(
        event_type="MQTT",
        severity="INFO",
        message="MQTT connected"
    )

    settings = _mqtt_runtime_settings(userdata)
    result = client.subscribe(f"{settings.topic_prefix}/events")
    if isinstance(userdata, MqttConsumerContext):
        rc, mid = result
        if rc == mqtt.MQTT_ERR_SUCCESS:
            userdata.subscription_mid = mid
        else:
            _record_mqtt_runtime(userdata, "subscription_failed")
    review_result = client.subscribe(f"{settings.topic_prefix}/reviews")
    if isinstance(userdata, MqttConsumerContext):
        rc, mid = review_result
        if rc == mqtt.MQTT_ERR_SUCCESS:
            userdata.review_subscription_mid = mid
        else:
            _record_mqtt_runtime(userdata, 'reviews_subscription_failed')
    _wake_reviews(userdata)


def on_subscribe(client, userdata, mid, reason_codes, properties):
    expected_ack = (
        isinstance(userdata, MqttConsumerContext)
        and userdata.subscription_mid is not None
        and mid == userdata.subscription_mid
    )
    review_ack = (isinstance(userdata, MqttConsumerContext)
                  and userdata.review_subscription_mid is not None
                  and mid == userdata.review_subscription_mid)
    if not reason_codes or any(code.is_failure for code in reason_codes):
        if expected_ack:
            _record_mqtt_runtime(userdata, "subscription_failed")
        if review_ack:
            _record_mqtt_runtime(userdata, 'reviews_subscription_failed')
        logger.warning('MQTT %s subscription refused', 'review' if review_ack else 'event')
        return
    if expected_ack:
        _record_mqtt_runtime(userdata, "subscribed")
    if review_ack:
        _record_mqtt_runtime(userdata, 'reviews_subscribed')
    logger.info('MQTT %s subscription ready', 'review' if review_ack else 'event')


def on_disconnect(client, userdata, flags, reason_code, properties):
    if isinstance(userdata, MqttConsumerContext):
        userdata.subscription_mid = None
        userdata.review_subscription_mid = None
    _record_mqtt_runtime(userdata, "disconnect", reason_code)
    if reason_code != 0:
        logger.warning("Unexpected MQTT disconnection, trying to reconnect")
        while True:
            try:
                client.reconnect()
                break
            except (OSError, RuntimeError) as e:
                logger.warning(
                    "MQTT reconnection failed; retrying in 60 seconds: %s",
                    e,
                )
                time.sleep(60)
    else:
        logger.info("Expected MQTT disconnection")


def publish_new_species(client, common_name, scientific_name, score, camera_name, frigate_event):
    base = 'whosatmyfeeder/new_species'

    client.publish(
        f'{base}/common_name',
        common_name,
        qos=0,
        retain=True
    )

    client.publish(
        f'{base}/scientific_name',
        scientific_name,
        qos=0,
        retain=True
    )

    client.publish(
        f'{base}/score',
        f'{score:.2f}',
        qos=0,
        retain=True
    )

    client.publish(
        f'{base}/camera',
        camera_name,
        qos=0,
        retain=True
    )

    client.publish(
        f'{base}/frigate_event',
        frigate_event,
        qos=0,
        retain=True
    )

    # Combined JSON for HA automation trigger
    client.publish(
        base,
        json.dumps({
            'common_name': common_name,
            'scientific_name': scientific_name,
            'score': f'{score:.2f}',
            'camera': camera_name,
            'frigate_event': frigate_event,
        }),
        qos=1,
        retain=True
    )


def set_sublabel(client, frigate_event, sublabel):
    try:
        client.set_event_sub_label(frigate_event, sublabel)
    except FrigateError as e:
        logger.warning("Failed to set sublabel due to request error: %s", e)
        return

    logger.info("Sublabel set successfully to: %s", sublabel[:20])


def publish_grouped_observation(client, row):
    """Postcommit publication once per species occurrence, never per support."""
    name = row['common_name'] or row['scientific_name']
    client.publish('whosatmyfeeder/detections', name, qos=0, retain=False)
    post_observation_event(config.get('bridge', {}), common_name=name,
                           scientific_name=row['scientific_name'], confidence=row['score'],
                           camera=row['camera_name'], frigate_event=row['event_id'])
    set_sublabel(frigate_client, row['event_id'], name)
    conn = connect_db(DBPATH, row_factory=False)
    try:
        first = conn.execute('SELECT COUNT(*) FROM detections WHERE display_name=?',
                             (row['scientific_name'],)).fetchone()[0] == 1
    finally:
        conn.close()
    if first:
        publish_new_species(client, name, row['scientific_name'], row['score'],
                            row['camera_name'], row['event_id'])


def commit_detection(conn, pending_observation=None):
    """Commit detection changes, then notify Bridge for a new row if present."""
    conn.commit()

    if pending_observation:
        post_observation_event(
            config.get('bridge', {}),
            **pending_observation
        )


def _process_qualifying_detection(
    client,
    after_data,
    frigate_event,
    frigate_url,
    formatted_start_time,
    index,
    score,
    display_name,
    category_name,
    common_name,
):
    """Archive and commit one qualifying detection under the media guard."""

    pending_observation = None
    should_set_sublabel = False
    is_first_species_detection = False

    # Serialize atomic archive publication and its database-reference commit
    # against cooperating media writers and retention scans.
    with media_activity_guard(DBPATH):
        conn = connect_db(DBPATH, row_factory=False)
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT
                    id,
                    detection_time,
                    detection_index,
                    score,
                    display_name,
                    category_name,
                    frigate_event,
                    camera_name,
                    wamf_snapshot_path,
                    wamf_clip_path
                FROM detections
                WHERE frigate_event = ?
                """,
                (frigate_event,)
            )
            result = cursor.fetchone()

            if result is None:
                logger.info("No record yet for event %s. Storing.", frigate_event)

                wamf_snapshot_path = archive_snapshot(
                    frigate_url,
                    frigate_event
                )
                wamf_clip_path = archive_clip(
                    frigate_url,
                    frigate_event,
                    frigate_config=(config or {}).get('frigate'),
                )

                cursor.execute(
                    """
                    INSERT INTO detections
                    (
                        detection_time,
                        detection_index,
                        score,
                        display_name,
                        category_name,
                        frigate_event,
                        camera_name,
                        wamf_snapshot_path,
                        wamf_clip_path
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        formatted_start_time,
                        index,
                        score,
                        display_name,
                        category_name,
                        frigate_event,
                        after_data['camera'],
                        wamf_snapshot_path,
                        wamf_clip_path
                    )
                )

                pending_observation = {
                    'common_name': common_name,
                    'scientific_name': display_name,
                    'confidence': score,
                    'camera': after_data.get('camera'),
                    'frigate_event': frigate_event,
                }
                should_set_sublabel = True

                cursor.execute(
                    """
                    SELECT COUNT(*)
                    FROM detections
                    WHERE display_name = ?
                    """,
                    (display_name,)
                )
                is_first_species_detection = cursor.fetchone()[0] == 1

            else:
                logger.info(
                    "Record already exists for event %s. Checking score.",
                    frigate_event,
                )
                existing_score = result[3]

                if score > existing_score:
                    logger.info("New score is higher. Updating record.")
                    cursor.execute(
                        """
                        UPDATE detections
                        SET detection_time = ?,
                            detection_index = ?,
                            score = ?,
                            display_name = ?,
                            category_name = ?
                        WHERE frigate_event = ?
                        """,
                        (
                            formatted_start_time,
                            index,
                            score,
                            display_name,
                            category_name,
                            frigate_event
                        )
                    )
                    should_set_sublabel = True
                else:
                    logger.info("New score is lower. Keeping existing record.")

            conn.commit()
        finally:
            conn.close()

    if should_set_sublabel:
        set_sublabel(
            frigate_client,
            frigate_event,
            common_name
        )

    if is_first_species_detection:
        logger.info(
            "New species detected for the first time: %s",
            common_name,
        )
        publish_new_species(
            client,
            common_name,
            display_name,
            score,
            after_data['camera'],
            frigate_event
        )

    if pending_observation:
        post_observation_event(
            config.get('bridge', {}),
            **pending_observation
        )


def on_message(client, userdata, message):

    try:
        _on_message_inner(
            client,
            userdata,
            message
        )

    except (
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
        sqlite3.Error,
        OSError,
        AttributeError,
    ):

        logger.exception("ERROR in on_message")


def _on_message_inner(client, userdata, message):

    settings = _mqtt_runtime_settings(userdata)
    cameras = (config or {}).get('frigate', {}).get('camera', [])
    if message.topic == f'{settings.topic_prefix}/reviews':
        if message.retain:
            return
        try:
            observed, issue = ingest_review(DBPATH, message.payload, cameras, now=time.time())
            if observed:
                _record_mqtt_runtime(userdata, 'review_received')
                _wake_reviews(userdata)
            if issue:
                _review_issue(userdata, issue)
        except ReviewInputError:
            _review_issue(userdata, 'malformed_review')
        except (sqlite3.Error, OSError, RuntimeError) as error:
            _review_issue(userdata, 'database_write_failed', message_type='review', error=error)
            _wake_reviews(userdata)
        return
    expected_topic = f"{settings.topic_prefix}/events"
    if message.topic != expected_topic:
        return
    _record_mqtt_runtime(userdata, "event_received")
    if message.retain:
        return

    try:
        decode_payload(message.payload)
        if ingest_event(DBPATH, message.payload, cameras):
            _wake_reviews(userdata)
    except ReviewInputError:
        _review_issue(userdata, 'malformed_event')
        return
    except ValueError:
        _review_issue(userdata, 'membership_conflict')
    except (sqlite3.Error, OSError, RuntimeError) as error:
        # Preparatory metadata must not disable the existing classification path.
        _review_issue(userdata, 'database_write_failed', message_type='event', error=error)
        _wake_reviews(userdata)

    if isinstance(userdata, MqttConsumerContext) and userdata.reconciler is not None:
        # Unknown/degraded capability waits for durable review recovery. SUBACK
        # and MQTT silence never opt activity into permanent event detections.
        with closing(connect_db(DBPATH)) as conn:
            known_reviews = conn.execute('SELECT 1 FROM frigate_reviews LIMIT 1').fetchone()
        if known_reviews or userdata.reconciler.status.api_state != 'unsupported':
            return
    return _process_live_message(client, message)


def _process_live_message(client, message):

    conn = None

    try:

        payload_dict = json.loads(
            message.payload
        )

        event_type = payload_dict.get("type")

        if event_type != "new":
            return

        after_data = payload_dict.get(
            'after',
            {}
        )

        if (
            after_data['camera'] in config['frigate']['camera']
            and after_data['label'] == 'bird'
        ):

            frigate_event = after_data['id']

            frigate_url = config['frigate']['frigate_url']

            logger.info("Getting image for event: %s", frigate_event)

            logger.info("Fetching snapshot")

            try:
                snapshot = frigate_client.get_event_snapshot(
                    frigate_event,
                    crop=True,
                    quality=95,
                )
            except FrigateError as e:
                logger.warning("Could not retrieve image due to request error: %s", e)
                return

            logger.info("Snapshot HTTP 200")

            if snapshot is not None:
                frigate_client.remember_event_snapshot(frigate_event, snapshot, after_data)
                logger.info("Classifying snapshot")
                categories = classify_snapshot(snapshot)

                if not categories:
                    logger.info("No usable classification result for event %s", frigate_event)
                    return

                category = categories[0]

                index = category.index

                score = float(category.score)

                display_name = (
                    category.display_name
                    or "Unknown"
                )

                category_name = (
                    category.category_name
                    or "Unknown"
                )

                start_time = datetime.fromtimestamp(
                    after_data['start_time']
                )

                formatted_start_time = (
                    start_time.strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )
                )

                result_text = (
                    formatted_start_time
                    + "\n"
                    + str(category)
                )

                logger.info("Classification result: %s", result_text)

                if (
                    index != classifier_background_index
                    and score > config['classification']['threshold']
                ):

                    common_name = (
                        get_common_name(display_name)
                        or display_name
                    )

                    client.publish(
                        'whosatmyfeeder/detections',
                        common_name,
                        qos=0,
                        retain=False
                    )

                    _process_qualifying_detection(
                        client,
                        after_data,
                        frigate_event,
                        frigate_url,
                        formatted_start_time,
                        index,
                        score,
                        display_name,
                        category_name,
                        common_name,
                    )

                else:

                    sub_label_data = after_data.get(
                        'sub_label'
                    )

                    # sub_label is ["Common Name", score]
                    # or a plain string

                    if (
                        isinstance(sub_label_data, list)
                        and len(sub_label_data) >= 2
                        and sub_label_data[1] is not None
                    ):

                        frigate_common = sub_label_data[0]

                        frigate_score = float(
                            sub_label_data[1]
                        )

                    elif (
                        isinstance(sub_label_data, str)
                        and sub_label_data
                    ):

                        frigate_common = sub_label_data

                        frigate_score = score

                    else:

                        frigate_common = None
                        frigate_score = None

                    if frigate_common:

                        scientific_name = get_scientific_name(
                            frigate_common
                        )

                        if scientific_name:

                            logger.info(
                                "WAMF below threshold; using Frigate sub_label: "
                                "%s (WAMF score: %.2f)",
                                frigate_common,
                                frigate_score,
                            )

                            conn = connect_db(DBPATH, row_factory=False)
                            cursor = conn.cursor()

                            cursor.execute(
                                """
                                SELECT
                                    id,
                                    detection_time,
                                    detection_index,
                                    score,
                                    display_name,
                                    category_name,
                                    frigate_event,
                                    camera_name,
                                    wamf_snapshot_path,
                                    wamf_clip_path
                                FROM detections
                                WHERE frigate_event = ?
                                """,
                                (frigate_event,)
                            )

                            result = cursor.fetchone()

                            pending_observation = None

                            if result is None:

                                cursor.execute(
                                    """
                                    INSERT INTO detections
                                    (
                                        detection_time,
                                        detection_index,
                                        score,
                                        display_name,
                                        category_name,
                                        frigate_event,
                                        camera_name
                                    )
                                    VALUES (?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    (
                                        formatted_start_time,
                                        -1,
                                        frigate_score,
                                        scientific_name,
                                        'frigate_classified',
                                        frigate_event,
                                        after_data['camera']
                                    )
                                )

                                pending_observation = {
                                    'common_name': frigate_common,
                                    'scientific_name': scientific_name,
                                    'confidence': frigate_score,
                                    'camera': after_data.get('camera'),
                                    'frigate_event': frigate_event,
                                }

                                set_sublabel(
                                    frigate_client,
                                    frigate_event,
                                    frigate_common
                                )

                                cursor.execute(
                                    """
                                    SELECT COUNT(*)
                                    FROM detections
                                    WHERE display_name = ?
                                    """,
                                    (scientific_name,)
                                )

                                if cursor.fetchone()[0] == 1:

                                    logger.info(
                                        "New species via Frigate sub_label: %s",
                                        frigate_common,
                                    )

                                    publish_new_species(
                                        client,
                                        frigate_common,
                                        scientific_name,
                                        frigate_score,
                                        after_data['camera'],
                                        frigate_event
                                    )

                            else:

                                existing_score = result[3]

                                if frigate_score > existing_score:

                                    cursor.execute(
                                        """
                                        UPDATE detections
                                        SET score = ?,
                                            display_name = ?,
                                            category_name = ?
                                        WHERE frigate_event = ?
                                        """,
                                        (
                                            frigate_score,
                                            scientific_name,
                                            'frigate_classified',
                                            frigate_event
                                        )
                                    )

                                    set_sublabel(
                                        frigate_client,
                                        frigate_event,
                                        frigate_common
                                    )

                            commit_detection(conn, pending_observation)

    finally:
        if conn is not None:
            conn.close()


def load_config():

    global config
    global frigate_client

    config = load_runtime_config()

    frigate_client = FrigateClient(config.get('frigate', {}).get('frigate_url') or '',
                                   frigate_config=config.get('frigate'))


def configure_worker_runtime(runtime_config, database_path):
    """Receive the parent's validated snapshot without reloading or migrating."""
    global config, DBPATH, frigate_client
    from copy import deepcopy

    import webui

    config = deepcopy(runtime_config)
    config.setdefault('storage', {})['database_path'] = str(database_path)
    DBPATH = database_path
    frigate_client = FrigateClient(config.get('frigate', {}).get('frigate_url') or '',
                                   frigate_config=config.get('frigate'))
    webui.configure_runtime(config, database_path)


def _mqtt_runtime_settings(userdata=None):
    if isinstance(userdata, MqttConsumerContext):
        return userdata.settings
    if isinstance(userdata, MqttSettings):
        return userdata
    return mqtt_settings_from_config(normalize_config(config).config)


def run_webui(mqtt_runtime_reader=None, runtime_config=None, database_path=None,
              restart_capability=None, *, ready=None):
    from werkzeug.serving import ThreadedWSGIServer

    from app.database_admin import DatabaseJobs
    from app.metadata_tasks import stop_metadata_worker

    initialize_worker('webui', restart_capability)
    if runtime_config is not None:
        configure_worker_runtime(runtime_config, database_path)
    set_detection_worker_enabled(not preflight(config))
    read_runtime = (partial(get_mqtt_runtime_status, mqtt_runtime_reader) if mqtt_runtime_reader is not None
                    else lambda: MqttRuntimeSnapshot(reason_code='diagnostics_unavailable'))
    app.extensions['mqtt_runtime_status'] = read_runtime
    jobs = app.extensions.setdefault('database_jobs', DatabaseJobs())
    stop = threading.Event()
    stopping = False

    def terminate(signum, frame):
        nonlocal stopping
        stopping = True

    class WebServer(ThreadedWSGIServer):
        daemon_threads = False  # server_close joins requests and their one-shot helpers.

        def verify_request(self, request, client_address):
            return not stopping

    previous_term = signal.signal(signal.SIGTERM, terminate)
    try:
        with WebServer(config.get('webui', {}).get('host', '0.0.0.0'),
                       config.get('webui', {}).get('port', DEFAULT_PORT), app) as server:
            server.timeout = 0.25
            health = start_health_monitor(mqtt_runtime_status=read_runtime, stop_event=stop)
            try:
                if ready is not None:
                    ready()
                while not stopping:
                    server.handle_request()
            finally:
                stop.set()
                background = (jobs.stop(), stop_metadata_worker(), health)
        # A stuck request or helper prevents a successful exit. Core owns the deadline.
        for thread in background:
            if thread is not None:
                thread.join()
        if jobs.cleanup_failed:
            raise RuntimeError('Database job cleanup failed')
    finally:
        signal.signal(signal.SIGTERM, previous_term)


def initialize_worker_classifier(runtime_writer=None):
    """Initialize once in the consumer and publish its actual loaded identity."""
    from app.classifier_runtime import ClassifierRuntimeSnapshot, loaded_classifier

    try:
        selection = resolve_classifier_model(config, repo_root=REPO_ROOT)
        if selection.managed:
            initialize_classifier(
                selection.path, artifact=selection.artifact,
                allowed_root=REPO_ROOT if selection.artifact.bundled_path else get_models_path(config),
            )
        else:
            initialize_classifier(selection.path)
    except Exception:
        if runtime_writer is not None:
            runtime_writer.record_classifier(ClassifierRuntimeSnapshot(state="failed"))
        raise
    try:
        observation = loaded_classifier(selection)
    except OSError:
        observation = ClassifierRuntimeSnapshot(state="unknown")
    if runtime_writer is not None:
        runtime_writer.record_classifier(observation)
    return observation


def run_mqtt_client(runtime_writer=None, runtime_config=None, database_path=None, *, diagnostic=None):
    initialize_worker('mqtt')
    terminating = False

    def terminate(signum, frame):
        nonlocal terminating
        if not terminating:
            terminating = True
            raise SystemExit(0)

    previous_term = signal.signal(signal.SIGTERM, terminate)
    publisher = review_worker = None
    stop = threading.Event()
    try:
        if runtime_config is not None:
            configure_worker_runtime(runtime_config, database_path)

        if runtime_writer is not None:
            runtime_writer.record("started")
        if diagnostic is not None:
            publisher = threading.Thread(target=publish_mqtt, args=(diagnostic, runtime_writer, stop), daemon=True)
            publisher.start()

        settings = _mqtt_runtime_settings()

        logger.info(
            "Starting MQTT client. Connecting to: %s",
            settings.host,
        )

        now = datetime.now()

        current_time = now.strftime(
            "%Y%m%d%H%M%S"
        )

        client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id="birdspeciesid" + current_time
        )
        context = MqttConsumerContext(settings, runtime_writer)
        client.user_data_set(context)

        client.on_message = on_message
        client.on_subscribe = on_subscribe
        client.on_disconnect = on_disconnect
        client.on_connect = on_connect

        configure_mqtt_client(client, settings)
        client.connect(settings.host, settings.port)

        try:
            loaded_model = initialize_worker_classifier(runtime_writer)
        except BaseException:
            # The network loop has not processed CONNACK. Close the transport
            # directly so failure cleanup cannot dispatch reconnect callbacks.
            connection = client.socket()
            if connection is not None:
                with suppress(OSError):
                    connection.close()
            raise
        logger.info("Classifier initialized in MQTT subprocess")

        # Thread ownership belongs to this supervised child, after native model
        # initialization. TERM unwinds the context before process exit.
        cameras = (config or {}).get('frigate', {}).get('camera', [])
        terminal = TerminalClassifier(
            frigate_client, classify_snapshot, model_id=terminal_model_identity(loaded_model),
            threshold=config.get('classification', {}).get('threshold', .7),
            background_index=classifier_background_index, common_name=get_common_name,
        )
        review_worker = (ReviewReconciler(DBPATH, cameras, frigate_client, runtime_writer,
                                         terminal_classifier=terminal, aggregator=ReviewAggregator(
                                             archive=lambda identity, *, existing=None: archive_representative(
                                                 frigate_client, identity, review_worker.stop, existing=existing),
                                             publish=lambda row: publish_grouped_observation(client, row),
                                             cleanup=cleanup_unreferenced_archive))
                         if DBPATH is not None and cameras and frigate_client is not None else nullcontext())
        with review_worker as reconciler:
            context.reconciler = reconciler
            client.loop_forever()
    finally:
        stop.set()
        if publisher is not None and publisher.ident is not None:
            publisher.join(timeout=1)
            if publisher.is_alive():
                raise RuntimeError('MQTT diagnostic publisher did not stop')
        signal.signal(signal.SIGTERM, previous_term)
        if isinstance(review_worker, ReviewReconciler) and review_worker.thread is not None and review_worker.thread.is_alive():
            raise RuntimeError('Review reconciliation did not stop')


def main(*, native=False):
    configure_logging()
    with WorkerSupervisor() as workers:
        with ExitStack() as lifecycle:
            try:
                if native:
                    prepare_native_startup()
                result = _main(lifecycle, workers)
            finally:
                workers.stop()
        workers.reexec_ready = True
        if workers.restart_requested:
            logger.info('Workers stopped; re-executing WAMF')
            reexec_application()
        return result


def _main(lifecycle, workers):
    if workers.stopping:
        return

    try:
        load_config()
        setup_issues = preflight(config)
        # Resolve once from the validated snapshot, never from a later YAML read.
        database_path = get_database_path(config).resolve()
        startup = lifecycle.enter_context(database_startup(database_path))
        with maintenance_access(startup.lease):
            ensure_schema(database_path)
        # ensure_schema has committed and closed its connection before binding
        # any consumers or constructing diagnostics/processes/background work.
        ensure_storage_paths(config)
        configure_worker_runtime(config, database_path)
        startup.allow_consumers()
    except Exception as exc:
        if isinstance(exc, DatabaseNewerError):
            reason = 'database is newer than this WAMF build'
        elif isinstance(exc, SchemaMigrationError):
            reason = 'invalid or unsupported database schema/history'
        else:
            reason = 'configuration or database initialization failed'
        # Exception text may contain SQL values or secrets. Process logging is
        # available even when no application database can be opened.
        logger.error('WAMF startup refused: %s (%s)', reason, type(exc).__name__)
        raise SystemExit(1) from exc

    now = datetime.now()

    current_time = now.strftime(
        '%Y-%m-%d %H:%M:%S.%f'
    )[:-3]

    

    log_system_event(
        event_type="SYSTEM",
        severity="INFO",
        message=f"WAMF {VERSION} started",
        db_path=DBPATH,
    )


    logger.info("Time: %s", current_time)
    logger.info("Python version: %s", sys.version)
    logger.info("Version info: %s", sys.version_info)

    retention_schedule = parse_retention_schedule(config)
    scheduler_state = None
    if retention_schedule.enabled:
        scheduler_state = SchedulerWorkerState(
            config_snapshot=build_scheduler_config_snapshot(config)
        )

    mqtt_runtime = MqttRuntimeDiagnostics()
    # Core keeps its relay open until it has stopped supervising these workers.
    lifecycle.callback(mqtt_runtime.close)
    workers.create_restart_capability()
    endpoint = mqtt_runtime.web_channel()
    with endpoint if endpoint is not None else nullcontext():
        flask_process = workers.start(
            'webui', config, DBPATH, diagnostics=endpoint, grace=WEBUI_SHUTDOWN_GRACE_SECONDS,
        )
    if workers.stopping:
        return

    mqtt_process = None
    if setup_issues:
        logger.warning("WAMF setup/configuration required: %s. MQTT/classification worker is disabled.", ', '.join(setup_issues))
    else:
        mqtt_process = _start_mqtt_worker(workers, mqtt_runtime)
    mqtt_started_at = time.monotonic()
    mqtt_restart_at = None
    mqtt_restart_delay = MQTT_RESTART_INITIAL_SECONDS
    if scheduler_state is not None:
        _start_scheduler_worker(workers, scheduler_state)
    if workers.stopping:
        return

    startup.mark_succeeded()
    if mqtt_process is not None:
        mqtt_runtime.publish()
    while not workers.stopping and flask_process.poll() is None:
        workers.poll_restart()
        if workers.stopping:
            break
        now = time.monotonic()
        if mqtt_process is not None:
            if mqtt_process.poll() is not None:
                mqtt_runtime.stop_worker()
                exitcode = workers.reap(mqtt_process)
                mqtt_process = None
                mqtt_restart_at = now + mqtt_restart_delay
                logger.warning('MQTT subprocess exited unexpectedly (code=%s); retrying in %.1f seconds',
                               exitcode, mqtt_restart_delay)
                mqtt_restart_delay = min(mqtt_restart_delay * 2, MQTT_RESTART_MAX_SECONDS)
            elif now - mqtt_started_at >= MQTT_RESTART_STABLE_SECONDS:
                mqtt_restart_delay = MQTT_RESTART_INITIAL_SECONDS
        elif mqtt_restart_at is not None and now >= mqtt_restart_at:
            mqtt_process = _start_mqtt_worker(workers, mqtt_runtime)
            mqtt_started_at = time.monotonic()
            mqtt_restart_at = None
        mqtt_runtime.poll()
        if scheduler_state is not None:
            _monitor_scheduler_worker(workers, scheduler_state)
        time.sleep(0.5)

    if mqtt_process is not None:
        mqtt_runtime.stop_worker()
    if workers.received_signal is not None:
        action = "Restart" if workers.restart_requested else "Shutdown"
        logger.info("%s requested by signal %s; stopping all workers", action, workers.received_signal)
    elif flask_process.returncode:
        logger.error('Web worker exited unexpectedly (code=%s); stopping WAMF', flask_process.returncode)
        return 1


if __name__ == '__main__':
    raise SystemExit(main(native=True) or 0)
