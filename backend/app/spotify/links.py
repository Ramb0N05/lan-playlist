"""Parsing of Spotify track links (ANF-030).

Accepted forms:
  - https://open.spotify.com/track/{id} with arbitrary query parameters
  - spotify:track:{id}

Any other link type (album, artist, episode, playlist, ...) is rejected
with a clear error message.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

TRACK_URL_RE = re.compile(r"^https?://open\.spotify\.com/(?:intl-[a-z]{2}(?:-[A-Za-z]{2})?/)?track/([A-Za-z0-9]+)/?$")
TRACK_URI_RE = re.compile(r"^spotify:track:([A-Za-z0-9]+)$")
SPOTIFY_HOST_RE = re.compile(r"^(open\.spotify\.com|spotify\.com)$")


class LinkParseError(ValueError):
    """Raised when a link is not a valid Spotify track link."""


PLAYLIST_URL_RE = re.compile(r"^https?://open\.spotify\.com/playlist/([A-Za-z0-9]+)/?$")
PLAYLIST_URI_RE = re.compile(r"^spotify:playlist:([A-Za-z0-9]+)$")


def parse_playlist_id(value: str) -> str:
    """Accept a raw playlist ID, a playlist URL or a spotify:playlist URI (ANF-006)."""
    text = (value or "").strip()
    uri_match = PLAYLIST_URI_RE.match(text)
    if uri_match:
        return uri_match.group(1)
    url_match = PLAYLIST_URL_RE.match(text.split("?")[0])
    if url_match:
        return url_match.group(1)
    if re.fullmatch(r"[A-Za-z0-9]+", text):
        return text
    raise LinkParseError("not a Spotify playlist ID/URL/URI")


def parse_track_link(link: str) -> str:
    """Return the Spotify track ID for a track link/URI.

    Raises LinkParseError for anything that is not a track link.
    """
    if not link:
        raise LinkParseError("empty link")
    text = link.strip()

    uri_match = TRACK_URI_RE.match(text)
    if uri_match:
        return uri_match.group(1)

    parsed = urlparse(text)
    if parsed.scheme in ("http", "https") and SPOTIFY_HOST_RE.match(parsed.netloc or ""):
        path = parsed.path
        url_match = TRACK_URL_RE.match(f"{parsed.scheme}://{parsed.netloc}{path}")
        if url_match:
            return url_match.group(1)
        # Recognised Spotify link but not a track: report the actual type.
        parts = [p for p in path.split("/") if p]
        # skip locale segment like intl-de when naming the type
        if parts and parts[0].startswith("intl-"):
            parts = parts[1:]
        link_type = parts[0] if parts else "unknown"
        raise LinkParseError(
            f"unsupported link type '{link_type}': only track links are accepted"
        )

    raise LinkParseError("not a Spotify link")
