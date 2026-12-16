"""Unit tests for roles/media_tools/files/media_fix.py."""

import argparse
import codecs
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import load_repo_module

audit = load_repo_module("roles/media_tools/files/media_audit.py", name="media_audit")
fix = load_repo_module("roles/media_tools/files/media_fix.py", name="media_fix")


@pytest.fixture(autouse=True)
def media_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """media_fix edits only files under the media root: the test's own folder unless a test names another."""
    monkeypatch.setattr(audit, "HOST_MEDIA", str(tmp_path) + "/")


def track(number: int, kind: str, language: str = "und", default: bool = False, **props: Any) -> dict[str, Any]:
    properties = {"number": number, "language": language, "default_track": default} | props
    return {"type": kind, "properties": properties}


def plan(tracks: list[dict[str, Any]], target: str | None, tag_single: bool = False) -> tuple[dict, list[str]]:
    return fix.plan_tracks({"tracks": tracks}, target, {"eng", "fre", "und"}, tag_single)


def test_plan_tracks_moves_the_default_to_the_original_language() -> None:
    edits, notes = plan(
        [
            track(1, "video"),
            track(2, "audio", "fre", default=True),
            track(3, "audio", "jpn", track_name="Commentary"),
            track(4, "audio", "jpn"),
            track(5, "subtitles", "und", default=True),
            track(6, "subtitles", "chi", forced_track=True),
            track(7, "subtitles", "fra", default=True),
        ],
        "jpn",
    )
    assert edits == {2: ["flag-default=0"], 4: ["flag-default=1"], 5: ["flag-default=0"], 6: ["flag-forced=0"]}
    assert notes == ["audio default -> jpn track 4", "und subtitle not default", "chi subtitle unforced"]


def test_plan_tracks_moves_the_default_off_a_commentary_in_the_right_language() -> None:
    edits, notes = plan(
        [track(1, "audio", "jpn", default=True, track_name="Director's Commentary"), track(2, "audio", "jpn")], "jpn"
    )
    assert edits == {1: ["flag-default=0"], 2: ["flag-default=1"]}
    assert notes == ["audio default -> jpn track 2"]


def test_plan_tracks_leaves_files_without_the_original_alone() -> None:
    edits, notes = plan([track(1, "audio", "fre", default=True)], "jpn")
    assert edits == {}
    assert notes == ["no jpn audio track; audio left alone"]


def test_plan_tracks_accepts_multilingual_and_keeps_a_correct_default() -> None:
    assert plan([track(1, "audio", "mul", default=True), track(2, "audio", "spa")], "fre") == ({}, [])


def test_plan_tracks_tags_a_lone_untagged_track_only_when_asked() -> None:
    assert plan([track(1, "audio", "und", default=True)], "eng") == ({}, [])
    edits, notes = plan([track(1, "audio", "und", default=True)], "eng", tag_single=True)
    assert edits == {1: ["language=eng"]}
    assert notes == ["untagged audio -> eng"]


def test_plan_tracks_flags_sdh_titled_subtitles_hearing_impaired() -> None:
    edits, notes = plan(
        [
            track(1, "subtitles", "eng", track_name="English SDH"),
            track(2, "subtitles", "eng", track_name="SDH", flag_hearing_impaired=True),
            track(3, "subtitles", "eng", track_name="Songs lyrics only sdh"),
            track(4, "subtitles", "eng"),
        ],
        None,
    )
    assert edits == {1: ["flag-hearing-impaired=1"]}
    assert notes == ["eng subtitle flagged hearing-impaired"]


def test_propedit_args_orders_tracks() -> None:
    assert fix.propedit_args("/m/a.mkv", {4: ["flag-default=1"], 2: ["flag-default=0", "language=eng"]}) == [
        "mkvpropedit", "--quiet", "/m/a.mkv",
        "--edit", "track:@2", "--set", "flag-default=0", "--set", "language=eng",
        "--edit", "track:@4", "--set", "flag-default=1",
    ]  # fmt: skip


def test_paths_and_rates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit, "HOST_MEDIA", "/mnt/media/")
    assert fix.container_path("/mnt/media/TV/a.mkv") == "/media/TV/a.mkv"
    assert fix.container_path("/media/TV/a.mkv") == "/media/TV/a.mkv"
    assert fix.parse_rate("30000/1001") == (30000, 1001)
    assert fix.parse_rate("25") == (25, 1)
    assert fix.default_duration_ns((24000, 1001)) == 41708333
    assert fix.default_duration_ns((30000, 1001)) == 33366667


def t(kind: str, language: str = "und", codec: str = "", packets: int = 1000) -> Any:
    codec = codec or {"video": "h264", "audio": "aac", "subtitle": "subrip"}[kind]
    return fix.Track(kind, codec, language, packets)


def probe(*tracks: Any, duration: float = 600.0, matroska: bool = True, attachments: int = 0) -> Any:
    return fix.Probe(list(tracks) or [t("video"), t("audio", "jpn")], attachments, duration, matroska)


def test_remux_problem_needs_every_track_in_order() -> None:
    old = probe(t("video"), t("audio", "jpn"), t("audio", "eng", "ac3"), t("subtitle", "fre"), attachments=2)
    assert fix.remux_problem(old, old._replace(duration=601.5), 0) is None
    assert fix.remux_problem(old, probe(*old.tracks[:3], attachments=2), 0) == (
        "tracks [video und, audio jpn, audio eng, subtitle fre] expected, [video und, audio jpn, audio eng] written"
    )
    swapped = probe(old.tracks[0], old.tracks[2], old.tracks[1], old.tracks[3], attachments=2)
    assert fix.remux_problem(old, swapped, 0).startswith("tracks [")
    truncated = probe(*old.tracks[:2], t("audio", "eng", "ac3", packets=500), old.tracks[3], attachments=2)
    assert fix.remux_problem(old, truncated, 0) == "track 2 (audio): packets 1000 -> 500"
    video = probe(t("video", packets=998), *old.tracks[1:], attachments=2)
    assert fix.remux_problem(old, video, 0) == "track 0 (video): packets 1000 -> 998"
    assert fix.remux_problem(old, video, 2) is None
    assert fix.remux_problem(old, old._replace(attachments=1), 0) == "attachments 2 -> 1"
    assert fix.remux_problem(old, old._replace(duration=590.0), 0) == "duration 600.00 -> 590.00"


def test_remux_problem_allows_what_leaving_mp4_changes() -> None:
    old = probe(t("video"), t("audio", "eng", packets=1000), t("subtitle", "eng", "mov_text", 40), matroska=False)
    new = probe(t("video"), t("audio", "eng", packets=995), t("subtitle", "eng", "subrip", 41))
    assert fix.remux_problem(old, new, 0) is None
    assert fix.remux_problem(old, probe(t("video"), t("audio", "eng", "ac3"), new.tracks[2]), 0) == (
        "track 1 (audio): codec aac -> ac3"
    )


def test_expected_probe_drops_and_tags_by_mkvmerge_id() -> None:
    old = probe(t("video"), t("audio"), t("subtitle", "eng"), t("subtitle", "fre"))
    info = {"tracks": [
        {"id": 0, "type": "video", "properties": {}},
        {"id": 1, "type": "audio", "properties": {"language": "und"}},
        {"id": 2, "type": "subtitles", "properties": {"language": "eng"}},
        {"id": 3, "type": "subtitles", "properties": {"language": "fre"}},
    ]}  # fmt: skip
    expected = fix.expected_probe(old, info, [2], "jpn")
    assert [(x.kind, x.language) for x in expected.tracks] == [
        ("video", "jpn"), ("audio", "jpn"), ("subtitle", "fre"),
    ]  # fmt: skip
    # The wrong subtitle gone fails even though the count matches.
    assert fix.remux_problem(expected, probe(t("video", "jpn"), t("audio", "jpn"), t("subtitle", "eng")), 0)
    with pytest.raises(RuntimeError, match="track 1 is not a subtitle"):
        fix.expected_probe(old, info, [1], None)
    with pytest.raises(RuntimeError, match="track 9 is not a subtitle"):
        fix.expected_probe(old, info, [9], None)
    with pytest.raises(RuntimeError, match="mkvmerge lists 4 tracks, ffprobe 2"):
        fix.expected_probe(probe(t("video"), t("audio")), info, [2], None)


def test_mkv_fails_on_errors_and_signals(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(code: int) -> None:
        monkeypatch.setattr(
            fix.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, code, "out", "warning")
        )

    run(1)
    assert fix.mkv("mkvpropedit", "x") == "out"
    with pytest.raises(RuntimeError, match="exited 1"):
        fix.mkv("mkvpropedit", "x", allow_warnings=False)
    run(-9)
    with pytest.raises(RuntimeError, match="exited -9"):
        fix.mkv("mkvpropedit", "x")


def test_language_args_tags_only_untagged_tracks() -> None:
    info = {"tracks": [
        {"id": 0, "properties": {"language": "und"}},
        {"id": 1, "properties": {}},
        {"id": 2, "properties": {"language": "fre"}},
    ]}  # fmt: skip
    assert fix.language_args(info, "eng") == ["--language", "0:eng", "--language", "1:eng"]


@pytest.fixture
def fake_remux(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """An MP4 source whose remux writes a stand-in MKV; set state['new'] to the remux's probe."""
    source = tmp_path / "e1.mp4"
    source.write_bytes(b"mp4")
    (tmp_path / "e1.trickplay").mkdir()
    state: dict[str, Any] = {"source": source, "old": probe(t("video"), t("audio", "eng"), matroska=False)}
    state["new"] = state["old"]._replace(matroska=True)

    def mkv(*args: str, allow_warnings: bool = True) -> str:
        if "-o" in args:
            Path(args[args.index("-o") + 1]).write_bytes(b"mkv")
        return json.dumps({"tracks": [
            {"id": 0, "type": "video", "properties": {}},
            {"id": 1, "type": "audio", "properties": {"language": "eng"}},
        ]})  # fmt: skip

    monkeypatch.setattr(audit, "HOST_MEDIA", str(tmp_path) + "/")
    monkeypatch.setattr(fix, "mkv", mkv)

    def probe_file(path: str) -> Any:
        if path.endswith(".mp4"):
            return state["old"]
        # Jellyfin's ffprobe reads the remux as the media files' owner, so it must not stay root-only.
        assert Path(audit.host_path(path)).stat().st_mode == source.stat().st_mode
        return state["new"]

    monkeypatch.setattr(fix, "probe_file", probe_file)
    return state


def test_remux_one_replaces_the_source_only_when_verified(fake_remux: dict[str, Any]) -> None:
    source: Path = fake_remux["source"]
    fix.remux_one(str(source), None, "eng", 0, apply=False)
    assert sorted(p.name for p in source.parent.iterdir()) == ["e1.mp4", "e1.trickplay"]
    # The untagged video track comes out tagged.
    fake_remux["new"] = probe(t("video", "eng"), t("audio", "eng"))
    fix.remux_one(str(source), None, "eng", 0, apply=True)
    assert sorted(p.name for p in source.parent.iterdir()) == ["e1.mkv"]
    assert (source.parent / "e1.mkv").read_bytes() == b"mkv"


def test_remux_one_keeps_the_source_when_a_stream_is_lost(fake_remux: dict[str, Any]) -> None:
    source: Path = fake_remux["source"]
    fake_remux["new"] = probe(t("video"))
    with pytest.raises(RuntimeError, match=r"tracks .* source kept"):
        fix.remux_one(str(source), None, None, 0, apply=True)
    assert sorted(p.name for p in source.parent.iterdir()) == ["e1.mp4", "e1.trickplay"]


def test_remux_one_refuses_a_symlinked_source(fake_remux: dict[str, Any]) -> None:
    source: Path = fake_remux["source"]
    link = source.with_name("e2.mp4")
    link.symlink_to(source)
    with pytest.raises(RuntimeError, match="not a regular file"):
        fix.remux_one(str(link), None, None, 0, apply=True)
    assert link.is_symlink()
    assert source.read_bytes() == b"mp4"


def test_safe_replacement_helpers(tmp_path: Path) -> None:
    a, b = tmp_path / "a.srt", tmp_path / "b.srt"
    a.write_text("one")
    identity = fix.regular_file(a)
    fix.check_unchanged(a, identity)
    a.write_text("changed")
    with pytest.raises(RuntimeError, match="changed while it was processed"):
        fix.check_unchanged(a, identity)
    temp = fix.sibling_temp(a, ".tmp")
    assert temp.parent == tmp_path
    assert temp.name.startswith(".a.srt.")
    assert temp.read_bytes() == b""
    b.write_text("kept")
    with pytest.raises(FileExistsError):
        fix.link_no_clobber(a, b)
    assert a.read_text() == "changed"
    assert b.read_text() == "kept"
    fix.link_no_clobber(temp, tmp_path / "c.srt")
    assert not temp.exists()


def test_regular_file_stays_in_the_media_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    media, elsewhere = tmp_path / "media", tmp_path / "etc"
    (media / "TV").mkdir(parents=True)
    elsewhere.mkdir()
    (elsewhere / "a.srt").write_text("x")
    (media / "linked").symlink_to(elsewhere)
    monkeypatch.setattr(audit, "HOST_MEDIA", f"{media}/")
    for path in (media / "linked/a.srt", media / "TV/../../etc/a.srt"):
        with pytest.raises(RuntimeError, match=r"through a symlink or \.\."):
            fix.regular_file(path)
    with pytest.raises(RuntimeError, match="outside"):
        fix.regular_file(elsewhere / "a.srt")


def test_versioned_backup_reserves_each_name(tmp_path: Path) -> None:
    first, second = fix.versioned_backup(tmp_path / "TV/a.srt"), fix.versioned_backup(tmp_path / "TV/a.srt")
    assert (first.name, second.name) == ("a.srt", "a.srt.1")
    assert first.exists()
    assert second.exists()
    with pytest.raises(RuntimeError, match=r"\.\. in a backup path"):
        fix.versioned_backup(tmp_path / "TV/../a.srt")


def test_hold_lock_lets_one_run_apply(tmp_path: Path) -> None:
    lock = tmp_path / "media_fix.lock"
    fix.hold_lock(lock)
    child = subprocess.run(
        [sys.executable, "-c", "import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_WRONLY);"
         " fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)", str(lock)],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert "BlockingIOError" in child.stderr


def test_note_hardlinks(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    a = tmp_path / "a.mkv"
    a.write_bytes(b"x")
    fix.note_hardlinks(a)
    (tmp_path / "seed.mkv").hardlink_to(a)
    fix.note_hardlinks(a)
    assert capsys.readouterr().out == "    note: a.mkv has 1 other hard link(s), which the edit changes too\n"


def test_selected_matches_whole_path_components() -> None:
    assert fix.selected("/media/TV/Show/e1.mkv", [])
    assert fix.selected("/media/TV/Show/e1.mkv", ["/media/TV/Show"])
    assert fix.selected("/media/TV/Show/e1.mkv", ["/media/TV/Show/"])
    assert fix.selected("/media/TV/Show/e1.mkv", ["/media/TV/Show/e1.mkv"])
    assert not fix.selected("/media/TV/Show 2/e1.mkv", ["/media/TV/Show"])


def test_nearest_rate_refuses_an_ambiguous_measurement(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit, "measured_fps", lambda _path: 23.977)
    assert fix.nearest_rate("/media/TV/a.mkv") == (24000, 1001)
    monkeypatch.setattr(audit, "measured_fps", lambda _path: 23.988)  # between 24000/1001 and 24
    with pytest.raises(RuntimeError, match="no clearly nearest standard rate; pass --rate"):
        fix.nearest_rate("/media/TV/a.mkv")
    monkeypatch.setattr(audit, "measured_fps", lambda _path: 27.0)
    with pytest.raises(RuntimeError, match="pass --rate"):
        fix.nearest_rate("/media/TV/a.mkv")


def ebml(element_id: int, payload: bytes) -> bytes:
    assert len(payload) < 127
    return element_id.to_bytes((element_id.bit_length() + 7) // 8, "big") + bytes([0x80 | len(payload)]) + payload


@pytest.fixture
def dovi_file(tmp_path: Path) -> Path:
    """A Matroska header whose video track carries a P8 dvvC record with compat id 6."""
    record = bytes([1, 0, 8 << 1, (6 << 3) | 0b101, 0x60]) + bytes(19)
    mapping = ebml(0x41E7, b"dvvC") + ebml(0x41ED, record)
    tracks = ebml(0xAE, ebml(0x83, b"\x02")) + ebml(0xAE, ebml(0x83, b"\x01") + ebml(0x41E4, mapping))
    path = tmp_path / "a.mkv"
    path.write_bytes(ebml(0x1A45DFA3, b"") + ebml(0x18538067, ebml(0x1654AE6B, tracks)))
    return path


def test_dovi_records_describe_the_configuration(dovi_file: Path) -> None:
    [(kind, _offset, record)] = fix.dovi_records(str(dovi_file))
    assert kind == "dvvC"
    assert fix.describe_dovi(record) == "v1.0 profile=8 level=6 rpu=1 el=0 bl=1 bl_compat_id=6"


def test_cmd_dovi_patches_one_nibble_only_with_apply(dovi_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fix, "probe_colour", lambda _path: ("smpte2084", "bt2020", "bt2020nc"))
    before = dovi_file.read_bytes()
    fix.cmd_dovi(argparse.Namespace(path=str(dovi_file), set=1, expect=6, apply=False))
    assert dovi_file.read_bytes() == before
    fix.cmd_dovi(argparse.Namespace(path=str(dovi_file), set=1, expect=6, apply=True))
    after = dovi_file.read_bytes()
    assert [i for i, (a, b) in enumerate(zip(before, after, strict=True)) if a != b] == [before.index(b"\x60")]
    [(_kind, _offset, record)] = fix.dovi_records(str(dovi_file))
    assert record[4] == 0x10


def test_cmd_dovi_refuses_colour_tags_jellyfin_would_reject(dovi_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fix, "probe_colour", lambda _path: ("smpte2084", "bt709", "bt709"))
    before = dovi_file.read_bytes()
    with pytest.raises(SystemExit, match="colour tags smpte2084/bt709/bt709 do not match compat 1"):
        fix.cmd_dovi(argparse.Namespace(path=str(dovi_file), set=1, expect=6, apply=True))
    assert dovi_file.read_bytes() == before


def test_cmd_dovi_skips_the_colour_check_for_an_sdr_base(dovi_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_probe(_path: str) -> tuple[str, str, str]:
        raise AssertionError("compat 2 needs no colour tags")

    monkeypatch.setattr(fix, "probe_colour", no_probe)
    fix.cmd_dovi(argparse.Namespace(path=str(dovi_file), set=2, expect=6, apply=False))


def test_cmd_dovi_refuses_an_unexpected_current_id(dovi_file: Path) -> None:
    with pytest.raises(SystemExit, match="bl_compat_id is 6, not 2"):
        fix.cmd_dovi(argparse.Namespace(path=str(dovi_file), set=1, expect=2, apply=True))


def test_cmd_trickplay_removes_only_with_apply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "Movies" / "Film"
    (folder / "old.trickplay" / "320").mkdir(parents=True)
    (folder / "kept.trickplay").mkdir()
    (folder / "kept.mkv").touch()
    monkeypatch.setattr(audit, "HOST_MEDIA", str(tmp_path) + "/")
    fix.cmd_trickplay(argparse.Namespace(apply=False))
    assert (folder / "old.trickplay").exists()
    fix.cmd_trickplay(argparse.Namespace(apply=True))
    assert sorted(p.name for p in folder.iterdir()) == ["kept.mkv", "kept.trickplay"]


def test_convert_subtitle_reencodes_and_keeps_a_backup(tmp_path: Path) -> None:
    original = "1\r\n00:00:01,000 --> 00:00:02,000\r\nÇa coûte 5 €\r\n".encode("cp1252")
    sub = tmp_path / "media" / "e1.fr.srt"
    sub.parent.mkdir()
    sub.write_bytes(original)
    backups = tmp_path / "backups"
    assert fix.convert_subtitle(sub, "e1.fr.srt", "cp1252", backups, apply=False).startswith("would convert")
    assert sub.read_bytes() == original
    assert fix.convert_subtitle(sub, "e1.fr.srt", "cp1252", backups, apply=True) == (
        "converted e1.fr.srt from cp1252: Ça coûte 5 €"
    )
    assert sub.read_bytes() == "1\r\n00:00:01,000 --> 00:00:02,000\r\nÇa coûte 5 €\r\n".encode()
    assert (backups / "e1.fr.srt").read_bytes() == original
    assert sorted(p.name for p in sub.parent.iterdir()) == ["e1.fr.srt"]


@pytest.mark.parametrize(
    ("data", "name", "explicit", "expected"),
    [
        ("x".encode("utf-16"), "e1.de.srt", None, "utf-16"),
        ("x".encode("utf-32"), "e1.srt", "cp1252", "utf-32"),
        ("1\r\nGarçon".encode("utf-16-le"), "e1.de.srt", None, "utf-16-le"),
        ("1\r\nGarçon".encode("utf-16-be"), "e1.de.srt", "cp1252", "utf-16-be"),
        (b"\xe9t\xe9", "e1.fr.srt", None, "cp1252"),
        (b"\xe9t\xe9", "e1.eng.hi.srt", None, "cp1252"),
        (b"\xe9t\xe9", "e1.ru.srt", None, None),
        (b"\xe9t\xe9", "e1.srt", None, None),
        (b"\xe9t\xe9", "e1.ru.srt", "cp1251", "cp1251"),
    ],
)
def test_subtitle_encoding(data: bytes, name: str, explicit: str | None, expected: str | None) -> None:
    assert fix.subtitle_encoding(data, audit.sidecar_tokens(name, "e1.mkv"), explicit) == expected


def test_subtitle_encoding_reads_language_from_the_sidecar_suffix_only() -> None:
    # A title word is not the subtitle's language.
    video = "/media/Movies/The French Dispatch/The.French.Dispatch.mkv"
    assert audit.sidecar_tokens("/x/The.French.Dispatch.ru.srt", video) == ["ru"]
    assert fix.subtitle_encoding(b"\xe9", audit.sidecar_tokens("/x/The.French.Dispatch.ru.srt", video), None) is None


def test_convert_subtitle_reads_utf16_and_versions_backups(tmp_path: Path) -> None:
    sub = tmp_path / "e1.fr.srt"
    sub.write_bytes("1\n00:00:01,000 --> 00:00:02,000\nÉté\n".encode("utf-16"))
    backups = tmp_path / "backups"
    (backups).mkdir()
    (backups / "e1.fr.srt").write_bytes(b"earlier")
    assert fix.convert_subtitle(sub, "e1.fr.srt", "utf-16", backups, apply=True).endswith(": Été")
    assert sub.read_text(encoding="utf-8") == "1\n00:00:01,000 --> 00:00:02,000\nÉté\n"
    assert (backups / "e1.fr.srt").read_bytes() == b"earlier"
    assert (backups / "e1.fr.srt.1").read_bytes().startswith(codecs.BOM_UTF16)


def test_convert_subtitle_refuses_text_that_decodes_to_nuls(tmp_path: Path) -> None:
    sub = tmp_path / "e1.fr.srt"
    original = "Été".encode("utf-16-le")
    sub.write_bytes(original)
    with pytest.raises(ValueError, match="NUL"):
        fix.convert_subtitle(sub, "e1.fr.srt", "cp1252", tmp_path / "b", apply=True)
    assert sub.read_bytes() == original


def test_convert_subtitle_refuses_bytes_invalid_in_the_encoding(tmp_path: Path) -> None:
    sub = tmp_path / "e1.srt"
    sub.write_bytes(b"\x81\x8d")
    with pytest.raises(UnicodeDecodeError):
        fix.convert_subtitle(sub, "e1.srt", "cp1252", tmp_path / "b", apply=True)
    assert sub.read_bytes() == b"\x81\x8d"


def test_hi_name_flags_before_the_extension() -> None:
    assert fix.hi_name("e1.en.srt") == "e1.en.hi.srt"
    assert fix.hi_name("e1.eng.0.ass") == "e1.eng.0.hi.ass"


def test_cmd_hi_renames_only_with_apply_and_never_overwrites(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    show = tmp_path / "TV" / "Show"
    show.mkdir(parents=True)
    hi_text = "".join(f"{n}\n00:00:{n:02d},000 --> 00:00:{n:02d},500\n[Gunfire]\n\n" for n in range(1, 21))
    for name in ("e1.en.srt", "e2.en.srt", "e2.en.hi.srt"):
        (show / name).write_text(hi_text, encoding="utf-8")
    monkeypatch.setattr(audit, "HOST_MEDIA", str(tmp_path) + "/")
    monkeypatch.setattr(audit, "connect", lambda _path: None)
    monkeypatch.setattr(audit, "library_videos", lambda _conn: [str(show / "e1.mkv"), str(show / "e2.mkv")])
    fix.cmd_hi(argparse.Namespace(apply=False))
    assert sorted(p.name for p in show.iterdir()) == ["e1.en.srt", "e2.en.hi.srt", "e2.en.srt"]
    fix.cmd_hi(argparse.Namespace(apply=True))
    assert sorted(p.name for p in show.iterdir()) == ["e1.en.hi.srt", "e2.en.hi.srt", "e2.en.srt"]


def sub(code2: str, hi: bool = False, forced: bool = False, path: str | None = None) -> dict[str, Any]:
    return {"code2": code2, "hi": hi, "forced": forced, "path": path}


def history(path: str, code2: str, action: int = 1, hi: bool = False) -> dict[str, Any]:
    return {"subtitles_path": path, "action": action, "language": {"code2": code2, "hi": hi}}


def test_cmd_replace_hi_searches_non_hi_only_with_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = {
        "/series?start=0&length=-1": {"data": [{"sonarrSeriesId": 7, "title": "Show"}]},
        "/episodes?seriesid[]=7": {"data": [
            {"sonarrEpisodeId": 70, "season": 1, "episode": 2, "subtitles": [sub("en", hi=True), sub("fr")]},
            {"sonarrEpisodeId": 71, "season": 1, "episode": 3, "subtitles": [sub("en")]},
        ]},
        "/movies?start=0&length=-1": {"data": [
            {"radarrId": 9, "title": "Film", "subtitles": [sub("fr", hi=True)]},
            {"radarrId": 10, "title": "Stripped", "subtitles": [sub("en", path="/m/s.en.srt")]},
        ]},
        "/episodes/history?start=0&length=-1": {"data": []},
        "/movies/history?start=0&length=-1": {"data": [history("/m/s.en.srt", "en", hi=True)]},
    }  # fmt: skip
    calls: list[tuple[str, str, Any]] = []

    def bazarr(base: str, path: str, method: str = "GET", body: Any = None) -> Any:
        calls.append((path, method, body))
        return replies.get(path)

    monkeypatch.setattr(audit, "load_config", lambda: {"bazarr": "http://bazarr/api"})
    monkeypatch.setattr(audit, "bazarr_request", bazarr)
    monkeypatch.setattr(audit, "connect", lambda path: None)
    # A French episode: its English subtitles are not searched for.
    french = item("/media/TV/Show/e4.mkv", "fre")
    monkeypatch.setattr(audit, "policy_items", lambda conn: iter([french]))
    replies["/episodes?seriesid[]=7"]["data"].append(
        {"sonarrEpisodeId": 72, "season": 1, "episode": 4, "path": french.path, "subtitles": [sub("en", hi=True)]}
    )
    fix.cmd_replace_hi(argparse.Namespace(languages="en,fr", apply=False))
    assert [c for c in calls if c[1] != "GET"] == []
    calls.clear()
    fix.cmd_replace_hi(argparse.Namespace(languages="en,fr", apply=True))
    assert [c for c in calls if c[1] != "GET"] == [
        ("/episodes/subtitles", "PATCH", {"seriesid": 7, "episodeid": 70, "language": "en", "forced": "False", "hi": "False"}),
        ("/movies/subtitles", "PATCH", {"radarrid": 9, "language": "fr", "forced": "False", "hi": "False"}),
        ("/movies/subtitles", "PATCH", {"radarrid": 10, "language": "en", "forced": "False", "hi": "False"}),
    ]  # fmt: skip


def test_cmd_redownload_subs_blacklists_bazarr_downloads_and_deletes_the_rest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    show = tmp_path / "TV/Show"
    show.mkdir(parents=True)
    for name in ("e1.fr.srt", "e1.en.hi.srt", "e1.de.srt", "e2.en.srt"):
        (show / name).write_text(name)
    french = audit.BazarrItem(
        "Show S01E02", "/episodes", {"seriesid": 7, "episodeid": 71},
        [sub("en", path="/media/TV/Show/e2.en.srt")], "/media/TV/Show/e2.mkv",
    )  # fmt: skip
    bazarr_item = audit.BazarrItem(
        "Show S01E01",
        "/episodes",
        {"seriesid": 7, "episodeid": 70},
        [
            sub("fr", path="/media/TV/Show/e1.fr.srt"),
            sub("en", hi=True, path="/media/TV/Show/e1.en.hi.srt"),
            sub("de", path="/media/TV/Show/e1.de.srt"),  # fits the runtime
        ],
    )
    downloaded = history("/media/TV/Show/e1.fr.srt", "fr") | {"provider": "gestdown", "subs_id": "42"}
    calls: list[tuple[str, str, Any]] = []
    monkeypatch.setattr(audit, "load_config", lambda: {"bazarr": "http://bazarr/api"})
    monkeypatch.setattr(audit, "connect", lambda path: None)
    monkeypatch.setattr(audit, "policy_items", lambda conn: iter([item("/media/TV/Show/e2.mkv", "fre")]))
    monkeypatch.setattr(audit, "video_runtimes", lambda conn: {})
    monkeypatch.setattr(fix, "SUBTITLE_BACKUPS", tmp_path / "backups")
    timing = [
        ("TV/Show/e1.fr.srt", "late"), ("TV/Show/e1.en.hi.srt", "early"), ("TV/Gone/e9.fr.srt", "late"),
        ("TV/Show/e2.en.srt", "late"),
    ]  # fmt: skip
    monkeypatch.setattr(audit, "subtitle_timing", lambda root, runtimes: timing)
    monkeypatch.setattr(audit, "bazarr_history", lambda base: [downloaded])
    monkeypatch.setattr(audit, "bazarr_items", lambda base: iter([bazarr_item, french]))
    monkeypatch.setattr(
        audit,
        "bazarr_request",
        lambda base, path, method="GET", body=None, timeout=60: calls.append((path, method, body)),
    )

    fix.cmd_redownload_subs(argparse.Namespace(apply=False))
    assert calls == []
    out = capsys.readouterr().out
    assert "skipped /media/TV/Gone/e9.fr.srt: not indexed by Bazarr" in out
    assert "skipped /media/TV/Show/e2.en.srt (late): English on French audio" in out
    fix.cmd_redownload_subs(argparse.Namespace(apply=True))
    ids = {"seriesid": 7, "episodeid": 70}
    assert calls == [
        ("/episodes/blacklist", "POST",
         ids | {"provider": "subvault", "subs_id": "42", "language": "fr", "subtitles_path": "/media/TV/Show/e1.fr.srt"}),
        ("/episodes/subtitles", "DELETE",
         ids | {"language": "en", "forced": "False", "hi": "True", "path": "/media/TV/Show/e1.en.hi.srt"}),
        ("/episodes/subtitles", "PATCH", ids | {"language": "en", "forced": "False", "hi": "False"}),
    ]  # fmt: skip
    # Each file Bazarr deletes was saved first.
    assert sorted(p.name for p in (tmp_path / "backups/TV/Show").iterdir()) == ["e1.en.hi.srt", "e1.fr.srt"]


@pytest.fixture
def fake_sonarr(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, Any]]:
    """Sonarr with a monitored and an unmonitored series, one tracked file each; returns the write calls."""
    replies = {
        "/series": [
            {"id": 1, "title": "Kept", "path": "/media/TV/Kept", "monitored": True},
            {"id": 2, "title": "Dropped", "path": "/media/TV/Dropped", "monitored": False},
        ],
        "/episodefile?seriesId=1": [{"id": 10, "path": "/media/TV/Kept/e1.avi"}],
        "/episodefile?seriesId=2": [{"id": 20, "path": "/media/TV/Dropped/e1.avi"}],
        "/episode?seriesId=1": [{"id": 100, "episodeFileId": 10, "seasonNumber": 1, "episodeNumber": 1, "monitored": True}],
        "/episode?seriesId=2": [{"id": 200, "episodeFileId": 20, "seasonNumber": 1, "episodeNumber": 1, "monitored": True}],
    }  # fmt: skip
    calls: list[tuple[str, str, Any]] = []

    def request(service: str, _base: str, path: str, method: str = "GET", body: Any = None) -> Any:
        if method != "GET":
            calls.append((path, method, body))
            return None
        return replies.get(path, []) if service == "sonarr" else []

    monkeypatch.setattr(audit, "load_config", lambda: {"sonarr": "s", "radarr": "r"})
    monkeypatch.setattr(audit, "arr_request", request)
    monkeypatch.setattr(audit, "arr_get", request)
    return calls


def redownload(apply: bool, monitor: bool = False) -> argparse.Namespace:
    paths = ["/media/TV/Kept/e1.avi", "/media/TV/Dropped/e1.avi"]
    return argparse.Namespace(paths=paths, from_audit=[], apply=apply, monitor=monitor)


def test_audit_paths_leave_out_accepted_findings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "jellyfin.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """create table BaseItems (Id text, Type text, Path text, Name text, Overview text, Size integer,
                 TotalBitrate integer, RunTimeTicks integer, IndexNumber integer, ParentIndexNumber integer,
                 SeriesId text, SeriesName text, ProductionYear integer, IsVirtualItem integer default 0);
               create table MediaStreamInfos (ItemId text, StreamType integer, Codec text, Profile text,
                 DvProfile integer, DvBlSignalCompatibilityId integer, RpuPresentFlag integer, BlPresentFlag integer,
                 CodecTag text, Language text);"""
        )
        movies = [
            ("Kept", 2001, "mkv", "hevc", 7), ("Replaced", 2002, "mkv", "hevc", 7),
            ("Old", 2003, "avi", "mpeg4", None), ("Older", 2004, "avi", "mpeg4", None),
        ]  # fmt: skip
        for item_id, year, ext, codec, dv in movies:
            conn.execute(
                "insert into BaseItems (Id, Type, Path, Name, ProductionYear) values (?, ?, ?, ?, ?)",
                (item_id, "MediaBrowser.Controller.Entities.Movies.Movie", f"/media/{item_id}.{ext}", item_id, year),
            )
            conn.execute(
                "insert into MediaStreamInfos values (?, 1, ?, 'Simple', ?, 6, 1, 1, null, null)", (item_id, codec, dv)
            )
    monkeypatch.setattr(audit, "JELLYFIN_DB", str(db))
    keys = ["dv_el", "video_codec", "container"]
    # Accept a line exactly as the audit prints it.
    ctx = audit.Context(audit.connect(str(db)), argparse.Namespace(subtitle_languages="eng,fre"), cast(Any, {}))
    lines = {check.key: check.run(ctx) for check in audit.CHECKS if check.key in keys}
    assert lines == {
        "dv_el": ["Kept (2001) -- P7", "Replaced (2002) -- P7"],
        "video_codec": ["mpeg4 Simple: 2 -- e.g. Old (2003)"],
        "container": ["Old: avi x1", "Older: avi x1"],
    }
    accepted = {
        key: [re.compile(f"^{re.escape(lines[key][0])}$")] for key in keys
    }  # Kept; both mpeg4 files, by their one grouped line; Old's container
    assert fix.audit_paths(keys, accepted) == ["/media/Older.avi", "/media/Replaced.mkv"]
    # A file another check still reports stays in.
    del accepted["video_codec"]
    assert fix.audit_paths(keys, accepted) == ["/media/Old.avi", "/media/Older.avi", "/media/Replaced.mkv"]
    assert fix.audit_paths(keys, {}) == ["/media/Kept.mkv", "/media/Old.avi", "/media/Older.avi", "/media/Replaced.mkv"]


def test_cmd_redownload_skips_unmonitored_series(fake_sonarr: list[tuple[str, str, Any]]) -> None:
    fix.cmd_redownload(redownload(apply=False))
    assert fake_sonarr == []
    fix.cmd_redownload(redownload(apply=True))
    assert fake_sonarr == [("/command", "POST", {"name": "EpisodeSearch", "episodeIds": [100]})]


def test_cmd_redownload_monitor_monitors_the_series_too(fake_sonarr: list[tuple[str, str, Any]]) -> None:
    fix.cmd_redownload(redownload(apply=True, monitor=True))
    assert fake_sonarr == [
        ("/episode/monitor", "PUT", {"episodeIds": [100], "monitored": True}),
        ("/command", "POST", {"name": "EpisodeSearch", "episodeIds": [100]}),
        ("/series/editor", "PUT", {"seriesIds": [2], "monitored": True}),
        ("/episode/monitor", "PUT", {"episodeIds": [200], "monitored": True}),
        ("/command", "POST", {"name": "EpisodeSearch", "episodeIds": [200]}),
    ]


def test_cmd_users_sets_playback_settings_only_with_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    users = [
        {"Id": "a", "Name": "Done", "Configuration": fix.PLAYBACK_SETTINGS | {"EnableNextEpisodeAutoPlay": True}},
        {"Id": "b", "Name": "Legacy", "Configuration": {"AudioLanguagePreference": "eng", "PlayDefaultAudioTrack": True, "SubtitleMode": "Default"}},
    ]  # fmt: skip
    calls: list[tuple[str, str, Any]] = []

    def request(_config: dict[str, str], path: str, method: str = "GET", body: Any = None) -> Any:
        calls.append((path, method, body))
        return users if path == "/Users" else None

    monkeypatch.setattr(audit, "load_config", dict)
    monkeypatch.setattr(audit, "jellyfin_request", request)
    fix.cmd_users(argparse.Namespace(apply=False))
    assert [c for c in calls if c[1] != "GET"] == []
    fix.cmd_users(argparse.Namespace(apply=True))
    assert [c for c in calls if c[1] != "GET"] == [
        ("/Users/Configuration?userId=b", "POST",
         {"AudioLanguagePreference": "OriginalLanguage", "PlayDefaultAudioTrack": False, "SubtitleMode": "Always",
          "SubtitleLanguagePreference": "eng", "RememberAudioSelections": False, "RememberSubtitleSelections": False}),
    ]  # fmt: skip


def test_cmd_metadata_refreshes_items_without_an_original_language(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "jellyfin.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """create table BaseItems (Id text, Type text, Path text, Name text, Overview text, Size integer,
                 TotalBitrate integer, IndexNumber integer, ParentIndexNumber integer, SeriesId text, SeriesName text,
                 ProductionYear integer, IsVirtualItem integer default 0, OriginalLanguage text);
               create table MediaStreamInfos (ItemId text, StreamType integer, Language text);"""
        )
        conn.executemany(
            "insert into BaseItems (Id, Type, Name, IsVirtualItem, OriginalLanguage) values (?, ?, ?, ?, ?)",
            [
                ("m1", "MediaBrowser.Controller.Entities.Movies.Movie", "Known", 0, "en"),
                ("m2", "MediaBrowser.Controller.Entities.Movies.Movie", "Missing", 0, None),
                ("s1", "MediaBrowser.Controller.Entities.TV.Series", "Show", 0, ""),
                ("e1", "MediaBrowser.Controller.Entities.TV.Episode", "Episode", 0, None),
                ("v1", "MediaBrowser.Controller.Entities.Movies.Movie", "Virtual", 1, None),
            ],
        )
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(audit, "JELLYFIN_DB", str(db))
    monkeypatch.setattr(audit, "load_config", dict)
    monkeypatch.setattr(
        audit, "jellyfin_request", lambda _c, path, method="GET", body=None: calls.append((path, method))
    )
    fix.cmd_metadata(argparse.Namespace(apply=False))
    assert calls == []
    fix.cmd_metadata(argparse.Namespace(apply=True))
    assert [path.split("?")[0] for path, _method in calls] == ["/Items/m2/Refresh", "/Items/s1/Refresh"]
    assert all("replaceAllMetadata=false" in path and method == "POST" for path, method in calls)


def stream(language: str, *flags: str, path: str = "") -> Any:
    return audit.Stream(
        2 if language.startswith("sub:") else 0, language.removeprefix("sub:"), "default" in flags,
        "forced" in flags, bool(path), False, path,
    )  # fmt: skip


def item(path: str, audio: str, *subs: Any) -> Any:
    return audit.PolicyItem("Show", path, audio, [stream(audio), *subs])


def bazarr_title(endpoint: str, id: int, path: str, profile: int | None = 1) -> Any:
    return audit.BazarrTitle(
        endpoint, {"/series": "seriesid", "/movies": "radarrid"}[endpoint], id, f"t{id}", path, profile
    )


def test_french_titles_need_every_item_to_play_french() -> None:
    items = [
        item("/media/TV/Bref/S01/e1.mkv", "fre"),
        item("/media/TV/Bref/S01/e2.mkv", "fre"),
        item("/media/TV/Mixed/e1.mkv", "fre"),
        item("/media/TV/Mixed/e2.mkv", "eng"),
        item("/media/Movies/Film/film.mkv", "fre"),
        item("/media/Movies/Film/film-extra.mkv", "eng"),
    ]
    titles = [
        bazarr_title("/series", 1, "/media/TV/Bref"),
        bazarr_title("/series", 2, "/media/TV/Mixed"),
        bazarr_title("/series", 3, "/media/TV/Bre"),  # a prefix of another series' path
        bazarr_title("/movies", 4, "/media/Movies/Film/film.mkv"),
    ]
    french, notes = audit.french_titles(titles, items)
    assert [t.id for t in french] == [1, 4]
    assert notes == ["t2: 1 of 2 items play French; Bazarr profile left alone"]


def test_assign_bazarr_profile_checks_bazarr_took_it(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, Any]] = []
    profiles = {1: 1, 2: 1, 7: 1}

    def bazarr(base: str, path: str, method: str = "GET", body: Any = None) -> Any:
        calls.append((method, path, body))
        if method == "POST":
            for id in body.get("seriesid", body.get("radarrid")):
                profiles[id] = int(body["profileid"][0]) if id != 2 else 1  # Bazarr ignores series 2
            return None
        key = "sonarrSeriesId" if path.startswith("/series") else "radarrId"
        return {"data": [
            {key: id, "title": f"t{id}", "profileId": profiles[id]} for id in (1, 2, 7) if f"={id}" in path
        ]}  # fmt: skip

    monkeypatch.setattr(audit, "bazarr_request", bazarr)
    fix.assign_bazarr_profile("b", [bazarr_title("/series", 1, "x"), bazarr_title("/movies", 7, "y")], 5)
    assert calls == [
        ("POST", "/series", {"seriesid": [1], "profileid": ["5"]}),
        ("GET", "/series?seriesid%5B%5D=1", None),
        ("POST", "/movies", {"radarrid": [7], "profileid": ["5"]}),
        ("GET", "/movies?radarrid%5B%5D=7", None),
    ]
    with pytest.raises(RuntimeError, match="kept its old profile on t2"):
        fix.assign_bazarr_profile("b", [bazarr_title("/series", 2, "x")], 5)
    # A title missing from the read-back did not take it either.
    with pytest.raises(RuntimeError, match="kept its old profile on t3"):
        fix.assign_bazarr_profile("b", [bazarr_title("/series", 3, "x")], 5)


def test_bazarr_profile_id_needs_a_french_only_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    profiles = [
        {"profileId": 1, "name": "English French", "items": [{"language": "en"}, {"language": "fr"}]},
        {"profileId": 2, "name": "French", "items": [{"language": "fr"}, {"language": "fr"}]},
    ]
    monkeypatch.setattr(audit, "bazarr_request", lambda base, path: profiles)
    assert audit.bazarr_profile_id("b", "French") == 2
    with pytest.raises(RuntimeError, match='"English French" wants en, fr, not French only'):
        audit.bazarr_profile_id("b", "English French")
    with pytest.raises(RuntimeError, match='no language profile named "Français"'):
        audit.bazarr_profile_id("b", "Français")


def test_bazarr_titles_drop_a_trailing_slash(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = {
        "/series?start=0&length=-1": {"data": [
            {"sonarrSeriesId": 1, "title": "Show", "path": "/media/TV/Show/", "profileId": 1},
        ]},
        "/movies?start=0&length=-1": {"data": []},
    }  # fmt: skip
    monkeypatch.setattr(audit, "bazarr_request", lambda base, path: replies[path])
    (show,) = audit.bazarr_titles("b")
    assert show.covers("/media/TV/Show/S01/e1.mkv")


def test_english_track_ids() -> None:
    info = {
        "tracks": [
            {"id": 0, "type": "video", "properties": {"language": "eng"}},
            {"id": 1, "type": "subtitles", "properties": {"language": "fre"}},
            {"id": 2, "type": "subtitles", "properties": {"language": "eng"}},
            {"id": 3, "type": "subtitles", "properties": {"language": "eng"}},
            {"id": 4, "type": "subtitles", "properties": {}},
        ]
    }
    assert fix.english_track_ids(info) == [2, 3]


def test_track_language_prefers_the_bcp47_tag() -> None:
    def sub(**props: str) -> dict[str, Any]:
        return {"id": 1, "type": "subtitles", "properties": props}

    assert fix.track_language(sub(language="und", language_ietf="fr-CA")) == "fre"
    assert fix.track_language(sub(language="fre", language_ietf="und")) == "fre"
    assert fix.track_language(sub(language="ger")) == "ger"
    assert fix.track_language(sub()) == "und"
    assert not fix.conflicting_language(sub(language="fre", language_ietf="fr-FR"))
    assert not fix.conflicting_language(sub(language="und", language_ietf="en"))
    # Removal and retagging follow the BCP 47 tag, and stop when the two disagree.
    assert fix.language_args({"tracks": [sub(language="und", language_ietf="fr-CA")]}, "eng") == []
    assert fix.english_track_ids({"tracks": [sub(language="und", language_ietf="en-US")]}) == [1]
    with pytest.raises(RuntimeError, match="tagged eng and fr-CA"):
        fix.english_track_ids({"tracks": [sub(language="eng", language_ietf="fr-CA")]})


@pytest.fixture
def french_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A French series item with an English sidecar and embedded English track, behind fake Bazarr and mkvmerge."""
    media, backups = tmp_path / "media", tmp_path / "backups"
    episode = media / "TV/Bref/e1.mkv"
    episode.parent.mkdir(parents=True)
    episode.write_bytes(b"mkv")
    sidecar = episode.with_name("e1.en.srt")
    sidecar.write_text("1\n")
    state: dict[str, Any] = {"events": [], "episode": episode, "sidecar": sidecar, "backups": backups}
    items = [
        item(
            "/media/TV/Bref/e1.mkv", "fre",
            stream("sub:eng", path="/media/TV/Bref/e1.en.srt"), stream("sub:eng"), stream("sub:fre", path="/x.fr.srt"),
        ),
    ]  # fmt: skip

    def bazarr(base: str, path: str, method: str = "GET", body: Any = None) -> Any:
        if path == "/system/languages/profiles":
            return [
                {"profileId": 1, "name": "English French", "items": [{"language": "en"}, {"language": "fr"}]},
                {"profileId": 2, "name": "French", "items": [{"language": "fr"}]},
            ]
        if method == "POST":
            state["events"].append(("bazarr", body))
            return None
        if path.startswith("/series?seriesid"):
            return {"data": [{"sonarrSeriesId": 9, "title": "Bref", "profileId": 2}]}
        if path.startswith("/series"):
            return {"data": [{"sonarrSeriesId": 9, "title": "Bref", "path": "/media/TV/Bref", "profileId": 1}]}
        return {"data": []}

    def remux(path: str, *args: Any) -> None:
        # apply, dropped tracks, and whether the file's identity was passed on
        state["events"].append(("remux", path, args[3], args[5], args[6] == fix.file_identity(episode)))

    state["tracks"] = [
        {"id": 1, "type": "audio", "properties": {"language": "fre"}},
        {"id": 2, "type": "subtitles", "properties": {"language": "fre", "codec_id": "S_TEXT/UTF8"}},
        {"id": 3, "type": "subtitles", "properties": {"language": "eng", "codec_id": "S_HDMV/PGS"}},
    ]

    def mkv(*args: str, allow_warnings: bool = True) -> str:
        if args[0] == "mkvextract":
            state["events"].append(("extract", args[3:]))
            for spec in args[3:]:
                Path(spec.split(":", 1)[1]).write_bytes(b"pgs")
            return ""
        return json.dumps({"container": {"type": "Matroska"}, "tracks": state["tracks"]})

    monkeypatch.setattr(audit, "HOST_MEDIA", str(media) + "/")
    monkeypatch.setattr(audit, "connect", lambda _db: None)
    state["items"] = items
    monkeypatch.setattr(audit, "policy_items", lambda _conn: iter(items))
    monkeypatch.setattr(audit, "load_config", lambda: {"bazarr": "b"})
    monkeypatch.setattr(audit, "bazarr_request", bazarr)
    monkeypatch.setattr(fix, "SUBTITLE_BACKUPS", backups)
    monkeypatch.setattr(fix, "mkv", mkv)
    monkeypatch.setattr(fix, "remux_one", remux)
    return state


def drop_args(apply: bool) -> argparse.Namespace:
    return argparse.Namespace(
        paths=[], bazarr_profile="French", allow_packet_delta=0, allow_warnings=False, apply=apply
    )


def test_cmd_drop_english_subs_changes_nothing_without_apply(french_library: dict[str, Any]) -> None:
    fix.cmd_drop_english_subs(drop_args(apply=False))
    assert french_library["sidecar"].exists()
    assert french_library["events"] == [("remux", "/media/TV/Bref/e1.mkv", False, [3], True)]


def test_cmd_drop_english_subs_sets_bazarr_first_and_keeps_what_it_removes(
    french_library: dict[str, Any],
) -> None:
    fix.cmd_drop_english_subs(drop_args(apply=True))
    backups: Path = french_library["backups"]
    assert french_library["events"] == [
        ("bazarr", {"seriesid": [9], "profileid": ["2"]}),
        ("extract", (f"3:{backups}/TV/Bref/e1.track3.eng.sup",)),
        ("remux", "/media/TV/Bref/e1.mkv", True, [3], True),
    ]
    assert not french_library["sidecar"].exists()
    assert (backups / "TV/Bref/e1.en.srt").read_text() == "1\n"


@pytest.mark.parametrize(
    ("original", "audio", "reason"),
    [
        # An unknown original language lets the default flag decide the audio:
        # Jellyfin's database is not enough to delete on.
        (None, "fre", "original language unknown, not French"),
        ("cn", "fre", "original language cn, not French"),
        # The file was replaced since Jellyfin read it.
        ("fre", "eng", "the file has no French audio track now"),
    ],
)
def test_cmd_drop_english_subs_needs_a_french_original_and_french_audio_on_disk(
    french_library: dict[str, Any], capsys: pytest.CaptureFixture[str], original: str | None, audio: str, reason: str
) -> None:
    french_library["items"][0] = french_library["items"][0]._replace(original_language=original)
    french_library["tracks"][0]["properties"]["language"] = audio
    fix.cmd_drop_english_subs(drop_args(apply=True))
    assert [e for e in french_library["events"] if e[0] != "bazarr"] == []
    assert french_library["sidecar"].exists()
    out = capsys.readouterr().out
    assert f"skipped: {reason}" in out
    assert "0 items changed, 1 skipped, 0 failed" in out


def test_cmd_drop_english_subs_reports_what_it_could_not_remove(
    french_library: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    french_library["tracks"][2]["properties"]["codec_id"] = "S_KATE"
    with pytest.raises(SystemExit):
        fix.cmd_drop_english_subs(drop_args(apply=True))
    assert "failed: subtitle track 3: no backup format for S_KATE" in capsys.readouterr().out
    assert not [e for e in french_library["events"] if e[0] == "remux"]
    assert french_library["sidecar"].exists()  # refused before anything moved


def test_english_sidecars_leave_shared_and_outside_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit, "HOST_MEDIA", str(tmp_path) + "/")
    (tmp_path / "Film").mkdir()
    for name in ("film.idx", "film.sub", "film.en.srt"):
        (tmp_path / "Film" / name).write_text("x")
    film = item(
        "/media/Film/film.mkv", "fre",
        stream("sub:eng", path="/media/Film/film.idx"), stream("sub:fre", path="/media/Film/film.idx"),
        stream("sub:eng", path="/media/Film/film.en.srt"), stream("sub:eng", path="/media/Film/film.en.srt"),
        stream("sub:eng", path="/config/metadata/film.en.srt"),
    )  # fmt: skip
    files, notes = fix.english_sidecars(film)
    assert files == [tmp_path / "Film/film.en.srt"]
    assert notes == [
        "/config/metadata/film.en.srt is outside the media root; left alone",
        "film.idx also holds fre subtitles; left alone",
    ]
    vobsub = item("/media/Film/film.mkv", "fre", stream("sub:eng", path="/media/Film/film.idx"))
    assert fix.english_sidecars(vobsub) == ([tmp_path / "Film/film.idx", tmp_path / "Film/film.sub"], [])


def test_cmd_drop_english_subs_skips_items_bazarr_does_not_list(
    french_library: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    french_library["items"][0] = french_library["items"][0]._replace(path="/media/Movies/Film/film.mkv")
    fix.cmd_drop_english_subs(drop_args(apply=True))
    assert "skipped: no Bazarr title covers it" in capsys.readouterr().out
    assert french_library["events"] == []


def test_cmd_drop_english_subs_reruns_before_a_rescan(
    french_library: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    fix.cmd_drop_english_subs(drop_args(apply=True))
    french_library["events"].clear()
    french_library["tracks"].pop()  # the remux removed the embedded track; Jellyfin still lists both
    fix.cmd_drop_english_subs(drop_args(apply=True))
    out = capsys.readouterr().out
    assert "e1.en.srt already moved" in out
    assert "0 items changed, 1 skipped, 0 failed" in out
    assert [e for e in french_library["events"] if e[0] != "bazarr"] == []


def test_cmd_drop_english_subs_needs_the_bazarr_profile(french_library: dict[str, Any]) -> None:
    args = drop_args(apply=True)
    args.bazarr_profile = "Français"
    with pytest.raises(RuntimeError, match='no language profile named "Français"'):
        fix.cmd_drop_english_subs(args)
    assert french_library["sidecar"].exists()
    assert french_library["events"] == []


def test_cmd_drop_english_subs_skips_titles_bazarr_keeps_english(
    french_library: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    french_library["items"].append(item("/media/TV/Bref/e2.mkv", "eng"))  # an English episode
    fix.cmd_drop_english_subs(drop_args(apply=True))
    assert french_library["events"] == []
    assert french_library["sidecar"].exists()
    assert "0 items changed, 1 skipped, 0 failed" in capsys.readouterr().out


def test_cmd_drop_english_subs_classifies_titles_beyond_the_given_paths(
    french_library: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    french_library["items"].append(item("/media/TV/Bref/e2.mkv", "eng"))
    args = drop_args(apply=True)
    args.paths = ["/media/TV/Bref/e1.mkv"]  # only the French episode of a mixed series
    fix.cmd_drop_english_subs(args)
    assert french_library["events"] == []
    out = capsys.readouterr().out
    assert "1 of 2 items play French; Bazarr profile left alone" in out
    assert "0 items changed, 1 skipped, 0 failed" in out
