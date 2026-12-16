"""Unit tests for roles/media_tools/files/media_audit.py."""

import argparse
import json
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import load_repo_module

audit = load_repo_module("roles/media_tools/files/media_audit.py", name="media_audit")

SCHEMA = """
create table BaseItems (Id text, Type text, Path text, Name text, Overview text, Size integer,
  TotalBitrate integer, RunTimeTicks integer, IndexNumber integer, ParentIndexNumber integer, SeriesId text, SeriesName text,
  ProductionYear integer, IsVirtualItem integer default 0, OriginalLanguage text);
create table MediaStreamInfos (ItemId text, StreamIndex integer, StreamType integer, Codec text,
  Profile text, Level real, BitDepth integer, IsInterlaced integer default 0, RealFrameRate real,
  AverageFrameRate real, ColorTransfer text, ColorPrimaries text, ColorSpace text, DvProfile integer, DvBlSignalCompatibilityId integer, ElPresentFlag integer,
  RpuPresentFlag integer, BlPresentFlag integer, CodecTag text, Language text,
  IsDefault integer default 0, IsForced integer default 0, IsExternal integer default 0, IsOriginal integer default 0, Title text,
  IsHearingImpaired integer default 0, Path text);
create table BaseItemProviders (ItemId text, ProviderId text, ProviderValue text);
create table BaseItemImageInfos (ItemId text, ImageType integer);
create table Users (Id text, Username text, AudioLanguagePreference text default 'OriginalLanguage',
  PlayDefaultAudioTrack integer default 0, SubtitleMode integer default 0, SubtitleLanguagePreference text,
  RememberAudioSelections integer default 1, RememberSubtitleSelections integer default 1);
create table UserData (ItemId text, UserId text, CustomDataKey text, AudioStreamIndex integer,
  SubtitleStreamIndex integer, LastPlayedDate text);
"""
DV = {"RpuPresentFlag": 1, "BlPresentFlag": 1}
MOVIE, EPISODE = "MediaBrowser.Controller.Entities.Movies.Movie", "MediaBrowser.Controller.Entities.TV.Episode"


def add_item(db: sqlite3.Connection, item_id: str, kind: str = MOVIE, **fields: object) -> None:
    row = {
        "Id": item_id, "Type": kind, "Path": f"/media/{item_id}.mkv", "Name": item_id, "Overview": "x",
        "OriginalLanguage": "en",
    } | fields  # fmt: skip
    db.execute(f"insert into BaseItems ({','.join(row)}) values ({','.join('?' * len(row))})", list(row.values()))
    if kind == MOVIE:
        db.execute("insert into BaseItemProviders values (?, 'Tmdb', ?)", (item_id, item_id))
        db.execute("insert into BaseItemImageInfos values (?, 0)", (item_id,))


def add_stream(
    db: sqlite3.Connection, item_id: str, index: int, stream_type: int, codec: str, **fields: object
) -> None:
    row = {"ItemId": item_id, "StreamIndex": index, "StreamType": stream_type, "Codec": codec} | fields
    db.execute(
        f"insert into MediaStreamInfos ({','.join(row)}) values ({','.join('?' * len(row))})", list(row.values())
    )


@pytest.fixture
def library(tmp_path: Path) -> sqlite3.Connection:
    """A small library with one clean movie and one known defect per check."""
    path = tmp_path / "jellyfin.db"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
        add_item(db, "Clean")
        add_stream(
            db, "Clean", 0, 1, "hevc", RealFrameRate=23.976, AverageFrameRate=23.976, DvProfile=8,
            DvBlSignalCompatibilityId=1, **DV, ColorTransfer="smpte2084", ColorPrimaries="bt2020",
            ColorSpace="bt2020nc",
        )  # fmt: skip
        add_stream(db, "Clean", 4, 0, "truehd", Language="eng", Profile="Dolby TrueHD + Dolby Atmos")
        add_stream(db, "Clean", 1, 0, "eac3", Language="eng", IsDefault=1)
        add_stream(db, "Clean", 2, 0, "ac3", Language="eng", Title="Commentary")
        add_stream(db, "Clean", 3, 2, "subrip", Language="fra", IsDefault=1)  # /T spelling of an allowed language
        add_stream(db, "Clean", 5, 2, "subrip", Language="eng", Title="SDH", IsHearingImpaired=1)
        add_stream(db, "Clean", 6, 2, "subrip", Language="eng", Title="Songs lyrics only SDH")

        add_item(db, "Patched", Name="Dovi")
        add_stream(db, "Patched", 0, 1, "hevc", RealFrameRate=24.0, DvProfile=8, DvBlSignalCompatibilityId=6, **DV)
        add_stream(db, "Patched", 1, 0, "truehd", Language="eng", IsDefault=1)
        add_stream(
            db, "Patched", 2, 2, "PGSSUB", Language="eng", Title="English (SDH)", IsDefault=1, IsHearingImpaired=1
        )
        add_stream(db, "Patched", 3, 2, "subrip", Language="eng", Title="Forced", IsDefault=1, IsForced=1)
        # A second default audio track must not list the subtitles twice.
        add_stream(db, "Patched", 4, 0, "ac3", Language="eng", IsDefault=1)

        for episode, title in ((1, "Pilot"), (1, "Pilot again"), (2, "")):
            item_id = f"Anime{episode}{title}"
            add_item(
                db, item_id, EPISODE, SeriesId="s1", SeriesName="Anime", ParentIndexNumber=1, IndexNumber=episode,
                Name=title,
            )  # fmt: skip
            add_stream(db, item_id, 0, 1, "h264", Profile="High 10", BitDepth=10, RealFrameRate=23.81)
            add_stream(db, item_id, 1, 0, "aac", Language="jpn", IsDefault=1)
            add_stream(db, item_id, 2, 2, "ass", Language="eng")
        # A remake sharing the series name is another series, not a duplicate.
        add_item(db, "Remake", EPISODE, SeriesId="s2", SeriesName="Anime", ParentIndexNumber=1, IndexNumber=2)
        add_stream(db, "Remake", 0, 1, "h264", RealFrameRate=23.976)
        add_stream(db, "Remake", 1, 0, "aac", Language="jpn", IsDefault=1)

        add_item(db, "Dubbed", Path="/media/Dubbed.avi")
        add_stream(
            db, "Dubbed", 0, 1, "mpeg4", Profile="Advanced Simple Profile", RealFrameRate=50.0, AverageFrameRate=25.0
        )
        add_stream(db, "Dubbed", 1, 0, "ac3", Language="fre", IsDefault=1)
        add_stream(db, "Dubbed", 2, 0, "vorbis", Language="jpn")
        add_stream(db, "Dubbed", 3, 2, "PGSSUB", Language="chi", IsForced=1)
        add_stream(db, "Dubbed", 4, 2, "subrip", Language="eng", Title="English [SDH]")
        add_stream(db, "Dubbed", 5, 2, "subrip", Language="fra", IsForced=1)  # /T spelling of the audio language

        add_item(db, "Unprobed", OriginalLanguage=None)
        db.executemany(
            "insert into Users (Username, AudioLanguagePreference, PlayDefaultAudioTrack) values (?, ?, ?)",
            [("Set", "OriginalLanguage", 0), ("Legacy", "eng", 1), ("Blank", "", 0)],
        )
        db.execute(
            "insert into BaseItems (Id, Type, Path, Name, IsVirtualItem) values ('Ghost', ?, '', 'Ghost', 1)", (MOVIE,)
        )
    return audit.connect(str(path))


def findings(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """The SQL sections' lines, run as the report runs them."""
    ctx = audit.Context(conn, argparse.Namespace(subtitle_languages="eng,fre"), cast(Any, {}))
    sql_keys = {key for key, _title, _query in audit.SQL_CHECKS}
    return {check.key: check.run(ctx) for check in audit.CHECKS if check.key in sql_keys}


HDR10_TAGS = {"ColorTransfer": "smpte2084", "ColorPrimaries": "bt2020", "ColorSpace": "bt2020nc"}


def test_dolby_vision_checks_follow_jellyfin_validity(tmp_path: Path) -> None:
    path = tmp_path / "jellyfin.db"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
        cases: dict[str, dict[str, object]] = {
            "P8 HDR10": {"DvProfile": 8, "DvBlSignalCompatibilityId": 1, **HDR10_TAGS},
            "P8 HDR10 upper case": {
                "DvProfile": 8, "DvBlSignalCompatibilityId": 1, "ColorTransfer": "SMPTE2084",
                "ColorPrimaries": "BT2020", "ColorSpace": "BT2020NC",
            },
            "P8 SDR untagged": {"DvProfile": 8, "DvBlSignalCompatibilityId": 2},
            "P10 no base compat": {"DvProfile": 10, "DvBlSignalCompatibilityId": 0},
            "P8 HDR10 bt709": {
                "DvProfile": 8, "DvBlSignalCompatibilityId": 1, **HDR10_TAGS, "ColorPrimaries": "bt709",
            },
            "P8 HLG tagged PQ": {"DvProfile": 8, "DvBlSignalCompatibilityId": 4, **HDR10_TAGS},
            "P10 compat 6": {"DvProfile": 10, "DvBlSignalCompatibilityId": 6, **HDR10_TAGS},
            "P7": {"DvProfile": 7, "DvBlSignalCompatibilityId": 6, **HDR10_TAGS},
            # Not Dolby Vision to Jellyfin: these play as their base layer.
            "P8 compat 3": {"DvProfile": 8, "DvBlSignalCompatibilityId": 3, **HDR10_TAGS},
            "P8 no RPU": {"DvProfile": 8, "DvBlSignalCompatibilityId": 6, **HDR10_TAGS, "RpuPresentFlag": 0},
            "P7 no base layer": {"DvProfile": 7, "DvBlSignalCompatibilityId": 6, **HDR10_TAGS, "BlPresentFlag": 0},
            # A Dolby Vision codec tag makes it one whatever the record says.
            "P8 compat 3 dvh1": {"DvProfile": 8, "DvBlSignalCompatibilityId": 3, **HDR10_TAGS, "CodecTag": "dvh1"},
        }  # fmt: skip
        for name, fields in cases.items():
            add_item(db, name)
            add_stream(db, name, 0, 1, "hevc", **(DV | fields))
            add_stream(db, name, 1, 0, "truehd", Language="eng", IsDefault=1)
    result = findings(audit.connect(str(path)))
    assert result["dv_invalid"] == [
        "P10 compat 6 -- P10 compat 6: compat id smpte2084/bt2020/bt2020nc",
        "P8 HDR10 bt709 -- P8 compat 1: colour tags smpte2084/bt709/bt2020nc",
        "P8 HLG tagged PQ -- P8 compat 4: colour tags smpte2084/bt2020/bt2020nc",
        "P8 compat 3 dvh1 -- P8 compat 3: compat id smpte2084/bt2020/bt2020nc",
    ]
    assert result["dv_el"] == ["P7 -- P7"]
    assert result["truehd_at_risk"] == [
        "P10 compat 6 -- hevc P10, truehd",
        "P7 -- hevc P7, truehd",
        "P8 HDR10 bt709 -- hevc P8, truehd",
        "P8 HLG tagged PQ -- hevc P8, truehd",
        "P8 compat 3 dvh1 -- hevc P8, truehd",
    ]


def test_dv_expected_transfer_matches_the_sql_case(tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path / "t.db")
    db.execute("create table v (DvProfile integer, DvBlSignalCompatibilityId integer)")
    combos = [(profile, compat) for profile in (5, 7, 8, 10) for compat in (None, 0, 1, 2, 4, 6)]
    db.executemany("insert into v values (?, ?)", combos)
    rows = db.execute(f"select DvProfile, DvBlSignalCompatibilityId, {audit.DV_EXPECTED_TRANSFER} from v").fetchall()
    assert rows == [(p, c, audit.dv_expected_transfer(p, c)) for p, c in combos]


def test_connect_opens_the_database_read_only(library: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        library.execute("delete from BaseItems")


def test_sql_checks_report_each_seeded_defect(library: sqlite3.Connection) -> None:
    result = findings(library)
    assert result["dv_invalid"] == ["Dovi -- P8 compat 6: compat id ?/?/?"]
    assert result["truehd_at_risk"] == ["Dovi -- hevc P8, truehd"]
    assert result["frame_rate_mismatch"] == ["Dubbed: header 50.000, average 25.000 x1"]
    assert result["video_codec"] == ["mpeg4 Advanced Simple Profile: 1 -- e.g. Dubbed"]
    assert result["hi10p"] == ["Anime: 3"]
    assert result["odd_fps"] == ["Anime: 23.810 fps x3"]
    assert result["audio_codec"] == ["vorbis: 1 items -- e.g. Dubbed"]
    assert result["foreign_subs"] == ["Dubbed: chi forced x1"]
    assert result["same_language_forced_subs"] == ["Dovi: eng x1", "Dubbed: fra x1"]
    assert result["same_language_default_subs"] == ['Dovi -- eng PGSSUB "English (SDH)"']
    assert result["ass_subs"] == ["Anime: 3"]
    assert result["container"] == ["Dubbed: avi x1"]
    assert result["hi_unflagged_embedded"] == ['Dubbed: eng "English [SDH]" x1']
    assert result["never_probed"] == ["Unprobed -- /media/Unprobed.mkv"]
    assert result["no_original_language"] == ["Unprobed"]
    assert result["audio_preference"] == ["Blank: any language", "Legacy: eng, play default track"]
    assert audit.playback_settings(library) == [
        "Blank: subtitles Default in any language; audio any language, play default track off;"
        " remember audio choice on, subtitle choice on",
        "Legacy: subtitles Default in any language; audio eng, play default track on;"
        " remember audio choice on, subtitle choice on",
        "Set: subtitles Default in any language; audio OriginalLanguage, play default track off;"
        " remember audio choice on, subtitle choice on",
    ]
    assert result["untitled_episodes"] == ["Anime: 1"]
    assert result["duplicate_episodes"] == ["Anime S1E1 x2"]


def test_metadata_language_flags_disagreements_with_the_arrs() -> None:
    arr = {
        "/m/a.mkv": "English",
        "/tv/B/": "Japanese",
        "/tv/C/": "Cantonese",
        "/m/d.mkv": "Klingon",
        "/m/e.mkv": "French",
    }
    titles = [
        ("A", "/m/a.mkv", "en"),
        ("B", "/tv/B/", "en"),
        ("C", "/tv/C/", "cn"),
        ("D", "/m/d.mkv", "tlh"),
        ("E", "/m/e.mkv", "xx"),
        ("F", "/m/f.mkv", "fr"),
        ("G", "/m/e.mkv", None),
    ]
    assert audit.metadata_language_findings(titles, arr.get) == [
        "B: Jellyfin en, Sonarr/Radarr Japanese",
        "E: Jellyfin xx (unmapped), Sonarr/Radarr French",
    ]


def test_sql_checks_ignore_the_clean_item(library: sqlite3.Connection) -> None:
    for key, lines in findings(library).items():
        assert not [line for line in lines if "Clean" in line], key


def test_original_language_flags_dubs_and_missing_originals(library: sqlite3.Connection) -> None:
    originals = {"/media/Clean.mkv": "English", "/media/Dubbed.avi": "Japanese", "/media/Patched.mkv": "Klingon"}
    result = audit.original_language_findings(audit.audio_tracks(library), originals.get)
    assert result == {
        "dubbed_default": ["Dubbed: default fre, original jpn x1"],
        "no_original_audio": [],
        "untagged_audio": [],
        "unmapped_language": ["Klingon x1 (add to LANGUAGE_CODES)"],
    }


def test_original_language_skips_commentary_untagged_and_multilingual() -> None:
    items = {
        "/commentary": ("A", "A", [("eng", True, "Commentary"), ("fre", False, "")]),
        "/untagged": ("B", "B", [("und", True, "")]),
        "/mul": ("C", "C", [("mul", True, ""), ("spa", False, "")]),
    }
    result = audit.original_language_findings(items, lambda _path: "English")
    assert result["no_original_audio"] == ["A: has fre, original eng x1"]
    assert result["untagged_audio"] == ["B: original eng x1"]
    assert result["dubbed_default"] == []


def test_tracking_compares_jellyfin_with_sonarr_and_radarr() -> None:
    arr = audit.ArrLibrary(
        movies=[{"title": "A", "movieFile": {"path": "/media/Movies/A/a.mkv"}, "originalLanguage": {"name": "French"}}],
        series=[{"path": "/media/TV/Show", "originalLanguage": {"name": "Korean"}}],
        episode_files=["/media/TV/Show/S01/e1.mkv", "/media/TV/Show/S01/e2.mkv"],
    )
    assert arr.original_language("/media/TV/Show/S01/e9.mkv") == "Korean"
    assert arr.original_language("/media/TV/Shower/e1.mkv") is None
    result = audit.tracking_findings(
        {"/media/Movies/A/a.mkv": "A", "/media/TV/Show/S01/e1.mkv": "Show", "/media/TV/Show/x.mkv": "Show"}, arr
    )
    assert result == {"untracked": ["Show: 1"], "unscanned": ["/media/TV/Show/S01: 1"]}


def test_movie_runtime_flags_only_much_shorter_files() -> None:
    def movie(title: str, runtime: int | None, file_runtime: str | None) -> dict[str, Any]:
        info = {"runTime": file_runtime} if file_runtime else {}
        return {
            "title": title,
            "runtime": runtime,
            "movieFile": {"path": f"/media/Movies/{title}.mkv", "mediaInfo": info},
        }

    arr = audit.ArrLibrary(
        movies=[
            movie("Sample", 120, "0:01:02"), movie("Theatrical", 120, "1:53:00"), movie("Extended", 120, "2:51:00"),
            movie("No runtime", None, "0:10:00"), movie("Unprobed", 120, None), {"title": "Missing", "runtime": 90},
        ],
        series=[], episode_files=[],
    )  # fmt: skip
    assert audit.movie_runtime_findings(arr.movie_runtimes) == ["Sample: runs 1 min, Radarr says 120 min (0.01x)"]


@pytest.mark.parametrize(
    ("name", "head", "expected"),
    [
        ("a.mkv", b"\x1a\x45\xdf\xa3" + bytes(185), None),
        ("a.mp4", b"\0\0\0\x20ftypisom" + bytes(177), None),
        ("a.mkv", b"\0\0\0\x20ftypisom" + bytes(177), "MP4 named .mkv"),
        ("a.mp4", (b"\x47" + bytes(187)) * 2, "MPEG-TS named .mp4"),
        ("a.mp4", b"", "empty file"),
        ("a.avi", b"RIFF" + bytes(185), None),
    ],
)
def test_container_mismatch(name: str, head: bytes, expected: str | None) -> None:
    assert audit.container_mismatch(name, head) == expected


def test_orphan_trickplay_lists_folders_with_stale_previews(tmp_path: Path) -> None:
    movie = tmp_path / "Movies" / "Film"
    movie.mkdir(parents=True)
    (movie / "Film [2160p].mkv").touch()
    (movie / "Film [2160p].trickplay" / "320").mkdir(parents=True)
    (movie / "Film [1080p].trickplay").mkdir()
    (movie / "Film [720p].trickplay").mkdir()
    assert audit.orphan_trickplay(str(tmp_path)) == [
        "Movies/Film/Film [1080p].trickplay",
        "Movies/Film/Film [720p].trickplay",
    ]


def entry(signature: list[int], mode: str, *errors: str) -> dict[str, Any]:
    return {"signature": signature, "mode": mode, "errors": list(errors), "checked": "2026-12-16"}


def test_decode_queue_puts_unchecked_files_first_and_skips_current_ones() -> None:
    cache = {
        "/b.mkv": entry([1, 1], "tail"), "/c.mkv": entry([9, 9], "full"), "/d.mkv": entry([4, 4], "full"),
        "/e.mkv": {"signature": [6, 6], "errors": [], "checked": "2024-01-01"},  # written before modes existed
    }  # fmt: skip
    signatures = {"/a.mkv": [5, 5], "/b.mkv": [1, 1], "/c.mkv": [2, 2], "/d.mkv": [4, 4], "/e.mkv": [6, 6]}
    signatures["/new.mkv"] = [7, 8]  # the most recent mtime
    paths = ["/d.mkv", "/c.mkv", "/b.mkv", "/a.mkv", "/e.mkv", "/new.mkv"]
    assert audit.decode_queue(paths, cache, signatures.__getitem__, "tail") == ["/new.mkv", "/a.mkv", "/c.mkv"]
    # A tail result does not answer for a full decode; a full one answers for both.
    assert audit.decode_queue(paths, cache, signatures.__getitem__, "full") == [
        "/new.mkv", "/a.mkv", "/c.mkv", "/b.mkv",
    ]  # fmt: skip


def test_decode_cache_round_trip_and_findings(tmp_path: Path) -> None:
    path = str(tmp_path / "decode.json")
    assert audit.load_decode_cache(path) == {}
    audit.save_json_atomic(path, {
        "/a.mkv": entry([1, 1], "tail", "moov atom not found"),
        "/b.mkv": entry([1, 1], "full"),
        "/changed.mkv": entry([0, 0], "full", "stale error"),
        "/removed.mkv": entry([1, 1], "full", "gone from the library"),
    })  # fmt: skip
    cache = audit.load_decode_cache(path)
    paths = ["/a.mkv", "/b.mkv", "/changed.mkv", "/new.mkv"]
    assert audit.decode_findings(paths, cache, lambda _path: [1, 1]) == (
        "2 of 4 files checked, 1 fully decoded",
        ["/a.mkv -- tail: moov atom not found"],
    )
    assert [p.name for p in tmp_path.iterdir()] == ["decode.json"]


def fake_podman(
    monkeypatch: pytest.MonkeyPatch, returncode: int, stderr: str = "", restarts: bool = False
) -> list[list[str]]:
    """Fake podman: inspect answers a start time (a new one after each decode when restarts), exec ffmpeg's result."""
    commands: list[list[str]] = []

    def run(command: list[str], **_kwargs: Any) -> Any:
        commands.append(command)
        if command[1] == "inspect":
            decodes = sum(c[1] == "exec" for c in commands)
            return subprocess.CompletedProcess(command, 0, f"start{decodes if restarts else 0}\n", "")
        return subprocess.CompletedProcess(command, returncode, "", stderr)

    monkeypatch.setattr(audit.subprocess, "run", run)
    return commands


def test_decode_errors_runs_a_bounded_decode_in_the_container(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = fake_podman(monkeypatch, 0)
    assert audit.decode_errors("/media/a.mkv", "tail", 300) == []
    decode = next(c for c in commands if c[1] == "exec")
    assert decode[:7] == ["podman", "exec", "jellyfin", "timeout", "-k", "10", "300"]
    assert decode[decode.index("-abort_on") + 1] == "empty_output_stream"
    assert "0:V:0" in decode


def test_decode_errors_keeps_podman_failures_out_of_the_results(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_podman(monkeypatch, 1, "[h264] error while decoding MB 3 4\n")
    assert audit.decode_errors("/media/a.mkv", "tail", 300) == ["[h264] error while decoding MB 3 4"]
    fake_podman(monkeypatch, 234, "[aost#0:1/ac3] Empty output stream\n")
    assert audit.decode_errors("/media/a.mkv", "tail", 300) == ["[aost#0:1/ac3] Empty output stream"]
    fake_podman(monkeypatch, 125, "Error: no container with name or ID jellyfin\n")
    with pytest.raises(audit.DecodeUnavailable, match="podman exec exited 125"):
        audit.decode_errors("/media/a.mkv", "tail", 300)
    # A restart kills the decode: that is not the file's error.
    fake_podman(monkeypatch, 137, restarts=True)
    with pytest.raises(audit.DecodeUnavailable, match="restarted"):
        audit.decode_errors("/media/a.mkv", "tail", 300)


def test_decode_errors_reports_a_hung_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_podman(monkeypatch, 124)
    with pytest.raises(audit.DecodeTimeout, match="tail decode still running after 300 s"):
        audit.decode_errors("/media/a.mkv", "tail", 300)


def test_run_decode_check_caches_nothing_when_podman_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(_path: str, _mode: str, _limit: float) -> list[str]:
        raise audit.DecodeUnavailable("podman exec exited 125")

    monkeypatch.setattr(audit, "file_signature", lambda _path: [1, 1])
    monkeypatch.setattr(audit, "decode_errors", unavailable)
    cache = tmp_path / "decode.json"
    with pytest.raises(audit.DecodeUnavailable):
        audit.run_decode_check(["/a.mkv"], str(cache), float("inf"), "2026-12-16", "tail")
    assert not cache.exists()


def test_run_decode_check_caches_only_the_files_own_timeouts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    limits: list[float] = []

    def hang(_path: str, mode: str, limit: float) -> list[str]:
        limits.append(limit)
        raise audit.DecodeTimeout(f"{mode} decode still running after {limit:.0f} s")

    monkeypatch.setattr(audit, "file_signature", lambda _path: [1, 1])
    monkeypatch.setattr(audit, "decode_errors", hang)
    cache = tmp_path / "decode.json"
    assert audit.run_decode_check(["/a.mkv", "/b.mkv"], str(cache), float("inf"), "2026-12-16", "tail") == 2
    assert audit.load_decode_cache(str(cache))["/a.mkv"]["errors"] == ["tail decode still running after 300 s"]
    # With 60 s left the limit is the deadline's: the timeout says nothing about the file.
    cache.unlink()
    monkeypatch.setattr(audit.time, "monotonic", lambda: 0.0)
    assert audit.run_decode_check(["/a.mkv", "/b.mkv"], str(cache), 60.0, "2026-12-16", "tail") == 0
    assert limits[-1] == 60.0
    assert not cache.exists()


def test_run_decode_check_runs_one_at_a_time(tmp_path: Path) -> None:
    cache = str(tmp_path / "decode.json")
    with audit.decode_lock(cache), pytest.raises(RuntimeError, match="another decode check is running"):
        audit.run_decode_check([], cache, float("inf"), "2026-12-16", "tail")


def test_session_findings_report_transcode_reasons() -> None:
    sessions = [
        {"Client": "Web", "DeviceName": "Firefox", "NowPlayingItem": {"Name": "Idle"}},
        {
            "Client": "Wholphin",
            "DeviceName": "Shield",
            "NowPlayingItem": {"SeriesName": "Show", "Name": "Pilot"},
            "TranscodingInfo": {
                "TranscodeReasons": ["VideoRangeTypeNotSupported", "AudioCodecNotSupported"],
                "IsVideoDirect": False,
                "VideoCodec": "hevc",
                "IsAudioDirect": False,
                "AudioCodec": "aac",
            },
        },
    ]
    assert audit.session_findings(sessions) == [
        "Wholphin on Shield: Show - Pilot -- VideoRangeTypeNotSupported, AudioCodecNotSupported (video hevc, audio aac)"
    ]


@pytest.mark.parametrize("duration", [41708333, None])
def test_video_default_duration_reads_the_first_video_track(duration: int | None) -> None:
    video = {"type": "video", "properties": {"default_duration": duration} if duration else {}}
    info = {"tracks": [{"type": "audio", "properties": {"default_duration": 21333333}}, video]}
    assert audit.video_default_duration(info) == duration


def test_mean_fps_reads_the_first_csv_field_and_negative_pts() -> None:
    lines = ["-0.083417", "N/A", "-0.041708,side_data", "0.000000", "", "0.041708,"]
    assert audit.mean_fps(lines) == pytest.approx(24000 / 1001, rel=1e-4)
    assert audit.mean_fps(["1.0"]) == 0.0
    assert audit.mean_fps(["1.0", "1.0"]) == 0.0


@pytest.mark.parametrize(
    ("measured", "expected"),
    [(23.977, (24000, 1001)), (25.05, (25, 1)), (29.97, (30000, 1001)), (27.0, None), (0.0, None)],
)
def test_nearest_standard_fps_refuses_rates_far_from_standard(
    measured: float, expected: tuple[int, int] | None
) -> None:
    assert audit.nearest_standard_fps(measured) == expected


def test_video_default_duration_without_video() -> None:
    assert audit.video_default_duration({"tracks": []}) is None


def journal_line(event: dict[str, str] | None) -> str:
    return json.dumps({"MESSAGE": json.dumps(event) if event else None})


def test_journal_findings_summarise_transcodes_and_clients() -> None:
    hls = (
        '-i file:"/media/Movies/A/a.mkv" -codec:v:0 copy -bsf:v hevc_metadata,remove_dovi -codec:a:0 libfdk_aac -f hls '
    )
    lines = [
        journal_line(None),
        json.dumps({"MESSAGE": "plain text"}),
        journal_line({"@t": "2026-12-15T10:00:00", "Arguments": hls}),
        journal_line({"@t": "2026-12-16T10:00:00", "Arguments": hls}),
        journal_line({"@t": "2026-12-16T10:00:00", "Arguments": "-f mp4 thumbnail"}),
        journal_line({"@m": "Playback stopped reported by app Wholphin", "0": "Wholphin"}),
    ]
    assert audit.journal_findings(lines) == {
        "transcodes": ["2026-12-15 x2   remux (Dolby Vision stripped), audio libfdk_aac a.mkv"],
        "clients": ["Wholphin: 1"],
    }


def test_describe_transcode_flags_tonemap_and_burn_in() -> None:
    args = '-i file:"/m/b.mkv" -codec:v:0 hevc_qsv -vf "tonemap_vaapi,subtitles=x" -codec:a:0 copy -f hls '
    assert audit.describe_transcode(args) == ("b.mkv", "video hevc_qsv + SDR tonemap + subtitle burn-in, audio copy")


def test_non_utf8_subtitles_flags_legacy_encodings_only(tmp_path: Path) -> None:
    show = tmp_path / "TV" / "Show"
    (show / "e1.trickplay").mkdir(parents=True)
    (show / "e1.fr.srt").write_bytes("1\r\n00:00:01,000 --> 00:00:02,000\r\nGarçon\r\n".encode("cp1252"))
    (show / "e1.en.srt").write_bytes("﻿plain".encode())
    (show / "e1.ja.ass").write_text("日本語", encoding="utf-8")
    (show / "._e1.fr.srt").write_bytes(b"\x00\x05\x16\x07\xff")
    (show / "e1.trickplay" / "x.srt").write_bytes(b"\xff")
    (show / "e10.fr.srt").write_bytes(b"\xff")  # another episode, not in the library
    (show / "e1.de.srt").write_bytes("Grüße".encode("utf-16-le"))  # UTF-16 without a BOM
    torrents = tmp_path / "Torrents" / "Show"
    torrents.mkdir(parents=True)
    (torrents / "e1.fr.srt").write_bytes(b"\xff")  # a download, not the library's
    videos = [str(show / "e1.mkv"), str(tmp_path / "Gone" / "e1.mkv")]
    assert audit.non_utf8_subtitles(str(tmp_path), videos) == [
        ("TV/Show/e1.de.srt", videos[0]),
        ("TV/Show/e1.fr.srt", videos[0]),
    ]


def test_sidecar_subtitles_match_the_longest_stem(tmp_path: Path) -> None:
    for name in ("Film.en.srt", "film.extended.EN.srt", "Filmography.en.srt", "Show.a.en.srt"):
        (tmp_path / name).touch()
    # Show.m2ts is as long a name as Show.a.ts, but its stem is shorter.
    videos = [str(tmp_path / n) for n in ("Film.mkv", "Film.Extended.mkv", "Show.m2ts", "Show.a.ts")]
    assert [(Path(s).name, Path(v).name) for s, v in audit.sidecar_subtitles(videos)] == [
        ("Film.en.srt", "Film.mkv"),
        ("Show.a.en.srt", "Show.a.ts"),
        ("film.extended.EN.srt", "Film.Extended.mkv"),
    ]


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("SDH", True),
        ("English (SDH)", True),
        ("Français (malentendants)", True),
        ("English CC", True),
        ("English", False),
        ("Songs lyrics only sdh", False),
        ("Forced SDH", False),
        ("Chinese", False),
        (None, False),
    ],
)
def test_is_hi_track_title(title: str | None, expected: bool) -> None:
    assert audit.is_hi_track_title(title) is expected


def srt(cues: list[str]) -> str:
    return "".join(f"{n}\r\n00:00:{n:02d},000 --> 00:00:{n:02d},500\r\n{cue}\r\n\r\n" for n, cue in enumerate(cues, 1))


def test_subtitle_cues_reads_srt_vtt_and_ass() -> None:
    assert audit.subtitle_cues(srt(["<i>[Door slams]</i>", "Hi."]), ".srt") == ["[Door slams]", "Hi."]
    vtt = "WEBVTT\n\nintro\n00:01.000 --> 00:02.000\n(Laughs)\n\n00:03.000 --> 00:04.000\nYes\n"
    assert audit.subtitle_cues(vtt, ".vtt") == ["(Laughs)", "Yes"]
    ass = "[Events]\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{\\an8}JEFF: Hey,\\Nyou\n"
    assert audit.subtitle_cues(ass, ".ass") == ["JEFF: Hey,\nyou"]


def test_reads_as_hi_needs_enough_marked_cues() -> None:
    marked = ["[Gunfire]", "(Man) Another bag here.", "JEFF: Neil.", "- MAN 2: It's Fat Neil."] * 4
    assert audit.reads_as_hi(marked + ["Line."] * 100)
    # A normal translation with a few descriptions, or lyrics only, stays normal.
    assert not audit.reads_as_hi(["(rires)"] * 13 + ["Ligne."] * 100)
    assert not audit.reads_as_hi(["(♪)", "♪ la la la ♪", "Okay: fine."] * 20)
    assert not audit.reads_as_hi(marked + ["Line."] * 1000)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("a.en.hi.srt", True),
        ("a.eng.sdh.srt", True),
        ("a.en.cc.vtt", True),
        ("a.en.srt", False),
        ("Hi.Score.en.srt", False),
    ],
)
def test_named_hi(name: str, expected: bool) -> None:
    assert audit.named_hi(name) is expected


def test_unflagged_hi_subtitles_skips_named_and_normal_files(tmp_path: Path) -> None:
    show = tmp_path / "TV" / "Show"
    show.mkdir(parents=True)
    hi_text = srt(["[Door slams]"] * 20 + ["Hello."] * 80)
    (show / "e1.en.srt").write_text("\ufeff" + hi_text, encoding="utf-8")
    (show / "e1.en.sdh.srt").write_text(hi_text, encoding="utf-8")
    (show / "e1.fr.srt").write_text(srt(["Bonjour."] * 100), encoding="utf-8")
    assert audit.unflagged_hi_subtitles(str(tmp_path), [str(show / "e1.mkv")]) == [("TV/Show/e1.en.srt", 20, 100)]


def test_cue_times_reads_srt_vtt_and_ass() -> None:
    assert audit.cue_times("1\r\n01:02:03,500 --> 01:02:04,250\r\nHi\r\n", ".srt") == [(3723.5, 3724.25)]
    assert audit.cue_times("WEBVTT\n\n00:01.000 --> 00:02.500\nYes\n", ".vtt") == [(1.0, 2.5)]
    ass = "[Events]\nDialogue: 0,0:00:01.50,0:00:02.00,Default,,0,0,0,,Hey\n"
    assert audit.cue_times(ass, ".ass") == [(1.5, 2.0)]


def test_timing_problem_flags_wrong_cut_or_frame_rate() -> None:
    assert audit.timing_problem([(10, 2500)], 2600) is None
    assert audit.timing_problem([(10, 2700)], 2600) == "last cue at 45.0 min, video 43.3 min"
    assert audit.timing_problem([(10, 1300)], 2600) == "cues stop at 50% of the video"
    assert audit.timing_problem([], 2600) == "no timed cues"


def test_subtitle_timing_matches_sidecars_to_their_video(tmp_path: Path) -> None:
    show = tmp_path / "TV" / "Show"
    show.mkdir(parents=True)
    late = "1\n00:50:00,000 --> 00:50:02,000\nLate\n"
    (show / "e1.en.srt").write_text(late)
    (show / "e1.en.forced.srt").write_text(late)
    (show / "e2.fr.srt").write_text("1\n00:40:00,000 --> 00:40:02,000\nOk\n")
    (show / "orphan.en.srt").write_text(late)
    (show / "e1.de.foreign.srt").write_text(late)  # covers only some lines, like a forced one
    (show / "e1.it.srt").write_bytes(late.encode("utf-16-le"))  # no BOM: read as UTF-16, not mojibake
    runtimes = {str(show / "e1.mkv"): 2400.0, str(show / "e2.mkv"): 2600.0}
    assert audit.subtitle_timing(str(tmp_path), runtimes) == [
        ("TV/Show/e1.en.srt", "last cue at 50.0 min, video 40.0 min"),
        ("TV/Show/e1.it.srt", "last cue at 50.0 min, video 40.0 min"),
    ]


def sub(code2: str, hi: bool = False, forced: bool = False, path: str | None = None) -> dict[str, Any]:
    return {"code2": code2, "hi": hi, "forced": forced, "path": path}


def test_hi_only_languages() -> None:
    subtitles = [sub("en", hi=True), sub("fr", hi=True), sub("fr"), sub("de", hi=True), sub("en", forced=True)]
    assert audit.hi_only_languages(subtitles, ["en", "fr", "it"], set()) == ["en"]
    stripped = [sub("en", path="/m/a.en.srt"), sub("fr", path="/m/a.fr.srt"), sub("fr", hi=True)]
    assert audit.hi_only_languages(stripped, ["en", "fr"], {"/m/a.en.srt", "/m/a.fr.srt"}) == ["en", "fr"]


def history(path: str, code2: str, action: int = 1, hi: bool = False) -> dict[str, Any]:
    return {"subtitles_path": path, "action": action, "language": {"code2": code2, "hi": hi}}


def test_stripped_hi_paths_reads_the_latest_content_row() -> None:
    rows = [  # newest first
        history("/m/a.en.srt", "en", action=5),  # a sync keeps the downloaded content
        history("/m/a.en.srt", "en", hi=True),
        history("/m/b.en.srt", "en"),  # replaced by a normal download
        history("/m/b.en.srt", "en", hi=True),
        history("/m/c.fr.srt", "fr", action=3, hi=True),
    ]
    assert audit.stripped_hi_paths(rows) == {"/m/a.en.srt", "/m/c.fr.srt"}


def test_check_keys_are_unique() -> None:
    keys = [check.key for check in audit.CHECKS]
    assert len(keys) == len(set(keys))
    assert set(keys) >= audit.INFORMATIONAL


def test_select_checks_honours_only_skip_and_opt_in() -> None:
    every = [check.key for check in audit.select_checks([], [], measure_fps=False)]
    assert "fps_measured" not in every
    assert "dv_invalid" in every
    assert "fps_measured" in [check.key for check in audit.select_checks([], [], measure_fps=True)]
    only = audit.select_checks(["fps_measured", "dv_invalid"], [], measure_fps=False)
    assert [check.key for check in only] == ["dv_invalid", "fps_measured"]
    assert "dv_invalid" not in [check.key for check in audit.select_checks([], ["dv_invalid"], measure_fps=False)]
    with pytest.raises(ValueError, match="unknown checks nope"):
        audit.select_checks(["nope"], [], measure_fps=False)


def report_args(**overrides: Any) -> argparse.Namespace:
    return argparse.Namespace(**({"all": False, "limit": 15, "since": "1 day ago"} | overrides))


def test_run_report_isolates_failures_and_hides_clean_sections(capsys: pytest.CaptureFixture[str]) -> None:
    def broken(_ctx: Any) -> list[str]:
        raise ConnectionError("sonarr down")

    checks = [
        audit.Check("found", "Has findings", lambda _ctx: ["a", "b"]),
        audit.Check("clean", "Nothing", lambda _ctx: []),
        audit.Check("broken", "Raises", broken),
        audit.Check("hi10p", "Informational", lambda _ctx: ["Anime: 3"]),
    ]
    ctx = audit.Context(sqlite3.connect(":memory:"), report_args(), {})
    counts = audit.run_report(ctx, checks, {})
    out = capsys.readouterr().out
    assert "== found: Has findings (2)\n   a\n   b" in out
    assert "== clean" not in out
    assert "== broken: Raises\n   FAILED: ConnectionError: sonarr down" in out
    assert audit.summary(counts) == "1 checks with findings, 1 clean, 1 failed, 1 informational"
    audit.run_report(audit.Context(sqlite3.connect(":memory:"), report_args(all=True), {}), checks, {})
    assert "== clean: Nothing (0)" in capsys.readouterr().out


def test_context_shares_a_failure_without_retrying() -> None:
    calls = []

    def fetch() -> None:
        calls.append(1)
        raise TimeoutError("arr timed out")

    ctx = audit.Context(sqlite3.connect(":memory:"), report_args(), {})
    for _ in range(3):
        with pytest.raises(TimeoutError):
            ctx.shared("arr", fetch)
    assert calls == [1]


def test_accepted_findings_are_hidden_and_counted(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "accepted.json"
    path.write_text(json.dumps({"hi10p": ["^Anime:"], "no_original_audio": ["Shogun", "Flow"]}))
    accepted = audit.load_accepted(str(path), ["hi10p", "no_original_audio", "dv_invalid"])
    checks = [
        audit.Check("no_original_audio", "No original", lambda _ctx: ["Shogun: has eng", "Other: has fre"]),
        audit.Check("hi10p", "Hi10P", lambda _ctx: ["Anime: 3"]),
    ]
    counts = audit.run_report(audit.Context(sqlite3.connect(":memory:"), report_args(), {}), checks, accepted)
    out = capsys.readouterr().out
    assert "== no_original_audio: No original (1, 1 accepted)\n   Other: has fre\n" in out
    assert "Shogun" not in out
    assert "hi10p" not in out
    assert audit.summary(counts) == "1 checks with findings, 1 clean, 0 failed; 2 accepted findings hidden"


@pytest.mark.parametrize(
    ("content", "error"),
    [
        ('{"nope": ["x"]}', "unknown checks nope"),
        ('{"hi10p": "x"}', "expected"),
        ('["x"]', "expected"),
        ('{"hi10p": ["("]}', "bad pattern"),
    ],
)
def test_load_accepted_fails_closed(tmp_path: Path, content: str, error: str) -> None:
    path = tmp_path / "accepted.json"
    path.write_text(content)
    with pytest.raises(ValueError, match=error):
        audit.load_accepted(str(path), ["hi10p"])
    assert audit.load_accepted(str(tmp_path / "missing.json"), ["hi10p"]) == {}


def stream(kind: str, language: str, *flags: str) -> Any:
    return audit.Stream(
        {"audio": 0, "sub": 2}[kind], language, "default" in flags, "forced" in flags, "external" in flags,
        "original" in flags,
    )  # fmt: skip


def test_jellyfin_audio_prefers_the_original_language() -> None:
    dub, original = stream("audio", "fre", "default"), stream("audio", "jpn")
    assert audit.jellyfin_audio([dub, original], "jpn") is original
    # Without the original language, the default track wins.
    assert audit.jellyfin_audio([original, dub], "kor") is dub
    # A track flagged original wins when it is in the original language, or the item has none.
    flagged = stream("audio", "eng", "original")
    assert audit.jellyfin_audio([dub, flagged], None) is flagged
    assert audit.jellyfin_audio([dub, flagged], "jpn") is dub
    assert audit.jellyfin_audio([], "eng") is None


def test_jellyfin_audio_follows_the_user_audio_settings() -> None:
    dub, original = stream("audio", "fre", "default"), stream("audio", "jpn", "original")
    # Play default track: the default track wins even over the original language.
    assert audit.jellyfin_audio([original, dub], "jpn", play_default=True) is dub
    assert audit.jellyfin_audio([original, stream("audio", "fre")], "jpn", play_default=True) is original
    # A language preference ranks that language first; none ranks by flags alone.
    assert audit.jellyfin_audio([dub, original], "jpn", "jpn") is original
    assert audit.jellyfin_audio([original, dub], "jpn", "") is dub


@pytest.mark.parametrize(
    ("code", "expected"),
    [("fr", "fre"), ("cy", "wel"), ("nb", "nob"), ("EN", "eng"), ("eng", "eng"), ("fra", "fre"), ("cn", "cn"),
     ("", None), (None, None)],
)  # fmt: skip
def test_jellyfin_language_resolves_like_normalize_language(code: str | None, expected: str | None) -> None:
    assert audit.jellyfin_language(code) == expected


def test_an_unknown_original_language_matches_no_track_instead_of_none() -> None:
    # TMDB's "cn" names no language Jellyfin knows: the default flag decides,
    # not a Chinese track, and not a flagged original in another language.
    dub, chinese = stream("audio", "eng", "default"), stream("audio", "chi")
    assert audit.jellyfin_audio([chinese, dub], audit.jellyfin_language("cn")) is dub
    welsh, french_dub = stream("audio", "wel"), stream("audio", "fre", "default")
    assert audit.jellyfin_audio([french_dub, welsh], audit.jellyfin_language("cy")) is welsh


def test_policy_items_inherit_only_a_missing_original_language(tmp_path: Path) -> None:
    path = tmp_path / "jellyfin.db"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
        db.execute("insert into BaseItems (Id, Type, Name, OriginalLanguage) values ('s', 'Series', 'Show', 'cy')")
        for item_id, language in (("e1", None), ("e2", ""), ("e3", "fr")):
            add_item(db, item_id, EPISODE, SeriesId="s", SeriesName="Show", OriginalLanguage=language)
            add_stream(db, item_id, 0, 0, "aac", Language="wel")
    items = {item.path: item.original_language for item in audit.policy_items(audit.connect(str(path)))}
    assert items == {"/media/e1.mkv": "wel", "/media/e2.mkv": None, "/media/e3.mkv": "fre"}


DEFAULT, ALWAYS, ONLY_FORCED, NONE, SMART = range(5)


def test_jellyfin_default_subtitle_follows_default_mode() -> None:
    eng_default = stream("sub", "eng", "default")
    fre_sidecar, eng_sidecar = stream("sub", "fre", "external"), stream("sub", "eng", "external")
    # Any sidecar beats an embedded default; among sidecars the user's language wins.
    assert audit.jellyfin_default_subtitle([eng_default, fre_sidecar], {"eng"}, DEFAULT, "eng") is fre_sidecar
    assert audit.jellyfin_default_subtitle([fre_sidecar, eng_sidecar], {"eng"}, DEFAULT, "eng") is eng_sidecar
    assert audit.jellyfin_default_subtitle([fre_sidecar, eng_sidecar], set(), DEFAULT, "eng") is fre_sidecar
    # Embedded tracks need a default or forced flag.
    forced, full = stream("sub", "eng", "forced"), stream("sub", "eng")
    assert audit.jellyfin_default_subtitle([full, forced], {"eng"}, DEFAULT, "eng") is forced
    assert audit.jellyfin_default_subtitle([full], {"eng"}, DEFAULT, "eng") is None


def test_jellyfin_default_subtitle_follows_language_modes() -> None:
    eng_forced, eng_full, fre_full = (
        stream("sub", "eng", "forced"),
        stream("sub", "eng"),
        stream("sub", "fre", "external"),
    )
    subs = [eng_forced, eng_full, fre_full]
    # Always: a full track in the user's language whatever the audio, else a forced one.
    assert audit.jellyfin_default_subtitle(subs, {"eng"}, ALWAYS, "fre") is eng_full
    assert audit.jellyfin_default_subtitle([eng_forced], {"eng"}, ALWAYS, "eng") is eng_forced
    # Smart: the user's language when the audio is in another one, else forced only.
    assert audit.jellyfin_default_subtitle(subs, {"eng"}, SMART, "fre") is eng_full
    assert audit.jellyfin_default_subtitle(subs, {"eng"}, SMART, "eng") is eng_forced
    assert audit.jellyfin_default_subtitle(subs, {"fre"}, SMART, "fre") is None
    assert audit.jellyfin_default_subtitle(subs, {"eng"}, ONLY_FORCED, "fre") is eng_forced
    assert audit.jellyfin_default_subtitle(subs, {"eng"}, NONE, "fre") is None


@pytest.mark.parametrize(
    ("streams", "expected"),
    [
        ([stream("audio", "eng"), stream("sub", "eng", "default")], None),
        ([stream("audio", "eng"), stream("sub", "eng")], "eng audio plays none, wants eng"),
        ([stream("audio", "jpn"), stream("sub", "fre", "external")], "jpn audio plays fre sidecar, wants eng (no full eng subtitle)"),
        ([stream("audio", "fre"), stream("sub", "eng", "external"), stream("sub", "fre", "external")],
         "fre audio plays eng sidecar, wants fre"),
        ([stream("audio", "fre"), stream("sub", "fre", "external")], None),
        ([stream("audio", "eng"), stream("sub", "eng", "default", "forced"), stream("sub", "eng")],
         "eng audio plays eng embedded forced, wants eng"),
        ([stream("audio", "und"), stream("sub", "eng")], None),
    ],
)  # fmt: skip
def test_subtitle_policy_problem(streams: list[Any], expected: str | None) -> None:
    user = audit.UserSettings("a", DEFAULT, "eng", "OriginalLanguage", False, True, True)
    assert audit.subtitle_policy_problem(audit.PolicyItem("Show", "/m.mkv", None, streams), user) == expected


@pytest.fixture
def french_series(tmp_path: Path) -> sqlite3.Connection:
    """Two episodes of a French series with an English dub flagged default, English and French sidecars."""
    path = tmp_path / "jellyfin.db"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
        db.execute("insert into BaseItems (Id, Type, Name, OriginalLanguage) values ('s', 'Series', 'Bref', 'fr')")
        for n in (1, 2):
            add_item(db, f"e{n}", EPISODE, SeriesId="s", SeriesName="Bref", OriginalLanguage=None)
            add_stream(db, f"e{n}", 0, 2, "subrip", Language="eng", IsExternal=1, Path=f"/media/TV/Bref/e{n}.en.srt")
            add_stream(db, f"e{n}", 1, 2, "subrip", Language="fra", IsExternal=1, Path=f"/media/TV/Bref/e{n}.fr.srt")
            add_stream(db, f"e{n}", 2, 0, "aac", Language="eng", IsDefault=1)  # a dub, flagged default
            add_stream(db, f"e{n}", 3, 0, "aac", Language="fre")
        add_stream(db, "e2", 4, 2, "subrip", Language="eng", IsForced=1)
        # An English film with a French dub: English audio plays, its English subtitle stays.
        add_item(db, "m", MOVIE, OriginalLanguage="en")
        add_stream(db, "m", 0, 0, "aac", Language="fre", IsDefault=1)
        add_stream(db, "m", 1, 0, "aac", Language="eng")
        add_stream(db, "m", 2, 2, "subrip", Language="eng")
        db.execute(
            "insert into Users (Id, Username, SubtitleMode, SubtitleLanguagePreference) values"
            " ('ua', 'a', 0, 'eng'), ('ub', 'b', 0, 'eng'), ('uc', 'c', 4, 'fre')"
        )
    return audit.connect(str(path))


def write(conn: sqlite3.Connection, sql: str, rows: list[tuple[Any, ...]] | None = None) -> None:
    """Change the database behind a read-only audit connection."""
    with sqlite3.connect(conn.execute("pragma database_list").fetchone()[2]) as db:
        db.executemany(sql, rows) if rows else db.execute(sql)


def test_english_subs_on_french_audio_lists_every_english_track(french_series: sqlite3.Connection) -> None:
    items = audit.english_subs_on_french_audio(audit.policy_items(french_series))
    assert [[s.path for s in audit.english_subtitles(item)] for item in items] == [
        ["/media/TV/Bref/e1.en.srt"],
        ["/media/TV/Bref/e2.en.srt", ""],
    ]
    assert audit.english_subs_french_audio_findings(audit.policy_items(french_series)) == [
        "Bref: 2 items (eng embedded forced x1, eng sidecar x2)"
    ]


def test_subtitle_policy_findings_counts_per_show(french_series: sqlite3.Connection) -> None:
    items = list(audit.policy_items(french_series))
    write(french_series, "update Users set RememberSubtitleSelections = 0 where Username = 'b'")
    assert audit.subtitle_policy_findings(audit.user_settings(french_series), items) == [
        "[a, b: Default eng] Bref: fre audio plays eng sidecar, wants fre x2",
        "[a, b: Default eng] m: eng audio plays none, wants eng x1",
        "[c: Smart fre] Bref: fre audio plays none, wants fre x2",
        "[c: Smart fre] m: eng audio plays none, wants eng x1",
    ]
    # Other audio settings are evaluated apart, and named.
    write(french_series, "update Users set PlayDefaultAudioTrack = 1 where Username = 'b'")
    lines = audit.subtitle_policy_findings(audit.user_settings(french_series), items)
    assert "[b: Default eng, play default audio] Bref: eng audio plays eng sidecar, wants eng x2" not in lines
    # French audio with no subtitle under another subtitle language is the accepted compromise: one line.
    assert "[b: Default eng, play default audio] accepted: French audio plays no subtitle on 1 items" in lines


def test_remembered_findings_name_what_overrides_the_settings(french_series: sqlite3.Connection) -> None:
    write(french_series, "update Users set SubtitleMode = 1")  # Always
    write(
        french_series,
        "insert into UserData (ItemId, UserId, CustomDataKey, AudioStreamIndex, SubtitleStreamIndex, LastPlayedDate)"
        " values (?, ?, ?, ?, ?, ?)",
        [
            ("e1", "ua", "k", None, -1, "2026-01-01"),  # subtitles off
            ("e2", "ua", "k", 2, 0, "2026-01-01"),  # the English dub and its subtitle
            ("e2", "ua", "old", None, -1, None),  # an older key, which playback no longer updates
            ("m", "ua", "k", None, 9, "2026-01-01"),  # a stream that is gone: Jellyfin ignores it
            ("e1", "ub", "k", None, 0, "2026-01-01"),  # the subtitle the settings pick anyway
            ("e1", "uc", "k", None, -1, "2026-01-01"),  # Remember subtitle selections is off
        ],
    )  # fmt: skip
    write(french_series, "update Users set RememberSubtitleSelections = 0 where Username = 'c'")
    users, items = audit.user_settings(french_series), list(audit.policy_items(french_series))
    assert audit.remembered_findings(users, items, audit.remembered_selections(french_series)) == [
        "[a] Bref: audio eng embedded instead of fre embedded x1",
        "[a] Bref: subtitle off instead of eng sidecar x1",
    ]


def test_remembered_full_subtitle_does_not_apply_under_only_forced() -> None:
    audio, full, forced = stream("audio", "eng"), stream("sub", "eng"), stream("sub", "eng", "forced")
    item = audit.PolicyItem(
        "Show", "/m.mkv", "eng", [audio, full._replace(stream_index=1), forced._replace(stream_index=2)]
    )
    user = audit.UserSettings("a", ONLY_FORCED, "eng", "OriginalLanguage", False, True, True)
    assert audit.jellyfin_tracks(item, user, (None, 1))[1] == forced._replace(stream_index=2)
    assert audit.jellyfin_tracks(item, user, (None, -1))[1] is None
    assert audit.jellyfin_tracks(item, user._replace(mode=NONE), (None, 1))[1] is None


def test_settings_simulation_scores_each_mode_and_language() -> None:
    english = audit.PolicyItem("Show", "/e.mkv", "eng", [stream("audio", "eng"), stream("sub", "eng")])
    french = audit.PolicyItem("Show", "/f.mkv", "fre", [stream("audio", "fre"), stream("sub", "fre")])
    user = audit.UserSettings("a", ALWAYS, "eng", "OriginalLanguage", False, True, True)
    lines = audit.settings_simulation([user], [english, french])
    assert len(lines) == len(audit.SUBTITLE_MODES) * 3
    # Always in any language turns on each item's only subtitle; English leaves French audio without one.
    assert lines[0] == "Always any language: 0 of 2 items miss the rule"
    assert "Always eng: 1 of 2 items miss the rule (current: a)" in lines
    assert "None eng: 2 of 2 items miss the rule" in lines


def test_playback_info_findings_report_where_jellyfin_disagrees_with_the_model() -> None:
    audio = stream("audio", "eng")._replace(stream_index=1)
    english = stream("sub", "eng")._replace(stream_index=2)
    item = audit.PolicyItem("Show", "/media/TV/Show/e1.mkv", "eng", [audio, english], "i1")
    other = item._replace(path="/media/TV/Show/e2.mkv", id="i2")
    user = audit.UserSettings("a", ALWAYS, "eng", "OriginalLanguage", False, True, True)
    replies = {
        "i1": {"MediaSources": [{"Path": item.path, "DefaultAudioStreamIndex": 1, "DefaultSubtitleStreamIndex": -1}]},
        # Another version's source is not this file's.
        "i2": {"MediaSources": [{"Path": "/media/TV/Show/e2 - 4K.mkv", "DefaultSubtitleStreamIndex": -1}]},
    }
    calls = []

    def fetch(item_id: str, user_id: str) -> dict[str, Any]:
        calls.append((item_id, user_id))
        return replies[item_id]

    assert audit.playback_info_findings([(user, "u1")], [item, other], {}, fetch) == (
        1,
        ["[a] Show: Jellyfin plays subtitle none, modelled eng embedded x1"],
    )
    assert calls == [("i1", "u1"), ("i2", "u1")]
    # A remembered "off" is part of the model: no difference left.
    assert audit.playback_info_findings([(user, "u1")], [item], {("a", "i1"): (None, -1)}, fetch) == (1, [])


def episode(season: int, number: int, title: str, runtime: int = 22) -> dict[str, Any]:
    return {"seasonNumber": season, "episodeNumber": number, "title": title, "runtime": runtime}


SHOW = [
    episode(2, 1, "Fire Drill"), episode(2, 2, "Garden Party"), episode(2, 3, "The Garden Party Afterparty"),
    episode(2, 4, "Night Shift"), episode(2, 5, "Reunion Part 1"), episode(2, 6, "Reunion Part 2"),
]  # fmt: skip


def episode_file(release: str, *episodes: dict[str, Any], runtime: float = 22 * 60) -> Any:
    return audit.EpisodeFile("Show", f"/media/TV/Show/{release}.mkv", release, runtime, list(episodes))


@pytest.mark.parametrize(
    ("release", "count"),
    [
        ("Show.S02E05-E06.1080p.WEB", 2),
        ("Show.S02E05E06.1080p", 2),
        ("Show.S02E05-06.1080p", 2),
        ("Show.S02E05.Reunion.1080p", 1),
        ("Show.S02E05-1080p", 1),
        ("Show.2010.1080p.WEB", None),
    ],
)
def test_named_episode_count(release: str, count: int | None) -> None:
    assert audit.named_episode_count(release) == count


def test_episode_count_flags_doubles_filed_as_single_and_the_reverse() -> None:
    files = [
        episode_file("Show.S02E05-E06.Reunion.1080p", SHOW[4], runtime=44 * 60),
        episode_file("Show.S02E01.Fire.Drill.1080p", SHOW[0], SHOW[1]),
        episode_file("Show.S02E05-E06.Reunion.1080p", SHOW[4], SHOW[5]),
        episode_file("", SHOW[3]),
        episode_file("Show.S01E02.2015.1080p", SHOW[0], SHOW[1], runtime=44 * 60),
    ]
    assert audit.episode_count_findings(files) == [
        "Show S02E05: filed as 1 episode(s), the release numbers 2 (Show.S02E05-E06.Reunion.1080p)",
        "Show S02E01+S02E02: filed as 2 episode(s), the release numbers 1 (Show.S02E01.Fire.Drill.1080p)",
    ]


def test_runtime_flags_files_far_from_their_episodes() -> None:
    files = [
        episode_file("double", SHOW[0], runtime=44 * 60),
        episode_file("extended", SHOW[1], runtime=39 * 60),
        episode_file("clip", SHOW[2], runtime=11 * 60),
        episode_file("single as double", SHOW[4], SHOW[5], runtime=22 * 60),
        episode_file("special", episode(0, 1, "Bonus"), runtime=90 * 60),
        episode_file("no runtime", episode(2, 7, "Unknown", runtime=0), runtime=90 * 60),
        episode_file("unprobed", SHOW[3], runtime=0),
    ]
    assert audit.runtime_findings(files) == [
        "Show S02E01: runs 44 min, its episodes 22 min (2.0x; more episodes than filed?)",
        "Show S02E03: runs 11 min, its episodes 22 min (0.5x; fewer episodes than filed, or the wrong video?)",
        "Show S02E05+S02E06: runs 22 min, its episodes 44 min (0.5x; fewer episodes than filed, or the wrong video?)",
    ]


def test_title_flags_releases_naming_another_episode_or_none() -> None:
    files = [
        episode_file("Show.S02E01.Garden.Party.1080p.WEB-DL", SHOW[0]),
        episode_file("Show.S02E04.Afterparty.1080p.WEB-DL", SHOW[3]),
        episode_file("Show.S02E02.Late.Night.Talk.September.30.1080p", SHOW[1]),
        episode_file("Show.S02E02.Garden.Party.Extended.1080p", SHOW[1]),
        episode_file("Show.S02E05.Reunion.Part.1.1080p", SHOW[4]),
        episode_file("Show.S02E06.FiNAL.1080p", SHOW[5]),
        episode_file("Show.S02E06.2019.1080p", SHOW[5]),
        episode_file("Show.S02E04.Garden.Shift.1080p", SHOW[3]),
        episode_file("", SHOW[2]),
    ]
    assert audit.title_findings(files, {"Show": SHOW}) == [
        "Show S02E01: the release titles it 'Garden Party', which is S02E02 'Garden Party'"
        " (Show.S02E01.Garden.Party.1080p.WEB-DL)",
        "Show S02E04: the release titles it 'Afterparty', which is S02E03 'The Garden Party Afterparty'"
        " (Show.S02E04.Afterparty.1080p.WEB-DL)",
        "Show S02E02: the release titles it 'Late Night Talk September 30', which matches no episode well"
        " (Show.S02E02.Late.Night.Talk.September.30.1080p)",
    ]


def test_repeated_content_compares_same_length_files_by_their_ending() -> None:
    endings = {"a": "same ending", "b": "same ending", "c": "other ending", "d": None, "e": "same ending"}
    files = [
        audit.EpisodeFile("Show", "a", "", 1000.0, [SHOW[0]]),
        audit.EpisodeFile("Show", "b", "", 1003.4, [SHOW[1]]),
        audit.EpisodeFile("Show", "c", "", 1000.2, [SHOW[2]]),
        audit.EpisodeFile("Show", "d", "", 1000.1, [SHOW[3]]),
        audit.EpisodeFile("Show", "e", "", 1300.0, [SHOW[4]]),
        audit.EpisodeFile("Other", "f", "", 1000.0, [SHOW[5]]),
    ]
    read = []

    def ending(path: str, runtime: float) -> str | None:
        read.append(path)
        return endings.get(path, "same ending")

    assert audit.duplicate_findings(files, ending) == ["Show: S02E01, S02E02 end on the same subtitles"]
    assert sorted(read) == ["a", "b", "c", "d"]


def test_ending_text_ignores_where_reading_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    def srt(first: int) -> str:
        return "".join(f"{n}\n00:00:{n:02d},000 --> 00:00:{n:02d},500\nline {n}\n\n" for n in range(first, 31))

    outputs = iter([srt(1), srt(4), srt(28)])
    monkeypatch.setattr(
        audit.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, next(outputs), "")
    )
    early, late, short = (audit.ending_text("x.mkv", 1000.0) for _ in range(3))
    assert early == late == "\n".join(f"line {n}" for n in range(11, 31))
    assert short is None


def test_sonarr_episode_files_maps_files_to_episodes(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = {
        "/series": [{"id": 1, "title": "Show"}],
        "/episode?seriesId=1": [
            {**SHOW[1], "episodeFileId": 10}, {**SHOW[0], "episodeFileId": 10}, {**SHOW[2], "episodeFileId": 0},
        ],
        "/episodefile?seriesId=1": [
            {"id": 10, "path": "/media/TV/Show/a.mkv", "sceneName": "Show.S02E01E02", "mediaInfo": {"runTime": "1:02:03"}},
        ],
    }  # fmt: skip
    monkeypatch.setattr(audit, "arr_get", lambda service, base, path: replies[path])
    files, episodes = audit.sonarr_episode_files("http://sonarr")
    assert [(f.label, f.release, f.runtime) for f in files] == [("Show S02E01+S02E02", "Show.S02E01E02", 3723.0)]
    assert len(episodes["Show"]) == 3


def test_bazarr_profile_findings_compare_profiles_with_played_audio() -> None:
    def title(name: str, profile: int | None) -> Any:
        return audit.BazarrTitle("/series", "seriesid", 1, name, f"/media/TV/{name}", profile)

    def episode(show: str, n: int, audio: str) -> Any:
        return audit.PolicyItem(
            show, f"/media/TV/{show}/e{n}.mkv", audio, [audit.Stream(0, audio, False, False, False, False)]
        )

    profiles = {1: ("English French", {"en", "fr"}), 2: ("French", {"fr"})}
    titles = [
        title("Moved", 2), title("Stale", 1), title("Unset", None), title("Mixed", 2), title("English", 1),
        title("Not in Jellyfin", 1),
    ]  # fmt: skip
    items = [
        episode("Moved", 1, "fre"), episode("Stale", 1, "fre"), episode("Unset", 1, "fre"),
        episode("Mixed", 1, "fre"), episode("Mixed", 2, "spa"), episode("English", 1, "eng"),
    ]  # fmt: skip
    assert audit.bazarr_profile_findings(titles, profiles, items) == [
        "Mixed: on profile French, but 1 of 2 items do not play French",
        "Stale: plays French, on profile English French (media_fix drop_english_subs)",
        "Unset: plays French, on profile no profile (media_fix drop_english_subs)",
    ]


@pytest.mark.parametrize(
    "argv",
    [
        ["--decode-full"], ["--decode-only"], ["--decode-only", "--decode-minutes", "5", "--only", "hi10p"],
        ["--measure-fps", "--skip", "fps_measured"], ["--measure-fps", "--only", "hi10p"],
    ],
)  # fmt: skip
def test_parse_args_refuses_flags_that_would_do_nothing(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        audit.parse_args(argv)


def test_parse_args_accepts_flags_that_act() -> None:
    assert audit.parse_args(["--decode-only", "--decode-minutes", "5", "--decode-full"]).decode_full
    assert audit.parse_args(["--measure-fps", "--only", "fps_measured,hi10p"]).measure_fps
