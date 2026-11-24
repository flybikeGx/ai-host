"""HTTP presentation helpers shared by the human API and the MCP data plane.

Both surfaces serve the same content, so range parsing, ETag matching and the
download disposition are defined once here instead of being copied per route.
"""
from __future__ import annotations

import os
import re
from urllib.parse import quote

from .filehub import FileHubError

SAFE_INLINE = frozenset({'image/png', 'image/jpeg', 'image/gif', 'image/webp', 'image/avif'})


def parse_range(value, size: int):
    """Return ``(start, end)`` for a single satisfiable byte range, else None.

    Multi-range and non-byte units are rejected as unsatisfiable instead of
    silently serving the whole file, so a client never believes a partial body
    was a complete one.
    """
    if value is None:
        return None
    match = re.fullmatch(r'bytes=([0-9]*)-([0-9]*)', value.strip(), re.IGNORECASE)
    if not match or (not match.group(1) and not match.group(2)):
        raise FileHubError('Requested range is not satisfiable', 416, 'range_not_satisfiable')
    first, last = match.groups()
    if not first:
        length = int(last)
        if length == 0 or size == 0:
            raise FileHubError('Requested range is not satisfiable', 416, 'range_not_satisfiable')
        return max(0, size - length), size - 1
    start = int(first)
    if start >= size:
        raise FileHubError('Requested range is not satisfiable', 416, 'range_not_satisfiable')
    end = min(int(last), size - 1) if last else size - 1
    if end < start:
        raise FileHubError('Requested range is not satisfiable', 416, 'range_not_satisfiable')
    return start, end


def etag_matches(value, etag: str) -> bool:
    if not value:
        return False
    for candidate in value.split(','):
        candidate = candidate.strip()
        if candidate == '*' or candidate == etag or candidate == 'W/' + etag:
            return True
    return False


def disposition(kind: str, name: str) -> str:
    fallback = re.sub(r'[^A-Za-z0-9._-]', '_', name.encode('ascii', 'ignore').decode('ascii'))
    fallback = fallback.strip('.') or 'download'
    return f"{kind}; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


def inline_allowed(mime: str) -> bool:
    """Only inert media may render in a browser; HTML/SVG stay attachments."""
    normalized = mime.split(';', 1)[0].strip().lower()
    return normalized in SAFE_INLINE or normalized == 'application/pdf' or (
        normalized.startswith('text/') and normalized != 'text/html')


def download_headers(metadata: dict, *, inline: bool = False) -> dict:
    etag = '"' + metadata['sha256'] + '"'
    kind = 'inline' if inline and inline_allowed(metadata['mime']) else 'attachment'
    media_type = metadata['mime'] if kind == 'inline' else 'application/octet-stream'
    return {
        'Accept-Ranges': 'bytes',
        'ETag': etag,
        'Content-Type': media_type,
        'Content-Disposition': disposition(kind, metadata['name']),
        'X-Content-Type-Options': 'nosniff',
        'Cache-Control': 'no-store',
    }


def stream_file(fd, start: int, length: int):
    """Yield up to ``length`` bytes from ``fd`` starting at ``start``, then close."""
    try:
        os.lseek(fd, start, os.SEEK_SET)
        remaining = length
        while remaining:
            chunk = os.read(fd, min(1024 * 1024, remaining))
            if not chunk:
                raise OSError('stored file ended before its recorded size')
            remaining -= len(chunk)
            yield chunk
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
