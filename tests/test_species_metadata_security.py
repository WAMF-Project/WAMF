import json
import queue
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote

import pytest
from yarl import URL

from app import metadata_tasks as tasks
from app import species_metadata as metadata
from app.frigate_transport import FrigateTransportError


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


def test_worker_survives_and_enforces_cooldown(monkeypatch, summary):
    class Finished(Exception):
        pass

    class Jobs(queue.Queue):
        def get(self):
            if self.empty():
                raise Finished
            return super().get(False)

    jobs = Jobs()
    monkeypatch.setattr(tasks, "_metadata_queue", jobs)
    monkeypatch.setattr(tasks, "_queued_species", set())
    monkeypatch.setattr(tasks, "_failed_until", OrderedDict())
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
    monkeypatch.setattr(tasks.time, "monotonic", lambda: now)
    assert tasks.queue_metadata_refresh("bad")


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
