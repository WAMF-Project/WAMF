import logging
import time
from contextlib import ExitStack

import requests

from app.archive_storage import ArchiveDirectory
from app.frigate_client import FrigateClient, FrigateError
from app.frigate_identifiers import valid_identifier
from app.frigate_settings import clip_download_limit_bytes
from app.frigate_transport import cancellation
from app.system_events import log_system_event
from wamf_paths import ensure_storage_paths, get_clips_path, get_snapshots_path

logger = logging.getLogger(__name__)


def archive_snapshot(
    frigate_url: str,
    frigate_event: str
) -> str | None:

    if not valid_identifier(frigate_event):
        return None
    ensure_storage_paths()

    destination = (
        get_snapshots_path()
        / f"{frigate_event}.jpg"
    )

    try:

        with ArchiveDirectory(destination.parent) as directory:
            snapshot = FrigateClient(frigate_url).get_event_snapshot(frigate_event)
            directory.publish(destination.name, (snapshot,), limit=4 * 1024 * 1024)

        logger.info("Archived snapshot: %s", destination)

        return str(destination)

    except FrigateError as e:

        if e.status_code is not None:
            logger.warning(
                f"Snapshot download failed: "
                f"{e.status_code}"
            )

            return None

        logger.warning("Snapshot archive request error: %s", e)

        return None

    except OSError as e:

        logger.warning("Snapshot archive file error: %s", e)

        return None


def archive_clip(
    frigate_url: str,
    frigate_event: str,
    *, frigate_config=None,
) -> str | None:

    if not valid_identifier(frigate_event):
        return None
    ensure_storage_paths()

    destination = (
        get_clips_path()
        / f"{frigate_event}.mp4"
    )

    try:

        with ArchiveDirectory(destination.parent) as directory, ExitStack() as responses:
            client = FrigateClient(frigate_url, frigate_config=frigate_config)

            for attempt in range(10):

                try:
                    response = responses.enter_context(client.stream_event_media(
                        frigate_event,
                        "clip.mp4",
                    ))
                    break
                except FrigateError as e:
                    if e.status_code is None:
                        raise
                    status_code = e.status_code

                logger.info(
                    "Clip not ready yet for event %s (attempt %s)",
                    frigate_event,
                    attempt + 1,
                )

                log_system_event(
                    "WARN",
                    "ARCHIVE",
                    f"Clip not ready yet "
                    f"(attempt {attempt + 1}) "
                    f"for event {frigate_event}"
                )

                time.sleep(2)

            else:

                logger.error(
                    "Clip download failed for event %s: %s",
                    frigate_event,
                    status_code,
                )

                log_system_event(
                    "ERROR",
                    "ARCHIVE",
                    f"Clip archive failed "
                    f"for event {frigate_event}"
                )

                return None

            directory.publish(destination.name, response.iter_content(chunk_size=8192),
                              limit=clip_download_limit_bytes(frigate_config))

            logger.info("Archived clip: %s", destination)

            log_system_event(
                "INFO",
                "ARCHIVE",
                f"Archived clip successfully "
                f"for event {frigate_event}"
            )

            return str(destination)

    except (FrigateError, requests.exceptions.RequestException) as e:

        logger.warning("Clip archive request error: %s", e)

        return None

    except OSError as e:

        logger.warning("Clip archive file error: %s", e)

        return None


def validated_archive_paths(existing, *, completed=(), clip_limit=None):
    """Check paths with completion established by this operation's atomic writer.

    Historical DB references and basic file checks do not establish completion.
    ``completed`` must contain only successful publication results from the
    current operation. This does not establish JPEG/MP4 integrity.
    """
    from wamf_paths import resolve_media_path

    limits = (4 * 1024 * 1024, clip_limit if clip_limit is not None else clip_download_limit_bytes())
    checked = []
    for stored, kind, root, limit in zip(existing or (None, None), ('snapshots', 'clips'),
                                        (get_snapshots_path(), get_clips_path()), limits, strict=True):
        valid = False
        if stored and stored in completed:
            try:
                with ArchiveDirectory(root) as directory:
                    valid = directory.valid(resolve_media_path(stored, kind), limit)
            except (OSError, ValueError, RuntimeError):
                pass
        checked.append(stored if valid else None)
    return tuple(checked)


def archive_representative(client, event_id, stop, *, existing=None):
    """Reacquire historical media; only successful publications prove completion.

    ``existing`` references belong to the review owner, which preserves them if
    reacquisition fails. They cannot authorize reuse of possibly partial files.
    """
    if not valid_identifier(event_id):
        return (None, None)
    ensure_storage_paths()
    clip_limit = client._clip_download_limit_bytes
    paths = []
    for root, suffix, media_name, limit in zip(
        (get_snapshots_path(), get_clips_path()), ('.jpg', '.mp4'),
        ('snapshot.jpg', 'clip.mp4'), (4 * 1024 * 1024, clip_limit), strict=True,
    ):
        try:
            if stop.is_set():
                paths.append(None)
                continue
            with (cancellation(stop), ArchiveDirectory(root) as directory,
                  client.stream_event_media(event_id, media_name, timeout=(2, 2)) as response):
                paths.append(directory.publish(f'{event_id}{suffix}', response.iter_content(chunk_size=65536),
                                               limit=limit, stop=stop))
        except (FrigateError, requests.exceptions.RequestException, OSError, ValueError, RuntimeError):
            logger.warning('Representative media unavailable')
            paths.append(None)
    return validated_archive_paths(paths, completed=paths, clip_limit=clip_limit)


def cleanup_unreferenced_archive(stored):
    """Caller checks DB references and holds media_activity_guard."""
    from wamf_paths import delete_wamf_media_files

    delete_wamf_media_files(stored, stored)


def unreferenced_archive_paths(conn, candidates, *, config=None):
    """Compare resolved paths too: historical references may be relative/absolute.

    Stream current references once; memory is bounded by this review's candidates,
    not the size of detection history. Caller holds the media guard.
    """
    from wamf_paths import contained_media_path

    candidates = {stored for stored in candidates if stored}
    by_path = {}
    for stored in candidates:
        for kind in ('snapshots', 'clips'):
            path = contained_media_path(stored, kind, config)
            if path is not None:
                by_path.setdefault(path.resolve(), set()).add(stored)
    protected = set()
    for row in conn.execute('SELECT wamf_snapshot_path,wamf_clip_path FROM detections'):
        for stored, kind in zip(row, ('snapshots', 'clips'), strict=True):
            if not stored:
                continue
            path = contained_media_path(stored, kind, config)
            if path is not None:
                protected.update(by_path.get(path.resolve(), ()))
    return candidates - protected
