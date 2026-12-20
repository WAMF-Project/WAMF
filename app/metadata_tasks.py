import logging
import queue
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import suppress
from datetime import UTC, datetime, timedelta

from app.database_lifecycle import DatabaseLifecycleError
from app.queries import get_common_name, get_species_info, save_species_info
from app.species_metadata import MetadataError, fetch_species_metadata
from app.system_events import log_system_event

logger = logging.getLogger(__name__)

_metadata_queue = queue.Queue(maxsize=256)
_queued_species = set()
_failed_until = OrderedDict()
_worker = None
_worker_stop = threading.Event()
_worker_lock = threading.Lock()


def species_needs_metadata(species_info):
    """Return True when the UI is missing enough metadata to justify a refresh."""
    if not species_info or not species_info.get("description"):
        return True
    if species_info.get("thumbnail_url"):
        return False
    try:
        updated = datetime.strptime(species_info["last_updated"], "%Y-%m-%d %H:%M:%S")
    except (KeyError, ValueError, TypeError):
        return True
    return datetime.now(UTC) - updated.replace(tzinfo=UTC) >= timedelta(days=1)


def refresh_species_metadata(scientific_name):
    metadata = fetch_species_metadata(scientific_name)

    save_species_info(
        scientific_name=scientific_name,
        common_name=get_common_name(scientific_name),
        description=metadata["description"],
        wikipedia_url=metadata["wikipedia_url"],
        thumbnail_url=metadata["thumbnail_url"]
    )


def _log_refresh_event(severity, message, error=None):
    try:
        if error is not None:
            logger.warning("%s: %s", message, error)
        log_system_event(severity, "SPECIES", message)
    except Exception:
        # Reporting can fail independently of the refresh, including in a log handler.
        with suppress(Exception):
            logger.exception("Unable to log metadata refresh event")


def _metadata_worker():
    """Process metadata refreshes outside request handling."""
    while not _worker_stop.is_set():
        try:
            scientific_name = _metadata_queue.get(timeout=0.25)
        except queue.Empty:
            continue

        try:
            if not species_needs_metadata(get_species_info(scientific_name)):
                continue
            refresh_species_metadata(scientific_name)
        except (sqlite3.ProgrammingError, sqlite3.InternalError):
            raise
        except (MetadataError, sqlite3.DatabaseError, OSError, DatabaseLifecycleError) as exc:
            with _worker_lock:
                _failed_until[scientific_name] = time.monotonic() + 15 * 60
            _log_refresh_event("WARN", f"Metadata refresh failed for {scientific_name}", exc)
        else:
            _log_refresh_event("INFO", f"Refreshed metadata for {scientific_name}")
        finally:
            with _worker_lock:
                _queued_species.discard(scientific_name)
            _metadata_queue.task_done()


def start_metadata_worker():
    global _worker

    with _worker_lock:
        if _worker_stop.is_set() or (_worker is not None and _worker.is_alive()):
            return

        worker = threading.Thread(
            target=_metadata_worker,
            name="wamf-metadata-refresh",
            daemon=True
        )
        worker.start()
        _worker = worker


def stop_metadata_worker():
    with _worker_lock:
        _worker_stop.set()
        return _worker


def queue_metadata_refresh(scientific_name):
    if not scientific_name:
        return False

    start_metadata_worker()

    with _worker_lock:
        now = time.monotonic()
        while _failed_until and next(iter(_failed_until.values())) <= now:
            _failed_until.popitem(last=False)
        # Reserve cooldown capacity for every pending lookup, including failures.
        if len(_failed_until) + len(_queued_species) >= 4096:
            return False
        if _worker_stop.is_set() or scientific_name in _queued_species or scientific_name in _failed_until:
            return False
        try:
            _metadata_queue.put_nowait(scientific_name)
        except queue.Full:
            return False
        _queued_species.add(scientific_name)
        return True
