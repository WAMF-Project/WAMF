# Frigate HTTP transport

FrigateClient remains synchronous. Metadata, snapshots and status-only sublabel
POSTs complete inside one `asyncio.run` call. Streaming media owns one
`asyncio.Runner` for context entry, each bounded read and context exit. Sessions,
responses, connectors and explicitly selected `aiohttp.AsyncResolver` instances
are scoped to the operation. There is no WAMF event-loop thread, pool, custom DNS
resolver or additional process/IPC layer. The seven experimental supervision
files are not used by this transport.

## Deadlines and cancellation

All limits are seconds and cover DNS, connection/TLS establishment, response
headers and body consumption. Existing connect and idle-read limits also apply.

| Operation | Overall deadline | Connect / idle read |
| --- | --- | --- |
| API probe, camera config and stats | 4 | 2 / 2 |
| Review/event metadata | 5 | 2 / 2 |
| Terminal snapshot with explicit byte limit | 5 | 2 / 2 |
| Other cropped snapshot | 2 | 2 / 2 |
| Other uncropped snapshot | 10 | 10 / 10 |
| Version | 5 | 5 / 5 |
| Sublabel POST (headers/status only) | 2 | 2 / 2 |
| Streamed clip | 30 | 30 / 30 |
| Other streamed media | 5 | 5 / 5 |
| Representative archive's explicit `(2, 2)` override | 4 | 2 / 2 |

A scalar timeout is also the total deadline. A tuple keeps the connect/read
limits and uses their sum as the total, unless an operation explicitly sets a
total. This intentionally replaces Requests' potentially unbounded DNS and
continuously progressing reads. The five-second historical terminal-image
elapsed guard now reports `timeout`, rather than conflating time and byte limits
as HTTP 413. Byte-limit failures still map to 413 for media.

Every resumed streaming read checks the original monotonic deadline, including
when bytes are already buffered. Consumer time counts against the deadline.
The loop does not run while the synchronous caller handles a chunk; an overdue
operation is rejected when the caller resumes. There is no guarantee around
arbitrary blocking filesystem operations, including CA/netrc reads or archive
writes. Atomic archive persistence and decoded-image resource protection are
separate tasks.

The review worker binds its existing stop event through a scoped context variable
for reconciliation, terminal processing and representative archives. Direct
representative archives also bind their supplied event. A small asyncio task
checks the event every 50 ms and cancels the active I/O task. A stopped event is
also checked before each resumed read. Watcher tasks are cancelled and awaited. Native asyncio cancellation is preserved
inside the async operation and translated to a safe error only at the synchronous
boundary, allowing Runner shutdown to unwind without spurious task errors.
`cancelled` and `timeout` have distinct safe transport codes and carry no HTTP
status. Generic FrigateError instances expose the safe code as well as the
existing status. Cancellation is cooperative and does not interrupt filesystem
work or model inference. Existing process signal ownership is unchanged;
`asyncio.run`/Runner unwind their owned tasks on interruption.

A small aiohttp middleware prevents its default one-time retry after a GET
connection disconnect, retaining Requests' single-attempt transport policy.
No ambiguous POST is automatically retried. Endpoint fallbacks still require
specific HTTP statuses; local transport failures do not trigger them.

## Bridge status-only notifications

The existing Bridge integration also uses this transport for a synchronous,
best-effort JSON POST. Its `bridge.timeout_seconds` is an overall network
deadline, including DNS, connection/TLS and response headers. Omission retains
one second; explicit values must be finite numeric values greater than zero and
at most ten seconds. Null, booleans, numeric strings and non-finite values are
invalid even when Bridge is disabled. Canonical runtime loading and structured
validation apply the same policy; persisted configuration remains readable for
correction. Valid v1/v2 configurations keep their existing migration path and
no schema version or persisted values are changed automatically. Previously
accepted invalid values must be corrected before runtime loading/startup.

Bridge explicitly selects HTTP 200–299 and `max_bytes=None`, then closes the
response without reading or decompressing its body. It also explicitly permits
encoded headers in that status-only mode; that option cannot be used with body
reads. Transport defaults remain exact HTTP 200 and rejection of non-identity
encoding for all existing Frigate callers, including status-only sublabel POSTs.
Redirects and automatic retries remain disabled. Existing review-worker
cancellation applies to Bridge calls, and standalone/health calls have the total
deadline. Notification failures remain isolated after observation commits.

## Security and environment compatibility

Only HTTP 200 is accepted. Redirects are disabled and rejected before application
body consumption. Requests send `Accept-Encoding: identity`, disable automatic
decompression and reject non-identity or combined encoding headers. Declared
length, streamed byte count and exact received length are validated. Invalid
framing is rejected by aiohttp or the transport; payload/parser errors produce
fixed local diagnostics without inheriting HTTP status. Existing identifier and
configurable media limits remain in FrigateClient.

Requests remains an application dependency for other integrations. Its maintained
helpers also preserve Frigate's environment behaviour:

- TLS verifies certificates and hostnames. The default trust bundle remains
  Requests/certifi. `REQUESTS_CA_BUNDLE`, then `CURL_CA_BUNDLE`, may specify a PEM
  file or OpenSSL-hashed CA directory. Plain HTTP does not require a CA bundle.
- URL credentials retain Requests' percent decoding and Latin-1 Basic encoding.
  `.netrc`/`NETRC` lookup retains Requests' precedence over URL credentials.
  Credentials are removed from the outgoing URL and sent through Authorization.
  aiohttp rejects a colon in a decoded Basic username (RFC 7617); Requests would
  construct such a header. Passwords containing colons remain supported.
- Environment proxies and `NO_PROXY`/`no_proxy` exclusions use Requests' helpers,
  including `ALL_PROXY`, proxy credentials and proxy URLs lacking a scheme.
  aiohttp `trust_env` stays false to avoid a second interpretation of these
  settings. TLS connections through proxies retain certificate verification.
- Complete endpoint URLs are passed to aiohttp, retaining Frigate path prefixes
  rather than using leading-slash joins against an aiohttp base URL.

c-ares uses local hosts entries and DNS configuration. Local localhost/hosts-file
resolution and silent-DNS deadline behaviour are tested. It does not promise
arbitrary libc NSS plugin behaviour (for example Avahi/mDNS `.local` discovery).
Such deployments need hosts or DNS records. Docker's embedded DNS is not exercised
by the local regression suite.

A synchronous Frigate call requires a thread without an already-running asyncio
loop. Nested loops are rejected before creating coroutines. The private async
transport helper can be awaited by a future async caller; no background loop is
created to bridge this limitation.

## Dependencies and validation

The canonical requirements manifest pins aiohttp 3.14.5, aiodns 4.0.4 and
pycares 5.2.1 plus their runtime dependencies. The tested pycares wheel bundles
c-ares 1.34.9. pycares owns native resolver work and a daemon channel-cleanup
thread; WAMF does not manage those threads. Closure schedules library-owned
channel destruction; resource tests check that descriptors do not accumulate.

Docker remains `python:3.11-slim`; CI also uses Python 3.11. The implementation
uses asyncio APIs available in 3.11. Compatible Linux x86_64 Python 3.11 wheel
sets were downloaded during feasibility testing. Development/tests use Bird-Lab's
`.venv312`. No custom native build or Docker migration is required. Docker runtime,
other architectures and TLS-to-proxy (HTTPS proxy URL) connections still need
deployment validation. HTTPS requests through a local HTTP CONNECT proxy are tested.

`tests/test_frigate_transport_network.py` uses controlled local HTTP/DNS/TLS
endpoints in disposable children, bounded by `tests/worker_subprocess.py` parent
deadlines. It covers stalled DNS/TLS, slow headers/bodies/drips, cancellation,
recovery, signal-driven loop shutdown, malformed/oversized responses, status-only POSTs, streaming lifetime,
TLS trust and hostname checks, Basic/netrc auth, proxies and descriptor cleanup.
aiohttp also applies its own stricter HTTP parser and default 8190-byte header
field/line limits; a deployment with unusually large valid headers may need an
explicit reviewed limit. The TLS fixture uses the test host's OpenSSL executable.
No live Frigate, MQTT or cameras are required. Existing offline client and archive
regressions retain fallback, retry, status and bounded-response coverage.
