"""Frigate identifier boundaries do not accept path or URL syntax."""

from unittest.mock import Mock, patch

import pytest

from app import archive_media
from app.frigate_client import FrigateClient, FrigateError, FrigateReviewError
from app.frigate_identifiers import valid_identifier
from app.review_ingestion import ReviewInputError, normalize_event, normalize_review

INVALID = ['.', '..', '', None, 12, True, 'a/b', 'a\\b', '%2f', '%2e%2e',
           'a?b', 'a#b', 'a\nb', 'a' * 201]


@pytest.mark.parametrize('value', ['1700000000.123456-abc', 'a_b.c:d-e', 'a' * 200])
def test_valid_identifiers(value):
    assert valid_identifier(value)


@pytest.mark.parametrize('value', INVALID)
def test_invalid_identifiers_rejected_at_every_http_boundary(value):
    assert not valid_identifier(value)
    client = FrigateClient('http://fixture/prefix')
    operations = [lambda: client.get_event_snapshot(value),
                  lambda: client.stream_event_media(value, 'clip.mp4'),
                  lambda: client.set_event_sub_label(value, 'bird'),
                  lambda: client.get_tracked_event(value),
                  lambda: client.get_review(value),
                  lambda: client.get_review_for_event(value, camera='c', start_time=1)]
    with patch('app.frigate_transport.aiohttp.ClientSession.request') as get, patch('app.frigate_client.requests.post') as post:
        for operation in operations:
            with pytest.raises((FrigateError, FrigateReviewError)):
                operation()
    get.assert_not_called()
    post.assert_not_called()


@pytest.mark.parametrize('value', INVALID)
def test_invalid_identifiers_never_touch_archive_storage(value, monkeypatch):
    ensure = Mock(side_effect=AssertionError('storage must not be touched'))
    monkeypatch.setattr(archive_media, 'ensure_storage_paths', ensure)
    assert archive_media.archive_snapshot('http://fixture', value) is None
    assert archive_media.archive_clip('http://fixture', value) is None
    assert archive_media.archive_representative(Mock(), value, Mock()) == (None, None)
    ensure.assert_not_called()


@pytest.mark.parametrize('value', INVALID)
def test_ingestion_rejects_invalid_event_review_and_membership(value):
    event = {'id': value, 'camera': 'camera', 'label': 'bird', 'start_time': 1}
    review = {'id': 'r1', 'camera': 'camera', 'start_time': 1,
              'data': {'detections': [value]}}
    with pytest.raises(ReviewInputError):
        normalize_event(event)
    with pytest.raises(ReviewInputError):
        normalize_review(review)
    review['id'] = value
    review['data']['detections'] = []
    with pytest.raises(ReviewInputError):
        normalize_review(review)


def test_camera_dot_semantics_are_preserved():
    event = {'id': '1700000000.123456-abc', 'camera': '..', 'label': 'bird', 'start_time': 1}
    assert normalize_event(event)['camera_name'] == '..'


def test_event_path_quotes_supported_punctuation():
    client = FrigateClient('http://fixture/prefix/')
    assert client._event_url('1.23:abc-def', 'snapshot.jpg') == (
        'http://fixture/prefix/api/events/1.23%3Aabc-def/snapshot.jpg'
    )
