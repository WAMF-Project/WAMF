#  WAMF (Wildlife Activity Monitoring Framework)

> A wildlife observatory platform built around Frigate NVR, bird species identification, feeder activity analytics, and live wildlife monitoring.

---

## Project Background

WAMF is a fork of:

- https://github.com/k1n6b0b/whosatmyfeeder

Which itself is a fork of the original project:

- https://github.com/mmcc-xx/WhosAtMyFeeder

All original work and credit belongs to the original authors and contributors.

This fork has evolved beyond the original sidecar classifier concept and is now focused on building a modern wildlife observatory platform around:

- Frigate integration
- Species analytics
- Activity visualisation
- Observatory-style UI/UX
- Live detection feeds
- Species exploration
- Behaviour tracking

while remaining compatible with the original Frigate-based bird detection workflow.

---

# Observatory Features

## Detection Pipeline

- Bird species classification from Frigate snapshots
- SQLite-backed event storage
- MQTT integration
- Frigate sub-label support
- Confidence scoring
- Species taxonomy lookup database

## Observatory UI

- Live recent detections feed
- Daily summaries
- Hourly activity views
- Species exploration pages
- Activity analytics dashboard
- Interactive navigation between detections and species
- Mobile-friendly responsive interface
- Thumbnail abstraction layer for Frigate or development media

## Activity Analytics

- Activity-by-hour visualisation
- Species peak activity tracking
- Detection timelines
- Top visitor statistics
- Behaviour-focused observatory views

## Infrastructure

- MQTT TLS support
- GitHub Container Registry images
- Automated CI pipeline
- Vulnerability scanning
- Python 3.14 primary runtime for Kingfisher
- Modern Flask-based web UI

---

# Architecture

WAMF combines Frigate detections, species classification, and observatory analytics into a unified wildlife monitoring platform.

```text
Frigate → MQTT/Event Detection
        ↓
Species Classification
        ↓
SQLite Detection Store
        ↓
birdnames.db Taxonomy Lookup
        ↓
Flask Observatory UI
```

---

# Features Added In Previous Forks

## From k1n6b0b fork

- MQTT TLS support
- MQTT detection publish support
- MQTT new species alerts
- Frigate sub-label fallback support
- Python 3.11 base image
- GitHub Container Registry publishing
- CI pipeline improvements

## Features Added In This Fork

- Observatory dashboard redesign
- Live recent detection feed
- Activity analytics page
- Species activity tracking
- Interactive species navigation
- Thumbnail abstraction system
- Modernised observatory UI
- Improved responsive layouts
- Development thumbnail support
- Fake detection seeding workflows (For development only)
- Refactored analytics and summary views

---

# Screenshots

## Dashboard

An overview of recent wildlife observations and activity recorded by WAMF.

![WAMF dashboard overview](docs/assets/dashboard-overview.png)

## Recent Observations

Recent bird detections with species identification and observation media.

![WAMF recent observations](docs/assets/dashboard-recent-feed.png)

## Activity

Bird activity over time, showing when wildlife is most active.

![WAMF activity view](docs/assets/activity.png)

---

# Prerequisites

- A working Frigate installation
- An MQTT broker connected to Frigate
- Frigate configured to detect the bird object
- Snapshots enabled in Frigate

---

# Frigate Configuration

## Frigate must be configured to:

- detect birds
- generate snapshots
- publish MQTT events

Example configuration:

```yaml
mqtt:
  host: <your-mqtt-host>
  port: 1883
  topic_prefix: frigate
  user: mqtt_username_here
  password: mqtt_password_here

detectors:
  coral:
    type: edgetpu
    device: usb

objects:
  track:
    - bird

snapshots:
  enabled: true

cameras:
  birdcam:
    record:
      enabled: true
      events:
        objects:
          - bird

    ffmpeg:
      inputs:
        - path: rtsp://<camera-ip>:8554/cam
          roles:
            - detect
            - record
```

---

# Setup

## Directory Structure

```text

/WAMF/
├── docker-compose.yml
├── config/
│   ├── config.yml
│   └── secrets.yml
└── data/

```

---

# Configuration

Native startup creates `config/config.yml` from the example when absent. You can
also prepare it beforehand by copying:

```text

config/config.yml.example

```

to:

```text

config/config.yml

```

Authentication material is stored separately in `config/secrets.yml` (schema
`secrets_version: 1`). Active YAML files and their locks are owner-only (0600).
Ordinary Settings and model-selection saves use validated, locked atomic writes
without configuration history. Password and API-token changes likewise create no
secrets history. Identical saves still use the normal persistence path.

Before a qualifying persisted migration, WAMF captures exact original config and
secrets bytes (or records secrets absence) in a protected
`config/recovery/migration-<identifier>/` directory. These recovery points may
contain credentials. Directories are 0700 and files are 0600; points remain until
explicitly removed by the administrator. Required capture failures abort migration.
There is no automatic restoration or restoration interface. Existing historical
configuration and secrets backups are preserved and are no longer pruned by saves.
WAMF recognises historical `.backup`, `.bak`, and supported timestamped `.bak`
names beside both active YAML files, and attempts to restrict their permissions
to `0600` without reading or rewriting their contents. Unsafe or unprotectable
entries produce actionable startup warnings and are left untouched; investigate
those warnings. Historical files may contain retired credentials. Permission
hardening does not undo any earlier exposure. Administrators may explicitly
remove obsolete historical files after confirming they are no longer needed.
Migration recovery points are separate and are not automatically pruned.

The obsolete `retention.config_backups_max_files` field is accepted in historical
YAML and removed by configuration migration without changing the schema version.
Older Settings form submissions containing `config_backups_max_files` are accepted
and ignored; the field is no longer displayed or used. It is not a media or database
retention setting. New clients should omit it; this submission compatibility can be
retired only with a separately reviewed API change.

Back up configuration, secrets and the relevant deployment settings before upgrades
or risky edits. Broader backup and disaster recovery remain administrator-managed;
local migration points do not protect against loss of the configuration volume.
Restoring historical credentials can reactivate retired signing keys, passwords or
API tokens. Review configuration/secrets together and preserve the intended
`WAMF_SECRET_KEY` override when planning manual recovery. Database Backup & Restore
is a separate database-only feature and does not restore these files.

Automatic retention scheduling is optional and disabled by default. WAMF
supports one daily local wall-clock time in an explicit IANA timezone:

```yaml
retention:
  schedule:
    enabled: false
    time: "03:00"
    timezone: "UTC"
```

Schedule changes take effect after restarting WAMF. A first start, enable, or
schedule change waits for the next future occurrence; schedules missed while
WAMF was offline are not replayed. The supported deployment model is one WAMF
Core supervisor per WAMF database.

# Example:

```yaml
config_version: 2

frigate:
  frigate_url: http://<frigate-ip>:5000
  camera:
    - birdcam
  object: bird

mqtt:
  host: <mqtt-host>
  port: 1883
  topic_prefix: frigate
  authentication:
    enabled: false
  tls:
    enabled: false
    insecure: false

classification:
  model: model.tflite
  threshold: 0.7

webui:
  port: 7767
  host: 0.0.0.0
```

Model Manager is in **Administration → Settings → Classification**, alongside
the confidence threshold. Fresh installs include the default bird classifier
(`bird/bundled-1`, stored as `model.tflite`), which works without a model download.
The optional `bird/aiy-v1` CPU classifier can be installed from the supported
catalogue when internet access is available. Downloads are checked for exact
size, SHA-256, and compatibility before installation; they do not select or
activate a model automatically.

Choose **Use after restart** on an installed, validated model to save just its
selection, then use the existing **Restart WAMF** control to apply it. Model
Manager distinguishes the worker's running model from the saved selection and
shows when a restart is required. Other unsaved Settings fields are preserved
on the page. Downloaded models live under `data/models/<id>/<version>/`, using
Docker's existing `/app/data` persistence, and remain usable offline once
installed. Supported models arrive with WAMF's repository catalogue; there is
no independently refreshed remote catalogue.

Existing `classification.model` configurations remain supported without
automatic migration. Custom paths can still be edited under **Custom model
path** and saved with **Save settings**. Managed selections store both
`classification.model_id` and `classification.model_version` instead of a
legacy path. See [AIY artifact provenance and Apache 2.0 notices](models/aiy-v1.md)
for the downloadable model's source, packaging, and licence details.

# Docker Compose

Docker is the recommended deployment method. The supported container target is
Linux/AMD64. The registry-backed `docker-compose.yml` selects the published
`ghcr.io/wamf-project/wamf:0.4.3` release. To try the Python 3.14 candidate from
this checkout, use the source-build example:

```bash
docker compose -f docker-compose.yml.example up -d --build
docker compose -f docker-compose.yml.example logs -f
```

Open `http://<server-ip>:7767`. First startup creates configuration and prints a
temporary admin password. Sign in and configure Frigate/MQTT through the Admin UI.
Config, database, and media persist in `./config`, `./data`, and `./media`, mounted
beneath `/app`. See [Docker installation and testing](docs/docker-testing.md) for
setup, existing-install migration, and validation details.

Both Compose files set a 45-second stop grace period. If you use `docker run`,
set `--stop-timeout 45` when creating the container. Recreate an existing
container to apply the new timeout, using the same persistent mounts.

---

# Native installation and development

Native installation is supported on Linux/AMD64 with separately provisioned
standard CPython 3.14 and `venv` support. The qualified version is 3.14.11.
Keep Ubuntu's system Python in place and select the separate interpreter
explicitly. The commands below assume it is available as `python3.14`. Use its
absolute path if it is outside your `PATH`.

```bash
python3.14 -m venv .venv314 &&
  sh scripts/bootstrap-pip.sh .venv314/bin/python &&
  .venv314/bin/python -m pip install -r requirements.txt --only-binary=:all:
```

Run these commands from the repository root. The chained commands stop before
application dependency installation if venv creation, pip upgrade or exact
version verification fails. After success, activate with `source .venv314/bin/activate`.

`constraints-tooling.txt` is the canonical source of the pip and optional Ruff
versions. It is a constraints file: select each tool separately, and do not
install it with `-r`. The bootstrap script uses the selected interpreter to
upgrade only pip, requires a binary wheel from HTTPS PyPI, disables the automatic
version check and verifies the installed version against the constraints. It
disables inherited pip configuration and index overrides for that step. Deployments
requiring a different trusted package source must review that bootstrap procedure
before use; do not disable TLS verification.

The initial upgrade still executes the distribution-provided bootstrap pip.
This approved procedure reduces exposure but does not eliminate it. Application
dependencies are installed only after the audited pip version is verified.
Continue applying distribution security updates. Creating a pip-free venv with
`--without-pip` and provisioning it through an independently trusted updated
installer remains an alternative; pip supports targeting such environments with
[`--python`](https://pip.pypa.io/en/stable/topics/python-option/).

`requirements.txt` is the fully pinned runtime manifest. For Python tests and
development, also install the canonical developer manifest in the same venv:

```bash
sh scripts/bootstrap-pip.sh .venv314/bin/python &&
  .venv314/bin/python -m pip install -r requirements-dev.txt --only-binary=:all:
```

Bird-Lab development uses `.venv314`. Run tests with `make test` or
`.venv314/bin/python -m pytest -q`.
Dependency pins reflect the validated runtime
closure; update them only as part of a separately validated dependency change.
Playwright/browser QA remains npm-based;
see [Browser QA](docs/browser-testing.md).

Ruff is optional and can be installed independently of WAMF and its test
dependencies in a separate tooling environment:

```bash
tooling_venv="$HOME/.local/share/wamf-tooling"
python3.14 -m venv "$tooling_venv" &&
  sh scripts/bootstrap-pip.sh "$tooling_venv/bin/python" &&
  "$tooling_venv/bin/python" -m pip --disable-pip-version-check install \
    --index-url https://pypi.org/simple --only-binary=:all: --no-deps \
    --constraint constraints-tooling.txt ruff
make lint RUFF="$tooling_venv/bin/ruff"
```

The Ruff install command selects only Ruff, without installing pip or
application dependencies. `make lint` defaults to `ruff` on PATH, accepts an
explicit `RUFF` executable path and rejects versions that differ from the
canonical constraint. It performs non-mutating checks without a cache or fixes;
lint findings cause failure. Existing findings remain a separate cleanup task,
and lint is not part of `make check` or a mandatory CI gate. On Bird-Lab, the
separately maintained tool can be selected with
`make lint RUFF="$HOME/tools/security-audit-venv/bin/ruff"`.

Repository secret scanning uses a separate, checksum-verified Gitleaks executable.
See [Secret scanning](docs/secret-scanning.md) for local setup, scan scopes and CI coverage.

Run the native application:

```bash
.venv314/bin/python speciesid.py
```

On first native start, WAMF creates `config/config.yml` from the native example
if it is missing. If Frigate, MQTT, or camera settings are incomplete, WAMF
starts the web/admin UI in setup mode on port 7767 (or your configured port).
The detection worker stays disabled, and health reports setup required instead
of treating placeholder settings as service outages.

Sign in and open Configuration to enter the Frigate URL, MQTT broker/topic,
camera names, and any required MQTT credentials/TLS options. Save & Restart
saves the configuration, stops and joins the workers, and re-executes the current
Python command in the same parent process. Restart applies the existing saved
configuration the same way. Both actions work directly in a terminal and under
systemd, without requiring an external supervisor to relaunch WAMF. The browser
waits for the new application instance, then reloads the Admin UI. Saving alone
shows a restart-required message and does not start detection. Advanced users can still edit the YAML file directly.
Structurally invalid configuration or invalid web bind settings remain startup errors.

With admin authentication enabled, missing or invalid bootstrap credentials are
replaced automatically. WAMF prints a random temporary admin password once to
the startup console, stores only its hash in `secrets.yml`, and generates a session secret when
needed. Keep the temporary password, then sign in at `http://<server-ip>:7767/login`
and change it at `/admin/password`. Subsequent starts preserve valid credentials
and do not display the password again. Generated credentials are saved before
the web UI starts, so keep the password shown on that first run.
Configuration and secrets files are restricted to their owner (mode 0600).

The native default port is 7767; existing configured ports are preserved. The
config, bundled model, and taxonomy database resolve from the application
location. `WHOSATMYFEEDER_CONFIG` can select another existing file (relative paths
are relative to the caller's working directory); a missing override is an error.
Parent-directory aliases and symbolic links remain supported. The final active
configuration and `secrets.yml` entries must be regular, single-link files owned
by the WAMF runtime user; final symbolic links, including dangling links, are
rejected. This tightens earlier pathname-resolution behavior. Before upgrading an
installation using a final configuration symlink, explicitly set
`WHOSATMYFEEDER_CONFIG` to its fully resolved regular target path and review the
adjacent secrets, locks, historical backups and recovery directory. Independently
symlinked secrets need administrator attention: arrange a regular, appropriately
owned `secrets.yml` in that authoritative directory. WAMF will not automatically
copy, unlink or replace unsafe links. Existing installations outside the documented
examples may need this adjustment. Configuration directories and their ancestors
remain trusted; do not allow untrusted users to replace their entries.
Ordinary writes fsync file contents and replace atomically; directory fsync is
best effort and logs a warning on failure. Configuration and secrets remain
separate commits. Use storage supporting the existing interprocess `flock`
semantics; network-mounted filesystems require deployment-specific validation.
`WAMF_SECRET_KEY`, when set to a valid value, continues to override the configured
session secret. The supervisor initializes and migrates the configured SQLite
database before starting services; incompatible/newer schemas or migration
failures refuse startup. Runtime storage directories are created automatically.
The runtime account needs write access for database initialization, bootstrap,
and admin configuration changes. See [database migrations](docs/database-migrations.md)
for the migration and read-only compatibility inspection APIs.

Authenticated administrators can create and download database backups and preview
a database-only restore under **Admin → System Health → Database Backup & Restore**.
Restore requires an explicit confirmation and native controlled restart; destructive
media retention stays held until acknowledged. See [database backups and recovery](docs/database-backups.md)
before restoring. Live Bird-Lab restore and rollback validation is still outstanding.

Wait for `MQTT event subscription ready` in the console before testing a new
bird event. This message follows the broker subscription acknowledgement.
MQTT retained deliveries are skipped explicitly. The first live `new` bird event
on the configured topic and camera is processed, including after a cold start.

## Native upgrade and rollback

Create `.venv314` alongside the existing environment. Keep the previous WAMF
code, interpreter, virtual environment, and service definition available for
rollback. Stop the old instance and take a consistent backup of configuration,
secrets, the database, and media, including paths outside the checkout.

For systemd, switch `ExecStart` to the absolute path to `.venv314/bin/python` and
the new checkout's `speciesid.py`. Preserve the service user, configuration
selection, environment overrides, and storage paths. Keep the existing
90-second stop timeout. Verify startup, credentials, database and media access,
and Admin restart before retiring the rollback copy.

To roll back, stop the new instance and restore the previous code and startup
command. If the older release cannot read the resulting configuration or
database, restore the matching pre-upgrade backup before starting it. Run only
one instance against the database during either transition.

---

# Development Notes

## Bridge events

When enabled, the Bridge integration emits events for newly committed
observations and for overall health state changes. Health events are sent only
when WAMF's background monitor detects a move between healthy, degraded, and
unhealthy states. The monitor runs every 60 seconds by default, including when
Bridge delivery is disabled. Delivery is best effort; Bridge outages never
interrupt WAMF processing or health checks.

## WAMF currently supports:

- Frigate-backed thumbnails
- Static development thumbnails
- Fake detection seeding for UI testing
- SQLite development workflows

This allows rapid UI and analytics development without requiring a live Frigate deployment during testing.

---

# Roadmap

## Planned and experimental observatory features include:

- Real-time Frigate event streaming
- Species heatmaps
- Dawn/dusk activity overlays
- Seasonal behaviour analysis
- Weather integration
- Multi-camera observatories
- Notification and alerting systems
- Long-term wildlife trend analysis

---

# Attribution

Original project:

https://github.com/mmcc-xx/WhosAtMyFeeder

Intermediate fork:

https://github.com/k1n6b0b/whosatmyfeeder

This repository continues to build upon both projects while evolving toward a broader wildlife observatory platform.

## License

This project is licensed under the MIT License.  
See the LICENSE file for details.
