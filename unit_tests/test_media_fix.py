"""Unit tests for roles/media_tools/files/media_fix.py."""

import argparse
from pathlib import Path
from typing import Any

import pytest
from conftest import load_repo_module

audit = load_repo_module("roles/media_tools/files/media_audit.py", name="media_audit")
fix = load_repo_module("roles/media_tools/files/media_fix.py", name="media_fix")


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


def test_propedit_args_orders_tracks() -> None:
    assert fix.propedit_args("/m/a.mkv", {4: ["flag-default=1"], 2: ["flag-default=0", "language=eng"]}) == [
        "mkvpropedit", "--quiet", "/m/a.mkv",
        "--edit", "track:@2", "--set", "flag-default=0", "--set", "language=eng",
        "--edit", "track:@4", "--set", "flag-default=1",
    ]  # fmt: skip


def test_paths_and_rates() -> None:
    assert fix.container_path("/mnt/media/TV/a.mkv") == "/media/TV/a.mkv"
    assert fix.container_path("/media/TV/a.mkv") == "/media/TV/a.mkv"
    assert fix.parse_rate("30000/1001") == (30000, 1001)
    assert fix.parse_rate("25") == (25, 1)
    assert fix.default_duration_ns((24000, 1001)) == 41708333
    assert fix.default_duration_ns((30000, 1001)) == 33366667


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


def test_cmd_dovi_patches_one_nibble_only_with_apply(dovi_file: Path) -> None:
    before = dovi_file.read_bytes()
    fix.cmd_dovi(argparse.Namespace(path=str(dovi_file), set=1, expect=6, apply=False))
    assert dovi_file.read_bytes() == before
    fix.cmd_dovi(argparse.Namespace(path=str(dovi_file), set=1, expect=6, apply=True))
    after = dovi_file.read_bytes()
    assert [i for i, (a, b) in enumerate(zip(before, after, strict=True)) if a != b] == [before.index(b"\x60")]
    [(_kind, _offset, record)] = fix.dovi_records(str(dovi_file))
    assert record[4] == 0x10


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


def test_convert_subtitle_refuses_bytes_invalid_in_the_encoding(tmp_path: Path) -> None:
    sub = tmp_path / "e1.srt"
    sub.write_bytes(b"\x81\x8d")
    with pytest.raises(UnicodeDecodeError):
        fix.convert_subtitle(sub, "e1.srt", "cp1252", tmp_path / "b", apply=True)
    assert sub.read_bytes() == b"\x81\x8d"


def release(title: str, score: int, episodes: list[int] | None = None, **extra: Any) -> dict[str, Any]:
    return {"title": title, "customFormatScore": score, "episodeNumbers": episodes or [], "guid": title} | extra


def test_pick_releases_prefers_season_packs_and_skips_excluded_titles() -> None:
    releases = [
        release("Show.S01E01.DVDRip.XviD-OLD", 9000, [1]),
        release("Show.S01E01.1080p.WEB.h264-NEW", 5000, [1]),
        release("Show.S01.1080p.BluRay.x264-PACK", 100, fullSeason=True),
        release("Show.S01E02.720p.HDTV.x264-REJ", 8000, [2], rejections=["Release is in the blocklist"]),
    ]
    assert [r["title"] for r in fix.pick_releases(releases, {1, 2}, fix.DEFAULT_EXCLUDE)] == [
        "Show.S01.1080p.BluRay.x264-PACK"
    ]


def test_pick_releases_covers_episodes_and_accepts_upgrade_only_rejections() -> None:
    releases = [
        release(
            "Show.S01E01.1080p.WEB.x264-A",
            50,
            [1],
            rejections=["Existing file on disk is of equal or higher preference"],
        ),
        release("Show.S01E01.720p.WEB.x264-B", 10, [1]),
        release("Show.S01E02.Hi10P.1080p-C", 90, [2]),
        release("Show.S01E02.1080p.10bit.x264-D", 80, [2]),
    ]
    assert [r["title"] for r in fix.pick_releases(releases, {1, 2}, fix.DEFAULT_EXCLUDE)] == [
        "Show.S01E01.1080p.WEB.x264-A"
    ]


def test_pick_releases_for_a_movie_takes_the_single_best() -> None:
    releases = [release("Film.2005.DivX-X", 999, []), release("Film.2005.1080p-Y", 1), release("Film.2005.720p-Z", 0)]
    assert fix.pick_releases(releases, None, fix.DEFAULT_EXCLUDE) == [releases[1]]
