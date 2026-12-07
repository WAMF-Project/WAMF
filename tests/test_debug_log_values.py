import io
import logging
from contextlib import contextmanager
from urllib.parse import quote

import pytest


@contextmanager
def diagnostic_output(logger, caplog):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        logger.addHandler(handler)
        try:
            yield stream
        finally:
            logger.removeHandler(handler)
            handler.close()


@pytest.mark.parametrize(('value', 'shown'), [
    ('Étourneau 星', 'Étourneau 星'),
    ('Étourneau\r\npart\x1b\t\x00\x85\u2028\u2029', r'Étourneau\r\npart\x1b\t\x00\x85\u2028\u2029'),
])
def test_route_debug_output_and_query_values(flask_client, monkeypatch, caplog, value, shown):
    import webui

    seen = []
    real_count = webui.get_detection_count_for_scientific_name_and_date

    def count(name, date):
        seen.append((name, date))
        return real_count(name, date)

    monkeypatch.setattr(webui, 'get_detection_count_for_scientific_name_and_date', count)
    component = quote(value, safe='')
    with diagnostic_output(webui.logger, caplog) as stream:
        response = flask_client.get(f'/detections/by_scientific_name/{component}/{component}')
    assert response.status_code == 200
    assert seen == [(value, value)]
    with caplog.at_level(logging.INFO, logger=webui.logger.name):
        control = flask_client.get(f'/detections/by_scientific_name/{component}/{component}')
    assert (response.status_code, response.data) == (control.status_code, control.data)
    assert stream.getvalue().splitlines() == [f'scientific_name = [{shown}]', f'date = [{shown}]']


def test_name_lookup_miss_emits_one_line(patched_queries, caplog):
    with diagnostic_output(patched_queries.logger, caplog) as stream:
        assert patched_queries.get_common_name('未知\r\nsecond\x1b') is None
    assert stream.getvalue().splitlines() == [r'No common name for: 未知\r\nsecond\x1b']


def test_exact_name_lookup_preserves_control_characters(patched_queries, tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    db = tmp_path / 'names.sqlite'
    name, common = 'Species\r\nname', 'Bird\tname'
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('CREATE TABLE birdnames (scientific_name TEXT, common_name TEXT)')
        conn.execute('INSERT INTO birdnames VALUES (?, ?)', (name, common))
    monkeypatch.setattr(patched_queries, 'NAMEDBPATH', db)
    assert patched_queries.get_common_name(name) == common
