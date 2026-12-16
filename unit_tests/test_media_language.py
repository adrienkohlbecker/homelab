"""Unit tests for roles/media_tools/files/media_language.py."""

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from conftest import load_repo_module

audit = load_repo_module("roles/media_tools/files/media_audit.py", name="media_audit")
language = load_repo_module("roles/media_tools/files/media_language.py", name="media_language")

MOVIE, SERIES = "MediaBrowser.Controller.Entities.Movies.Movie", "MediaBrowser.Controller.Entities.TV.Series"


def test_metadata_targets_pick_listed_languages_not_yet_applied() -> None:
    rows = [
        ("a", "Purple Noon", "fr", None, None),
        ("b", "Parlement", "fr", "fr", ""),  # already French
        ("c", "Shogun", "ja", None, None),  # not listed
        ("d", "Bref", "FR", "en", "BE"),  # keeps its own country
        ("e", "Unknown", None, None, None),
    ]
    assert audit.metadata_targets(rows, {"fr": "FR"}, set()) == [
        audit.Retitle("d", "Bref", "fr", None),
        audit.Retitle("a", "Purple Noon", "fr", "FR"),
    ]
    # A run that set the language but stopped before the refresh left b pending.
    assert audit.Retitle("b", "Parlement", "fr", "FR") in audit.metadata_targets(rows, {"fr": "FR"}, {"b"})


@pytest.fixture
def jellyfin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, Any]]:
    """A database with one French movie to retitle; returns the Jellyfin API calls."""
    db = tmp_path / "jellyfin.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """create table BaseItems (Id text, Type text, Path text, Name text, Overview text, Size integer,
                 TotalBitrate integer, RunTimeTicks integer, IndexNumber integer, ParentIndexNumber integer,
                 SeriesName text, SeriesId text, ProductionYear integer, IsVirtualItem integer default 0,
                 OriginalLanguage text, PreferredMetadataLanguage text, PreferredMetadataCountryCode text);
               create table MediaStreamInfos (ItemId text, StreamType integer, Language text);"""
        )
        conn.executemany(
            "insert into BaseItems (Id, Type, Name, OriginalLanguage, PreferredMetadataLanguage, IsVirtualItem)"
            " values (?, ?, ?, ?, ?, ?)",
            [
                ("m1", MOVIE, "Purple Noon", "fr", None, 0),
                ("s1", SERIES, "Bref", "fr", "fr", 0),
                ("m2", MOVIE, "Missing", "fr", None, 1),
            ],
        )
    calls: list[tuple[str, str, Any]] = []

    def request(_config: dict[str, Any], path: str, method: str = "GET", body: Any = None) -> Any:
        calls.append((path, method, body))
        if path == "/Users":
            return [
                {"Id": "u0", "Policy": {"IsAdministrator": False}},
                {"Id": "u1", "Policy": {"IsAdministrator": True}},
            ]
        if method == "GET":
            return {
                "Id": "m1",
                "Name": "Purple Noon",
                "Overview": "Tom Ripley",
                "PreferredMetadataLanguage": None,
                "Trickplay": {"src": {"320": {"Width": 320}}},  # Jellyfin 12 rejects it on POST
            }
        return None

    monkeypatch.setattr(audit, "JELLYFIN_DB", str(db))
    monkeypatch.setattr(audit, "METADATA_PENDING", str(tmp_path / "pending.json"))
    monkeypatch.setattr(audit, "jellyfin_request", request)
    return calls


def test_run_changes_nothing_without_apply(jellyfin: list[tuple[str, str, Any]]) -> None:
    assert language.run({"metadata_languages": {"fr": "FR"}}, apply=False) == (1, 0)
    assert jellyfin == []


def test_run_posts_the_whole_item_then_refreshes(jellyfin: list[tuple[str, str, Any]]) -> None:
    assert language.run({"metadata_languages": {"fr": "FR"}}, apply=True) == (1, 0)
    item = {"Id": "m1", "Name": "Purple Noon", "Overview": "Tom Ripley"}
    assert [(path.split("?")[0], method, body) for path, method, body in jellyfin] == [
        ("/Users", "GET", None),
        ("/Items/m1", "GET", None),
        ("/Items/m1", "POST", item | {"PreferredMetadataLanguage": "fr", "PreferredMetadataCountryCode": "FR"}),
        ("/Items/m1/Refresh", "POST", None),
    ]
    assert jellyfin[1][0] == "/Items/m1?userId=u1"
    assert "replaceAllMetadata=true" in jellyfin[3][0]
    assert "replaceAllImages=false" in jellyfin[3][0]


def test_run_without_listed_languages_does_nothing(jellyfin: list[tuple[str, str, Any]]) -> None:
    assert language.run({}, apply=True) == (0, 0)
    assert jellyfin == []


def test_run_resumes_a_title_whose_refresh_failed(
    jellyfin: list[tuple[str, str, Any]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fail(*_args: Any) -> None:
        raise OSError("HTTP Error 500")

    config: Any = {"metadata_languages": {"fr": "FR"}}
    with monkeypatch.context() as patch:
        patch.setattr(language, "retitle", fail)
        assert language.run(config, apply=True) == (1, 1)
    assert audit.load_metadata_pending(str(tmp_path / "pending.json")) == {"m1"}
    # Jellyfin now has the language; the pending record keeps the title a target until its refresh runs.
    with sqlite3.connect(audit.JELLYFIN_DB) as db:
        db.execute("update BaseItems set PreferredMetadataLanguage = 'fr' where Id = 'm1'")
    assert language.run(config, apply=True) == (1, 0)
    assert audit.load_metadata_pending(str(tmp_path / "pending.json")) == set()
    assert language.run(config, apply=True) == (0, 0)


def test_run_needs_an_administrator(jellyfin: list[tuple[str, str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit, "jellyfin_request", lambda *_args: [{"Id": "u0", "Policy": {"IsAdministrator": False}}])
    with pytest.raises(RuntimeError, match="no administrator"):
        language.run({"metadata_languages": {"fr": "FR"}}, apply=True)
