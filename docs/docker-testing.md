# Docker installation and testing

Docker is the recommended deployment method. The image targets Linux/AMD64
and uses standard CPython 3.14.11 on a digest-pinned Debian slim base.

Run these commands from a WAMF checkout on the Docker host:

```bash
docker compose -f docker-compose.yml.example up -d --build
docker compose -f docker-compose.yml.example logs -f
```

The example Compose file builds this checkout. The registry-backed
`docker-compose.yml` selects the published 0.4.3 release. Use the example to
validate the Python 3.14 candidate until a release image includes these changes.

The build uses the verified pip bootstrap to select pip 26.3 from
`constraints-tooling.txt`, installs the production pins from binary wheels and
runs `pip check`. It then uninstalls the installed pip distribution so the
runtime container does not carry the installer or its vendored dependencies. pip
remains a build and development tool; the image is not intended for runtime
package installation. Python's bundled `ensurepip` wheel and the inherited
base-image layers still contain the original packaging files, so uninstalling
pip neither removes those layer bytes nor guarantees that every scanner finding
disappears.

The base already provides the C and C++ runtime libraries used by LiteRT. The
build applies only the reviewed Debian security updates for `login.defs` and
`passwd` from trixie-security, pinned to exact `1:4.17.5-0+deb13u1` versions
using `--only-upgrade` and `--no-install-recommends`, and removes apt lists in
the same layer. `--only-upgrade` prevents explicitly requested absent packages
from being newly installed, and `--no-install-recommends` excludes recommended
packages; APT may still install required dependencies when necessary.

For the current hardened QA candidate, manual comparison of the complete
installed Debian package inventories in the original and hardened images
confirmed exactly two version changes with no additional packages installed,
removed or upgraded: `login.defs` and `passwd` were each updated from
`1:4.17.4-2` to `1:4.17.5-0+deb13u1`.

Exact Debian pins must be refreshed with the base digest when trixie-security
rotates the package versions or the build will fail because those versions are
no longer available. Rebuild and rescan regularly rather than relying on
runtime OS updates.

Open `http://<docker-host>:7767/login`. On first startup WAMF creates missing
configuration and generates a session secret and temporary admin password using
its existing bootstrap. The password is printed once to the container logs;
sign in and change it. Valid existing credentials are preserved.

Incomplete Frigate/MQTT settings start the Admin UI in setup mode without the
detection worker. Use Configuration to enter the Frigate URL, MQTT host/topic,
cameras, and any credentials/TLS options. Use addresses reachable from the
container: `127.0.0.1` refers to WAMF's container, not the Docker host. Certificate
paths must likewise exist inside the container (for example under `/app/config`).
Keep `webui.port: 7767` and `webui.host: 0.0.0.0` for these Compose mappings.

Save stores changes only. Restart and Save & Restart stop/join the workers and
re-execute the parent; the browser waits for the new Admin UI instance. You can
also edit the YAML manually. Optional API tokens and live view can be configured
through the existing mechanisms. Bridge remains disabled by default.

## Controlled shutdown

Both Compose files allow 45 seconds for shutdown. When creating the container
with `docker run`, add `--stop-timeout 45` before the image name. Recreate an
existing container to apply the timeout while keeping its persistent mounts.

Core gives Flask 30 seconds to finish requests and join its background workers,
including a metadata worker that may be completing a 10-second network request.
The MQTT and retention workers have 10 and 32 seconds respectively. These
budgets share the same shutdown start time. Core then has up to five seconds
to reap workers it had to kill. A blocked operation can still require forced
termination and prevent Admin restart.

## Persistent directories

Both Compose files mount:

```text
./config/  -> /app/config/
./data/    -> /app/data/
./media/   -> /app/media/
```

The relative database and media paths in both config examples resolve beneath
`/app`, matching these mounts. WAMF creates missing database/media directories and
the SQLite schema. The entire config directory persists generated credentials,
configuration edits, protected migration recovery points and any existing historical
backups. Ordinary saves and credential changes do not create rolling history.
Migration recovery points remain until the administrator explicitly removes them.
At startup, WAMF also attempts to set recognised historical configuration and
secrets backup files to `0600`. Unsafe entries are left unchanged and reported
as warnings; investigate warnings and remove obsolete files only after confirming
they are no longer needed. These files may contain retired credentials, and
changing permissions cannot undo earlier exposure. Migration recovery points
are separate and are not automatically pruned.
Active YAML files must be regular, single-link files owned by the container's
effective runtime UID. Parent-directory aliases are supported, but final config
and secrets symlinks are rejected. For upgrades using a final config symlink,
select its resolved regular target explicitly and review the associated secrets,
locks and recovery directory; independently symlinked secrets require administrator
provisioning of a regular file. The documented directory bind mounts are expected
to remain compatible, subject to S5 runtime validation. Review host/container UID
mapping rather than making the active files broadly writable.

For an empty config mount, the Docker entrypoint copies a bundled example into
`/app/config/config.yml.example` only when that example is absent. Python then
performs the normal bootstrap. Existing examples and configuration are not
replaced. Actual host configuration, credentials, and backups are excluded from
the image build context.

The image currently runs as root. Generated config files use mode `0600`, so host
inspection/editing may require elevated permissions. If running with a custom
UID, give that user write access to the three mounted directories first.

## Existing Docker installations

Back up existing configuration, secrets, database, and media before changing the mounts.
Disaster recovery remains administrator-managed. Database Backup & Restore does not
include configuration or secrets. Restoring old credentials may reactivate retired
authentication material; review matching files and environment overrides together.
Older Docker config examples used `/data/speciesid.db` and `/media/wamf/...`.
Update those settings to `./data/speciesid.db`, `./media/wamf/snapshots`, and
`./media/wamf/clips` (or the equivalent `/app/...` paths). Mount changes do not
rewrite existing configuration. Update an existing `webui.port: 7766` to `7767`.

The database may contain absolute archive paths beginning `/media/`. Those rows
retain their old paths; either migrate them to the new locations with a backed-up,
reviewed database migration, or retain an additional `/media` compatibility mount
for that installation. A fresh installation needs only the supplied mounts.

## Validation checklist

- Build succeeds and `docker compose -f docker-compose.yml.example ps` shows WAMF running.
- Starting with an empty config directory creates the example and configuration,
  prints a temporary password, and serves the setup/admin UI on port 7767.
- Login, password changes, atomic config saves and Admin Restart work without
  generating rolling configuration or secrets backups.
- After configuration, logs report `MQTT event subscription ready`; the first
  qualifying live bird event is classified and appears in the UI.
- `data/speciesid.db`, `media/wamf/snapshots`, and `media/wamf/clips` exist on the host.
- Credentials, detections, and archived files survive container recreation.
- `docker compose -f docker-compose.yml.example stop` cleanly stops all workers.
- `retention.py` is present for separately scheduled maintenance; it is not
  automatically scheduled by the container.

Stop and remove the container while preserving the host directories:

```bash
docker compose -f docker-compose.yml.example down
```
