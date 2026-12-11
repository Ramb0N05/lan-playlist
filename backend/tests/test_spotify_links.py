"""Tests for the Spotify link parser (ANF-030)."""

import pytest

from app.spotify.links import LinkParseError, parse_track_link


def test_https_track_link():
    assert parse_track_link("https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC") == "4uLU6hMCjMI75M1A2tKUQC"


def test_https_track_link_with_query_params():
    url = "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC?si=abc123&utm_source=copy-link"
    assert parse_track_link(url) == "4uLU6hMCjMI75M1A2tKUQC"


def test_spotify_uri():
    assert parse_track_link("spotify:track:4uLU6hMCjMI75M1A2tKUQC") == "4uLU6hMCjMI75M1A2tKUQC"


def test_album_link_rejected():
    with pytest.raises(LinkParseError, match="album"):
        parse_track_link("https://open.spotify.com/album/1DFixLWuPkv3KT3TnV35m3")


def test_artist_link_rejected():
    with pytest.raises(LinkParseError, match="artist"):
        parse_track_link("https://open.spotify.com/artist/0OdUWJ0sBjDrqHygGUXeCF")


def test_episode_link_rejected():
    with pytest.raises(LinkParseError, match="episode"):
        parse_track_link("https://open.spotify.com/episode/512ojhOuo1ktJprKbVcKyQ")


def test_playlist_link_rejected():
    with pytest.raises(LinkParseError, match="playlist"):
        parse_track_link("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M")


def test_non_spotify_link_rejected():
    with pytest.raises(LinkParseError):
        parse_track_link("https://example.com/track/abc")


def test_empty_rejected():
    with pytest.raises(LinkParseError):
        parse_track_link("")


def test_parse_playlist_id_raw():
    from app.spotify.links import parse_playlist_id

    assert parse_playlist_id("37i9dQZF1DXcBWIGoYBM5M") == "37i9dQZF1DXcBWIGoYBM5M"


def test_parse_playlist_id_url():
    from app.spotify.links import parse_playlist_id

    assert parse_playlist_id("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc") == "37i9dQZF1DXcBWIGoYBM5M"


def test_parse_playlist_id_uri():
    from app.spotify.links import parse_playlist_id

    assert parse_playlist_id("spotify:playlist:37i9dQZF1DXcBWIGoYBM5M") == "37i9dQZF1DXcBWIGoYBM5M"


def test_parse_playlist_id_rejects_track_link():
    from app.spotify.links import parse_playlist_id

    with pytest.raises(LinkParseError):
        parse_playlist_id("https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC")


def test_intl_locale_track_link():
    assert parse_track_link("https://open.spotify.com/intl-de/track/1M6eFjlWSWEQzwbGany5aY?si=16aee525ed594699") == "1M6eFjlWSWEQzwbGany5aY"


def test_intl_locale_track_link_no_query():
    assert parse_track_link("https://open.spotify.com/intl-de/track/1M6eFjlWSWEQzwbGany5aY") == "1M6eFjlWSWEQzwbGany5aY"
