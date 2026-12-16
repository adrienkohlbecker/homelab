#!/usr/bin/env python3
"""Repairs for issues media_audit reports, without re-encoding anything.

Every subcommand that changes files prints its plan and changes nothing unless
given --apply. Paths may be host paths (/mnt/media/...) or the container paths
Jellyfin and the arrs use (/media/...). The media dataset has no snapshots, so
a remux checks every track survived, with its language, codec, and packets,
before it replaces the source.

  tracks     default/forced flags: original-language audio default (from
             Sonarr/Radarr), no default or forced subtitles outside the kept
             languages; the hearing-impaired flag on subtitles titled SDH/HI/CC
  fps        set the Matroska video DefaultDuration (the frame rate players read)
  remux      repackage into Matroska (MP4, MPEG-TS, mislabelled files), optionally
             setting the frame rate and track language
  dovi       show or patch the Dolby Vision BL signal compatibility id
  subtitles  re-encode non-UTF-8 sidecar subtitles as UTF-8 (originals kept
             under /var/lib/media_audit/subtitle_backups)
  hi         add the hi flag to sidecar subtitles that read as hearing-impaired
             (a.en.srt -> a.en.hi.srt), so Jellyfin and Bazarr know
  replace_hi ask Bazarr for a normal subtitle wherever a language has only
             hearing-impaired ones: sidecar, embedded, or an HI download that
             Bazarr's remove_HI mod saved under a normal name (its history still
             records the download as HI). The search is non-HI
             only because Bazarr's profile lists a non-HI item for each language
             before its HI fallback (notes: runbooks/bazarr_config.md). A normal
             subtitle lands beside the HI one; nothing is deleted.
  redownload_subs
             replace the sidecar subtitles media_audit lists under
             subtitle_timing: Bazarr blacklists the file (when it downloaded
             it) and deletes it, then searches for another; one it did not
             download is deleted and searched for again. Bazarr syncs the new
             subtitle to the audio.
  trickplay  delete trickplay folders whose media file is gone
  redownload have Sonarr/Radarr replace what no repair fixes (Xvid, AVI,
             decode errors). It never deletes the current file: --apply runs
             the arr's own search, which grabs only a release its quality
             profile prefers, so without one the file stays until RSS finds an
             upgrade (if the cutoff is unmet) or the profile changes.
             Unmonitored items are skipped unless --monitor (unmonitoring may
             be deliberate).
  rescan     ask Sonarr, Radarr, Jellyfin, and Bazarr to rescan after changes
  drop_english_subs
             remove English subtitles from items playing French audio: their
             series or movie gets Bazarr's French-only profile first (so Bazarr
             does not fetch English again), English sidecars move under
             /var/lib/media_audit/subtitle_backups, and embedded English
             tracks are saved there too, then remuxed out (verified like
             remux). Only items whose original language is French and
             whose file still has French audio are touched.
  users      set every Jellyfin user to original-language audio and English
             subtitles always on
  metadata   refresh movies and series Jellyfin has no original language for
"""

import argparse
import collections
import fcntl
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

import media_audit as audit

SECONDARY_AUDIO = audit.SECONDARY_AUDIO


def container_path(path: str) -> str:
    return audit.CONTAINER_MEDIA + path.removeprefix(audit.HOST_MEDIA) if path.startswith(audit.HOST_MEDIA) else path


def parse_rate(rate: str) -> tuple[int, int]:
    num, _, den = rate.partition("/")
    return int(num), int(den or 1)


def default_duration_ns(rate: tuple[int, int]) -> int:
    return round(1e9 * rate[1] / rate[0])


def mkv(*args: str, allow_warnings: bool = True) -> str:
    """Run an MKVToolNix command and return its output.

    Exit status 1 means warnings only: printed, or an error unless
    allow_warnings. Anything else, a signal's negative status included, fails.
    """
    result = subprocess.run(list(args), capture_output=True, text=True, check=False)
    output = f"{result.stdout.strip()} {result.stderr.strip()}".strip()
    if result.returncode == 1 and allow_warnings:
        print(f"    {args[0]} warnings: {output}", file=sys.stderr)
    elif result.returncode:
        raise RuntimeError(f"{args[0]} exited {result.returncode}: {output}")
    return result.stdout


# --- safe file replacement ------------------------------------------------------
# The media tree is written by Sonarr, Radarr, Bazarr, and Transmission while
# a repair runs, and the dataset has no snapshots: every rewrite goes through a
# unique temp file, refuses symlinks, and backs off if the source changed.

FileIdentity = tuple[int, int, int, int]


def file_identity(path: Path) -> FileIdentity:
    stat = path.lstat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def regular_file(path: Path) -> FileIdentity:
    """The identity of a regular file in the media tree.

    Refuses symlinks, a path through a symlinked folder or "..", and
    anything outside the media root: this runs as root on paths that come
    from Jellyfin's database and the arrs.
    """
    if path.is_symlink() or not path.is_file():
        raise RuntimeError(f"{path}: not a regular file; left alone")
    real = os.path.realpath(path)
    if ".." in path.parts or real != os.path.abspath(path):
        raise RuntimeError(f"{path}: reached through a symlink or ..; left alone")
    if not real.startswith(os.path.realpath(audit.HOST_MEDIA) + os.sep):
        raise RuntimeError(f"{path}: outside {audit.HOST_MEDIA}; left alone")
    return file_identity(path)


def note_hardlinks(path: Path) -> None:
    """Say when an in-place edit also changes other names of the file, such as a seeding torrent's."""
    links = path.stat().st_nlink
    if links > 1:
        print(f"    note: {path.name} has {links - 1} other hard link(s), which the edit changes too")


def check_unchanged(path: Path, identity: FileIdentity) -> None:
    if file_identity(path) != identity:
        raise RuntimeError(f"{path} changed while it was processed; left alone")


def sibling_temp(path: Path, suffix: str) -> Path:
    """A new, uniquely named empty file beside path, hidden so library scans skip it."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=suffix)
    os.close(fd)
    return Path(name)


def copy_ownership(source: Path, target: Path) -> None:
    stat = source.stat()
    os.chown(target, stat.st_uid, stat.st_gid)
    os.chmod(target, stat.st_mode & 0o7777)


def link_no_clobber(source: Path, target: Path) -> None:
    """Rename source to target, raising FileExistsError instead of replacing target."""
    os.link(source, target)
    source.unlink()


# --- tracks -------------------------------------------------------------------


def track_language(track: dict[str, Any]) -> str:
    """A track's language from `mkvmerge -J` output, as ISO 639-2/B ("und" when untagged).

    The BCP 47 tag (language_ietf) wins over the legacy one when both are
    set, as Matroska (RFC 9559) requires.
    """
    props = track["properties"]
    ietf = (props.get("language_ietf") or "").partition("-")[0]
    if ietf and ietf.lower() != "und":
        return audit.jellyfin_language(ietf) or "und"
    return audit.normalise_language(props.get("language"))


def conflicting_language(track: dict[str, Any]) -> bool:
    """True when a track's legacy and BCP 47 language tags name different languages."""
    props = track["properties"]
    legacy = audit.normalise_language(props.get("language"))
    return legacy not in audit.UNTAGGED and props.get("language_ietf") is not None and legacy != track_language(track)


def plan_tracks(
    info: dict[str, Any], target: str | None, keep_subs: set[str], tag_single: bool
) -> tuple[dict[int, list[str]], list[str]]:
    """mkvpropedit edits, keyed by track number, and notes for one file's `mkvmerge -J` output.

    target: the original language (ISO 639-2/B). Its first main track becomes the
    only default audio when the current default is another language, a
    commentary or description track, or several tracks are default. tag_single: tag a lone untagged audio track with target.
    Subtitles outside keep_subs lose default and forced; untagged subtitle
    defaults go too when the audio default moves.
    """
    edits: dict[int, list[str]] = {}
    notes: list[str] = []

    def set_prop(track: dict[str, Any], prop: str, value: Any) -> None:
        # Track number, not UID: some muxers omit TrackUID.
        edits.setdefault(track["properties"]["number"], []).append(f"{prop}={value}")

    lang = track_language

    def secondary(track: dict[str, Any]) -> bool:
        return any(m in (track["properties"].get("track_name") or "").lower() for m in SECONDARY_AUDIO)

    audio = [t for t in info["tracks"] if t["type"] == "audio"]
    defaults = [t for t in audio if t["properties"].get("default_track")]
    audio_moved = False
    if target and (len(defaults) != 1 or lang(defaults[0]) != target or secondary(defaults[0])):
        main = [t for t in audio if lang(t) in (target, "mul") and not secondary(t)]
        if main:
            for track in audio:
                want = int(track is main[0])
                if int(bool(track["properties"].get("default_track"))) != want:
                    set_prop(track, "flag-default", want)
            audio_moved = bool(edits)
            if audio_moved:
                notes.append(f"audio default -> {lang(main[0])} track {main[0]['properties']['number']}")
        elif not all(lang(t) in audit.UNTAGGED for t in audio):
            # All-untagged audio gives nothing to choose between; only tag_single acts on it.
            notes.append(f"no {target} audio track; audio left alone")
    if target and tag_single and len(audio) == 1 and lang(audio[0]) in audit.UNTAGGED:
        set_prop(audio[0], "language", target)
        notes.append(f"untagged audio -> {target}")

    for track in (t for t in info["tracks"] if t["type"] == "subtitles"):
        props, sub_lang = track["properties"], lang(track)
        foreign = sub_lang not in keep_subs
        if props.get("forced_track") and foreign:
            set_prop(track, "flag-forced", 0)
            notes.append(f"{sub_lang} subtitle unforced")
        if props.get("default_track") and (foreign or (audio_moved and sub_lang in audit.UNTAGGED)):
            set_prop(track, "flag-default", 0)
            notes.append(f"{sub_lang} subtitle not default")
        if audit.is_hi_track_title(props.get("track_name")) and not props.get("flag_hearing_impaired"):
            set_prop(track, "flag-hearing-impaired", 1)
            notes.append(f"{sub_lang} subtitle flagged hearing-impaired")
    return edits, notes


def propedit_args(path: str, edits: dict[int, list[str]]) -> list[str]:
    args = ["mkvpropedit", "--quiet", path]
    for number, props in sorted(edits.items()):
        args += ["--edit", f"track:@{number}"]
        for prop in props:
            args += ["--set", prop]
    return args


def selected(path: str, wanted: list[str]) -> bool:
    """Whether path is one of the wanted files or folders (container paths); all paths when none are."""
    return not wanted or any(path == p or path.startswith(p.rstrip("/") + "/") for p in wanted)


def library_mkvs(prefixes: list[str]) -> Iterator[str]:
    conn = audit.connect(audit.JELLYFIN_DB)
    wanted = [container_path(p) for p in prefixes]
    for (path,) in conn.execute("select Path from items where Ext = 'mkv' order by Path"):
        if selected(path, wanted):
            yield path


def cmd_tracks(args: argparse.Namespace) -> None:
    arr = audit.ArrLibrary.fetch(audit.load_config())
    keep = {audit.normalise_language(c) for c in args.subtitle_languages.split(",")} | {"und"}
    changed = 0
    for path in library_mkvs(args.paths):
        name = arr.original_language(path)
        target = audit.LANGUAGE_CODES.get(name) if name else None
        host = audit.host_path(path)
        info = json.loads(mkv("mkvmerge", "-J", host))
        if info["container"]["type"] != "Matroska":
            print(f"{path}\n    skipped: {info['container']['type']}, not Matroska (media_fix remux)")
            continue
        edits, notes = plan_tracks(info, target, keep, args.tag_single_untagged)
        if notes:
            print(f"{path}\n    " + "; ".join(notes), flush=True)
        if edits:
            changed += 1
            if args.apply:
                regular_file(Path(host))
                note_hardlinks(Path(host))
                mkv(*propedit_args(host, edits))
    print(f"{changed} files {'changed' if args.apply else 'to change (rerun with --apply)'}")


# --- fps / remux --------------------------------------------------------------


class Track(NamedTuple):
    """One stream as ffprobe reads it."""

    kind: str  # video, audio, or subtitle
    codec: str
    language: str  # as normalise_language returns it
    packets: int


class Probe(NamedTuple):
    """What a remux must preserve."""

    tracks: list[Track]  # in file order; cover art and data streams excluded
    attachments: int
    duration: float
    matroska: bool


def probe_file(path: str) -> Probe:
    """Every track with its packet count, the attachments, and the duration, via Jellyfin's ffprobe (reads it whole)."""
    data = json.loads(
        subprocess.run(
            [
                *audit.FFPROBE, "-v", "error", "-of", "json", "-count_packets", "-show_entries",
                "stream=codec_type,codec_name,nb_read_packets:stream_tags=language:stream_disposition=attached_pic"
                ":format=duration,format_name",
                path,
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )  # fmt: skip
    # Cover art is a video stream with one packet that mkvmerge turns into an
    # attachment, and MP4 data streams (timecode, chapters) have no Matroska
    # track: neither is media to lose.
    tracks = [
        Track(
            s["codec_type"], s.get("codec_name", "?"), audit.normalise_language((s.get("tags") or {}).get("language")),
            int(s.get("nb_read_packets") or 0),
        )
        for s in data["streams"]
        if s.get("codec_type") in ("video", "audio", "subtitle")
        and not (s.get("disposition") or {}).get("attached_pic")
    ]  # fmt: skip
    if not any(t.kind == "video" for t in tracks):
        raise RuntimeError(f"{path}: no video stream")
    attachments = sum(
        1
        for s in data["streams"]
        if s.get("codec_type") == "attachment" or (s.get("disposition") or {}).get("attached_pic")
    )
    fmt = data["format"]
    return Probe(tracks, attachments, float(fmt["duration"]), "matroska" in fmt.get("format_name", ""))


def expected_probe(old: Probe, info: dict[str, Any], drop: list[int], language: str | None) -> Probe:
    """What a remux of old must give: drop (mkvmerge ids) gone, untagged tracks tagged language.

    info is the source's `mkvmerge -J` output, whose track list ffprobe's
    tracks follow. Raises RuntimeError when they do not line up, or a
    dropped id is not one of the file's subtitles.
    """
    tracks = list(old.tracks)
    if (drop or language) and len(info["tracks"]) != len(tracks):
        raise RuntimeError(f"mkvmerge lists {len(info['tracks'])} tracks, ffprobe {len(tracks)}; not matching them")
    ids = [t["id"] for t in info["tracks"]]
    for track_id in drop:
        if track_id not in ids or info["tracks"][ids.index(track_id)]["type"] != "subtitles":
            raise RuntimeError(f"track {track_id} is not a subtitle of this file")
    if language:
        for position, track in enumerate(info["tracks"]):
            if track_language(track) in audit.UNTAGGED:
                tracks[position] = tracks[position]._replace(language=audit.normalise_language(language))
    if drop:
        tracks = [t for t, track_id in zip(tracks, ids, strict=True) if track_id not in drop]
    return old._replace(tracks=tracks)


def remux_problem(expected: Probe, new: Probe, packet_delta: int) -> str | None:
    """Why a remux lost or changed something it should have kept, or None.

    Every expected track must come out in order with its type, language,
    codec, and packets; a subtitle's codec changes from MP4 (mov_text to
    SubRip), and packets are compared exactly (within packet_delta) only
    between Matroska files: another container can split audio frames
    differently, so its audio may differ by 1%. Attachments must survive,
    and durations may differ slightly: Matroska's includes the audio's tail.
    """

    def layout(probe: Probe) -> str:
        return ", ".join(f"{t.kind} {t.language}" for t in probe.tracks)

    if [(t.kind, t.language) for t in expected.tracks] != [(t.kind, t.language) for t in new.tracks]:
        return f"tracks [{layout(expected)}] expected, [{layout(new)}] written"
    for number, (old, now) in enumerate(zip(expected.tracks, new.tracks, strict=True)):
        if old.codec != now.codec and (old.kind != "subtitle" or expected.matroska):
            return f"track {number} ({old.kind}): codec {old.codec} -> {now.codec}"
        if old.kind == "video" or expected.matroska:
            slack = packet_delta
        elif old.kind == "audio":
            slack = max(packet_delta, old.packets // 100)
        else:
            continue
        if abs(old.packets - now.packets) > slack:
            return f"track {number} ({old.kind}): packets {old.packets} -> {now.packets}"
    if new.attachments < expected.attachments:
        return f"attachments {expected.attachments} -> {new.attachments}"
    if abs(expected.duration - new.duration) >= 3:
        return f"duration {expected.duration:.2f} -> {new.duration:.2f}"
    return None


def language_args(info: dict[str, Any], language: str) -> list[str]:
    """mkvmerge --language options tagging only the untagged tracks of `mkvmerge -J` output."""
    args = []
    for track in info["tracks"]:
        if track_language(track) in audit.UNTAGGED:
            args += ["--language", f"{track['id']}:{language}"]
    return args


def nearest_rate(path: str) -> tuple[int, int]:
    """The standard frame rate the file's packet timestamps measure, refusing to guess when none is close."""
    measured = audit.measured_fps(container_path(path))
    rate = audit.nearest_standard_fps(measured)
    if not rate:
        raise RuntimeError(f"{path}: measured {measured:.3f} fps, no clearly nearest standard rate; pass --rate")
    return rate


def cmd_fps(args: argparse.Namespace) -> None:
    for path in args.paths:
        host = audit.host_path(container_path(path))
        if Path(host).suffix.lower() != ".mkv":
            print(f"{path}: not Matroska; use media_fix remux --rate")
            continue
        rate = parse_rate(args.rate) if args.rate else nearest_rate(path)
        ns = default_duration_ns(rate)
        print(f"{path}: video DefaultDuration -> {ns} ns ({rate[0]}/{rate[1]} fps)")
        if args.apply:
            regular_file(Path(host))
            note_hardlinks(Path(host))
            mkv("mkvpropedit", "--quiet", host, "--edit", "track:v1", "--set", f"default-duration={ns}")


def remux_one(
    path: str,
    rate: tuple[int, int] | None,
    language: str | None,
    packet_delta: int,
    apply: bool,
    allow_warnings: bool = False,
    drop_subtitles: list[int] | None = None,
    inspected: FileIdentity | None = None,
) -> None:
    """Remux path into Matroska, replacing it only once every stream (but drop_subtitles, mkvmerge track ids) survived.

    mkvmerge warnings (exit 1) fail the remux unless allow_warnings: they
    often mean dropped or mangled data. inspected is the identity the file
    had when the caller chose drop_subtitles: a file replaced since then may
    number its tracks differently.
    """
    source = Path(audit.host_path(container_path(path)))
    identity = regular_file(source)
    if inspected and identity != inspected:
        raise RuntimeError(f"{source} changed since it was inspected; left alone")
    target = source.with_suffix(".mkv")
    if target != source and target.exists():
        raise RuntimeError(f"{target} already exists")
    info = json.loads(mkv("mkvmerge", "-J", str(source)))
    tags = language_args(info, language) if language else []
    drop = ["--subtitle-tracks", "!" + ",".join(map(str, drop_subtitles))] if drop_subtitles else []
    plan = source.name if target == source else f"{source.name} -> {target.name}"
    plan += f", {rate[0]}/{rate[1]} fps" if rate else ""
    plan += f", {len(tags) // 2} untagged tracks tagged {language}" if tags else ""
    plan += f", subtitle tracks {','.join(map(str, drop_subtitles))} dropped" if drop_subtitles else ""
    if not apply:
        print(f"would remux {plan}")
        return
    tmp = sibling_temp(source, ".remux.tmp")
    try:
        mkv("mkvmerge", "--quiet", "-o", str(tmp), *tags, *drop, str(source), allow_warnings=allow_warnings)
        if rate:
            ns = default_duration_ns(rate)
            mkv(
                "mkvpropedit", "--quiet", str(tmp), "--edit", "track:v1", "--set", f"default-duration={ns}",
                allow_warnings=False,
            )  # fmt: skip
        # Before the probe: mkstemp leaves the file root-only, which Jellyfin's ffprobe cannot read.
        copy_ownership(source, tmp)
        new = probe_file(container_path(str(tmp)))
        expected = expected_probe(probe_file(container_path(str(source))), info, drop_subtitles or [], language)
        problem = remux_problem(expected, new, packet_delta)
        if problem:
            raise RuntimeError(f"{source.name}: {problem}; source kept")
        check_unchanged(source, identity)
        if target == source:
            os.replace(tmp, target)
        else:
            link_no_clobber(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    if target != source:
        check_unchanged(source, identity)
        source.unlink()
        shutil.rmtree(source.with_suffix(".trickplay"), ignore_errors=True)
    print(f"remuxed {plan} ({len(new.tracks)} tracks verified)")


def cmd_remux(args: argparse.Namespace) -> None:
    rate = parse_rate(args.rate) if args.rate else None
    for path in args.paths:
        remux_one(path, rate, args.language, args.allow_packet_delta, args.apply, args.allow_warnings)


# --- dovi ---------------------------------------------------------------------


SEGMENT, TRACKS, TRACK_ENTRY = 0x18538067, 0x1654AE6B, 0xAE
BLOCK_ADDITION_MAPPING, ADD_ID_TYPE, ADD_ID_EXTRA = 0x41E4, 0x41E7, 0x41ED
DOVI_TYPES = {b"dvcC", b"dvvC", b"dvwC"}


def read_vint(f: Any, keep_marker: bool) -> tuple[int, bool]:
    first = f.read(1)
    if not first:
        raise EOFError
    length = next((n for n in range(1, 9) if first[0] & (0x80 >> (n - 1))), 0)
    if not length:
        raise ValueError(f"bad EBML vint at {f.tell() - 1}")
    value = first[0] if keep_marker else first[0] & (0xFF >> length)
    for byte in f.read(length - 1):
        value = (value << 8) | byte
    return value, not keep_marker and value == (1 << (7 * length)) - 1


def children(f: Any, end: int) -> Iterator[tuple[int, int, int]]:
    while f.tell() < end:
        element, _ = read_vint(f, keep_marker=True)
        size, unknown = read_vint(f, keep_marker=False)
        start = f.tell()
        stop = end if unknown else start + size
        yield element, start, stop
        f.seek(stop)


def dovi_records(path: str) -> Iterator[tuple[str, int, bytes]]:
    """(type, file offset, bytes) of each Dolby Vision configuration record in the track headers.

    mkvpropedit cannot edit BlockAdditionMapping, so this walks the EBML tree itself.
    """
    with open(path, "rb") as f:
        for element, start, stop in children(f, os.fstat(f.fileno()).st_size):
            if element != SEGMENT:
                continue
            f.seek(start)
            for child, c_start, c_stop in children(f, stop):
                if child != TRACKS:
                    continue
                f.seek(c_start)
                for entry, e_start, e_stop in children(f, c_stop):
                    if entry != TRACK_ENTRY:
                        continue
                    f.seek(e_start)
                    for field, m_start, m_stop in children(f, e_stop):
                        if field != BLOCK_ADDITION_MAPPING:
                            continue
                        here = f.tell()
                        f.seek(m_start)
                        kind, extra = None, None
                        for sub, s_start, s_stop in children(f, m_stop):
                            pos = f.tell()
                            f.seek(s_start)
                            if sub == ADD_ID_TYPE:
                                kind = int.from_bytes(f.read(s_stop - s_start), "big")
                            elif sub == ADD_ID_EXTRA:
                                extra = (s_start, f.read(s_stop - s_start))
                            f.seek(pos)
                        name = kind.to_bytes(4, "big") if kind else None
                        if name in DOVI_TYPES and extra:
                            yield name.decode(), extra[0], extra[1]
                        f.seek(here)
                    f.seek(e_stop)
                return
            return


def describe_dovi(record: bytes) -> str:
    profile = record[2] >> 1
    level = ((record[2] & 1) << 5) | (record[3] >> 3)
    rpu, el, bl = (record[3] >> 2) & 1, (record[3] >> 1) & 1, record[3] & 1
    return (
        f"v{record[0]}.{record[1]} profile={profile} level={level} rpu={rpu} el={el} bl={bl} "
        f"bl_compat_id={record[4] >> 4}"
    )


def probe_colour(path: str) -> tuple[str, str, str]:
    """(transfer, primaries, matrix) of the first video stream via Jellyfin's ffprobe."""
    stream = json.loads(
        subprocess.run(
            [
                *audit.FFPROBE, "-v", "error", "-of", "json", "-select_streams", "v:0",
                "-show_entries", "stream=color_transfer,color_primaries,color_space", path,
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )["streams"][0]  # fmt: skip
    return stream.get("color_transfer", ""), stream.get("color_primaries", ""), stream.get("color_space", "")


def cmd_dovi(args: argparse.Namespace) -> None:
    path = audit.host_path(container_path(args.path))
    records = list(dovi_records(path))
    if not records:
        sys.exit("no Dolby Vision configuration record found")
    for kind, offset, record in records:
        print(f"{kind} @ {offset}: {record.hex()} -> {describe_dovi(record)}")
    if args.set is None:
        return
    if args.expect is None:
        sys.exit("--set needs --expect OLD")
    if len(records) != 1:
        sys.exit(f"expected one record, found {len(records)}; not patching")
    _kind, offset, record = records[0]
    if record[4] >> 4 != args.expect:
        sys.exit(f"bl_compat_id is {record[4] >> 4}, not {args.expect}; not patching")
    # A compat id that names an HDR base layer only counts as valid Dolby
    # Vision when the base layer's colour tags agree; patching the id alone
    # would leave Jellyfin classing the file as invalid.
    transfer = audit.dv_expected_transfer(record[2] >> 1, args.set)
    if transfer:
        tags = probe_colour(container_path(args.path))
        if tuple(tag.lower() for tag in tags) != (transfer, "bt2020", "bt2020nc"):
            sys.exit(
                f"colour tags {'/'.join(tags)} do not match compat {args.set} "
                f"({transfer}/bt2020/bt2020nc); Jellyfin would still mark it invalid, not patching"
            )
    old, new = record[4], (args.set << 4) | (record[4] & 0x0F)
    if not args.apply:
        print(f"would patch byte {offset + 4}: {old:#04x} -> {new:#04x}")
        return
    regular_file(Path(path))
    note_hardlinks(Path(path))
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    try:
        if os.pread(fd, 1, offset + 4)[0] != old:
            sys.exit("byte changed under us; not patching")
        os.pwrite(fd, bytes([new]), offset + 4)
        os.fsync(fd)
    finally:
        os.close(fd)
    print(f"patched byte {offset + 4}: {old:#04x} -> {new:#04x} (undo: --set {args.expect} --expect {args.set})")


# --- subtitles ----------------------------------------------------------------

SUBTITLE_BACKUPS = Path("/var/lib/media_audit/subtitle_backups")
# Windows Western (cp1252) is the usual legacy encoding of French and English
# subtitles; in another language it decodes without error but to mojibake.
CP1252_LANGUAGES = {"fr", "fre", "fra", "french", "en", "eng", "english"}


def subtitle_encoding(data: bytes, tokens: list[str], explicit: str | None) -> str | None:
    """The encoding to read a non-UTF-8 sidecar with, or None when the operator must name one.

    data is the start of the file, tokens what its name adds to its video's
    (audit.sidecar_tokens). A UTF-16/32 byte order mark decides; then NULs
    in every other byte, UTF-16 without one; then --encoding; then cp1252
    for a French or English sidecar.
    """
    unicode = audit.unicode_encoding(data)
    if unicode:
        return unicode
    if explicit:
        return explicit
    return "cp1252" if set(tokens) & CP1252_LANGUAGES else None


def versioned_backup(backup: Path) -> Path:
    """Create backup, or backup.1, backup.2, ... when taken, as an empty file for the caller to fill.

    Creating it (O_EXCL) reserves the name, so two runs never write the same backup.
    """
    if ".." in backup.parts:
        raise RuntimeError(f"{backup}: .. in a backup path")
    backup.parent.mkdir(parents=True, exist_ok=True)
    for n in itertools.count():
        candidate = backup.with_name(f"{backup.name}.{n}") if n else backup
        try:
            os.close(os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            continue  # an earlier backup of the same file holds the name
        return candidate
    raise AssertionError("unreachable")


def convert_subtitle(path: Path, rel: str, encoding: str, backup_root: Path, apply: bool) -> str:
    """Re-encode one sidecar subtitle as UTF-8, keeping the original under backup_root/rel.

    Raises UnicodeDecodeError when the bytes are not valid in `encoding`, and
    ValueError when the text decodes to NULs (UTF-16 read as a single-byte encoding).
    """
    identity = regular_file(path)
    text = path.read_bytes().decode(encoding)
    if "\x00" in text:
        raise ValueError(f"decodes to NUL characters in {encoding}")
    sample = next((line.strip() for line in text.splitlines() if not line.isascii()), "")
    if not apply:
        return f"would convert {rel} from {encoding}: {sample[:70]}"
    shutil.copy2(path, versioned_backup(backup_root / rel))
    tmp = sibling_temp(path, ".utf8.tmp")
    try:
        # newline="" keeps the original line endings.
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        check_unchanged(path, identity)
        copy_ownership(path, tmp)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return f"converted {rel} from {encoding}: {sample[:70]}"


def cmd_subtitles(args: argparse.Namespace) -> None:
    root = audit.HOST_MEDIA
    failed = 0
    for rel, video in audit.non_utf8_subtitles(root, audit.library_videos(audit.connect(audit.JELLYFIN_DB))):
        path = Path(root) / rel
        with open(path, "rb") as f:
            head = f.read(4096)
        encoding = subtitle_encoding(head, audit.sidecar_tokens(str(path), video), args.encoding)
        if not encoding:
            failed += 1
            print(f"skipped {rel}: not French or English by its name; pass --encoding")
            continue
        try:
            print(convert_subtitle(path, rel, encoding, SUBTITLE_BACKUPS, args.apply))
        except UnicodeDecodeError as error:
            failed += 1
            print(f"skipped {rel}: not valid {encoding} ({error.reason} at byte {error.start})")
        except ValueError as error:
            failed += 1
            print(f"skipped {rel}: {error}")
    if failed:
        sys.exit(f"{failed} files need another --encoding")


# --- hearing-impaired subtitles -------------------------------------------------


def hi_name(name: str) -> str:
    """The sidecar name with an hi flag before the extension: a.en.srt -> a.en.hi.srt."""
    stem, suffix = os.path.splitext(name)
    return f"{stem}.hi{suffix}"


def cmd_hi(args: argparse.Namespace) -> None:
    root = Path(audit.HOST_MEDIA)
    found = audit.unflagged_hi_subtitles(str(root), audit.library_videos(audit.connect(audit.JELLYFIN_DB)))
    for rel, marked, total in found:
        source = root / rel
        target = source.with_name(hi_name(source.name))
        try:
            identity = regular_file(source)
        except RuntimeError as error:
            print(f"skipped {error}")
            continue
        if target.exists():
            print(f"skipped {rel}: {target.name} exists")
            continue
        print(f"{'renamed' if args.apply else 'would rename'} {rel} -> {target.name} ({marked} of {total} cues)")
        if args.apply:
            check_unchanged(source, identity)
            link_no_clobber(source, target)
    if found:
        print("then: media_fix rescan" if args.apply else "dry run: rerun with --apply to rename")


def cmd_replace_hi(args: argparse.Namespace) -> None:
    base = audit.load_config()["bazarr"]
    french = audit.french_paths(audit.policy_items(audit.connect(audit.JELLYFIN_DB)))
    searches = audit.hi_only_subtitles(base, args.languages.split(","), french)
    for item, language in searches:
        print(f"{'searching' if args.apply else 'would search'} {language} for {item.label}")
        if args.apply:
            body = item.ids | {"language": language, "forced": "False", "hi": "False"}
            audit.bazarr_request(base, f"{item.endpoint}/subtitles", "PATCH", body)
    print(f"{len(searches)} hearing-impaired-only subtitles"
          + ("; searches queued in Bazarr" if args.apply else " (rerun with --apply to search)"))  # fmt: skip


# Providers Bazarr renamed (RENAMED_PROVIDERS in its app/config.py). History keeps
# the old name, but a blacklist entry only filters the provider's current name.
RENAMED_PROVIDERS = {"gestdown": "subvault", "animetosho_xyz": "animetosho_net"}


def subtitle_flag(subtitle: dict[str, Any], key: str) -> str:
    return "True" if subtitle.get(key) else "False"


def cmd_redownload_subs(args: argparse.Namespace) -> None:
    base = audit.load_config()["bazarr"]
    runtimes = audit.video_runtimes(audit.connect(audit.JELLYFIN_DB))
    targets = {
        container_path(audit.HOST_MEDIA + rel): problem
        for rel, problem in audit.subtitle_timing(audit.HOST_MEDIA, runtimes)
    }
    downloads = audit.latest_downloads(audit.bazarr_history(base))
    french = audit.french_paths(audit.policy_items(audit.connect(audit.JELLYFIN_DB)))
    found = 0
    for item in audit.bazarr_items(base):
        for subtitle in item.subtitles:
            path = subtitle.get("path")
            if path not in targets:
                continue
            if subtitle["code2"] == "en" and item.path in french:
                # Searching would bring English back to French audio.
                print(f"skipped {path} ({targets.pop(path)}): English on French audio; media_fix drop_english_subs")
                continue
            found += 1
            download = downloads.get(path)
            if download and not (download.get("provider") and download.get("subs_id")):
                download = None  # Bazarr can only blacklist a subtitle it knows the provider id of
            provider = RENAMED_PROVIDERS.get(download["provider"], download["provider"]) if download else None
            how = f"blacklist {provider}" if download else "delete"
            print(f"{'replacing' if args.apply else 'would replace'} {item.label} {subtitle['code2']}"
                  f" ({targets.pop(path)}): {how} and search")  # fmt: skip
            if not args.apply:
                continue
            # Bazarr deletes the file either way; a wrong timing diagnosis must stay recoverable.
            print(f"    saved as {copy_to_backups(Path(audit.host_path(path)), SUBTITLE_BACKUPS)}")
            if download:
                # Bazarr deletes the file and searches the item's missing languages before it answers.
                body = item.ids | {
                    "provider": provider,
                    "subs_id": download["subs_id"],
                    "language": subtitle["code2"],
                    "subtitles_path": path,
                }
                audit.bazarr_request(base, f"{item.endpoint}/blacklist", "POST", body, timeout=600)
            else:
                flags = {"forced": subtitle_flag(subtitle, "forced"), "hi": subtitle_flag(subtitle, "hi")}
                body = item.ids | {"language": subtitle["code2"]} | flags
                audit.bazarr_request(base, f"{item.endpoint}/subtitles", "DELETE", body | {"path": path})
                audit.bazarr_request(base, f"{item.endpoint}/subtitles", "PATCH", body | {"hi": "False"}, timeout=600)
    for path in sorted(targets):
        print(f"skipped {path}: not indexed by Bazarr")
    print(f"{found} subtitles" + ("; rerun media_audit once Bazarr is done" if args.apply else " (rerun with --apply)"))


# --- trickplay / rescan -------------------------------------------------------


def cmd_trickplay(args: argparse.Namespace) -> None:
    stale = audit.orphan_trickplay(audit.HOST_MEDIA)
    for folder in stale:
        print(("removing " if args.apply else "would remove ") + folder)
        if args.apply:
            shutil.rmtree(os.path.join(audit.HOST_MEDIA, folder))
    print(f"{len(stale)} stale trickplay folders")


# --- redownload ---------------------------------------------------------------

# Audit findings no header edit or remux can fix, as path queries over the audit's views.
# Hi10P is deliberately absent: 8-bit re-releases of 10-bit anime often band
# worse, and clients decode it in software, so it stays informational.
# (path, title, show, the check's own audit line for the file): an accepted
# pattern of the check may match any of the last three. Grouped sections
# print one line per group, rebuilt here per file with window functions.
REDOWNLOAD_QUERIES = {
    "video_codec": """select i.Path, i.Title, i.Show,
                             v.Codec || coalesce(' ' || nullif(v.Profile, ''), '') || ': '
                             || count(*) over g || ' -- e.g. ' || min(i.Title) over g
                      from items i join v on v.ItemId = i.Id where v.Codec not in ('h264', 'hevc', 'vp9')
                      window g as (partition by v.Codec, v.Profile)""",
    "container": """select Path, Title, Show, Show || ': ' || Ext || ' x' || count(*) over (partition by Show, Ext)
                    from items where Ext not in ('mkv', 'mp4', 'm4v')""",
    "dv_el": f"""select i.Path, i.Title, i.Show, i.Title || ' -- P7' from items i join v on v.ItemId = i.Id
                where {audit.DV_EL}""",
}


def audit_paths(keys: list[str], accepted: audit.Accepted) -> list[str]:
    """The files the audit's checks keys report, less those their accepted findings keep.

    A file is kept when one of its check's accepted patterns matches its
    title, its show, its path, or its finding line where the check lists one
    per file: the operator accepted it, so it is not replaced.
    """
    conn = audit.connect(audit.JELLYFIN_DB)
    paths: set[str] = set()
    for key in keys:
        patterns = accepted.get(key, [])
        if key == "decode_errors":
            cache = audit.load_decode_cache(audit.DECODE_CACHE)
            errors = audit.current_decode_errors(audit.existing_paths(conn), cache, audit.file_signature)
            rows = [(path, "", "", f"{path} -- {error}") for path, error in errors.items()]
        else:
            rows = conn.execute(REDOWNLOAD_QUERIES[key]).fetchall()
        paths |= {row[0] for row in rows if not any(p.search(text) for p in patterns for text in row if text)}
    return sorted(paths)


def sonarr_targets(base: str, paths: set[str]) -> dict[tuple[int, int], list[dict[str, Any]]]:
    """Episodes whose file is one of paths, grouped by (series id, season)."""
    targets: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for series in audit.arr_get("sonarr", base, "/series"):
        prefix = series["path"].rstrip("/") + "/"
        if not any(path.startswith(prefix) for path in paths):
            continue
        files = {
            f["id"]: f
            for f in audit.arr_get("sonarr", base, f"/episodefile?seriesId={series['id']}")
            if f["path"] in paths
        }
        for episode in audit.arr_get("sonarr", base, f"/episode?seriesId={series['id']}"):
            if episode.get("episodeFileId") in files:
                episode["file"] = files[episode["episodeFileId"]]
                episode["seriesTitle"] = series["title"]
                episode["seriesMonitored"] = series["monitored"]
                targets.setdefault((series["id"], episode["seasonNumber"]), []).append(episode)
    return targets


def radarr_targets(base: str, paths: set[str]) -> list[dict[str, Any]]:
    return [m for m in audit.arr_get("radarr", base, "/movie") if (m.get("movieFile") or {}).get("path") in paths]


SEARCH_QUEUED = (
    "    search queued; the arr grabs only a release its quality profile prefers"
    " (check Activity > Queue, or Wanted > Cutoff Unmet for later upgrades)"
)


def file_summary(file: dict[str, Any]) -> str:
    quality = file.get("quality", {}).get("quality", {}).get("name", "?")
    return f"{quality}, score {file.get('customFormatScore', '?')}"


def cmd_redownload(args: argparse.Namespace) -> None:
    config = audit.load_config()
    paths = {container_path(p) for p in args.paths}
    if args.from_audit:
        keys = [check.key for check in audit.CHECKS]
        paths |= set(audit_paths(args.from_audit, audit.load_accepted(audit.ACCEPTED, keys)))
    if not paths:
        sys.exit("no files given (paths or --from-audit)")
    sonarr, radarr = config["sonarr"], config["radarr"]
    found: set[str] = set()

    for (series_id, season), episodes in sorted(sonarr_targets(sonarr, paths).items()):
        found |= {e["file"]["path"] for e in episodes}
        numbers = sorted(e["episodeNumber"] for e in episodes)
        series_monitored = episodes[0]["seriesMonitored"]
        state = "" if series_monitored else ", series unmonitored"
        state += "" if all(e["monitored"] for e in episodes) else ", episodes unmonitored"
        print(f"{episodes[0]['seriesTitle']} S{season:02d} E{','.join(map(str, numbers))}: "
              f"{file_summary(episodes[0]['file'])}{state}")  # fmt: skip
        if not args.apply:
            continue
        if args.monitor:
            if not series_monitored:
                audit.arr_request("sonarr", sonarr, "/series/editor", "PUT", {"seriesIds": [series_id], "monitored": True})  # fmt: skip
            ids = [e["id"] for e in episodes]
            audit.arr_request("sonarr", sonarr, "/episode/monitor", "PUT", {"episodeIds": ids, "monitored": True})
        else:
            # The arr searches unmonitored items when asked; skipping them keeps
            # a deliberate unmonitor (series or episode) in force.
            ids = [e["id"] for e in episodes if e["monitored"] and series_monitored]
            if not ids:
                print("    unmonitored; skipped (--monitor to include)")
                continue
        audit.arr_request("sonarr", sonarr, "/command", "POST", {"name": "EpisodeSearch", "episodeIds": ids})
        print(SEARCH_QUEUED)

    for movie in radarr_targets(radarr, paths):
        found.add(movie["movieFile"]["path"])
        print(f"{movie['title']} ({movie.get('year')}): {file_summary(movie['movieFile'])}"
              + ("" if movie["monitored"] else ", unmonitored"))  # fmt: skip
        if not args.apply:
            continue
        if args.monitor:
            audit.arr_request("radarr", radarr, "/movie/editor", "PUT", {"movieIds": [movie["id"]], "monitored": True})
        elif not movie["monitored"]:
            print("    unmonitored; skipped (--monitor to include)")
            continue
        audit.arr_request("radarr", radarr, "/command", "POST", {"name": "MoviesSearch", "movieIds": [movie["id"]]})
        print(SEARCH_QUEUED)

    for path in sorted(paths - found):
        print(f"not tracked by Sonarr/Radarr: {path}")
    if not args.apply:
        print("dry run: rerun with --apply to search")


def cmd_rescan(_args: argparse.Namespace) -> None:
    config = audit.load_config()
    audit.arr_request("sonarr", config["sonarr"], "/command", "POST", {"name": "RescanSeries"})
    audit.arr_request("radarr", config["radarr"], "/command", "POST", {"name": "RescanMovie"})
    audit.jellyfin_request(config, "/Library/Refresh", "POST")
    for task in ("series_full_scan_subtitles", "movies_full_scan_subtitles"):
        audit.bazarr_request(config["bazarr"], "/system/tasks", "POST", {"taskid": task})
    print("rescans queued in Sonarr, Radarr, Jellyfin, and Bazarr")


# --- drop_english_subs ----------------------------------------------------------


def assign_bazarr_profile(base: str, titles: list[audit.BazarrTitle], profile: int) -> None:
    """Give titles the Bazarr profile, checking Bazarr took it (its API ignores a body it cannot parse).

    Every title must read back with the profile: one missing from the answer counts as not taken.
    """
    for endpoint, id_field, key in (("/series", "seriesid", "sonarrSeriesId"), ("/movies", "radarrid", "radarrId")):
        wanted = {t.id: t.title for t in titles if t.endpoint == endpoint}
        if not wanted:
            continue
        ids = list(wanted)
        audit.bazarr_request(base, endpoint, "POST", {id_field: ids, "profileid": [str(profile)] * len(ids)})
        query = urllib.parse.urlencode({f"{id_field}[]": ids}, doseq=True)
        taken = {r[key] for r in audit.bazarr_request(base, f"{endpoint}?{query}")["data"] if r["profileId"] == profile}
        stale = [title for title_id, title in wanted.items() if title_id not in taken]
        if stale:
            raise RuntimeError(f"Bazarr kept its old profile on {', '.join(stale)}")


def english_track_ids(info: dict[str, Any]) -> list[int]:
    """mkvmerge ids of the English subtitle tracks in `mkvmerge -J` output.

    Raises RuntimeError when a subtitle's language tags disagree: which one
    a player believes is unknown, so the removal waits for a look by hand.
    """
    subtitles = [t for t in info["tracks"] if t["type"] == "subtitles"]
    for t in subtitles:
        if conflicting_language(t):
            props = t["properties"]
            raise RuntimeError(
                f"subtitle track {t['id']} is tagged {props.get('language')} and {props.get('language_ietf')}"
            )
    return [t["id"] for t in subtitles if track_language(t) == "eng"]


def archive_sidecar(path: Path, backup_root: Path, apply: bool) -> str:
    """Move a sidecar subtitle under backup_root, at its path below the media root."""
    if not apply:
        return f"would move {path.name} to {backup_root}"
    identity = regular_file(path)
    # The backups live on another dataset: copy, then remove the source only if it did not change meanwhile.
    backup = copy_to_backups(path, backup_root)
    check_unchanged(path, identity)
    path.unlink()
    return f"moved {path.name} to {backup}"


def copy_to_backups(path: Path, backup_root: Path) -> Path:
    """Copy a media file under backup_root, at its path below the media root; returns the copy."""
    regular_file(path)
    backup = versioned_backup(backup_root / path.relative_to(audit.HOST_MEDIA))
    shutil.copy2(path, backup)
    return backup


class Skip(Exception):
    """An item drop_english_subs leaves alone, and why."""


# Where mkvextract writes each subtitle codec's track (a VobSub's .idx lands beside the .sub).
SUBTITLE_EXTENSIONS = {
    "S_TEXT/UTF8": "srt", "S_TEXT/ASS": "ass", "S_TEXT/SSA": "ssa", "S_TEXT/WEBVTT": "vtt",
    "S_HDMV/PGS": "sup", "S_VOBSUB": "sub",
}  # fmt: skip


def french_main_audio(info: dict[str, Any]) -> bool:
    """True when `mkvmerge -J` output has a French audio track that is not commentary or description."""
    return any(
        t["type"] == "audio"
        and track_language(t) == "fre"
        and not any(m in (t["properties"].get("track_name") or "").lower() for m in SECONDARY_AUDIO)
        for t in info["tracks"]
    )


def track_backups(source: Path, info: dict[str, Any], ids: list[int]) -> list[tuple[int, Path]]:
    """Where under SUBTITLE_BACKUPS each subtitle track ids of source goes before it is remuxed out.

    The media dataset has no snapshots, so this copy is the only way back:
    a codec mkvextract cannot write as a file raises RuntimeError.
    """
    rel = source.relative_to(audit.HOST_MEDIA)
    targets = []
    for track in (t for t in info["tracks"] if t["id"] in ids):
        codec = track["properties"].get("codec_id", "")
        if codec not in SUBTITLE_EXTENSIONS:
            raise RuntimeError(f"subtitle track {track['id']}: no backup format for {codec or 'its codec'}")
        name = f"{source.stem}.track{track['id']}.{track_language(track)}.{SUBTITLE_EXTENSIONS[codec]}"
        targets.append((track["id"], SUBTITLE_BACKUPS / rel.parent / name))
    return targets


def backup_tracks(source: Path, targets: list[tuple[int, Path]], identity: FileIdentity) -> list[Path]:
    """Extract tracks to their track_backups paths (versioned when taken); returns the files written."""
    targets = [(n, versioned_backup(path)) for n, path in targets]
    mkv("mkvextract", str(source), "tracks", *(f"{n}:{path}" for n, path in targets), allow_warnings=False)
    check_unchanged(source, identity)
    return [path for _n, path in targets]


def english_sidecars(item: audit.PolicyItem) -> tuple[list[Path], list[str]]:
    """The host paths of an item's English sidecar files to move, and notes on those left.

    Jellyfin can read several streams from one file (a VobSub .idx with
    French and English), so a file goes only when all its streams are
    English; a VobSub's .sub goes with its .idx. Sidecars outside the media
    root (Jellyfin's own metadata folder) are not the library's to move.
    """
    languages: dict[str, set[str]] = collections.defaultdict(set)
    for stream in item.streams:
        if stream.kind == 2 and stream.external:
            languages[stream.path].add(stream.language)
    files, notes = [], []
    for path, found in sorted(languages.items()):
        host = Path(audit.host_path(path))
        if "eng" not in found:
            continue
        if found != {"eng"}:
            notes.append(f"{host.name} also holds {', '.join(sorted(found - {'eng'}))} subtitles; left alone")
        elif not host.is_relative_to(audit.HOST_MEDIA) or ".." in host.parts:
            notes.append(f"{path} is outside the media root; left alone")
        else:
            files.append(host)
            if host.suffix.lower() == ".idx" and host.with_suffix(".sub").exists():
                files.append(host.with_suffix(".sub"))
    return files, notes


def drop_english(item: audit.PolicyItem, args: argparse.Namespace) -> str:
    """Remove an item's English subtitles: "changed", "partial" (some left, noted), or "unchanged".

    Raises Skip for an item the live file or its metadata does not show to be
    French: the decision comes from Jellyfin's database, which can be stale,
    and an original language Jellyfin lacks lets the default flag pick the audio.
    """
    if item.original_language != "fre":
        raise Skip(f"original language {item.original_language or 'unknown'}, not French")
    source = Path(audit.host_path(item.path))
    identity = regular_file(source)
    info = json.loads(mkv("mkvmerge", "-J", str(source)))
    if not french_main_audio(info):
        raise Skip("the file has no French audio track now (media_fix rescan, then rerun)")
    sidecars, notes = english_sidecars(item)
    ids, backups = [], []
    # Everything that can refuse the embedded removal runs before a sidecar moves.
    if any(not s.external for s in audit.english_subtitles(item)):
        if info["container"]["type"] != "Matroska":
            notes.append(f"embedded English left: {info['container']['type']}, not Matroska (media_fix remux first)")
        else:
            ids = english_track_ids(info)
            backups = track_backups(source, info, ids)
    moved = 0
    for sidecar in sidecars:
        if not sidecar.exists() and not sidecar.is_symlink():
            # Moved by an earlier run: Jellyfin lists it until its next scan.
            print(f"    {sidecar.name} already moved")
            continue
        print("    " + archive_sidecar(sidecar, SUBTITLE_BACKUPS, args.apply))
        moved += 1
    for note in notes:
        print(f"    {note}")
    if ids:
        if args.apply:
            saved = backup_tracks(source, backups, identity)
            print(f"    tracks {','.join(map(str, ids))} saved as {', '.join(p.name for p in saved)}")
        print("    ", end="")
        remux_one(item.path, None, None, args.allow_packet_delta, args.apply, args.allow_warnings, ids, identity)
    if not (ids or moved):
        return "unchanged"
    return "partial" if notes else "changed"


def cmd_drop_english_subs(args: argparse.Namespace) -> None:
    wanted = [container_path(p) for p in args.paths]
    library = list(audit.policy_items(audit.connect(audit.JELLYFIN_DB)))
    items = [item for item in library if selected(item.path, wanted)]
    base = audit.load_config()["bazarr"]
    profile = audit.bazarr_profile_id(base, args.bazarr_profile)
    titles = [t for t in audit.bazarr_titles(base) if any(t.covers(item.path) for item in items)]
    # A title is French only if every item of it is, so classify over the whole
    # library: a run limited to one French season must not move a mixed series.
    french, notes = audit.french_titles(titles, library)
    for note in notes:
        print(note)
    english_titles = [t for t in titles if t not in french]
    # Bazarr first: an English subtitle it still wants would come back at its next search.
    change = [t for t in french if t.profile_id != profile]
    for title in change:
        print(f"{title.title}: Bazarr profile {title.profile_id} -> {profile} ({args.bazarr_profile})")
    if change and args.apply:
        assign_bazarr_profile(base, change, profile)
    outcomes: collections.Counter[str] = collections.Counter()
    targets = [item for item in items if audit.plays_french(item) and audit.english_subtitles(item)]
    for item in targets:
        print(item.path, flush=True)
        keeper = next((t for t in english_titles if t.covers(item.path)), None)
        if keeper or not any(t.covers(item.path) for t in french):
            # Bazarr would download English again for a title whose profile keeps
            # it, and nothing shows the profile of one it does not list.
            why = f"Bazarr profile of {keeper.title} still wants English" if keeper else "no Bazarr title covers it"
            print(f"    skipped: {why}")
            outcomes["skipped"] += 1
            continue
        try:
            outcomes[drop_english(item, args)] += 1
        except Skip as reason:
            print(f"    skipped: {reason}")
            outcomes["skipped"] += 1
        except (RuntimeError, OSError, ValueError, subprocess.CalledProcessError) as error:
            print(f"    failed: {error}")
            outcomes["failed"] += 1
    verb = "changed" if args.apply else "to change (rerun with --apply)"
    partial = f", {outcomes['partial']} only in part" if outcomes["partial"] else ""
    print(f"{outcomes['changed']} items {verb}{partial}, {outcomes['skipped'] + outcomes['unchanged']} skipped,"
          f" {outcomes['failed']} failed")  # fmt: skip
    if args.apply and targets:
        print("then: media_fix rescan")
    if outcomes["failed"]:
        sys.exit(1)


# --- users / metadata ----------------------------------------------------------

# Jellyfin 12's original-language audio: with PlayDefaultAudioTrack off, an
# item whose OriginalLanguage is known plays that language's track even when
# the file flags a dub as default, and an item without one falls back to the
# default flag (MediaSourceManager.SetDefaultAudioStreamIndex).
# Subtitles: Always in English is the closest single setting to the household
# rule (French with French audio, English otherwise): only French-audio items
# miss it, and they carry no English subtitles (drop_english_subs).
# Remembering a track picked by hand would pin it per item over these
# settings, which Jellyfin offers no way to clear.
PLAYBACK_SETTINGS = {
    "AudioLanguagePreference": "OriginalLanguage",
    "PlayDefaultAudioTrack": False,
    "SubtitleMode": "Always",
    "SubtitleLanguagePreference": "eng",
    "RememberAudioSelections": False,
    "RememberSubtitleSelections": False,
}


def cmd_users(args: argparse.Namespace) -> None:
    config = audit.load_config()
    changed = 0
    for user in audit.jellyfin_request(config, "/Users"):
        current = user["Configuration"]
        if all(current.get(key) == value for key, value in PLAYBACK_SETTINGS.items()):
            continue
        changed += 1
        before = {key: current.get(key) for key in PLAYBACK_SETTINGS}
        print(f"{user['Name']}: {before} -> {PLAYBACK_SETTINGS}")
        if args.apply:
            body = current | PLAYBACK_SETTINGS
            audit.jellyfin_request(config, f"/Users/Configuration?userId={user['Id']}", "POST", body)
    print(f"{changed} users {'changed' if args.apply else 'to change (rerun with --apply)'}")


def cmd_metadata(args: argparse.Namespace) -> None:
    """Refresh movies and series that have no original language, filling only empty fields."""
    conn = audit.connect(audit.JELLYFIN_DB)
    rows = conn.execute(
        """select Id, Name from BaseItems
           where (Type like '%.Movie' or Type like '%.Series') and IsVirtualItem = 0
             and coalesce(OriginalLanguage, '') = '' order by Name"""
    ).fetchall()
    for item_id, name in rows:
        print(name)
        if args.apply:
            # FullRefresh re-queries the providers; without replaceAllMetadata
            # Jellyfin only fills empty fields, so edited metadata survives.
            audit.jellyfin_request(
                audit.load_config(),
                f"/Items/{item_id}/Refresh?metadataRefreshMode=FullRefresh&imageRefreshMode=Default"
                "&replaceAllMetadata=false&replaceAllImages=false",
                "POST",
            )
    print(f"{len(rows)} items {'queued for refresh' if args.apply else 'to refresh (rerun with --apply)'}")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    tracks = sub.add_parser("tracks", help="fix default/forced track flags")
    tracks.add_argument("paths", nargs="*", help="path prefixes to limit the run (default: whole library)")
    tracks.add_argument("--subtitle-languages", default="eng,fre", help="subtitle languages that may stay default")
    tracks.add_argument("--tag-single-untagged", action="store_true", help="tag a lone und audio track as original")
    tracks.set_defaults(func=cmd_tracks)

    fps = sub.add_parser("fps", help="set the Matroska video frame rate")
    fps.add_argument("paths", nargs="+")
    fps.add_argument("--rate", help="e.g. 24000/1001; default: the standard rate nearest the measured one")
    fps.set_defaults(func=cmd_fps)

    remux = sub.add_parser("remux", help="repackage into Matroska and replace the source")
    remux.add_argument("paths", nargs="+")
    remux.add_argument("--rate", help="also set the video frame rate, e.g. 30000/1001")
    remux.add_argument("--language", help="tag every untagged track with this ISO 639-2 code")
    remux.add_argument("--allow-packet-delta", type=int, default=0, help="tolerate this many dropped empty packets")
    remux.add_argument("--allow-warnings", action="store_true", help="accept a remux mkvmerge warned about")
    remux.set_defaults(func=cmd_remux)

    dovi = sub.add_parser("dovi", help="show or patch the Dolby Vision compatibility id")
    dovi.add_argument("path")
    dovi.add_argument("--set", type=int, help="new bl_compat_id (Jellyfin accepts 1, 2, 4)")
    dovi.add_argument("--expect", type=int, help="current bl_compat_id, required with --set")
    dovi.set_defaults(func=cmd_dovi)

    subtitles = sub.add_parser("subtitles", help="re-encode non-UTF-8 sidecar subtitles as UTF-8")
    subtitles.add_argument(
        "--encoding",
        help="source encoding (default: a UTF-16/32 byte order mark, else Windows Western for fr/en sidecars)",
    )
    subtitles.set_defaults(func=cmd_subtitles)

    hi = sub.add_parser("hi", help="add the hi flag to sidecar subtitles that read as hearing-impaired")
    hi.set_defaults(func=cmd_hi)

    replace_hi = sub.add_parser("replace_hi", help="ask Bazarr for normal subtitles where only HI ones exist")
    replace_hi.add_argument(
        "--languages", default=",".join(audit.BAZARR_LANGUAGES), help="ISO 639-1 languages to check (Bazarr's codes)"
    )
    replace_hi.set_defaults(func=cmd_replace_hi)

    redownload_subs = sub.add_parser(
        "redownload_subs", help="replace the sidecar subtitles media_audit lists under subtitle_timing"
    )
    redownload_subs.set_defaults(func=cmd_redownload_subs)

    trickplay = sub.add_parser("trickplay", help="delete trickplay folders whose media file is gone")
    trickplay.set_defaults(func=cmd_trickplay)

    redownload = sub.add_parser("redownload", help="have Sonarr/Radarr replace files no repair can fix")
    redownload.add_argument("paths", nargs="*", help="media files to replace")
    redownload.add_argument(
        "--from-audit",
        action="append",
        default=[],
        choices=[*REDOWNLOAD_QUERIES, "decode_errors"],
        help="also take every file an audit check flags (repeatable)",
    )
    redownload.add_argument("--monitor", action="store_true", help="monitor unmonitored items instead of skipping them")
    redownload.set_defaults(func=cmd_redownload)

    rescan = sub.add_parser("rescan", help="queue Sonarr, Radarr, Jellyfin, and Bazarr library rescans")
    rescan.set_defaults(func=cmd_rescan)

    drop_english = sub.add_parser("drop_english_subs", help="remove English subtitles from French-audio items")
    drop_english.add_argument("paths", nargs="*", help="path prefixes to limit the run (default: whole library)")
    drop_english.add_argument(
        "--bazarr-profile", default="French", help="Bazarr language profile for French-audio titles (default: French)"
    )
    drop_english.add_argument(
        "--allow-packet-delta", type=int, default=0, help="tolerate this many dropped empty packets"
    )
    drop_english.add_argument("--allow-warnings", action="store_true", help="accept a remux mkvmerge warned about")
    drop_english.set_defaults(func=cmd_drop_english_subs)

    users = sub.add_parser(
        "users", help="set every Jellyfin user's audio and subtitle preferences, and stop remembering picks"
    )
    users.set_defaults(func=cmd_users)

    metadata = sub.add_parser("metadata", help="refresh movies and series that lack an original language")
    metadata.set_defaults(func=cmd_metadata)

    for command in (
        tracks, fps, remux, dovi, subtitles, hi, replace_hi, redownload_subs, trickplay, redownload, drop_english,
        users, metadata,
    ):  # fmt: skip
        command.add_argument("--apply", action="store_true", help="make the changes (default: print the plan)")
    return parser.parse_args(argv)


LOCK = Path("/run/media_fix.lock")


def hold_lock(path: Path) -> None:
    """Exit unless this is the only media_fix --apply running; the lock lasts until the process exits."""
    fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("media_fix: another media_fix --apply is running")


def main() -> int:
    args = parse_args(sys.argv[1:])
    if os.geteuid() != 0:
        sys.exit("media_fix: run as root (it edits media files and reads service API keys)")
    if args.apply:
        hold_lock(LOCK)
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
