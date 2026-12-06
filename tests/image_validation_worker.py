"""Bounded image resource and lock scenarios; no application import at collection."""


def resource_scenario(root):
    import io
    import json
    import resource
    import struct
    import time
    import warnings
    import zlib
    from pathlib import Path

    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
    resource.setrlimit(resource.RLIMIT_CPU, (8, 8))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    from PIL import Image

    import speciesid

    with warnings.catch_warnings():
        # Module initialization installs this permanently in production, with
        # no per-request filter mutation. This child has no pytest filters.
        try:
            warnings.warn('synthetic bomb warning', Image.DecompressionBombWarning)
        except Image.DecompressionBombWarning:
            pass
        else:
            raise AssertionError('worker policy did not reject decompression warning')

    speciesid.classify = lambda array: list(array.shape)

    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))

    results = []
    for width, height in [(4096, 4096), (8192, 2048), (2048, 8192), (8000, 8000), (1, 1000000), (1000000, 1)]:
        compressor = zlib.compressobj(9)
        row = bytes(width + 1)
        compressed = b''.join(compressor.compress(row) for _ in range(height)) + compressor.flush()
        data = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 0, 0, 0, 0))
                + chunk(b'IDAT', compressed) + chunk(b'IEND', b''))
        start = time.monotonic()
        try:
            assert speciesid.classify_snapshot(data) == [224, 224, 3]
            outcome = 'accepted'
        except OSError:
            outcome = 'rejected'
        assert outcome == ('accepted' if width * height <= 16_777_216 and max(width, height) <= 8192 else 'rejected')
        results.append({'size': [width, height], 'bytes': len(data), 'outcome': outcome,
                        'elapsed_ms': round((time.monotonic()-start)*1000, 2),
                        'peak_rss_kib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss})
    with Image.new('RGB', (32, 24)) as image:
        output = io.BytesIO()
        image.save(output, format='JPEG')
    assert speciesid.classify_snapshot(output.getvalue()) == [224, 224, 3]
    Path(root, 'image-resources.json').write_text(json.dumps(results, indent=2)+'\n')


def concurrency_scenario():
    import threading

    import speciesid

    entered, release, second_started, second_entered = (threading.Event() for _ in range(4))
    calls, errors = [], []

    def preprocess(data):
        calls.append(data)
        if data == b'first':
            entered.set()
            assert release.wait(2)
        else:
            second_entered.set()
        return data

    speciesid._snapshot_array = preprocess
    speciesid._classify_locked = lambda image: image
    # Logging requires shape/dtype, so use a small array after the blocking step.
    import numpy as np
    original = speciesid._snapshot_array

    def array(data):
        original(data)
        return np.zeros((224, 224, 3), dtype=np.uint8)

    speciesid._snapshot_array = array

    def run(data):
        try:
            if data == b'second':
                second_started.set()
            speciesid.classify_snapshot(data)
        except (AssertionError, RuntimeError, ValueError) as error:
            errors.append(error)

    first = threading.Thread(target=run, args=(b'first',), daemon=True)
    second = threading.Thread(target=run, args=(b'second',), daemon=True)
    try:
        first.start()
        assert entered.wait(2)
        second.start()
        assert second_started.wait(2)
        assert not second_entered.wait(.1)
        assert calls == [b'first']
    finally:
        release.set()
        for thread in (first, second):
            if thread.ident is not None:
                thread.join(timeout=2)
    assert not first.is_alive() and not second.is_alive() and not errors, errors
    assert calls == [b'first', b'second']
