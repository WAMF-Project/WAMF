import json
import queue
import sqlite3
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import unquote

import pytest
from yarl import URL

from app import metadata_tasks as tasks
from app import species_metadata as metadata
from app.frigate_transport import FrigateTransportError


@pytest.fixture
def metadata_jobs(monkeypatch):
    jobs = queue.Queue(maxsize=256)
    monkeypatch.setattr(tasks, "_metadata_queue", jobs)
    monkeypatch.setattr(tasks, "_queued_species", set())
    monkeypatch.setattr(tasks, "_failed_until", OrderedDict())
    monkeypatch.setattr(tasks, "_worker", None)
    monkeypatch.setattr(tasks, "_worker_stop", threading.Event())
    yield jobs
    worker = tasks.stop_metadata_worker()
    if worker is not None:
        worker.join(timeout=5)
        assert not worker.is_alive()


def wait_for_metadata_jobs(jobs):
    with jobs.all_tasks_done:
        assert jobs.all_tasks_done.wait_for(lambda: jobs.unfinished_tasks == 0, timeout=5)
    assert jobs.empty()
    assert not tasks._queued_species


@pytest.fixture
def summary():
    return {
        "title": "European robin",
        "type": "standard",
        "extract": "The European robin (Erithacus rubecula) is a small bird.",
        "content_urls": {
            "desktop": {"page": "https://en.wikipedia.org/wiki/European_robin"}
        },
        "thumbnail": {"source": "https://upload.wikimedia.org/robin.jpg", "width": 320},
    }


@pytest.mark.parametrize("with_thumbnail", [True, False])
def test_title_and_summary_contract(monkeypatch, summary, with_thumbnail):
    title = "É /../?#%2F robin"
    if not with_thumbnail:
        del summary["thumbnail"]

    def read(method, url, **kwargs):
        target = URL(url)
        prefix = "/api/rest_v1/page/summary/"
        assert (
            method == "GET"
            and target.host == "en.wikipedia.org"
            and target.scheme == "https"
        )
        assert (
            target.raw_path.startswith(prefix)
            and not target.query
            and not target.fragment
        )
        component = target.raw_path[len(prefix) :]
        assert "/" not in component and unquote(component) == title.replace(" ", "_")
        assert kwargs["timeout"] == 10 and kwargs["max_bytes"] == 1024**2
        return json.dumps(summary).encode()

    monkeypatch.setattr(metadata, "read_request", read)
    result = metadata.fetch_species_metadata(title)
    assert result == {
        "scientific_name": title,
        "description": summary["extract"],
        "wikipedia_url": summary["content_urls"]["desktop"]["page"],
        "thumbnail_url": summary["thumbnail"]["source"] if with_thumbnail else None,
    }


@pytest.mark.parametrize("body", [b"{", b"null", b"[]", b"{}", b'{"thumbnail":null}'])
def test_invalid_response_never_reaches_storage(monkeypatch, body):
    monkeypatch.setattr(metadata, "read_request", lambda *a, **kw: body)
    monkeypatch.setattr(
        tasks, "save_species_info", lambda **kw: pytest.fail("invalid write")
    )
    with pytest.raises(metadata.MetadataError):
        tasks.refresh_species_metadata("Robin")


def test_worker_survives_and_enforces_cooldown(monkeypatch, summary, metadata_jobs):
    class Finished(Exception):
        pass

    class Jobs(queue.Queue):
        def get(self, block=True, timeout=None):
            if self.empty():
                raise Finished
            return super().get(block, timeout)

    jobs = Jobs()
    monkeypatch.setattr(tasks, "_metadata_queue", jobs)
    monkeypatch.setattr(tasks, "start_metadata_worker", lambda: None)
    monkeypatch.setattr(tasks, "get_species_info", lambda _: None)
    monkeypatch.setattr(tasks, "get_common_name", lambda _: None)
    saved = []
    monkeypatch.setattr(tasks, "save_species_info", lambda **kw: saved.append(kw))
    monkeypatch.setattr(tasks, "log_system_event", lambda *args: None)

    def read(method, url, **kwargs):
        if url.endswith("slow"):
            raise FrigateTransportError("timeout")
        if url.endswith("bad"):
            return json.dumps({**summary, "extract": {}}).encode()
        return json.dumps(summary).encode()

    monkeypatch.setattr(metadata, "read_request", read)
    for name in ("slow", "bad", "good"):
        assert tasks.queue_metadata_refresh(name)
        assert not tasks.queue_metadata_refresh(name)
    with pytest.raises(Finished):
        tasks._metadata_worker()
    assert [r["scientific_name"] for r in saved] == ["good"]
    assert jobs.unfinished_tasks == 0
    assert not tasks.queue_metadata_refresh("bad")
    now = tasks._failed_until["bad"]
    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: now))
    assert tasks.queue_metadata_refresh("bad")


def test_worker_recovers_after_sqlite_commit_fails(
    monkeypatch, tmp_dbs, bound_database, metadata_jobs, caplog
):
    from app import queries

    now = 100.0
    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: now))
    connect_db = queries.connect_db

    def connect_without_busy_wait(path):
        conn = connect_db(path)
        conn.execute("PRAGMA busy_timeout = 0")
        return conn

    monkeypatch.setattr(queries, "connect_db", connect_without_busy_wait)
    monkeypatch.setattr(tasks, "fetch_species_metadata", lambda _: {
        "description": "Synthetic description",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Example",
        "thumbnail_url": "https://upload.wikimedia.org/example.jpg",
    })

    failed, reader_closed = threading.Event(), threading.Event()

    def unavailable_event_log(severity, *_):
        if severity == "WARN":
            failed.set()
            assert reader_closed.wait(timeout=5)
        raise OSError("event storage unavailable")

    monkeypatch.setattr(tasks, "log_system_event", unavailable_event_log)
    try:
        with closing(sqlite3.connect(tmp_dbs["det_db"])) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT scientific_name FROM species_info").fetchall()
            assert tasks.queue_metadata_refresh("first")
            worker = tasks._worker
            assert failed.wait(timeout=5)
            assert tasks._failed_until == {"first": now + 15 * 60}
            assert tasks.queue_metadata_refresh("second")
            assert not tasks.queue_metadata_refresh("second")
    finally:
        reader_closed.set()

    wait_for_metadata_jobs(metadata_jobs)
    assert tasks._worker is worker and worker.is_alive()
    assert "database is locked" in caplog.text
    assert queries.get_species_info("first") is None
    assert queries.get_species_info("second")["description"] == "Synthetic description"
    assert tasks._failed_until == {"first": now + 15 * 60}
    assert not tasks.queue_metadata_refresh("first")
    now += 15 * 60
    assert tasks.queue_metadata_refresh("first")
    wait_for_metadata_jobs(metadata_jobs)
    assert not tasks._failed_until
    assert queries.get_species_info("first")["description"] == "Synthetic description"


@pytest.mark.parametrize("shutdown", [False, True])
def test_failed_thread_start_leaves_no_owned_worker(monkeypatch, metadata_jobs, shutdown):
    class UnstartableThread(threading.Thread):
        def start(self):
            assert tasks._worker is None
            raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patches:
        patches.setattr(tasks, "threading", SimpleNamespace(Thread=UnstartableThread))
        with pytest.raises(RuntimeError, match="can't start new thread"):
            tasks.queue_metadata_refresh("first")
        assert tasks._worker is None
        assert metadata_jobs.unfinished_tasks == 0
        assert not tasks._queued_species
        if shutdown:
            assert tasks.stop_metadata_worker() is None
            assert not tasks.queue_metadata_refresh("first")
            assert tasks._worker is None
            return

    monkeypatch.setattr(tasks, "get_species_info", lambda _: {
        "description": "Cached", "thumbnail_url": "https://upload.wikimedia.org/example.jpg"
    })
    assert tasks.queue_metadata_refresh("first")
    wait_for_metadata_jobs(metadata_jobs)
    assert tasks._worker.is_alive()


def test_concurrent_submissions_replace_exited_worker_once(monkeypatch, metadata_jobs):
    entered, release = threading.Event(), threading.Event()
    errors, processed = [], []

    def lookup(name):
        if name == "broken":
            entered.set()
            assert release.wait(timeout=5)
            raise sqlite3.ProgrammingError("unexpected query error")
        processed.append(name)
        return {"description": "Cached", "thumbnail_url": "https://upload.wikimedia.org/example.jpg"}

    monkeypatch.setattr(tasks, "get_species_info", lookup)
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args.exc_value))
    assert tasks.queue_metadata_refresh("broken")
    exited = tasks._worker
    try:
        assert entered.wait(timeout=5)
        assert tasks.queue_metadata_refresh("pending")
        assert tasks._worker is exited
    finally:
        release.set()
    exited.join(timeout=5)
    assert not exited.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], sqlite3.ProgrammingError)
    assert tasks._queued_species == {"pending"}
    assert metadata_jobs.unfinished_tasks == 1
    assert not tasks._failed_until

    started = []

    def new_thread(**kwargs):
        worker = threading.Thread(**kwargs)
        started.append(worker)
        return worker

    monkeypatch.setattr(tasks, "threading", SimpleNamespace(Thread=new_thread))
    ready = threading.Barrier(2, timeout=5)

    def submit(name):
        ready.wait()
        return tasks.queue_metadata_refresh(name)

    try:
        with ThreadPoolExecutor(max_workers=2) as callers:
            requests = [callers.submit(submit, name) for name in ("new", "another")]
            assert all(request.result(timeout=5) for request in requests)
        wait_for_metadata_jobs(metadata_jobs)
        assert sorted(processed) == ["another", "new", "pending"]
        assert started == [tasks._worker]
    finally:
        worker = tasks.stop_metadata_worker()
        for thread in started:
            if thread.ident is not None:
                thread.join(timeout=5)
                assert not thread.is_alive()
    assert worker is started[0]
    assert not tasks.queue_metadata_refresh("after shutdown")
    assert started == [tasks._worker]


def test_thumbnail_refresh_age():
    row = {"description": "bird", "thumbnail_url": None}
    now = datetime.now(UTC)
    for hours, due in [(23, False), (25, True)]:
        row["last_updated"] = (now - timedelta(hours=hours)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        assert tasks.species_needs_metadata(row) is due


def metadata_transport_scenario(root):
    from pathlib import Path
    from unittest.mock import patch

    from tests.frigate_transport_scenarios import clean_environment, server

    with (
        clean_environment(Path(root)),
        server() as (origin, base),
        server() as (other, target),
    ):
        # Use the established finite transport fixtures and shorten the production
        # budget so the subprocess can verify both timeout paths promptly.
        def bounded(method, url, **kwargs):
            assert kwargs["timeout"] == 10 and kwargs["max_bytes"] == 1024**2
            kwargs.update(timeout=0.25, max_bytes=16384)
            return original(method, url, **kwargs)

        original = metadata.read_request
        original_header = origin.RequestHandlerClass.send_header

        def header(handler, key, value):
            if key == "Location":
                value = target + "/followed"
            return original_header(handler, key, value)

        with (
            patch.object(metadata, "SUMMARY_URL", base + "/"),
            patch.object(metadata, "read_request", bounded),
            patch.object(origin.RequestHandlerClass, "send_header", header),
        ):
            for title, code in [
                ("headers", "timeout"),
                ("drip", "timeout"),
                ("large", "too_large"),
                ("overflow", "too_large"),
                ("encoding", "content_encoding"),
                ("redirect", "http_error"),
            ]:
                with pytest.raises(metadata.MetadataError) as error:
                    metadata.fetch_species_metadata(title)
                assert error.value.__cause__.code == code
        assert len(origin.seen) == 6 and not other.seen


def test_metadata_network_policy(tmp_path):
    from tests.worker_subprocess import run_worker_scenario

    run_worker_scenario(metadata_transport_scenario, tmp_path)
