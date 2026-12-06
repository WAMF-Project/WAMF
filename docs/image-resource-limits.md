# Snapshot decoding safeguards

Live MQTT classification, terminal review classification and cached snapshot
fallback all use `speciesid.classify_snapshot`. Internal inclusive limits are
4 MiB encoded bytes, 16,777,216 pixels, and 8,192 pixels per axis, with positive
dimensions. No image-format restriction or configuration setting is added.

Pillow's pixel limit is fixed to 16,777,216 during module initialization, before
worker threads start. A permanent, category-specific warning filter makes
`DecompressionBombWarning` an error. These are explicit process-wide security
policies: request handling never changes or restores shared Pillow limits or
warning filters. Other warning categories are unaffected. Pillow's hard error
threshold remains twice its configured warning threshold (33,554,432 pixels).

WebP can allocate its canvas inside `Image.open`, before emitting a warning.
The shared boundary therefore first uses the pinned Pillow WebP plugin's own
`_accept` and `_get_size` helpers for VP8, VP8L and VP8X headers. It enforces the
application's full pixel and axis limits before opening a WebP decoder. A
recognized WebP header with no readable size fails closed. These private Pillow
helpers are a small, explicit dependency on the pinned version; regression tests
must accompany any future Pillow upgrade. WAMF does not duplicate their parsers.

All images receive dimension checks immediately after opening, before RGB
conversion. Pillow's maintained safeguards also apply to internal decoder checks,
including TIFF tiles. Decode/validation errors, compressed-metadata failures and
allocation failures are converted to a safe `OSError('Invalid snapshot')`.
Inference errors remain outside this normalization boundary. Existing terminal
retry/exhaustion, review finalization and MQTT callback handling remain unchanged.

The existing classifier lock is reentrant and covers opening, preprocessing and
inference. Reentrancy allows `classify_snapshot` to call the synchronized
`classify` entry point without deadlock; direct inference still uses the same
lock. This serializes live and terminal preprocessing. Context-managed `closing`
explicitly closes the source, converted and resized images, including failures;
Pillow's base image context manager alone does not release converted pixel cores.

Cancellation checks remain owned by the existing callers. Terminal processing
checks stop before committing outcomes; a currently running decoder or lock wait
is not forcibly interrupted. No new workers, queues or supervisor machinery are
introduced. Pixel limits do not guarantee a fixed RSS or CPU deadline: codec
buffers, metadata, the interpreter/model and other application memory still count.

Potentially expensive boundary tests run in disposable children with address-space,
CPU and parent wall-clock limits. They demonstrate rejection and recovery under
controlled conditions, not an absolute process-memory guarantee.
