import json
from urllib.parse import quote, urlsplit

from app.frigate_transport import FrigateTransportError, read_request

SUMMARY_URL = 'https://en.wikipedia.org/api/rest_v1/page/summary/'
MAX_RESPONSE_BYTES = 1024 * 1024


class MetadataError(ValueError):
    """A lookup failed before a validated summary could be saved."""


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise MetadataError('Missing metadata text')
    value.encode('utf-8')  # Reject unpaired JSON surrogates before SQLite binding.
    return value


def _url(value):
    parsed = urlsplit(_text(value))
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None:
        raise MetadataError('Invalid metadata URL')
    return value


def fetch_species_metadata(scientific_name):
    try:
        title = _text(scientific_name).replace(' ', '_')
        if title in ('.', '..'):
            raise MetadataError('Invalid article title')
        body = read_request(
            'GET', SUMMARY_URL + quote(title, safe=''), timeout=10,
            max_bytes=MAX_RESPONSE_BYTES,
            headers={'User-Agent': 'WAMF/1.0 (Bird Wildlife Monitoring)'},
        )
        summary = json.loads(body)
        thumbnail = _url(summary['thumbnail']['source']) if 'thumbnail' in summary else None
        return {
            'scientific_name': scientific_name,
            'description': _text(summary['extract']),
            'wikipedia_url': _url(summary['content_urls']['desktop']['page']),
            'thumbnail_url': thumbnail,
        }
    except FrigateTransportError as exc:
        raise MetadataError(f'Metadata request failed ({exc.code})') from exc
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise MetadataError('Invalid article title or metadata response') from exc
