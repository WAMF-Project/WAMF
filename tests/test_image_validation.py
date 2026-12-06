"""Shared snapshot limits, decoder failures and safe classification recovery."""

import io
import json
import struct
import threading
import warnings
import zlib
from contextlib import closing
from unittest.mock import Mock

import numpy as np
import pytest
from PIL import Image, WebPImagePlugin

import speciesid
from app import review_repository
from app.review_aggregation import ReviewAggregator
from app.review_ingestion import metadata_connection
from app.review_reconciliation import ReviewReconciler
from app.terminal_evidence import TerminalImage
from tests import test_classifier as classifier_fixtures
from tests import test_terminal_classification as terminal_fixtures
from tests.image_validation_worker import concurrency_scenario, resource_scenario
from tests.worker_subprocess import run_worker_scenario

database = terminal_fixtures.database
synthetic_snapshot = classifier_fixtures.synthetic_snapshot


@pytest.fixture(autouse=True)
def production_warning_policy():
    # Pytest installs per-test filters after module initialization. Reproduce
    # the worker's fixed error policy rather than weakening warning assertions.
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        yield


def png_header(width, height, *, metadata=False):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))

    result = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 0, 0, 0, 0))
    if metadata:
        result += chunk(b'zTXt', b'k\0\0' + zlib.compress(b'a' * (1024 * 1024 + 1)))
    return result + chunk(b'IDAT', zlib.compress(b'\0\0')) + chunk(b'IEND', b'')


@pytest.mark.parametrize('size', [(4096, 4096), (8192, 2048), (2048, 8192), (8192, 1), (1, 8192), (1, 1)])
def test_inclusive_dimension_limits(size):
    speciesid._snapshot_dimensions(size)


@pytest.mark.parametrize('size', [(4096, 4097), (8193, 1), (1, 8193), (0, 1), (1, 0),
                                (-1, 1), (1, -1), (1, 1000000), (1000000, 1)])
def test_invalid_dimensions_never_reach_conversion(size, monkeypatch):
    image = Mock(size=size)
    monkeypatch.setattr(Image, 'open', Mock(return_value=image))
    with pytest.raises(OSError, match='^Invalid snapshot$'):
        speciesid.classify_snapshot(b'synthetic header')
    image.convert.assert_not_called()
    image.close.assert_called_once()


@pytest.mark.parametrize('payload', [b'', b'x' * (4 * 1024 * 1024 + 1)])
def test_encoded_limit_precedes_image_open(payload, monkeypatch):
    opened = Mock()
    monkeypatch.setattr(Image, 'open', opened)
    with pytest.raises(OSError):
        speciesid.classify_snapshot(payload)
    opened.assert_not_called()


def test_encoded_limit_is_inclusive(synthetic_snapshot, monkeypatch):
    inference = Mock(return_value=[])
    monkeypatch.setattr(speciesid, 'classify', inference)
    speciesid.classify_snapshot(synthetic_snapshot.ljust(4 * 1024 * 1024, b'\0'))
    inference.assert_called_once()


@pytest.mark.parametrize('format,mode', [('JPEG', 'RGB'), ('JPEG', 'CMYK'), ('PNG', 'RGB'),
                                      ('PNG', 'RGBA'), ('PNG', 'L'), ('PNG', 'P'),
                                      ('WEBP', 'RGB'), ('GIF', 'P'), ('TIFF', 'RGB'), ('BMP', 'RGB')])
def test_supported_formats_and_unchanged_preprocessing(format, mode, monkeypatch):
    output = io.BytesIO()
    with Image.new(mode, (32, 24)) as image:
        image.save(output, format=format)
    payload = output.getvalue()
    with (closing(Image.open(io.BytesIO(payload))) as source,
          closing(source.convert('RGB')) as rgb, closing(rgb.resize((224, 224))) as resized):
        expected = np.ascontiguousarray(np.array(resized, dtype=np.uint8))
    inference = Mock(return_value=['classified'])
    monkeypatch.setattr(speciesid, 'classify', inference)
    assert speciesid.classify_snapshot(payload) == ['classified']
    actual = inference.call_args.args[0]
    assert np.array_equal(actual, expected)
    assert actual.shape == (224, 224, 3) and actual.dtype == np.uint8 and actual.flags.c_contiguous


def webp_header(mode, size):
    output = io.BytesIO()
    with Image.new('RGB', (32, 24), 'red') as first, Image.new('RGB', (32, 24), 'blue') as second:
        options = {'lossless': True} if mode == 'VP8L' else {}
        if mode == 'VP8X':
            options.update(save_all=True, append_images=[second], duration=100, loop=0)
        first.save(output, format='WEBP', **options)
    data = bytearray(output.getvalue())
    assert data[12:16] == mode.encode().ljust(4)
    width, height = size
    if mode == 'VP8':
        data[26:30] = struct.pack('<HH', width, height)
    elif mode == 'VP8L':
        bits = int.from_bytes(data[21:25], 'little') & 0xf0000000
        data[21:25] = (bits | (width - 1) | ((height - 1) << 14)).to_bytes(4, 'little')
    else:
        data[24:27], data[27:30] = (width - 1).to_bytes(3, 'little'), (height - 1).to_bytes(3, 'little')
    return bytes(data)


@pytest.mark.parametrize('mode', ['VP8', 'VP8L', 'VP8X'])
@pytest.mark.parametrize('size', [(8193, 1), (1, 8193), (5000, 5000), (8192, 8192)])
def test_webp_rejected_before_canvas_allocation(mode, size, monkeypatch):
    data = webp_header(mode, size)
    decoder = Mock(side_effect=AssertionError('oversized canvas must not be allocated'))
    monkeypatch.setattr(WebPImagePlugin._webp, 'WebPAnimDecoder', decoder)
    with pytest.raises(OSError, match='^Invalid snapshot$'):
        speciesid.classify_snapshot(data)
    decoder.assert_not_called()


@pytest.mark.parametrize('mode', ['VP8', 'VP8L', 'VP8X'])
@pytest.mark.parametrize('size', [(8192, 2048), (2048, 8192), (4096, 4096)])
def test_webp_inclusive_boundaries_reach_decoder(mode, size, monkeypatch):
    decoder = Mock(side_effect=ValueError('stop before synthetic canvas allocation'))
    monkeypatch.setattr(WebPImagePlugin._webp, 'WebPAnimDecoder', decoder)
    with pytest.raises(OSError):
        speciesid.classify_snapshot(webp_header(mode, size))
    decoder.assert_called_once()


@pytest.mark.parametrize('mode', ['VP8L', 'VP8X'])
def test_lossless_and_animated_webp_remain_supported(mode, monkeypatch):
    inference = Mock(return_value=[])
    monkeypatch.setattr(speciesid, 'classify', inference)
    assert speciesid.classify_snapshot(webp_header(mode, (32, 24))) == []
    inference.assert_called_once()


def test_webp_missing_header_size_is_rejected(monkeypatch):
    data = webp_header('VP8L', (32, 24))
    monkeypatch.setattr(WebPImagePlugin, '_get_size', lambda header: None)
    opened = Mock()
    monkeypatch.setattr(Image, 'open', opened)
    with pytest.raises(OSError):
        speciesid.classify_snapshot(data)
    opened.assert_not_called()


def test_library_warning_and_hard_thresholds():
    assert Image.MAX_IMAGE_PIXELS == 16_777_216
    # WebP's built-in preflight intentionally skips warnings at 1x.
    Image._decompression_bomb_check((5000, 5000), error_only=True)
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with pytest.raises(Image.DecompressionBombWarning):
            Image._decompression_bomb_check((5000, 5000))
    with pytest.raises(Image.DecompressionBombError):
        Image._decompression_bomb_check((8192, 8192), error_only=True)


@pytest.mark.parametrize('failure', [OSError, ValueError, SyntaxError, EOFError, OverflowError,
                                   MemoryError, Image.DecompressionBombWarning, Image.DecompressionBombError])
def test_decoder_errors_are_safe_and_release_lock(failure, synthetic_snapshot, monkeypatch):
    real_open = Image.open
    monkeypatch.setattr(Image, 'open', Mock(side_effect=failure('PRIVATE decoder details')))
    with pytest.raises(OSError, match='^Invalid snapshot$'):
        speciesid.classify_snapshot(synthetic_snapshot)
    acquired = []

    def probe():
        if speciesid.CLASSIFIER_LOCK.acquire(timeout=.3):
            try:
                acquired.append(True)
            finally:
                speciesid.CLASSIFIER_LOCK.release()

    thread = threading.Thread(target=probe, daemon=True)
    thread.start()
    thread.join(timeout=1)
    assert acquired == [True] and not thread.is_alive()
    monkeypatch.setattr(Image, 'open', real_open)
    monkeypatch.setattr(speciesid, 'classify', Mock(return_value=[]))
    assert speciesid.classify_snapshot(synthetic_snapshot) == []


def test_image_resources_close_after_array_failure(synthetic_snapshot, monkeypatch):
    closed = []
    original = Image.Image.close

    def close(image):
        closed.append(image)
        original(image)

    monkeypatch.setattr(Image.Image, 'close', close)
    monkeypatch.setattr(speciesid.np, 'array', Mock(side_effect=MemoryError('synthetic allocation failure')))
    with pytest.raises(OSError):
        speciesid.classify_snapshot(synthetic_snapshot)
    assert len({id(image) for image in closed}) == 3


def test_inference_programming_errors_are_not_image_errors(synthetic_snapshot, monkeypatch):
    monkeypatch.setattr(speciesid, 'classify', Mock(side_effect=ValueError('inference failure')))
    with pytest.raises(ValueError, match='inference failure'):
        speciesid.classify_snapshot(synthetic_snapshot)


@pytest.mark.parametrize('format', ['JPEG', 'PNG'])
def test_truncated_images_are_invalid(format, synthetic_snapshot, monkeypatch):
    if format == 'JPEG':
        output = io.BytesIO()
        with Image.new('RGB', (32, 24)) as image:
            image.save(output, format=format)
        data = output.getvalue()[:-10]
    else:
        data = synthetic_snapshot[:len(synthetic_snapshot)//2]
    inference = Mock()
    monkeypatch.setattr(speciesid, 'classify', inference)
    with pytest.raises(OSError, match='^Invalid snapshot$'):
        speciesid.classify_snapshot(data)
    inference.assert_not_called()


def test_processing_does_not_swap_global_policy(synthetic_snapshot, monkeypatch):
    filters, pixels = list(warnings.filters), Image.MAX_IMAGE_PIXELS
    monkeypatch.setattr(speciesid, 'classify', Mock(return_value=[]))
    speciesid.classify_snapshot(synthetic_snapshot)
    assert warnings.filters == filters and Image.MAX_IMAGE_PIXELS == pixels


@pytest.mark.parametrize('payload', [b'not an image', png_header(14000, 14000),
                                   png_header(5000, 5000), png_header(32, 24, metadata=True)])
def test_mqtt_callback_survives_and_processes_next_image(payload, synthetic_snapshot, monkeypatch, tmp_path):
    from app import db

    path = tmp_path / 'mqtt.db'
    db.ensure_schema(path)
    client = Mock()
    client.get_event_snapshot.side_effect = [payload, synthetic_snapshot]
    monkeypatch.setattr(speciesid, 'frigate_client', client)
    monkeypatch.setattr(speciesid, 'DBPATH', path)
    monkeypatch.setattr(speciesid, 'config', {'frigate': {'camera': ['birdcam'], 'frigate_url': 'http://fixture.invalid'},
                                           'mqtt': {'topic_prefix': 'frigate'}, 'classification': {'threshold': .7}})
    inference = Mock(return_value=[])
    monkeypatch.setattr(speciesid, 'classify', inference)
    message = Mock(retain=False, topic='frigate/events', payload=json.dumps({'type': 'new', 'after': {
        'id': 'e1', 'camera': 'birdcam', 'label': 'bird', 'start_time': 100}}).encode())
    speciesid.on_message(Mock(), None, message)
    inference.assert_not_called()
    speciesid.on_message(Mock(), None, message)
    inference.assert_called_once()


@pytest.mark.parametrize('source', ['event_snapshot_after_end', 'cached_legacy_fallback'])
@pytest.mark.parametrize('recover', [False, True])
def test_review_worker_retry_finalization_and_recovery(database, synthetic_snapshot, monkeypatch, source, recover):
    terminal_fixtures.seed(database)
    with metadata_connection(database) as conn:
        review_repository.set_review_state(conn, 'r1', 'closing', reconciliation_status='synced')
    terminal = terminal_fixtures.processor(classifier=speciesid.classify_snapshot)
    inference = Mock(return_value=[terminal_fixtures.category()])
    monkeypatch.setattr(speciesid, 'classify', inference)
    count, now = 0, 200
    reconciler = ReviewReconciler(database, ['feeder'], terminal.client)
    monkeypatch.setattr(reconciler.wakeup, 'wait', lambda timeout: None)

    def scan():
        nonlocal count, now
        count += 1
        assert count <= 6
        data = synthetic_snapshot if recover and count == 2 else png_header(14000, 14000)
        terminal.client.acquire_terminal_image.return_value = TerminalImage(data, 150, source, 'synthetic')
        terminal.run_batch(database, ['feeder'], reconciler.stop, lambda: now)
        row = terminal_fixtures.read_event(database)
        if count == 1:
            assert row['retry_count'] == 1 and row['last_error'] == 'terminal:invalid_snapshot'
            inference.assert_not_called()
        if row['classification_state'] in ('failed', 'classified'):
            ReviewAggregator().run_batch(database, ['feeder'], reconciler.stop, lambda: now)
            with metadata_connection(database) as conn:
                assert review_repository.get_review(conn, 'r1')['state'] == 'finalized'
            reconciler.stop.set()
        else:
            now = row['next_retry_at']

    monkeypatch.setattr(reconciler, 'scan', scan)
    reconciler.run()
    row = terminal_fixtures.read_event(database)
    assert count == (2 if recover else 6)
    assert row['retry_count'] == (0 if recover else 6)
    assert row['classification_state'] == ('classified' if recover else 'failed')
    assert inference.call_count == int(recover)


def test_bounded_resource_experiments(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENBLAS_NUM_THREADS', '1')
    monkeypatch.setenv('OMP_NUM_THREADS', '1')
    run_worker_scenario(resource_scenario, tmp_path, timeout=15)


def test_preprocessing_and_inference_are_serialized(monkeypatch):
    monkeypatch.setenv('OPENBLAS_NUM_THREADS', '1')
    run_worker_scenario(concurrency_scenario, timeout=8)
