#!/usr/bin/env python3
# [MISE] description="Read-only audit of the Jellyfin library on lab: direct-play risks, track flags, original-language audio, Sonarr/Radarr drift, metadata gaps, recent transcodes"
# [USAGE] flag "--host <host>" help="ssh destination running Jellyfin, Sonarr and Radarr" default="lab"
# [USAGE] flag "--since <since>" help="journalctl --since window for the transcode and client history" default="30 days ago"
# [USAGE] flag "--subtitle-languages <langs>" help="Comma-separated ISO 639-2 subtitle languages allowed to be default or forced" default="eng,fre"
# [USAGE] flag "--limit <limit>" help="Lines shown per section (0 = all)" default="15"
# [USAGE] flag "--measure-fps" help="Measure the real frame rate of files with an unusual one (reads every video packet; slow)"
"""Read-only audit of the Jellyfin library for issues that cost a direct play.

Run on the workstation, the script ships itself over ssh and reruns as
`sudo python3 - --remote` on the media host, so the remote half is stdlib only
and installs nothing. It reads:

- the Jellyfin database (opened read-only) for codecs, Dolby Vision
  configuration, frame rates, track flags, and metadata;
- the Sonarr and Radarr APIs (keys read from their config.xml in-process,
  never printed) for each title's original language and the files they track;
- the media tree for mislabelled containers and orphaned trickplay folders;
- the Jellyfin journal for HLS transcode jobs and playback clients.

It reports and never changes anything. The exit status is non-zero only when
a check itself fails, so a partial audit cannot look clean.
"""

import argparse
import collections
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, BinaryIO

JELLYFIN_DB = "/mnt/services/jellyfin/data/jellyfin.db"
ARR = {
    "sonarr": ("/mnt/services/sonarr/config.xml", "http://127.0.0.1:8989/api/v3"),
    "radarr": ("/mnt/services/radarr/config.xml", "http://127.0.0.1:7878/api/v3"),
}
# Jellyfin, Sonarr and Radarr all bind the host's media tree at /media.
CONTAINER_MEDIA, HOST_MEDIA = "/media/", "/mnt/media/"
FFPROBE = ["podman", "exec", "jellyfin", "/usr/lib/jellyfin-ffmpeg/ffprobe"]

# ISO 639-2/T codes some muxers write instead of the /B codes Jellyfin and mkvmerge use.
LANGUAGE_ALIASES = {
    "fra": "fre", "deu": "ger", "zho": "chi", "ces": "cze", "nld": "dut", "ell": "gre", "fas": "per",
    "ron": "rum", "slk": "slo", "sqi": "alb", "hye": "arm", "eus": "baq", "mya": "bur", "kat": "geo",
    "isl": "ice", "mkd": "mac", "mri": "mao", "msa": "may", "bod": "tib", "cym": "wel",
}  # fmt: skip
# Sonarr/Radarr originalLanguage names; regional variants share the base code.
LANGUAGE_CODES = {
    "Arabic": "ara", "Bengali": "ben", "Bulgarian": "bul", "Cantonese": "chi", "Catalan": "cat",
    "Chinese": "chi", "Croatian": "hrv", "Czech": "cze", "Danish": "dan", "Dutch": "dut",
    "English": "eng", "Estonian": "est", "Finnish": "fin", "Flemish": "dut", "French": "fre",
    "German": "ger", "Greek": "gre", "Hebrew": "heb", "Hindi": "hin", "Hungarian": "hun",
    "Icelandic": "ice", "Indonesian": "ind", "Italian": "ita", "Japanese": "jpn", "Korean": "kor",
    "Latvian": "lav", "Lithuanian": "lit", "Malay": "may", "Malayalam": "mal", "Mandarin": "chi",
    "Norwegian": "nor", "Persian": "per", "Polish": "pol", "Portuguese": "por",
    "Portuguese (Brazil)": "por", "Romanian": "rum", "Russian": "rus", "Serbian": "srp",
    "Slovak": "slo", "Slovenian": "slv", "Spanish": "spa", "Spanish (Latino)": "spa",
    "Swedish": "swe", "Tagalog": "tgl", "Tamil": "tam", "Telugu": "tel", "Thai": "tha",
    "Turkish": "tur", "Ukrainian": "ukr", "Vietnamese": "vie",
}  # fmt: skip
UNTAGGED = {"", "und", "unk", "zxx"}
SECONDARY_AUDIO = ("comment", "descri", "(ad)", "compatib")
STANDARD_FPS = [(24000, 1001), (24, 1), (25, 1), (30000, 1001), (30, 1), (50, 1), (60000, 1001), (60, 1)]

VIEWS = """
create temp view items as
select Id, Type, Path, Name, Overview, Size, TotalBitrate, IndexNumber, ParentIndexNumber,
       coalesce(SeriesName, Name) as Show,
       case when Type like '%.Episode'
            then coalesce(SeriesName, '?') || ' S' || coalesce(ParentIndexNumber, '?') || 'E' || coalesce(IndexNumber, '?')
            else Name || coalesce(' (' || ProductionYear || ')', '') end as Title,
       lower(replace(Path, rtrim(Path, replace(Path, '.', '')), '')) as Ext
from BaseItems
where (Type like '%.Movie' or Type like '%.Episode') and IsVirtualItem = 0;
create temp view v as select * from MediaStreamInfos where StreamType = 1;
create temp view a as select *, lower(coalesce(nullif(Language, ''), 'und')) as Lang
                      from MediaStreamInfos where StreamType = 0;
create temp view s as select *, lower(coalesce(nullif(Language, ''), 'und')) as Lang
                      from MediaStreamInfos where StreamType = 2;
"""

ODD_FPS = """v.RealFrameRate is not null and not exists (
  select 1 from (select 23.976 r union all select 24 union all select 25 union all select 29.97
                 union all select 30 union all select 50 union all select 59.94 union all select 60)
  where abs(v.RealFrameRate - r) < 0.01)"""
IMAGE_SUBS = "('pgssub', 'hdmv_pgs_subtitle', 'dvdsub', 'dvd_subtitle', 'dvbsub', 'vobsub')"

# (key, title, query). Each query returns one text column, one finding per row.
# Named parameters: :keep_subs is a JSON array of subtitle languages.
SQL_CHECKS: list[tuple[str, str, str]] = [
    ("dv_invalid", "Dolby Vision Jellyfin classes as invalid (P8 compat id not 1/2/4) or with an enhancement layer (P7)",
     """select i.Title || ' -- P' || v.DvProfile || ' compat ' || coalesce(v.DvBlSignalCompatibilityId, '?')
        from items i join v on v.ItemId = i.Id
        where (v.DvProfile = 8 and coalesce(v.DvBlSignalCompatibilityId, -1) not in (1, 2, 4)) or v.DvProfile = 7
        order by 1"""),
    ("video_codec", "Video codec other than H.264/HEVC/VP9",
     """select v.Codec || coalesce(' ' || nullif(v.Profile, ''), '') || ': ' || count(*) || ' -- e.g. ' || min(i.Title)
        from items i join v on v.ItemId = i.Id where v.Codec not in ('h264', 'hevc', 'vp9')
        group by v.Codec, v.Profile order by count(*) desc"""),
    ("hi10p", "10-bit H.264 (Hi10P has no hardware decode)",
     """select i.Show || ': ' || count(*) from items i join v on v.ItemId = i.Id
        where v.Codec = 'h264' and (v.BitDepth >= 10 or v.Profile like 'High 10%')
        group by i.Show order by count(*) desc"""),
    ("interlaced", "Interlaced video",
     """select i.Show || ': ' || count(*) from items i join v on v.ItemId = i.Id where v.IsInterlaced = 1
        group by i.Show order by count(*) desc"""),
    ("odd_fps", "Unusual frame rate (often a missing Matroska DefaultDuration; --measure-fps for the fix)",
     f"""select i.Show || ': ' || printf('%.3f', v.RealFrameRate) || ' fps x' || count(*)
         from items i join v on v.ItemId = i.Id where {ODD_FPS}
         group by i.Show, round(v.RealFrameRate, 3) order by count(*) desc"""),
    ("high_bitrate", "HEVC level above 5.1 or bitrate above 100 Mbit/s",
     """select i.Title || ' -- level ' || coalesce(v.Level, '?') || ', ' || (coalesce(i.TotalBitrate, 0) / 1000000) || ' Mbit/s'
        from items i join v on v.ItemId = i.Id
        where (v.Codec = 'hevc' and v.Level > 153) or i.TotalBitrate > 100000000 order by 1"""),
    ("multi_video", "More than one video stream",
     """select i.Title || ' -- ' || count(*) || ' video streams' from items i join v on v.ItemId = i.Id
        group by i.Id having count(*) > 1 order by 1"""),
    ("no_audio", "Video without an audio stream",
     """select i.Title from items i
        where exists (select 1 from v where v.ItemId = i.Id) and not exists (select 1 from a where a.ItemId = i.Id)
        order by 1"""),
    ("audio_codec", "Audio codec other than AAC/AC-3/E-AC-3/DTS/TrueHD/FLAC/MP3/Opus/PCM",
     """select a.Codec || ': ' || count(distinct i.Id) || ' items -- e.g. ' || min(i.Title)
        from items i join a on a.ItemId = i.Id
        where a.Codec not in ('aac', 'ac3', 'eac3', 'dts', 'truehd', 'flac', 'mp3', 'opus') and a.Codec not like 'pcm%'
        group by a.Codec order by count(distinct i.Id) desc"""),
    ("no_default_audio", "Several audio tracks, none flagged default",
     """select i.Show || ': ' || count(*) from items i
        where (select count(*) from a where a.ItemId = i.Id) > 1
          and not exists (select 1 from a where a.ItemId = i.Id and a.IsDefault = 1)
        group by i.Show order by count(*) desc"""),
    ("multi_default_audio", "More than one audio track flagged default",
     """select i.Show || ': ' || count(*) from items i
        where (select count(*) from a where a.ItemId = i.Id and a.IsDefault = 1) > 1
        group by i.Show order by count(*) desc"""),
    ("secondary_default_audio", "Default audio track is untagged or commentary while other tracks exist",
     """select i.Title || ' -- default ' || a.Lang || coalesce(' "' || a.Title || '"', '')
        from items i join a on a.ItemId = i.Id
        where a.IsDefault = 1 and (a.Lang in ('und', 'unk') or lower(a.Title) like '%comment%')
          and (select count(*) from a a2 where a2.ItemId = i.Id) > 1
        order by 1"""),
    ("foreign_subs", "Default or forced embedded subtitle outside the allowed languages",
     """select i.Show || ': ' || s.Lang || case when s.IsForced = 1 then ' forced' else ' default' end || ' x' || count(*)
        from items i join s on s.ItemId = i.Id
        where s.IsExternal = 0 and (s.IsDefault = 1 or s.IsForced = 1)
          and s.Lang not in (select value from json_each(:keep_subs))
        group by i.Show, s.Lang, s.IsForced order by count(*) desc"""),
    ("image_subs_default", "Default or forced image subtitle (PGS/VobSub burn in on clients that cannot render them)",
     f"""select i.Show || ': ' || count(distinct i.Id) from items i join s on s.ItemId = i.Id
         where s.IsExternal = 0 and lower(s.Codec) in {IMAGE_SUBS} and (s.IsDefault = 1 or s.IsForced = 1)
         group by i.Show order by count(distinct i.Id) desc"""),
    ("ass_subs", "Styled ASS/SSA subtitles (burn in on clients without libass)",
     """select i.Show || ': ' || count(distinct i.Id) from items i join s on s.ItemId = i.Id
        where lower(s.Codec) in ('ass', 'ssa') group by i.Show order by count(distinct i.Id) desc"""),
    ("never_probed", "No streams recorded (never probed, or unreadable)",
     """select i.Title || ' -- ' || i.Path from items i
        where not exists (select 1 from MediaStreamInfos m where m.ItemId = i.Id) order by 1"""),
    ("container", "Container other than MKV/MP4",
     """select i.Show || ': ' || i.Ext || ' x' || count(*) from items i where i.Ext not in ('mkv', 'mp4', 'm4v')
        group by i.Show, i.Ext order by count(*) desc"""),
    ("no_provider_id", "Movie or series without a TMDB/TVDB/IMDb id",
     """select b.Name || coalesce(' (' || b.ProductionYear || ')', '') from BaseItems b
        where (b.Type like '%.Movie' or b.Type like '%.Series') and b.IsVirtualItem = 0
          and not exists (select 1 from BaseItemProviders p where p.ItemId = b.Id and p.ProviderId in ('Tmdb', 'Tvdb', 'Imdb'))
        order by 1"""),
    ("no_artwork", "Movie or series without a poster or overview",
     """select b.Name || ' --' ||
               case when not exists (select 1 from BaseItemImageInfos im where im.ItemId = b.Id and im.ImageType = 0)
                    then ' no poster' else '' end ||
               case when coalesce(b.Overview, '') = '' then ' no overview' else '' end
        from BaseItems b
        where (b.Type like '%.Movie' or b.Type like '%.Series') and b.IsVirtualItem = 0
          and (not exists (select 1 from BaseItemImageInfos im where im.ItemId = b.Id and im.ImageType = 0)
               or coalesce(b.Overview, '') = '')
        order by 1"""),
    ("no_episode_number", "Episode without a season or episode number",
     """select i.Show || ' -- ' || i.Path from items i
        where i.Type like '%.Episode' and (i.IndexNumber is null or i.ParentIndexNumber is null) order by 1"""),
    ("untitled_episodes", "Episodes without a title or overview (refresh, or missing upstream)",
     """select i.Show || ': ' || count(*) from items i
        where i.Type like '%.Episode'
          and (coalesce(i.Overview, '') = '' or coalesce(i.Name, '') = '' or i.Name like 'Episode %')
        group by i.Show order by count(*) desc"""),
    ("duplicate_movies", "Movies sharing a TMDB id",
     """select p.ProviderValue || ': ' || group_concat(i.Path, ' ;; ')
        from items i join BaseItemProviders p on p.ItemId = i.Id and p.ProviderId = 'Tmdb'
        where i.Type like '%.Movie' group by p.ProviderValue having count(*) > 1"""),
    ("duplicate_episodes", "Episodes sharing a series, season and episode number",
     """select i.Title || ' x' || count(*) from items i
        where i.Type like '%.Episode' and i.IndexNumber is not null and i.ParentIndexNumber is not null
        group by i.Show, i.ParentIndexNumber, i.IndexNumber having count(*) > 1 order by 1"""),
]  # fmt: skip


def connect(path: str) -> sqlite3.Connection:
    """Open the Jellyfin database read-only and create the audit's temp views."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.executescript(VIEWS)
    return conn


def normalise_language(code: str | None) -> str:
    code = (code or "").strip().lower()
    return LANGUAGE_ALIASES.get(code, code) or "und"


def run_sql_checks(conn: sqlite3.Connection, keep_subs: list[str]) -> Iterator[tuple[str, str, list[str]]]:
    # The database keeps the muxer's tag, so match both the /B and /T spellings.
    keep = {normalise_language(code) for code in keep_subs} | {"und"}
    keep |= {alias for alias, code in LANGUAGE_ALIASES.items() if code in keep}
    params = {"keep_subs": json.dumps(sorted(keep))}
    for key, title, query in SQL_CHECKS:
        yield key, title, [row[0] for row in conn.execute(query, params)]


def library_summary(conn: sqlite3.Connection) -> str:
    count, movies, episodes, size = conn.execute(
        "select count(*), sum(Type like '%.Movie'), sum(Type like '%.Episode'), coalesce(sum(Size), 0) from items"
    ).fetchone()
    return f"{count} items ({movies or 0} movies, {episodes or 0} episodes), {size / 1e12:.1f} TB"


# --- Original-language audio ------------------------------------------------


def audio_tracks(conn: sqlite3.Connection) -> dict[str, tuple[str, str, list[tuple[str, bool, str]]]]:
    """Map each item's path to (show, title, [(language, is_default, track title), ...])."""
    items: dict[str, tuple[str, str, list[tuple[str, bool, str]]]] = {}
    for path, show, title, lang, default, track_title in conn.execute(
        "select i.Path, i.Show, i.Title, a.Lang, a.IsDefault, coalesce(a.Title, '')"
        " from items i join a on a.ItemId = i.Id order by i.Path, a.StreamIndex"
    ):
        items.setdefault(path, (show, title, []))[2].append((normalise_language(lang), bool(default), track_title))
    return items


def original_language_findings(
    items: dict[str, tuple[str, str, list[tuple[str, bool, str]]]],
    original_of: Callable[[str], str | None],
) -> dict[str, list[str]]:
    """Compare each item's default audio with its original language.

    `original_of` maps a path to the Sonarr/Radarr language name, or None when
    neither manages the file. Multilingual (`mul`) tracks count as original.
    Items whose audio is all untagged are skipped: there is nothing to choose.
    """
    dubbed: collections.Counter[tuple[str, str, str]] = collections.Counter()
    no_original: collections.Counter[tuple[str, str, str]] = collections.Counter()
    unmapped: collections.Counter[str] = collections.Counter()
    for path, (show, _title, tracks) in items.items():
        name = original_of(path)
        if not name or name in ("Any", "Original", "Unknown"):
            continue
        code = LANGUAGE_CODES.get(name)
        if not code:
            unmapped[name] += 1
            continue
        if all(lang in UNTAGGED for lang, _, _ in tracks):
            continue
        main = [
            (lang, default)
            for lang, default, title in tracks
            if not any(marker in title.lower() for marker in SECONDARY_AUDIO)
        ]
        originals = [lang for lang, _ in main if lang in (code, "mul")]
        defaults = sorted({lang for lang, default in main if default})
        if not originals:
            have = ",".join(sorted({lang for lang, _ in main}))
            no_original[(show, code, have)] += 1
        elif defaults and not set(defaults) & {code, "mul"}:
            dubbed[(show, code, ",".join(defaults))] += 1
    return {
        "dubbed_default": [
            f"{show}: default {default}, original {code} x{n}" for (show, code, default), n in dubbed.most_common()
        ],
        "no_original_audio": [
            f"{show}: has {have}, original {code} x{n}" for (show, code, have), n in no_original.most_common()
        ],
        "unmapped_language": [f"{name} x{n} (add to LANGUAGE_CODES)" for name, n in unmapped.most_common()],
    }


# --- Sonarr / Radarr --------------------------------------------------------


def arr_get(service: str, path: str) -> Any:
    config, base = ARR[service]
    key = ET.parse(config).findtext("ApiKey")
    if not key:
        raise RuntimeError(f"{config} has no ApiKey")
    request = urllib.request.Request(base + path, headers={"X-Api-Key": key, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


class ArrLibrary:
    """Files Sonarr and Radarr track, and the original language behind each path."""

    def __init__(self, movies: list[dict[str, Any]], series: list[dict[str, Any]], episode_files: list[str]):
        self.movie_language = {
            m["movieFile"]["path"]: (m.get("originalLanguage") or {}).get("name") for m in movies if m.get("movieFile")
        }
        self.series_language = sorted(
            ((s["path"].rstrip("/") + "/", (s.get("originalLanguage") or {}).get("name")) for s in series),
            key=lambda entry: -len(entry[0]),
        )
        self.files = set(self.movie_language) | set(episode_files)

    @classmethod
    def fetch(cls) -> ArrLibrary:
        series = arr_get("sonarr", "/series")
        episode_files = [f["path"] for s in series for f in arr_get("sonarr", f"/episodefile?seriesId={s['id']}")]
        return cls(arr_get("radarr", "/movie"), series, episode_files)

    def original_language(self, path: str) -> str | None:
        if path in self.movie_language:
            return self.movie_language[path]
        return next((name for prefix, name in self.series_language if path.startswith(prefix)), None)


def tracking_findings(jellyfin_paths: dict[str, str], arr: ArrLibrary) -> dict[str, list[str]]:
    """Files only one side knows about, grouped by show or parent folder."""
    untracked = collections.Counter(show for path, show in jellyfin_paths.items() if path not in arr.files)
    unscanned = collections.Counter(str(Path(path).parent) for path in arr.files - set(jellyfin_paths))
    return {
        "untracked": [f"{show}: {n}" for show, n in untracked.most_common()],
        "unscanned": [f"{folder}: {n}" for folder, n in unscanned.most_common()],
    }


# --- Files on disk ----------------------------------------------------------


def host_path(path: str) -> str:
    return HOST_MEDIA + path.removeprefix(CONTAINER_MEDIA) if path.startswith(CONTAINER_MEDIA) else path


def container_mismatch(path: str, head: bytes) -> str | None:
    """Describe a file whose bytes do not match its extension, else None."""
    if not head:
        return "empty file"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        actual = "Matroska"
    elif head[4:8] == b"ftyp":
        actual = "MP4"
    elif head[:1] == b"\x47" and head[188:189] == b"\x47":
        actual = "MPEG-TS"
    else:
        actual = "unknown"
    expected = {".mkv": "Matroska", ".webm": "Matroska", ".mp4": "MP4", ".m4v": "MP4"}.get(Path(path).suffix.lower())
    if expected and actual != expected:
        return f"{actual} named {Path(path).suffix}"
    return None


def file_findings(paths: Iterable[str]) -> dict[str, list[str]]:
    mislabelled, missing = [], []
    for path in sorted(paths):
        try:
            with open(host_path(path), "rb") as f:
                problem = container_mismatch(path, f.read(189))
        except FileNotFoundError:
            missing.append(path)
            continue
        if problem:
            mislabelled.append(f"{path} -- {problem}")
    return {"mislabelled_container": mislabelled, "missing_file": missing}


def orphan_trickplay(root: str) -> list[str]:
    """Folders holding trickplay images whose media file is gone (upgraded, renamed, or deleted)."""
    orphans: collections.Counter[str] = collections.Counter()
    for directory, subdirs, files in os.walk(root):
        stems = {Path(name).stem for name in files}
        for name in [d for d in subdirs if d.endswith(".trickplay")]:
            subdirs.remove(name)
            if name.removesuffix(".trickplay") not in stems:
                orphans[os.path.relpath(directory, root)] += 1
    return [f"{folder}: {n}" for folder, n in sorted(orphans.items())]


# --- Frame rate measurement -------------------------------------------------


def _read_vint(f: BinaryIO, keep_marker: bool) -> tuple[int, bool]:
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


def _children(f: BinaryIO, end: int) -> Iterator[tuple[int, int, int]]:
    while f.tell() < end:
        element, _ = _read_vint(f, keep_marker=True)
        size, unknown = _read_vint(f, keep_marker=False)
        start = f.tell()
        stop = end if unknown else start + size
        yield element, start, stop
        f.seek(start if unknown else stop)


def matroska_video_default_duration(path: str) -> int | None:
    """DefaultDuration (ns) of the first Matroska video track, None when unset."""
    segment, tracks, track_entry, track_type, default_duration = 0x18538067, 0x1654AE6B, 0xAE, 0x83, 0x23E383
    with open(path, "rb") as f:
        for element, start, stop in _children(f, os.fstat(f.fileno()).st_size):
            if element != segment:
                continue
            f.seek(start)
            for child, c_start, c_stop in _children(f, stop):
                if child != tracks:
                    continue
                f.seek(c_start)
                for entry, e_start, e_stop in _children(f, c_stop):
                    if entry != track_entry:
                        continue
                    fields = {}
                    f.seek(e_start)
                    for field, f_start, f_stop in _children(f, e_stop):
                        if field in (track_type, default_duration):
                            here = f.tell()
                            f.seek(f_start)
                            fields[field] = int.from_bytes(f.read(f_stop - f_start), "big")
                            f.seek(here)
                    if fields.get(track_type) == 1:
                        return fields.get(default_duration)
            return None
    return None


def measured_fps(path: str) -> float:
    """Mean frame rate over the whole file from video packet timestamps."""
    out = subprocess.run(
        [*FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time", "-of", "csv=p=0", path],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    pts = sorted(float(line) for line in out.split() if line.replace(".", "", 1).isdigit())
    return (len(pts) - 1) / (pts[-1] - pts[0]) if len(pts) > 1 else 0.0


def fps_findings(conn: sqlite3.Connection) -> list[str]:
    findings = []
    query = f"select i.Title, i.Path, v.RealFrameRate from items i join v on v.ItemId = i.Id where {ODD_FPS} order by 1"
    for title, path, declared in conn.execute(query):
        measured = measured_fps(path)
        num, den = min(STANDARD_FPS, key=lambda rate: abs(rate[0] / rate[1] - measured))
        line = f"{title}: declared {declared:.3f}, measured {measured:.3f} (~{num}/{den})"
        if path.lower().endswith(".mkv"):
            current = matroska_video_default_duration(host_path(path))
            line += f", DefaultDuration {current or 'unset'}"
            line += f" -> mkvpropedit --edit track:v1 --set default-duration={round(1e9 * den / num)}"
        else:
            line += " -> remux to MKV, then set DefaultDuration"
        findings.append(line)
    return findings


# --- Journal ----------------------------------------------------------------


def journal_events(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Jellyfin's structured log events from `journalctl -o json` lines."""
    for line in lines:
        message = json.loads(line).get("MESSAGE") or ""
        if isinstance(message, list):
            message = bytes(message).decode("utf-8", "replace")
        if not isinstance(message, str) or not message.startswith("{"):
            continue
        try:
            yield json.loads(message)
        except json.JSONDecodeError:
            continue  # a plain log line that happens to start with a brace


def describe_transcode(arguments: str) -> tuple[str, str] | None:
    """(source file name, what the HLS job did) for an ffmpeg command line."""
    if " -f hls " not in arguments:
        return None
    source = re.search(r'-i file:"([^"]+)"', arguments)
    video = re.search(r"-codec:v:0 (\S+)", arguments)
    audio = re.search(r"-codec:a:0 (\S+)", arguments)
    if not video:
        kind = "no video"
    elif video.group(1) == "copy":
        kind = "remux" + (" (Dolby Vision stripped)" if "remove_dovi" in arguments else "")
    else:
        kind = "video " + video.group(1)
    if "tonemap" in arguments:
        kind += " + SDR tonemap"
    if "subtitles=" in arguments or "overlay" in arguments:
        kind += " + subtitle burn-in"
    kind += ", audio " + (audio.group(1) if audio else "none")
    return (source.group(1).rsplit("/", 1)[-1] if source else "?"), kind


def journal_findings(lines: Iterable[str]) -> dict[str, list[str]]:
    transcodes: dict[tuple[str, str], list[Any]] = {}
    clients: collections.Counter[str] = collections.Counter()
    for event in journal_events(lines):
        if event.get("@m", "").startswith("Playback stopped reported by app"):
            clients[str(event.get("0"))] += 1
        job = describe_transcode(event.get("Arguments", ""))
        if job:
            entry = transcodes.setdefault(job, [event.get("@t", "")[:10], 0])
            entry[1] += 1
    return {
        "transcodes": [f"{day} x{n:<3} {kind:45} {name}" for (name, kind), (day, n) in sorted(transcodes.items())],
        "clients": [f"{client}: {n}" for client, n in clients.most_common()],
    }


# --- Report -----------------------------------------------------------------


def print_section(key: str, title: str, lines: list[str], limit: int) -> None:
    print(f"\n== {key}: {title} ({len(lines)})")
    shown = lines if limit <= 0 else lines[:limit]
    for line in shown:
        print(f"   {line}")
    if len(shown) < len(lines):
        print(f"   ... {len(lines) - len(shown)} more (--limit 0 for all)")


def audit(args: argparse.Namespace) -> None:
    conn = connect(JELLYFIN_DB)
    print(f"Library: {library_summary(conn)}")
    for key, title, lines in run_sql_checks(conn, args.subtitle_languages.split(",")):
        print_section(key, title, lines, args.limit)

    if args.measure_fps:
        print_section("fps_measured", "Measured frame rate of the odd_fps files", fps_findings(conn), args.limit)

    arr = ArrLibrary.fetch()
    jellyfin_paths = dict(conn.execute("select Path, Show from items"))
    language = original_language_findings(audio_tracks(conn), arr.original_language)
    print_section(
        "dubbed_default", "Default audio is not the original language, which is present", language["dubbed_default"],
        args.limit,
    )  # fmt: skip
    print_section("no_original_audio", "No original-language audio track", language["no_original_audio"], args.limit)
    print_section("unmapped_language", "Original language name with no code", language["unmapped_language"], 0)
    tracking = tracking_findings(jellyfin_paths, arr)
    print_section("untracked", "In Jellyfin, not tracked by Sonarr/Radarr", tracking["untracked"], args.limit)
    print_section("unscanned", "Tracked by Sonarr/Radarr, not in Jellyfin", tracking["unscanned"], args.limit)

    files = file_findings(jellyfin_paths)
    print_section("mislabelled_container", "Extension does not match the container", files["mislabelled_container"], 0)
    print_section("missing_file", "In Jellyfin, missing on disk (rescan pending?)", files["missing_file"], args.limit)
    print_section(
        "orphan_trickplay",
        "Folders with stale trickplay data (media file gone)",
        orphan_trickplay(HOST_MEDIA),
        args.limit,
    )

    journal = subprocess.Popen(
        ["journalctl", "-u", "jellyfin", "-o", "json", "--no-pager", "--since", args.since],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert journal.stdout is not None
    history = journal_findings(journal.stdout)
    if journal.wait():
        raise RuntimeError(f"journalctl exited {journal.returncode}")
    print_section("transcodes", f"HLS transcode jobs since {args.since}", history["transcodes"], 0)
    print_section("clients", f"Playback sessions by client since {args.since}", history["clients"], 0)


def forward(args: argparse.Namespace) -> int:
    """Rerun this file as root on the media host, streaming its report."""
    remote = ["sudo", "python3", "-", "--remote", "--since", args.since, "--limit", str(args.limit)]
    remote += ["--subtitle-languages", args.subtitle_languages] + (["--measure-fps"] if args.measure_fps else [])
    with open(__file__, "rb") as source:
        return subprocess.run(["ssh", args.host, shlex.join(remote)], stdin=source, check=False).returncode


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="lab")
    parser.add_argument("--since", default="30 days ago")
    parser.add_argument("--subtitle-languages", default="eng,fre")
    parser.add_argument("--limit", type=int, default=15)
    parser.add_argument("--measure-fps", action="store_true")
    parser.add_argument("--remote", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args(sys.argv[1:])
    if not args.remote:
        return forward(args)
    audit(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
