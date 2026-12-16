#!/usr/bin/env python3
"""Audit of the Jellyfin library for issues that cost a direct play.

Runs as root on the media host (`mise run media:audit` from a workstation).
It reads:

- the Jellyfin database (opened read-only) for codecs, Dolby Vision
  configuration, frame rates, track flags, and metadata;
- the Sonarr and Radarr APIs (keys read from their config.xml in-process,
  never printed) for each title's original language, the files they track,
  and episode files whose release name, length or content says Sonarr filed
  them as the wrong episode;
- the Jellyfin API for why active sessions transcode;
- the media tree for mislabelled containers, stale trickplay folders, and
  sidecar subtitles that are not UTF-8 or read as hearing-impaired without
  being named so;
- the Jellyfin journal for HLS transcode jobs and playback clients.

It never changes the library. The optional decode check (--decode-minutes)
decodes the end of each file (or all of it, --decode-full) through
Jellyfin's ffmpeg and keeps its results in
/var/lib/media_audit, so each run resumes where the last stopped and the
report always lists the known decode errors. media_fix applies the fixes.

The exit status is non-zero only when a check itself fails, so a partial
audit cannot look clean.
"""

import argparse
import codecs
import collections
import contextlib
import datetime
import fcntl
import itertools
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, NamedTuple, NotRequired, TypedDict

import yaml

JELLYFIN_DB = "/mnt/services/jellyfin/data/jellyfin.db"
# Written by the media_tools role: Sonarr/Radarr/Jellyfin/Bazarr base URLs (from
# service_ports) and the name of the Jellyfin API key to use.
CONFIG = "/etc/media_audit.json"
# Findings the operator reviewed and keeps (load_accepted); edited by hand on the host.
ACCEPTED = "/etc/media_audit_accepted.json"
DECODE_CACHE = "/var/lib/media_audit/decode.json"
# Titles media_language changed the metadata language of but has not refreshed yet.
METADATA_PENDING = "/var/lib/media_audit/metadata_pending.json"
# Jellyfin, Sonarr and Radarr all bind the host's media tree at /media.
CONTAINER_MEDIA, HOST_MEDIA = "/media/", "/mnt/media/"
FFPROBE = ["podman", "exec", "jellyfin", "/usr/lib/jellyfin-ffmpeg/ffprobe"]
# Niced inside the container: podman exec processes descend from conmon, not
# from this script, so the calling unit's Nice= never reaches them.
NICE_FFMPEG = ["nice", "-n", "19", "/usr/lib/jellyfin-ffmpeg/ffmpeg"]
FFMPEG = ["podman", "exec", "jellyfin", *NICE_FFMPEG]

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
# ISO 639-1 codes and their ISO 639-2/B code, as Jellyfin 12.4's iso6392.txt
# lists them: its NormalizeLanguage resolves a TMDB original language (which
# Jellyfin stores as OriginalLanguage) and a user's language preference
# through that table before comparing them with track languages.
ISO_639_1 = {
    "aa": "aar", "ab": "abk", "af": "afr", "ak": "aka", "am": "amh", "ar": "ara", "an": "arg", "as": "asm",
    "av": "ava", "ae": "ave", "ay": "aym", "az": "aze", "ba": "bak", "bm": "bam", "be": "bel", "bn": "ben",
    "bh": "bih", "bi": "bis", "bo": "tib", "bs": "bos", "br": "bre", "bg": "bul", "ca": "cat", "cs": "cze",
    "ch": "cha", "ce": "che", "cu": "chu", "cv": "chv", "kw": "cor", "co": "cos", "cr": "cre", "cy": "wel",
    "da": "dan", "de": "ger", "dv": "div", "dz": "dzo", "el": "gre", "en": "eng", "eo": "epo", "et": "est",
    "eu": "baq", "ee": "ewe", "fo": "fao", "fa": "per", "fj": "fij", "fi": "fin", "fr": "fre", "fy": "fry",
    "ff": "ful", "gd": "gla", "ga": "gle", "gl": "glg", "gv": "glv", "gn": "grn", "gu": "guj", "ht": "hat",
    "ha": "hau", "he": "heb", "hz": "her", "hi": "hin", "ho": "hmo", "hr": "hrv", "hu": "hun", "hy": "arm",
    "ig": "ibo", "is": "ice", "io": "ido", "ii": "iii", "iu": "iku", "ie": "ile", "ia": "ina", "id": "ind",
    "ik": "ipk", "it": "ita", "jv": "jav", "ja": "jpn", "kl": "kal", "kn": "kan", "ks": "kas", "ka": "geo",
    "kr": "kau", "kk": "kaz", "km": "khm", "ki": "kik", "rw": "kin", "ky": "kir", "kv": "kom", "kg": "kon",
    "ko": "kor", "kj": "kua", "ku": "kur", "lo": "lao", "la": "lat", "lv": "lav", "li": "lim", "ln": "lin",
    "lt": "lit", "lb": "ltz", "lu": "lub", "lg": "lug", "mh": "mah", "ml": "mal", "mr": "mar", "mk": "mac",
    "mg": "mlg", "mt": "mlt", "mn": "mon", "mi": "mao", "ms": "may", "my": "bur", "na": "nau", "nv": "nav",
    "nr": "nbl", "nd": "nde", "ng": "ndo", "ne": "nep", "nl": "dut", "nn": "nno", "nb": "nob", "no": "nor",
    "ny": "nya", "oc": "oci", "oj": "oji", "or": "ori", "om": "orm", "os": "oss", "pa": "pan", "pi": "pli",
    "pl": "pol", "pt": "por", "ps": "pus", "qu": "que", "rm": "roh", "ro": "rum", "rn": "run", "ru": "rus",
    "sg": "sag", "sa": "san", "sr": "srp", "si": "sin", "sk": "slo", "sl": "slv", "se": "sme", "sm": "smo",
    "sn": "sna", "sd": "snd", "so": "som", "st": "sot", "es": "spa", "sq": "alb", "sc": "srd", "ss": "ssw",
    "su": "sun", "sw": "swa", "sv": "swe", "ty": "tah", "ta": "tam", "tt": "tat", "te": "tel", "tg": "tgk",
    "tl": "tgl", "th": "tha", "ti": "tir", "to": "ton", "tn": "tsn", "ts": "tso", "tk": "tuk", "tr": "tur",
    "tw": "twi", "ug": "uig", "uk": "ukr", "ur": "urd", "uz": "uzb", "ve": "ven", "vi": "vie", "vo": "vol",
    "wa": "wln", "wo": "wol", "xh": "xho", "yi": "yid", "yo": "yor", "za": "zha", "zh": "chi", "ze": "chi",
    "zu": "zul",
}  # fmt: skip
# TMDB original_language codes in the language Sonarr/Radarr name: TMDB's
# own "cn" is Cantonese, which they call Chinese, and they call Bokmål
# Norwegian. Jellyfin's playback knows no "cn" and reads "nb" as nob (see jellyfin_language).
TMDB_LANGUAGE_CODES = ISO_639_1 | {"cn": "chi", "nb": "nor"}
UNTAGGED = {"", "und", "unk", "zxx"}
SECONDARY_AUDIO = ("comment", "descri", "(ad)", "compatib")
STANDARD_FPS = [(24000, 1001), (24, 1), (25, 1), (30000, 1001), (30, 1), (50, 1), (60000, 1001), (60, 1)]

VIEWS = """
create temp view items as
select Id, Type, Path, Name, Overview, Size, TotalBitrate, RunTimeTicks, IndexNumber, ParentIndexNumber, SeriesId,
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
# Dolby Vision validity mirrors Jellyfin 12's MediaStream.GetVideoColorRange:
# P8 accepts compat id 1, 2 or 4 and P10 also 0; a compat id that names an
# HDR base layer (P8/P10 compat 1 or 4, and P7) also needs base-layer colour
# tags of bt2020 primaries, a bt2020nc matrix, and the matching transfer.
# Anything else is DOVIInvalid and plays as plain HDR/SDR. The SQL case and
# dv_expected_transfer() are the same table; a unit test keeps them in step.
# Jellyfin treats a stream as Dolby Vision at all only when DV_ELIGIBLE holds:
# a P5/7/8/10 record with RPU and base layer and a compat id of 0, 1, 2, 4 or
# 6, or a Dolby Vision codec tag. Other records play as their base layer.
DV_ELIGIBLE = """((v.DvProfile in (5, 7, 8, 10) and v.RpuPresentFlag = 1 and v.BlPresentFlag = 1
                  and v.DvBlSignalCompatibilityId in (0, 1, 2, 4, 6))
                 or lower(coalesce(v.CodecTag, '')) in ('dovi', 'dvh1', 'dvhe', 'dav1'))"""
DV_EXPECTED_TRANSFER = """(case
  when v.DvProfile = 7 or (v.DvProfile in (8, 10) and v.DvBlSignalCompatibilityId = 1) then 'smpte2084'
  when v.DvProfile in (8, 10) and v.DvBlSignalCompatibilityId = 4 then 'arib-std-b67' end)"""
DV_BAD_COMPAT = """((v.DvProfile = 8 and coalesce(v.DvBlSignalCompatibilityId, -1) not in (1, 2, 4))
  or (v.DvProfile = 10 and coalesce(v.DvBlSignalCompatibilityId, -1) not in (0, 1, 2, 4)))"""
DV_BAD_TAGS = f"""({DV_EXPECTED_TRANSFER} is not null
  and (lower(coalesce(v.ColorTransfer, '')) != {DV_EXPECTED_TRANSFER}
       or lower(coalesce(v.ColorPrimaries, '')) != 'bt2020' or lower(coalesce(v.ColorSpace, '')) != 'bt2020nc'))"""
DV_INVALID = f"({DV_ELIGIBLE} and ({DV_BAD_COMPAT} or {DV_BAD_TAGS}))"
DV_EL = f"({DV_ELIGIBLE} and v.DvProfile = 7)"
HI10P = "(v.Codec = 'h264' and (v.BitDepth >= 10 or v.Profile like 'High 10%'))"
# Video a typical hardware client cannot direct play: the stream transcodes,
# and with it any audio HLS cannot carry. P7's enhancement layer counts too.
VIDEO_TRANSCODE_RISK = f"({DV_INVALID} or {DV_EL} or {HI10P} or v.Codec not in ('h264', 'hevc', 'vp9'))"


def dv_expected_transfer(profile: int, compat: int | None) -> str | None:
    """The base-layer transfer Jellyfin requires for a Dolby Vision profile and compat id, if any."""
    if profile == 7 or (profile in (8, 10) and compat == 1):
        return "smpte2084"
    if profile in (8, 10) and compat == 4:
        return "arib-std-b67"
    return None


# (key, title, query). Each query returns one text column, one finding per row.
# Named parameters: :keep_subs is a JSON array of subtitle languages.
SQL_CHECKS: list[tuple[str, str, str]] = [
    ("dv_invalid", "Dolby Vision Jellyfin marks invalid and plays as plain HDR/SDR: an out-of-spec compat id"
                   " (P8 not 1/2/4, P10 not 0/1/2/4), or base-layer colour tags that do not match it"
                   " (PQ, or HLG for compat 4, with bt2020 primaries and a bt2020nc matrix)",
     f"""select i.Title || ' -- P' || v.DvProfile || ' compat ' || coalesce(v.DvBlSignalCompatibilityId, '?') || ': '
               || case when {DV_BAD_COMPAT} then 'compat id' else 'colour tags' end || ' '
               || coalesce(nullif(v.ColorTransfer, ''), '?') || '/' || coalesce(nullif(v.ColorPrimaries, ''), '?')
               || '/' || coalesce(nullif(v.ColorSpace, ''), '?')
         from items i join v on v.ItemId = i.Id where {DV_INVALID} order by 1"""),
    ("dv_el", "Dolby Vision P7 with an enhancement layer (most clients transcode it;"
              " media_fix redownload --from-audit dv_el)",
     f"""select i.Title || ' -- P7' from items i join v on v.ItemId = i.Id where {DV_EL} order by 1"""),
    ("video_codec", "Video codec other than H.264/HEVC/VP9 (AV1, MPEG-4 ASP, ... need a software decoder or a transcode)",
     """select v.Codec || coalesce(' ' || nullif(v.Profile, ''), '') || ': ' || count(*) || ' -- e.g. ' || min(i.Title)
        from items i join v on v.ItemId = i.Id where v.Codec not in ('h264', 'hevc', 'vp9')
        group by v.Codec, v.Profile order by count(*) desc"""),
    ("hi10p", "10-bit H.264 (informational: no hardware decode, so clients decode in software or transcode)",
     f"""select i.Show || ': ' || count(*) from items i join v on v.ItemId = i.Id where {HI10P}
         group by i.Show order by count(*) desc"""),
    ("truehd_at_risk", "TrueHD on a file whose video is likely to transcode (HLS cannot carry TrueHD, so Atmos is lost)",
     f"""select i.Title || ' -- ' || v.Codec || coalesce(' P' || v.DvProfile, '') || ', '
               || (select group_concat(distinct coalesce(nullif(a.Profile, ''), a.Codec)) from a
                   where a.ItemId = i.Id and a.Codec = 'truehd')
         from items i join v on v.ItemId = i.Id
         where {VIDEO_TRANSCODE_RISK} and exists (select 1 from a where a.ItemId = i.Id and a.Codec = 'truehd')
         order by 1"""),
    ("frame_rate_mismatch", "Header frame rate differs from the average (variable rate or a field-rate header;"
                            " refresh-rate switching picks the wrong mode)",
     """select i.Show || ': header ' || printf('%.3f', v.RealFrameRate) || ', average '
               || printf('%.3f', min(v.AverageFrameRate)) || case when max(v.AverageFrameRate) - min(v.AverageFrameRate) > 0.001
                  then '-' || printf('%.3f', max(v.AverageFrameRate)) else '' end || ' x' || count(*)
        from items i join v on v.ItemId = i.Id
        where v.AverageFrameRate > 0 and v.RealFrameRate > 0 and abs(v.AverageFrameRate - v.RealFrameRate) > 0.05
        group by i.Show, round(v.RealFrameRate, 2) order by count(*) desc"""),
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
    ("same_language_default_subs", "Full subtitle flagged default in the default audio's language"
                                   " (Jellyfin's Default subtitle mode turns it on for every playback)",
     """select i.Title || ' -- ' || group_concat(s.Lang || ' ' || s.Codec || coalesce(' "' || s.Title || '"', ''), ', ')
        from items i join s on s.ItemId = i.Id
        where s.IsDefault = 1 and coalesce(s.IsForced, 0) = 0 and s.Lang != 'und'
          and exists (select 1 from a where a.ItemId = i.Id and a.IsDefault = 1 and norm_lang(a.Lang) = norm_lang(s.Lang))
        group by i.Id order by 1"""),
    ("same_language_forced_subs", "Forced subtitle in the default audio's language (informational: usually translates"
                                  " foreign-language dialogue; one as long as the full track is likely mis-flagged)",
     """select i.Show || ': ' || s.Lang || ' x' || count(distinct i.Id)
        from items i join s on s.ItemId = i.Id
        where s.IsForced = 1 and s.Lang != 'und'
          and exists (select 1 from a where a.ItemId = i.Id and a.IsDefault = 1 and norm_lang(a.Lang) = norm_lang(s.Lang))
        group by i.Show, s.Lang order by count(distinct i.Id) desc, 1"""),
    ("ass_subs", "Styled ASS/SSA subtitles (informational: a client without libass burns them in, which transcodes)",
     """select i.Show || ': ' || count(distinct i.Id) from items i join s on s.ItemId = i.Id
        where lower(s.Codec) in ('ass', 'ssa') group by i.Show order by count(distinct i.Id) desc"""),
    ("hi_unflagged_embedded", "Embedded subtitle titled SDH/HI/CC without the hearing-impaired flag"
                              " (media_fix tracks sets it)",
     """select i.Show || ': ' || s.Lang || ' "' || s.Title || '" x' || count(*) from items i join s on s.ItemId = i.Id
        where s.IsExternal = 0 and coalesce(s.IsHearingImpaired, 0) = 0 and is_hi_track_title(s.Title)
        group by i.Show, s.Lang, s.Title order by count(*) desc"""),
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
    ("no_original_language", "Movie or series without an original language in Jellyfin (media_fix metadata"
                             " refreshes them; until then original-language playback falls back to the default track)",
     """select b.Name || coalesce(' (' || b.ProductionYear || ')', '') from BaseItems b
        where (b.Type like '%.Movie' or b.Type like '%.Series') and b.IsVirtualItem = 0
          and coalesce(b.OriginalLanguage, '') = ''
        order by 1"""),
    ("audio_preference", "Users not set to original-language audio without the default-track override"
                         " (media_fix users sets it)",
     """select Username || ': ' || coalesce(nullif(AudioLanguagePreference, ''), 'any language')
               || case when PlayDefaultAudioTrack then ', play default track' else '' end
        from Users where coalesce(AudioLanguagePreference, '') != 'OriginalLanguage' or PlayDefaultAudioTrack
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
        group by coalesce(i.SeriesId, i.Show), i.ParentIndexNumber, i.IndexNumber having count(*) > 1
        order by 1"""),
]  # fmt: skip


def connect(path: str) -> sqlite3.Connection:
    """Open the Jellyfin database read-only, with the audit's temp views and SQL functions."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.create_function("is_hi_track_title", 1, is_hi_track_title, deterministic=True)
    conn.create_function("norm_lang", 1, normalise_language, deterministic=True)
    conn.executescript(VIEWS)
    return conn


def normalise_language(code: str | None) -> str:
    code = (code or "").strip().lower()
    return LANGUAGE_ALIASES.get(code, code) or "und"


def jellyfin_language(code: str | None) -> str | None:
    """A TMDB original language or a user's language preference as Jellyfin 12.4's NormalizeLanguage resolves it.

    Returns the ISO 639-2/B code, or None for no language. A code Jellyfin
    does not know (TMDB's "cn") comes back as given: it then matches no track,
    as upstream, rather than counting as no original language, which would
    let the default flag pick the audio.
    """
    code = (code or "").strip().lower()
    if not code:
        return None
    return ISO_639_1.get(code) or normalise_language(code)


def sql_params(keep_subs: list[str]) -> dict[str, str]:
    """The named parameters SQL_CHECKS queries use."""
    # The database keeps the muxer's tag, so match both the /B and /T spellings.
    keep = {normalise_language(code) for code in keep_subs} | {"und"}
    keep |= {alias for alias, code in LANGUAGE_ALIASES.items() if code in keep}
    return {"keep_subs": json.dumps(sorted(keep))}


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
    Items whose audio is all untagged cannot be checked, so they get their own list.
    """
    dubbed: collections.Counter[tuple[str, str, str]] = collections.Counter()
    no_original: collections.Counter[tuple[str, str, str]] = collections.Counter()
    untagged: collections.Counter[tuple[str, str]] = collections.Counter()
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
            untagged[(show, code)] += 1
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
        "untagged_audio": [f"{show}: original {code} x{n}" for (show, code), n in untagged.most_common()],
        "unmapped_language": [f"{name} x{n} (add to LANGUAGE_CODES)" for name, n in unmapped.most_common()],
    }


def metadata_language_findings(
    titles: Iterable[tuple[str, str, str]], original_of: Callable[[str], str | None]
) -> list[str]:
    """Movies and series whose Jellyfin original language disagrees with Sonarr/Radarr.

    `titles` holds (name, path, Jellyfin OriginalLanguage) with series paths
    ending in "/" so they match the Sonarr series prefix. Titles either side
    leaves blank or unmapped are skipped: no_original_language and
    unmapped_language report those.
    """
    lines = []
    for name, path, language in titles:
        arr_name = original_of(path)
        expected = LANGUAGE_CODES.get(arr_name or "")
        if not expected or not language:
            continue
        actual = TMDB_LANGUAGE_CODES.get(language.lower())
        if actual != expected:
            lines.append(f"{name}: Jellyfin {language}{'' if actual else ' (unmapped)'}, Sonarr/Radarr {arr_name}")
    return sorted(lines)


class Retitle(NamedTuple):
    """A movie or series whose metadata media_language moves to its original language."""

    item_id: str
    name: str
    language: str
    country: str | None  # None: keep the item's own


def metadata_targets(
    rows: Iterable[tuple[str, str, str, str | None, str | None]], languages: dict[str, str], pending: set[str]
) -> list[Retitle]:
    """Movies and series whose metadata language is not their original language, when that one is listed.

    rows hold (Id, Name, OriginalLanguage, PreferredMetadataLanguage,
    PreferredMetadataCountryCode); languages maps an ISO 639-1 code to the
    country to set where the item has none. Ids in pending had their
    language set by a run that stopped before the refresh, so they stay
    targets until one finishes.
    """
    targets = []
    for item_id, name, original, language, country in rows:
        original = (original or "").lower()
        if original not in languages or ((language or "").lower() == original and item_id not in pending):
            continue
        targets.append(Retitle(item_id, name, original, None if country else languages[original]))
    return sorted(targets, key=lambda target: target.name)


def metadata_rows(conn: sqlite3.Connection) -> list[tuple[str, str, str, str | None, str | None]]:
    return conn.execute(
        """select Id, Name, OriginalLanguage, PreferredMetadataLanguage, PreferredMetadataCountryCode
           from BaseItems where (Type like '%.Movie' or Type like '%.Series') and IsVirtualItem = 0"""
    ).fetchall()


def load_metadata_pending(path: str) -> set[str]:
    try:
        with open(path) as f:
            return set(json.load(f))
    except FileNotFoundError:
        return set()


# --- Subtitle policy ------------------------------------------------------------
# The household's rule: subtitles always on, French with French audio and
# English with any other. The rule belongs to the users' settings, not the
# files (same_language_default_subs keeps files neutral), so this check reports
# what each user's settings make Jellyfin pick. The functions below mirror
# Jellyfin 12.4's MediaSourceManager.SetDefaultAudioStreamIndex and
# MediaStreamSelector.GetDefaultSubtitleStreamIndex.

UNDEFINED_LANGUAGES = {"", "und", "unknown", "undetermined", "mul", "zxx"}
# Jellyfin's SubtitlePlaybackMode enum, as the Users table stores it.
SUBTITLE_MODES = {0: "Default", 1: "Always", 2: "OnlyForced", 3: "None", 4: "Smart"}


class Stream(NamedTuple):
    """An audio (kind 0) or subtitle (kind 2) stream, in Jellyfin's index order."""

    kind: int
    language: str  # as normalise_language returns it
    default: bool
    forced: bool
    external: bool
    original: bool
    path: str = ""  # a sidecar's container path
    stream_index: int = -1  # Jellyfin's stream Index, which remembered selections name


class PolicyItem(NamedTuple):
    """A movie or episode with its audio and subtitle streams."""

    show: str
    path: str  # container path
    # jellyfin_language of the TMDB code, which an episode without one inherits from its series
    original_language: str | None
    streams: list[Stream]
    id: str = ""


class UserSettings(NamedTuple):
    """The Users columns Jellyfin's track selection reads."""

    name: str
    mode: int  # SUBTITLE_MODES
    subtitle_language: str  # jellyfin_language of the preference; "" for any language
    audio_preference: str  # "OriginalLanguage", a language code, or "" for any language
    play_default: bool
    remember_audio: bool
    remember_subtitles: bool


def user_settings(conn: sqlite3.Connection) -> list[UserSettings]:
    return [
        UserSettings(name, mode, jellyfin_language(sub) or "", audio or "", bool(default), bool(ra), bool(rs))
        for name, mode, sub, audio, default, ra, rs in conn.execute(
            """select Username, SubtitleMode, SubtitleLanguagePreference, AudioLanguagePreference,
                      PlayDefaultAudioTrack, RememberAudioSelections, RememberSubtitleSelections
               from Users order by Username"""
        )
    ]


def jellyfin_audio(
    streams: list[Stream],
    original_language: str | None,
    preference: str = "OriginalLanguage",
    play_default: bool = False,
) -> Stream | None:
    """The audio Jellyfin plays for a user's audio preference, without a remembered choice.

    original_language is the item's original language as jellyfin_language
    resolves it, or None. On the original-language preference without
    play_default, a track flagged original wins when it is in that language
    (or the item has none). Otherwise the tracks rank by the preferred
    language, then forced, then default, and play_default takes the first
    default track of that ranking.
    """
    audio = [s for s in streams if s.kind == 0]
    by_original = preference.lower() == "originallanguage"
    if by_original and not play_default:
        flagged = next((s for s in audio if s.original), None)
        if flagged and (not original_language or flagged.language == original_language):
            return flagged
    preferred = original_language if by_original else jellyfin_language(preference)
    ranked = sorted(  # sorted is stable in reverse, as Jellyfin's OrderByDescending is
        audio, key=lambda s: (preferred is not None and s.language == preferred, s.forced, s.default, s.external),
        reverse=True,
    )  # fmt: skip
    if play_default:
        return next((s for s in ranked if s.default), next(iter(ranked), None))
    return next(iter(ranked), None)


def jellyfin_default_subtitle(
    streams: list[Stream], preferred: set[str], mode: int, audio_language: str
) -> Stream | None:
    """The subtitle Jellyfin turns on for a user's subtitle mode (SUBTITLE_MODES) and language.

    preferred holds the user's subtitle language (empty: any language);
    audio_language is the language of the audio that plays, which Smart mode
    compares with it.
    """

    def matches(s: Stream) -> bool:
        return not preferred or s.language in preferred

    def only_forced() -> Stream | None:
        forced = [s for s in ranked if s.forced and (matches(s) or s.language in UNDEFINED_LANGUAGES)]
        return max(forced, key=lambda s: (matches(s), s.language in UNDEFINED_LANGUAGES), default=None)

    ranked = sorted(
        (s for s in streams if s.kind == 2),
        key=lambda s: (
            s.external, s.default, not s.forced and matches(s), s.forced and matches(s),
            s.forced and s.language in UNDEFINED_LANGUAGES, s.forced,
        ),
        reverse=True,  # Python's sort stays stable in reverse, like LINQ's OrderByDescending
    )  # fmt: skip
    match SUBTITLE_MODES.get(mode):
        case "Default":
            return next((s for s in ranked if s.external or s.default or s.forced), None)
        case "Smart" if audio_language not in preferred:
            return next((s for s in ranked if matches(s)), None)
        case "Always":
            return next((s for s in ranked if not s.forced and matches(s)), None) or only_forced()
        case "Smart" | "OnlyForced":
            return only_forced()
        case _:
            return None


def policy_language(audio_language: str) -> str:
    """The subtitle language the household wants with this audio: French for French, else English."""
    return "fre" if audio_language == "fre" else "eng"


def describe_stream(stream: Stream | None) -> str:
    if stream is None:
        return "none"
    kind = "sidecar" if stream.external else "embedded"
    return f"{stream.language} {kind}" + (" forced" if stream.forced else "")


def jellyfin_tracks(
    item: PolicyItem, user: UserSettings, remembered: tuple[int | None, int | None] = (None, None)
) -> tuple[Stream | None, Stream | None]:
    """The audio and subtitle Jellyfin plays for user, as MediaSourceManager picks them.

    remembered holds the audio and subtitle stream indexes the user's
    UserData keeps for the item (subtitle -1: off). A remembered index wins
    while its Remember setting is on and the stream still exists, except a
    full subtitle under OnlyForced, and any subtitle under None.
    """
    audio_index, subtitle_index = remembered
    audio = None
    if user.remember_audio and audio_index is not None:
        audio = next((s for s in item.streams if s.kind == 0 and s.stream_index == audio_index), None)
    if audio is None:
        audio = jellyfin_audio(item.streams, item.original_language, user.audio_preference, user.play_default)
    mode = SUBTITLE_MODES.get(user.mode)
    if user.remember_subtitles and subtitle_index is not None and mode != "None":
        if subtitle_index == -1:
            return audio, None
        saved = next((s for s in item.streams if s.kind == 2 and s.stream_index == subtitle_index), None)
        if saved and (mode != "OnlyForced" or saved.forced):
            return audio, saved
    preferred = {user.subtitle_language} - {""}
    return audio, jellyfin_default_subtitle(item.streams, preferred, user.mode, audio.language if audio else "")


def subtitle_policy_problem(item: PolicyItem, user: UserSettings) -> str | None:
    """How the subtitle Jellyfin turns on for these user settings misses the household rule, or None.

    Items whose played audio is untagged are skipped: untagged_audio reports them.
    """
    audio, chosen = jellyfin_tracks(item, user)
    if audio is None or audio.language in UNDEFINED_LANGUAGES:
        return None
    want = policy_language(audio.language)
    streams = item.streams
    if chosen and not chosen.forced and chosen.language == want:
        return None
    available = any(s.kind == 2 and not s.forced and s.language == want for s in streams)
    return f"{audio.language} audio plays {describe_stream(chosen)}, wants {want}" + (
        "" if available else f" (no full {want} subtitle)"
    )


def policy_items(conn: sqlite3.Connection) -> Iterator[PolicyItem]:
    """Every movie and episode with its audio and subtitle streams."""
    rows = conn.execute(
        # coalesce, not nullif: like Episode.GetInheritedOriginalLanguage, an episode inherits only a NULL.
        """select i.Id, i.Show, i.Path, coalesce(b.OriginalLanguage, p.OriginalLanguage),
                  m.StreamType, m.Language, m.IsDefault, m.IsForced, m.IsExternal, m.IsOriginal, m.Path, m.StreamIndex
           from items i join BaseItems b on b.Id = i.Id left join BaseItems p on p.Id = i.SeriesId
           join MediaStreamInfos m on m.ItemId = i.Id and m.StreamType in (0, 2)
           order by i.Id, m.StreamIndex"""
    )
    for item_id, group in itertools.groupby(rows, key=lambda row: row[0]):
        rows_of_item = list(group)
        _id, show, item_path, tmdb_language, *_ = rows_of_item[0]
        streams = [
            Stream(
                kind, normalise_language(lang), bool(default), bool(forced), bool(external), bool(original),
                stream_path if external else "", index,
            )
            for *_, kind, lang, default, forced, external, original, stream_path, index in rows_of_item
        ]  # fmt: skip
        yield PolicyItem(show, item_path, jellyfin_language(tmdb_language), streams, item_id)


def plays_french(item: PolicyItem) -> bool:
    """Whether the audio Jellyfin plays for this item is French."""
    audio = jellyfin_audio(item.streams, item.original_language)
    return audio is not None and audio.language == "fre"


def english_subtitles(item: PolicyItem) -> list[Stream]:
    return [s for s in item.streams if s.kind == 2 and s.language == "eng"]


def english_subs_on_french_audio(items: Iterable[PolicyItem]) -> list[PolicyItem]:
    """Items playing French audio that carry English subtitles, embedded or sidecar (the household wants none)."""
    return [item for item in items if plays_french(item) and english_subtitles(item)]


def english_subs_french_audio_findings(items: Iterable[PolicyItem]) -> list[str]:
    counts: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    for item in english_subs_on_french_audio(items):
        counts[item.show]["items"] += 1
        for stream in english_subtitles(item):
            counts[item.show][describe_stream(stream)] += 1
    return [
        f"{show}: {c.pop('items')} items ({', '.join(f'{kind} x{n}' for kind, n in sorted(c.items()))})"
        for show, c in sorted(counts.items())
    ]


def settings_label(names: list[str], user: UserSettings) -> str:
    """[users: subtitle mode and language], plus the audio settings when they are not the household's."""
    audio = "" if user.audio_preference == "OriginalLanguage" else f", audio {user.audio_preference or 'any'}"
    default = ", play default audio" if user.play_default else ""
    language = user.subtitle_language or "any language"
    return f"[{', '.join(names)}: {SUBTITLE_MODES.get(user.mode, user.mode)} {language}{audio}{default}]"


def subtitle_policy_findings(users: list[UserSettings], items: list[PolicyItem]) -> list[str]:
    """Shows where a user's settings break the household subtitle rule, counted per show and problem.

    Users whose selection settings match are evaluated once. A track a user
    picked by hand is remembered per item: remembered_choices reports those.
    Jellyfin takes one subtitle language per user, so with another language
    French audio plays no subtitle: that accepted compromise is one line per
    settings, not a line per show.
    """
    groups: dict[UserSettings, list[str]] = {}
    for user in users:
        groups.setdefault(user._replace(name="", remember_audio=False, remember_subtitles=False), []).append(user.name)
    lines = []
    for user, names in sorted(groups.items()):
        label, counts, compromise = settings_label(names, user), collections.Counter(), 0
        for item in items:
            if not (problem := subtitle_policy_problem(item, user)):
                continue
            audio, chosen = jellyfin_tracks(item, user)
            if audio and audio.language == "fre" and chosen is None and user.subtitle_language not in ("fre", ""):
                compromise += 1
            else:
                counts[(item.show, problem)] += 1
        lines += [f"{label} {show}: {problem} x{n}" for (show, problem), n in counts.most_common()]
        if compromise:
            lines.append(f"{label} accepted: French audio plays no subtitle on {compromise} items")
    return lines


def settings_simulation(users: list[UserSettings], items: list[PolicyItem]) -> list[str]:
    """How many items break the subtitle rule under each subtitle mode and language, fewest first.

    Each pair runs with the household audio settings and no remembered
    choice; "(current: ...)" marks the users already on it. Items whose
    audio is untagged are left out, as in subtitle_policy.
    """
    current: dict[tuple[int, str], list[str]] = collections.defaultdict(list)
    for user in users:
        current[(user.mode, user.subtitle_language)].append(user.name)
    scored = []
    for mode, language in itertools.product(sorted(SUBTITLE_MODES), ("eng", "fre", "")):
        user = UserSettings("", mode, language, "OriginalLanguage", False, False, False)
        misses = sum(1 for item in items if subtitle_policy_problem(item, user))
        names = current.get((mode, language))
        scored.append((misses, f"{SUBTITLE_MODES[mode]} {language or 'any language'}", names))
    return [
        f"{label}: {misses} of {len(items)} items miss the rule" + (f" (current: {', '.join(names)})" if names else "")
        for misses, label, names in sorted(scored, key=lambda entry: entry[:2])
    ]


Remembered = tuple[int | None, int | None]


def remembered_selections(conn: sqlite3.Connection) -> dict[tuple[str, str], Remembered]:
    """(user name, item id) -> the audio and subtitle stream indexes Jellyfin remembers for a movie or episode."""
    rows = conn.execute(
        # An item can keep rows under older metadata keys; Jellyfin reads the one under its current key, which
        # is the one playback updates, so the last played row stands for it.
        """select u.Username, d.ItemId, d.AudioStreamIndex, d.SubtitleStreamIndex
           from UserData d join Users u on u.Id = d.UserId join items i on i.Id = d.ItemId
           where d.AudioStreamIndex is not null or d.SubtitleStreamIndex is not null
           order by d.LastPlayedDate nulls first"""
    )
    return {(user, item): (audio, subtitle) for user, item, audio, subtitle in rows}


def describe_choice(kind: str, chosen: Stream | None, settings: Stream | None) -> str:
    def name(stream: Stream | None) -> str:
        return describe_stream(stream) if stream else "off" if kind == "subtitle" else "none"

    return f"{kind} {name(chosen)} instead of {name(settings)}"


def remembered_findings(
    users: list[UserSettings], items: list[PolicyItem], remembered: dict[tuple[str, str], Remembered]
) -> list[str]:
    """Items where a track a user picked by hand overrides what their settings play, per user, show, and choice."""
    counts: collections.Counter[tuple[str, str, str]] = collections.Counter()
    for user in users:
        for item in items:
            saved = remembered.get((user.name, item.id))
            if saved is None:
                continue
            (audio, subtitle), (settings_audio, settings_subtitle) = (
                jellyfin_tracks(item, user, saved),
                jellyfin_tracks(item, user),
            )
            choices = [
                describe_choice(kind, chosen, wanted)
                for kind, chosen, wanted in (
                    ("audio", audio, settings_audio),
                    ("subtitle", subtitle, settings_subtitle),
                )
                if chosen != wanted
            ]
            if choices:
                counts[(user.name, item.show, "; ".join(choices))] += 1
    return [
        f"[{user}] {show}: {choice} x{n}"
        for (user, show, choice), n in sorted(counts.items(), key=lambda entry: (entry[0][0], -entry[1], entry[0][1:]))
    ]


def stream_at(item: PolicyItem, kind: int, index: int | None) -> Stream | None:
    return next((s for s in item.streams if s.kind == kind and s.stream_index == index), None)


def playback_info_findings(
    users: list[tuple[UserSettings, str]],
    items: list[PolicyItem],
    remembered: dict[tuple[str, str], Remembered],
    fetch: Callable[[str, str], dict[str, Any]],
) -> tuple[int, list[str]]:
    """How many (user, item) pairs were compared, and where Jellyfin's own pick disagrees with the audit's model.

    The disagreements are counted per user, show, and difference.

    users pairs each user's settings with their Jellyfin id; fetch(item id,
    user id) returns GET /Items/{id}/PlaybackInfo, whose media source for the
    item's file carries the default audio and subtitle indexes Jellyfin
    starts playback with (subtitle -1: off). A difference means the model
    behind subtitle_policy and remembered_choices is wrong for that case.
    """
    counts: collections.Counter[tuple[str, str, str]] = collections.Counter()
    compared = 0
    for user, user_id in users:
        for item in items:
            info = fetch(item.id, user_id)
            source = next((m for m in info.get("MediaSources") or [] if m.get("Path") == item.path), None)
            if source is None:
                continue
            compared += 1
            audio, subtitle = jellyfin_tracks(item, user, remembered.get((user.name, item.id), (None, None)))
            played = (
                stream_at(item, 0, source.get("DefaultAudioStreamIndex")),
                stream_at(item, 2, source.get("DefaultSubtitleStreamIndex")),
            )
            differences = [
                f"{kind} {describe_stream(jellyfin)}, modelled {describe_stream(model)}"
                for kind, jellyfin, model in (("audio", played[0], audio), ("subtitle", played[1], subtitle))
                if jellyfin != model
            ]
            if differences:
                counts[(user.name, item.show, "; ".join(differences))] += 1
    lines = [f"[{user}] {show}: Jellyfin plays {diff} x{n}" for (user, show, diff), n in sorted(counts.items())]
    return compared, lines


def playback_info_check(ctx: Context) -> list[str]:
    ids = dict(ctx.conn.execute("select Username, Id from Users"))
    users = [(user, ids[user.name].replace("-", "")) for user in ctx.users]

    def fetch(item_id: str, user_id: str) -> dict[str, Any]:
        return jellyfin_request(ctx.config, f"/Items/{item_id.replace('-', '')}/PlaybackInfo?userId={user_id}")

    compared, lines = playback_info_findings(users, ctx.policy_items, remembered_selections(ctx.conn), fetch)
    print(f"PlaybackInfo: compared {compared} of {len(users) * len(ctx.policy_items)} user and item pairs")
    return lines


# --- Bazarr -------------------------------------------------------------------

BAZARR_CONFIG = "/mnt/services/bazarr/config/config.yaml"
# The languages of Bazarr's profile, as its API codes them (ISO 639-1).
BAZARR_LANGUAGES = ["en", "fr"]


class BazarrItem(NamedTuple):
    """An episode or movie as Bazarr's API reports it."""

    label: str
    endpoint: str  # "/episodes" or "/movies": prefix of the subtitles and blacklist API paths
    ids: dict[str, int]  # the item's id fields in those API calls
    subtitles: list[dict[str, Any]]
    path: str = ""  # the video's container path


def bazarr_request(base: str, path: str, method: str = "GET", body: Any = None, timeout: float = 60) -> Any:
    """Call the Bazarr API, reading its key from config.yaml."""
    with open(BAZARR_CONFIG) as config:
        key = yaml.safe_load(config)["auth"]["apikey"]
    return http_json(base + path, {"X-API-KEY": key}, method, body, timeout)


# Bazarr history actions that write a subtitle's content: download, manual
# download, upgrade, upload. Syncs and translations keep or derive from it.
CONTENT_ACTIONS = {1, 2, 3, 4}


def latest_downloads(history: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The history row that last wrote each subtitle path's content (history newest first, as the API returns it)."""
    latest: dict[str, dict[str, Any]] = {}
    for row in history:
        path = row.get("subtitles_path")
        if path and row.get("action") in CONTENT_ACTIONS and path not in latest:
            latest[path] = row
    return latest


def stripped_hi_paths(history: list[dict[str, Any]]) -> set[str]:
    """Subtitle paths whose content came from an HI download, per Bazarr's history.

    remove_HI strips an HI subtitle's sound cues and saves it under a normal
    name, so only the history row still says it was HI. history is newest first,
    as Bazarr's API returns it; the latest content row for a path decides.
    """
    return {path for path, row in latest_downloads(history).items() if (row.get("language") or {}).get("hi")}


def hi_only_languages(subtitles: list[dict[str, Any]], languages: list[str], stripped: set[str]) -> list[str]:
    """Languages (ISO 639-1, as Bazarr reports them) whose only non-forced subtitles are hearing-impaired.

    A subtitle counts as HI when Bazarr flags it or its path is in stripped.
    """
    only = []
    for language in languages:
        present = [s for s in subtitles if s.get("code2") == language and not s.get("forced")]
        if present and all(s.get("hi") or s.get("path") in stripped for s in present):
            only.append(language)
    return only


def bazarr_items(base: str) -> Iterator[BazarrItem]:
    """Every episode and movie Bazarr tracks, with its subtitles."""
    for series in bazarr_request(base, "/series?start=0&length=-1")["data"]:
        for episode in bazarr_request(base, f"/episodes?seriesid[]={series['sonarrSeriesId']}")["data"]:
            yield BazarrItem(
                f"{series['title']} S{episode['season']:02d}E{episode['episode']:02d}",
                "/episodes",
                {"seriesid": series["sonarrSeriesId"], "episodeid": episode["sonarrEpisodeId"]},
                episode["subtitles"],
                episode.get("path") or "",
            )
    for movie in bazarr_request(base, "/movies?start=0&length=-1")["data"]:
        yield BazarrItem(
            movie["title"], "/movies", {"radarrid": movie["radarrId"]}, movie["subtitles"], movie.get("path") or ""
        )


def bazarr_history(base: str) -> list[dict[str, Any]]:
    """Bazarr's episode and movie history, each newest first (a path appears in only one)."""
    return [
        row
        for kind in ("episodes", "movies")
        for row in bazarr_request(base, f"/{kind}/history?start=0&length=-1")["data"]
    ]


def hi_only_subtitles(base: str, languages: list[str], french: set[str]) -> list[tuple[BazarrItem, str]]:
    """(item, language) pairs whose only subtitles in that language are hearing-impaired.

    English is skipped on the items in french (container paths of items
    playing French audio): the household wants no English there at all.
    """
    stripped = stripped_hi_paths(bazarr_history(base))
    return [
        (item, lang)
        for item in bazarr_items(base)
        for lang in hi_only_languages(item.subtitles, languages, stripped)
        if not (lang == "en" and item.path in french)
    ]


def french_paths(items: Iterable[PolicyItem]) -> set[str]:
    """Container paths of the items whose played audio is French."""
    return {item.path for item in items if plays_french(item)}


class BazarrTitle(NamedTuple):
    """A Bazarr series or movie: its API endpoint and id field, and its container path."""

    endpoint: str  # "/series" or "/movies"
    id_field: str  # "seriesid" or "radarrid"
    id: int
    title: str
    path: str
    profile_id: int | None

    def covers(self, item_path: str) -> bool:
        return item_path == self.path if self.endpoint == "/movies" else item_path.startswith(self.path + "/")


def bazarr_titles(base: str) -> list[BazarrTitle]:
    series = bazarr_request(base, "/series?start=0&length=-1")["data"]
    movies = bazarr_request(base, "/movies?start=0&length=-1")["data"]
    return [
        *(
            BazarrTitle("/series", "seriesid", s["sonarrSeriesId"], s["title"], s["path"].rstrip("/"), s["profileId"])
            for s in series
        ),
        *(BazarrTitle("/movies", "radarrid", m["radarrId"], m["title"], m["path"], m["profileId"]) for m in movies),
    ]


def bazarr_profile_id(base: str, name: str) -> int:
    """The id of Bazarr's French-only language profile called name.

    Raises RuntimeError when there is none, or when it also wants another
    language: it would bring English back to the titles it is given.
    """
    for profile in bazarr_request(base, "/system/languages/profiles"):
        if profile["name"] == name:
            languages = {item["language"] for item in profile.get("items") or []}
            if languages != {"fr"}:
                raise RuntimeError(
                    f'Bazarr profile "{name}" wants {", ".join(sorted(languages)) or "no language"}, not French only'
                )
            return profile["profileId"]
    raise RuntimeError(
        f'Bazarr has no language profile named "{name}": create it with French only in Settings > Languages'
        " (notes: runbooks/bazarr_config.md), or pass --bazarr-profile"
    )


def french_titles(titles: list[BazarrTitle], items: list[PolicyItem]) -> tuple[list[BazarrTitle], list[str]]:
    """The Bazarr titles whose every item plays French audio, and notes on those only some of whose items do."""
    french, notes = [], []
    for title in titles:
        plays = [plays_french(item) for item in items if title.covers(item.path)]
        if plays and all(plays):
            french.append(title)
        elif any(plays):
            notes.append(f"{title.title}: {sum(plays)} of {len(plays)} items play French; Bazarr profile left alone")
    return french, notes


def bazarr_profiles(base: str) -> dict[int, tuple[str, set[str]]]:
    """Bazarr's language profiles: id -> (name, the languages it wants)."""
    return {
        profile["profileId"]: (profile["name"], {item["language"] for item in profile.get("items") or []})
        for profile in bazarr_request(base, "/system/languages/profiles")
    }


def bazarr_profile_findings(
    titles: list[BazarrTitle], profiles: dict[int, tuple[str, set[str]]], items: list[PolicyItem]
) -> list[str]:
    """Bazarr titles whose language profile disagrees with the audio their items play.

    A title whose every item plays French belongs on a French-only profile,
    or Bazarr fetches English again; a title on one whose items do not all
    play French gets no English for those. Titles Jellyfin has no item of
    are skipped.
    """
    lines = []
    for title in titles:
        plays = [plays_french(item) for item in items if title.covers(item.path)]
        if not plays:
            continue
        name, languages = profiles.get(title.profile_id or -1, ("no profile", set()))
        if all(plays) and languages != {"fr"}:
            lines.append(f"{title.title}: plays French, on profile {name} (media_fix drop_english_subs)")
        elif languages == {"fr"} and not all(plays):
            lines.append(f"{title.title}: on profile {name}, but {plays.count(False)} of {len(plays)} items"
                         " do not play French")  # fmt: skip
    return sorted(lines)


# --- Sonarr / Radarr --------------------------------------------------------


class Config(TypedDict):
    """/etc/media_audit.json, as the media_tools role writes it."""

    sonarr: str  # API base URLs
    radarr: str
    jellyfin: str
    bazarr: str
    jellyfin_api_key: str  # the name of the key, read from Jellyfin's database
    metadata_languages: NotRequired[dict[str, str]]  # ISO 639-1 code -> metadata country


def load_config() -> Config:
    with open(CONFIG) as config:
        return json.load(config)


def http_json(url: str, headers: dict[str, str], method: str = "GET", body: Any = None, timeout: float = 60) -> Any:
    """Send a JSON request and decode the reply (None when the body is empty)."""
    data = json.dumps(body).encode() if body is not None else None
    headers = headers | {"Accept": "application/json", "Content-Type": "application/json"}
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = response.read()
    return json.loads(payload) if payload else None


def arr_request(service: str, base: str, path: str, method: str = "GET", body: Any = None) -> Any:
    """Call a Sonarr/Radarr API path, reading the key from the service's config.xml."""
    config = f"/mnt/services/{service}/config.xml"
    key = ET.parse(config).findtext("ApiKey")
    if not key:
        raise RuntimeError(f"{config} has no ApiKey")
    return http_json(base + path, {"X-Api-Key": key}, method, body)


def arr_get(service: str, base: str, path: str) -> Any:
    return arr_request(service, base, path)


def jellyfin_request(config: Config, path: str, method: str = "GET", body: Any = None) -> Any:
    """Call the Jellyfin API with the configured API key, read from its database."""
    # closing, not the connection's own context manager: that one ends a transaction and leaves the file open.
    with contextlib.closing(sqlite3.connect(f"file:{JELLYFIN_DB}?mode=ro", uri=True)) as conn:
        row = conn.execute("select AccessToken from ApiKeys where Name = ?", (config["jellyfin_api_key"],)).fetchone()
    if not row:
        raise RuntimeError(f"Jellyfin has no API key named {config['jellyfin_api_key']!r}")
    headers = {"Authorization": f'MediaBrowser Token="{row[0]}"'}
    return http_json(config["jellyfin"] + path, headers, method, body)


def session_findings(sessions: list[dict[str, Any]]) -> list[str]:
    """Why each active Jellyfin session transcodes, from its TranscodingInfo."""
    lines = []
    for session in sessions:
        info, item = session.get("TranscodingInfo"), session.get("NowPlayingItem")
        if not info or not item:
            continue
        name = " - ".join(filter(None, (item.get("SeriesName"), item.get("Name"))))
        reasons = ", ".join(info.get("TranscodeReasons") or []) or "no reason given"
        video = "video direct" if info.get("IsVideoDirect") else f"video {info.get('VideoCodec')}"
        audio = "audio direct" if info.get("IsAudioDirect") else f"audio {info.get('AudioCodec')}"
        lines.append(f"{session.get('Client')} on {session.get('DeviceName')}: {name} -- {reasons} ({video}, {audio})")
    return lines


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
        # path -> (title, Radarr's runtime, the file's runtime), in seconds
        self.movie_runtimes = {
            m["movieFile"]["path"]: (
                m["title"],
                (m.get("runtime") or 0) * 60,
                clock_seconds(m["movieFile"].get("mediaInfo", {}).get("runTime")),
            )
            for m in movies
            if m.get("movieFile")
        }

    @classmethod
    def fetch(cls, urls: Config) -> ArrLibrary:
        sonarr, radarr = urls["sonarr"], urls["radarr"]
        series = arr_get("sonarr", sonarr, "/series")
        episode_files = [
            f["path"] for s in series for f in arr_get("sonarr", sonarr, f"/episodefile?seriesId={s['id']}")
        ]
        return cls(arr_get("radarr", radarr, "/movie"), series, episode_files)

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


# --- Sonarr episode mapping -------------------------------------------------

# SxxEyy, then any further episodes: E06, -E06, -06, E06E07.
EPISODE_TOKEN = re.compile(r"(?i)\bS\d{1,3}E(\d{1,3})((?:[-_ .]?E\d{1,3}|-\d{1,3}(?!\d))*)(?!\d)")
# Where a release name's episode title ends: the first quality, source or codec token.
RELEASE_TAGS = re.compile(
    r"(?i)\b(?:2160p|1080p|720p|576p|480p|extended|proper|repack|internal|web|webrip|web-dl|bluray|blu-ray|hdtv|amzn"
    r"|pcok|nf|hulu|dsnp|atvp|hmax|max|dvdrip|remux|ddp?\d|dd\+?|aac|x26[45]|h\.?26[45]|hevc|10bit|multi|french"
    r"|vostfr|subbed|dubbed|uncut|unrated|imax)\b"
)
TITLE_NOISE = {"the", "and", "part", "final"}
# File runtime over the runtime Sonarr gives its episodes. Measured on lab in
# 2026-12: extended cuts reach 1.8x and the shortest correct files 0.64x.
RUNTIME_RATIO_HIGH, RUNTIME_RATIO_LOW = 1.9, 0.55


class EpisodeFile(NamedTuple):
    """A Sonarr episode file and the episodes Sonarr files it as."""

    series: str
    path: str
    release: str  # release name recorded at import; empty after a manual import
    runtime: float  # seconds, from Sonarr's media info; 0 when unknown
    episodes: list[dict[str, Any]]

    @property
    def label(self) -> str:
        numbers = "+".join(f"S{e['seasonNumber']:02d}E{e['episodeNumber']:02d}" for e in self.episodes)
        return f"{self.series} {numbers or '(no episode)'}"

    @property
    def season(self) -> int:
        return self.episodes[0]["seasonNumber"] if self.episodes else 0


def clock_seconds(text: str | None) -> float:
    """Seconds in Sonarr's "h:mm:ss" or "mm:ss" runtime; 0 for none."""
    seconds = 0.0
    for part in (text or "0").split(":"):
        seconds = seconds * 60 + float(part)
    return seconds


def sonarr_episode_files(base: str) -> tuple[list[EpisodeFile], dict[str, list[dict[str, Any]]]]:
    """Every Sonarr episode file, and every episode of each series by series title."""
    files, episodes_by_series = [], {}
    for series in arr_get("sonarr", base, "/series"):
        episodes = arr_get("sonarr", base, f"/episode?seriesId={series['id']}")
        episodes_by_series[series["title"]] = episodes
        filed: dict[int, list[dict[str, Any]]] = collections.defaultdict(list)
        for episode in sorted(episodes, key=lambda e: (e["seasonNumber"], e["episodeNumber"])):
            if episode.get("episodeFileId"):
                filed[episode["episodeFileId"]].append(episode)
        files.extend(
            EpisodeFile(series["title"], f["path"], f.get("sceneName") or "",
                        clock_seconds((f.get("mediaInfo") or {}).get("runTime")), filed[f["id"]])
            for f in arr_get("sonarr", base, f"/episodefile?seriesId={series['id']}")
        )  # fmt: skip
    return files, episodes_by_series


def named_episode_count(release: str) -> int | None:
    """How many episodes a release name numbers (S01E05-E06 is 2), or None without an SxxEyy."""
    match = EPISODE_TOKEN.search(release)
    if not match:
        return None
    first, rest = int(match[1]), re.findall(r"\d+", match[2])
    return int(rest[-1]) - first + 1 if rest and int(rest[-1]) > first else 1


def runtime_ratio(file: EpisodeFile) -> float | None:
    """File runtime over the runtime Sonarr gives its episodes; None when either is unknown or it is a special."""
    expected = sum(e.get("runtime") or 0 for e in file.episodes) * 60
    if not file.runtime or not file.season or not all(e.get("runtime") for e in file.episodes):
        return None
    return file.runtime / expected


def episode_count_findings(files: Iterable[EpisodeFile]) -> list[str]:
    """Files whose release name numbers more or fewer episodes than Sonarr files them as.

    A file whose runtime matches the episodes it is filed as is skipped: the
    release follows another numbering (a streamer's, which can pack several
    TVDB segments into one episode), and Sonarr mapped it on purpose.
    """
    lines = []
    for file in files:
        named = named_episode_count(file.release)
        ratio = runtime_ratio(file)
        confirmed = ratio is not None and RUNTIME_RATIO_LOW < ratio < RUNTIME_RATIO_HIGH
        if file.episodes and named and named != len(file.episodes) and not confirmed:
            lines.append(f"{file.label}: filed as {len(file.episodes)} episode(s), the release numbers {named}"
                         f" ({file.release})")  # fmt: skip
    return lines


def runtime_findings(files: Iterable[EpisodeFile]) -> list[str]:
    """Files far longer or shorter than the episodes Sonarr files them as.

    Longer suggests a double episode filed as one, shorter a single filed as
    a double, a clip, or the wrong video. Specials (season 0) and episodes
    with no runtime are skipped.
    """
    lines = []
    for file in files:
        ratio = runtime_ratio(file)
        if ratio is not None and (ratio >= RUNTIME_RATIO_HIGH or ratio <= RUNTIME_RATIO_LOW):
            expected = file.runtime / ratio
            hint = "more episodes than filed?" if ratio > 1 else "fewer episodes than filed, or the wrong video?"
            lines.append(f"{file.label}: runs {file.runtime / 60:.0f} min, its episodes {expected / 60:.0f} min"
                         f" ({ratio:.1f}x; {hint})")  # fmt: skip
    return lines


# File runtime over Radarr's: measured on lab in 2026-12, correct files run
# 0.94x to 1.43x (extended cuts), so only a much shorter file is flagged.
MOVIE_RUNTIME_LOW = 0.8


def movie_runtime_findings(runtimes: dict[str, tuple[str, float, float]]) -> list[str]:
    """Movie files far shorter than Radarr's runtime: a sample, a part of a split release, or the wrong video."""
    return sorted(
        f"{title}: runs {actual / 60:.0f} min, Radarr says {expected / 60:.0f} min ({actual / expected:.2f}x)"
        for title, expected, actual in runtimes.values()
        if expected and actual and actual / expected < MOVIE_RUNTIME_LOW
    )


def title_words(text: str) -> set[str]:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower().replace("'", "")
    words = re.split(r"[^a-z0-9]+", text)
    return {word for word in words if len(word) > 2 and not word.isdigit() and word not in TITLE_NOISE}


def release_title(release: str) -> str:
    """The episode title in a release name: the words between SxxEyy and the first quality tag."""
    match = EPISODE_TOKEN.search(release)
    if not match:
        return ""
    rest = release[match.end() :]
    tag = RELEASE_TAGS.search(rest)
    return (rest[: tag.start()] if tag else rest).replace(".", " ").strip(" -_")


def title_findings(files: Iterable[EpisodeFile], episodes_by_series: dict[str, list[dict[str, Any]]]) -> list[str]:
    """Files whose release name titles another episode of the series, or no episode at all.

    A title that shares more than half its words with another episode, and
    more than with the filed one, is a misfiled file. One that shares no word
    with the filed episode and matches no other that well (two words or more)
    is weaker: a foreign or alternate title, or a different programme.
    Numbers are ignored, since a year often follows SxxEyy.
    """
    lines = []
    for file in files:
        title = release_title(file.release)
        words = title_words(title)
        if not words or not file.episodes:
            continue

        def score(episode: dict[str, Any], words: set[str] = words) -> float:
            return len(words & title_words(episode.get("title") or "")) / len(words)

        filed = max(score(e) for e in file.episodes)
        others = [e for e in episodes_by_series.get(file.series, []) if e not in file.episodes]
        best = max(others, key=score, default=None)
        if best and score(best) > max(filed, 0.5):
            lines.append(
                f"{file.label}: the release titles it {title!r}, which is"
                f" S{best['seasonNumber']:02d}E{best['episodeNumber']:02d} {best['title']!r} ({file.release})"
            )
        elif not filed and len(words) >= 2:
            lines.append(
                f"{file.label}: the release titles it {title!r}, which matches no episode well ({file.release})"
            )
    return lines


def ending_text(path: str, runtime: float) -> str | None:
    """The last 20 text lines of the first subtitle track, or None without enough of them.

    Reading starts at nine tenths of the runtime; keeping only the last lines
    makes the text independent of that start, which differs between two
    encodes of one episode a few seconds apart.
    """
    result = subprocess.run(
        [
            *FFMPEG,
            "-nostdin",
            "-v",
            "error",
            "-ss",
            f"{runtime * 0.9:.0f}",
            "-i",
            path,
            "-map",
            "0:s:0",
            "-f",
            "srt",
            "-",
        ],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    lines = [line.strip() for line in result.stdout.splitlines()]
    text = [line for line in lines if line and "-->" not in line and not line.isdigit()]
    return "\n".join(text[-20:]) if result.returncode == 0 and len(text) >= 5 else None


def duplicate_findings(files: Iterable[EpisodeFile], ending: Callable[[str, float], str | None]) -> list[str]:
    """Files of one series that run about the same length and end on the same subtitle text.

    Runtimes chain within 5 s, since two encodes of one episode can differ by
    a few seconds (3.4 s measured). Same-length episodes are common
    (fixed-length shows), so the subtitle text decides; files with no text
    subtitle track are not compared.
    """
    by_series: dict[str, list[EpisodeFile]] = collections.defaultdict(list)
    for file in files:
        if file.runtime and file.episodes:
            by_series[file.series].append(file)
    lines = []
    for series_files in by_series.values():
        series_files.sort(key=lambda f: f.runtime)
        group: list[EpisodeFile] = []
        for file in [*series_files, None]:
            if file and group and file.runtime - group[-1].runtime <= 5:
                group.append(file)
                continue
            if len(group) > 1:
                endings = collections.defaultdict(list)
                for member in group:
                    text = ending(member.path, member.runtime)
                    if text:
                        endings[text].append(member)
                lines.extend(
                    f"{same[0].series}: {', '.join(m.label.removeprefix(m.series + ' ') for m in same)}"
                    " end on the same subtitles"
                    for same in endings.values() if len(same) > 1
                )  # fmt: skip
            group = [file] if file else []
    return sorted(lines)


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
    """Trickplay folders (relative to root) whose media file is gone: upgraded, renamed, or deleted."""
    orphans = []
    for directory, subdirs, files in os.walk(root):
        stems = {Path(name).stem for name in files}
        for name in [d for d in subdirs if d.endswith(".trickplay")]:
            subdirs.remove(name)
            if name.removesuffix(".trickplay") not in stems:
                orphans.append(os.path.relpath(os.path.join(directory, name), root))
    return sorted(orphans)


TEXT_SUBTITLES = {".srt", ".ass", ".ssa", ".vtt"}


# UTF-32 first: its little-endian BOM starts with UTF-16's.
BOMS = [
    (codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"),
]  # fmt: skip


def unicode_encoding(data: bytes) -> str | None:
    """The UTF-16/32 encoding of a text file's start, by its byte order mark or, without one, its NULs."""
    bom = next((encoding for mark, encoding in BOMS if data.startswith(mark)), None)
    if bom:
        return bom
    sample = data[: len(data) // 2 * 2]
    if sample and sample[1::2].count(0) > len(sample) // 4:
        return "utf-16-le"
    if sample and sample[0::2].count(0) > len(sample) // 4:
        return "utf-16-be"
    return None


def is_utf8(data: bytes) -> bool:
    """True for UTF-8, with or without a BOM (the BOM is itself valid UTF-8).

    Text subtitles hold no NUL, which UTF-16 without a BOM is full of while
    still decoding as UTF-8.
    """
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def library_videos(conn: sqlite3.Connection) -> list[str]:
    """Host paths of every movie and episode file Jellyfin knows."""
    return [host_path(path) for (path,) in conn.execute("select Path from items where Path != '' order by Path")]


def sidecar_subtitles(videos: Iterable[str]) -> Iterator[tuple[str, str]]:
    """(sidecar, video) host paths of the text subtitles beside library videos.

    A sidecar belongs to the video whose file stem its name starts with
    ("<stem>.", ignoring case), as Jellyfin matches them; the longest stem
    wins. Files elsewhere under the media root (downloads, music) are not
    the library's.
    """
    by_directory: dict[str, list[str]] = {}
    for video in videos:
        by_directory.setdefault(os.path.dirname(video), []).append(video)
    for directory, members in sorted(by_directory.items()):
        try:
            names = sorted(os.listdir(directory))
        except FileNotFoundError:
            continue  # a folder renamed since the last scan: missing_file reports its videos
        for name in names:
            # ._ files are macOS AppleDouble metadata, not subtitles.
            if Path(name).suffix.lower() not in TEXT_SUBTITLES or name.startswith("._"):
                continue
            owners = [video for video in members if name.lower().startswith(Path(video).stem.lower() + ".")]
            if owners:
                yield os.path.join(directory, name), max(owners, key=lambda video: len(Path(video).stem))


def sidecar_tokens(sidecar: str, video: str) -> list[str]:
    """The lower-case tokens a sidecar's name adds to its video's stem: e1.fr.hi.srt -> ["fr", "hi"]."""
    rest = Path(sidecar).name[len(Path(video).stem) + 1 :]
    return rest.lower().split(".")[:-1]


def non_utf8_subtitles(root: str, videos: Iterable[str]) -> list[tuple[str, str]]:
    """Library sidecar subtitles that are not UTF-8, which clients show as mojibake: (path relative to root, video)."""
    bad = []
    for path, video in sidecar_subtitles(videos):
        with open(path, "rb") as f:
            if not is_utf8(f.read()):
                bad.append((os.path.relpath(path, root), video))
    return sorted(bad)


# --- Hearing-impaired subtitles ---------------------------------------------

# A bracketed or parenthesised sound description with a word in it (a lone
# "(♪)" is a lyric, not a description), or an upper-case speaker label opening
# a line ("JEFF:", "- MAN 2:").
HI_SOUND = re.compile(r"[\[(][^\])♪]*[A-Za-zÀ-ÿ]{2,}[^\])♪]*[\])]")
HI_SPEAKER = re.compile(r"^(?:-\s*)?[A-ZÀ-Ý][A-ZÀ-Ý0-9 .'-]{1,24}:(?:\s|$)", re.MULTILINE)
MARKUP = re.compile(r"<[^>]+>|\{[^}]*\}")
# Measured on the library: HI files mark 4-21% of their cues, at least 15;
# normal translations at most 13 cues (2.4%), an occasional "(rires)".
HI_MIN_CUES, HI_MIN_SHARE = 15, 0.03
# File name flags Jellyfin and Bazarr both read as hearing-impaired.
HI_NAME_FLAGS = {"hi", "sdh", "cc"}
HI_TRACK_TITLE = re.compile(r"(?i)\b(sdh|cc|hi|hearing|malentendants?)\b")
# Lyric and forced tracks sometimes carry "SDH" in their title too.
NOT_HI_TRACK_TITLE = re.compile(r"(?i)lyric|song|forced|foreign")


def is_hi_track_title(title: str | None) -> bool:
    """True for an embedded subtitle track titled as SDH/HI/CC (also an SQL function in connect)."""
    return bool(title and HI_TRACK_TITLE.search(title) and not NOT_HI_TRACK_TITLE.search(title))


def subtitle_cues(text: str, suffix: str) -> list[str]:
    """Cue texts of an SRT/VTT or ASS/SSA subtitle, with markup removed."""
    if suffix in (".ass", ".ssa"):
        lines = (line.split(",", 9) for line in text.splitlines() if line.startswith("Dialogue:"))
        cues = [fields[9].replace("\\N", "\n") for fields in lines if len(fields) == 10]
    else:
        cues = []
        for block in re.split(r"\r?\n\s*\r?\n", text):
            lines = block.strip().splitlines()
            timing = next((i for i, line in enumerate(lines) if "-->" in line), None)
            if timing is not None:
                cues.append("\n".join(lines[timing + 1 :]))
    return [MARKUP.sub("", cue) for cue in cues]


def hi_cue_count(cues: list[str]) -> int:
    return sum(1 for cue in cues if HI_SOUND.search(cue) or HI_SPEAKER.search(cue))


def reads_as_hi(cues: list[str]) -> bool:
    """True when enough cues carry sound descriptions or speaker labels for a hearing-impaired subtitle."""
    marked = hi_cue_count(cues)
    return marked >= HI_MIN_CUES and marked >= HI_MIN_SHARE * len(cues)


def named_hi(name: str) -> bool:
    """True when a sidecar's name flags it hearing-impaired: a.en.hi.srt, a.eng.sdh.srt.

    Only the two tokens before the extension count, so a title word ("Hi.Score.en.srt") does not.
    """
    tokens = name.lower().split(".")[:-1]
    return bool(HI_NAME_FLAGS & set(tokens[-2:]))


def unflagged_hi_subtitles(root: str, videos: Iterable[str]) -> list[tuple[str, int, int]]:
    """Library sidecar subtitles (relative to root) that read as hearing-impaired but are not named so.

    Returns (path, marked cues, total cues). Jellyfin and Bazarr learn a
    sidecar is HI only from its name, so these count as normal subtitles.
    """
    found = []
    for path, _video in sidecar_subtitles(videos):
        if named_hi(os.path.basename(path)):
            continue
        with open(path, "rb") as f:
            cues = subtitle_cues(f.read().decode("utf-8-sig", "replace"), Path(path).suffix.lower())
        if reads_as_hi(cues):
            found.append((os.path.relpath(path, root), hi_cue_count(cues), len(cues)))
    return sorted(found)


# --- Subtitle timing ----------------------------------------------------------

SRT_TIME = re.compile(
    r"(?:(\d+):)?(\d{1,2}):(\d{2})[,.](\d{1,3})[ \t]*-->[ \t]*(?:(\d+):)?(\d{1,2}):(\d{2})[,.](\d{1,3})"
)
ASS_TIME = re.compile(
    r"^Dialogue:[^,]*,(\d+):(\d{2}):(\d{2})\.(\d{1,3}),(\d+):(\d{2}):(\d{2})\.(\d{1,3}),", re.MULTILINE
)
# A last cue may run this many seconds past the video (an end card), and must
# reach this share of it: end credits rarely take a quarter of the runtime.
TIMING_OVERRUN_S, TIMING_MIN_COVER = 30, 0.75


def cue_times(text: str, suffix: str) -> list[tuple[float, float]]:
    """(start, end) seconds of each cue of an SRT/VTT or ASS/SSA subtitle."""

    def seconds(h: str, m: str, s: str, frac: str) -> float:
        return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(frac) / 10 ** len(frac)

    pattern = ASS_TIME if suffix in (".ass", ".ssa") else SRT_TIME
    return [(seconds(*cue[:4]), seconds(*cue[4:])) for cue in pattern.findall(text)]


def timing_problem(cues: list[tuple[float, float]], runtime: float) -> str | None:
    """Why a subtitle's cues do not fit a video of runtime seconds, or None.

    Catches the wrong cut or frame rate (cues past the end, or stopping early),
    not a constant offset: that needs the audio (Bazarr's subsync).
    """
    if not cues:
        return "no timed cues"
    end = max(stop for _, stop in cues)
    if end > runtime + TIMING_OVERRUN_S:
        return f"last cue at {end / 60:.1f} min, video {runtime / 60:.1f} min"
    if end < TIMING_MIN_COVER * runtime:
        return f"cues stop at {end / runtime:.0%} of the video"
    return None


def video_runtimes(conn: sqlite3.Connection) -> dict[str, float]:
    """Host path to runtime in seconds of every video Jellyfin has probed."""
    return {
        host_path(p): t / 1e7 for p, t in conn.execute("select Path, RunTimeTicks from items where RunTimeTicks > 0")
    }


def subtitle_timing(root: str, runtimes: dict[str, float]) -> list[tuple[str, str]]:
    """Sidecar subtitles (path relative to root, problem) whose cues do not fit their video's runtime.

    runtimes maps host video paths to seconds (see sidecar_subtitles for the
    matching); forced and foreign sidecars only cover some lines.
    """
    found = []
    for path, video in sidecar_subtitles(runtimes):
        if {"forced", "foreign"} & set(sidecar_tokens(path, video)):
            continue
        with open(path, "rb") as f:
            data = f.read()
        # A legacy 8-bit encoding read as UTF-8 keeps its ASCII timestamps.
        text = data.decode(unicode_encoding(data) or "utf-8-sig", "replace")
        problem = timing_problem(cue_times(text, Path(path).suffix.lower()), runtimes[video])
        if problem:
            found.append((os.path.relpath(path, root), problem))
    return sorted(found)


# --- Decode check -----------------------------------------------------------


# "tail" decodes the last 30 seconds, where a truncated download or a broken
# remux shows (minutes for the whole library); "full" decodes everything
# (days). A full result also answers for the tail.
DECODE_MODES = {"tail": ["-sseof", "-30"], "full": []}
# Per file: a tail decode is seconds of work, so a minutes-long one hangs; a
# full decode of a long 4K film, niced, can take hours.
DECODE_TIMEOUT_S = {"tail": 300, "full": 6 * 3600}
# podman exec's own failures (container stopped, command missing), and
# timeout(1)'s when it cannot run ffmpeg: they say nothing about the file.
PODMAN_EXIT_CODES = {125, 126, 127}
# timeout(1): the time ran out (124), or ffmpeg ignored SIGTERM and was killed (137).
TIMEOUT_EXIT_CODES = {124, 137}


class DecodeUnavailable(RuntimeError):
    """The decode could not run at all, so it says nothing about the file and is not cached."""


class DecodeTimeout(RuntimeError):
    """The decode was still running when its time limit ran out."""


Signature = Callable[[str], list[int]]


def file_signature(path: str) -> list[int]:
    """Device, inode, size, and mtime in ns: a changed or replaced file is decoded again."""
    stat = os.stat(host_path(path))
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def current_result(entry: dict[str, Any] | None, signature: list[int], mode: str) -> bool:
    """True when a cache entry answers `mode` for the file as it is now."""
    # Entries written before tail decodes existed carry no mode: they were full decodes.
    return bool(entry) and entry["signature"] == signature and (mode == "tail" or entry.get("mode", "full") == "full")


def decode_queue(paths: Iterable[str], cache: dict[str, Any], signature: Signature, mode: str) -> list[str]:
    """Files without a current result for mode: never-checked ones first, each group newest first.

    The signature's last field is the mtime: a recent import is likelier to
    be a bad release than a file that has played for months.
    """
    stale = []
    for path in paths:
        current = signature(path)
        if not current_result(cache.get(path), current, mode):
            stale.append((path in cache, -current[-1], path))
    return [path for *_, path in sorted(stale)]


def container_started() -> str:
    """When the jellyfin container last started, or "" when podman cannot say."""
    result = subprocess.run(
        ["podman", "inspect", "--format", "{{.State.StartedAt}}", "jellyfin"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    return result.stdout.strip() if result.returncode == 0 else ""


def decode_errors(path: str, mode: str, limit: float) -> list[str]:
    """First error lines from decoding the main video and every audio stream through Jellyfin's ffmpeg.

    A stream that decodes to nothing is an error too. timeout(1) runs inside
    the container, since stopping podman exec would leave ffmpeg running,
    and raises DecodeTimeout after limit seconds. Raises DecodeUnavailable
    when podman could not run ffmpeg, or the container restarted meanwhile.
    """
    started = container_started()
    command = [
        "podman", "exec", "jellyfin", "timeout", "-k", "10", f"{limit:.0f}", *NICE_FFMPEG,
        "-nostdin", "-v", "error", "-abort_on", "empty_output_stream", *DECODE_MODES[mode], "-i", path,
        # V, not v: attached cover art is a video stream too.
        "-map", "0:V:0", "-map", "0:a?", "-f", "null", "-",
    ]  # fmt: skip
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=limit + 60)
    except subprocess.TimeoutExpired as error:
        raise DecodeUnavailable(f"podman exec still running a minute past its {limit:.0f} s limit") from error
    if result.returncode in PODMAN_EXIT_CODES:
        raise DecodeUnavailable(f"podman exec exited {result.returncode}: {result.stderr.strip()[:200]}")
    if result.returncode and container_started() != started:
        raise DecodeUnavailable("the jellyfin container restarted during the decode")
    if result.returncode in TIMEOUT_EXIT_CODES:
        raise DecodeTimeout(f"{mode} decode still running after {limit:.0f} s")
    errors = [line.strip() for line in result.stderr.splitlines() if line.strip()][:5]
    if result.returncode and not errors:
        errors = [f"ffmpeg exited {result.returncode}"]
    return errors


def save_json_atomic(path: str, data: Any) -> None:
    """Write beside the target and rename, so an interrupted run never leaves a torn cache."""
    directory = os.path.dirname(path)
    with tempfile.NamedTemporaryFile("w", dir=directory, delete=False, suffix=".tmp") as tmp:
        json.dump(data, tmp)
    os.replace(tmp.name, path)


def load_decode_cache(path: str) -> dict[str, Any]:
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


@contextlib.contextmanager
def decode_lock(cache_path: str) -> Iterator[None]:
    """Hold the decode cache's lock, so two runs never write over each other's results."""
    with open(cache_path + ".lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another decode check is running") from None
        yield


def run_decode_check(paths: list[str], cache_path: str, deadline: float, today: str, mode: str) -> int:
    """Decode queued files until the deadline (time.monotonic), saving after each; returns how many ran.

    Each decode gets its mode's time limit, cut to what is left of the run:
    one the run's deadline stopped is not the file's fault, so it is not
    cached and the run ends. DecodeUnavailable propagates: every later file
    would fail the same way.
    """
    with decode_lock(cache_path):
        cache = load_decode_cache(cache_path)
        checked = 0
        for path in decode_queue(paths, cache, file_signature, mode):
            limit = min(DECODE_TIMEOUT_S[mode], deadline - time.monotonic())
            if limit <= 0:
                break
            signature = file_signature(path)
            try:
                errors = decode_errors(path, mode, limit)
            except DecodeTimeout as timeout:
                if limit < DECODE_TIMEOUT_S[mode]:
                    print(f"Decode check: stopped at the deadline in {path}; give it more minutes")
                    break
                errors = [str(timeout)]
            cache[path] = {"signature": signature, "mode": mode, "errors": errors, "checked": today}
            save_json_atomic(cache_path, cache)
            checked += 1
    return checked


def current_decode_errors(paths: list[str], cache: dict[str, Any], signature: Signature) -> dict[str, str]:
    """Library files whose current decode result has errors, mapped to '<mode>: <errors>'.

    Results for files gone from the library, or changed since, are ignored.
    """
    failed = {}
    for path in paths:
        entry = cache.get(path)
        if current_result(entry, signature(path), "tail") and entry and entry["errors"]:
            failed[path] = f"{entry['mode']}: {'; '.join(entry['errors'])}"
    return failed


def decode_findings(paths: list[str], cache: dict[str, Any], signature: Signature) -> tuple[str, list[str]]:
    """(coverage summary, files with decode errors) for the current library files."""
    modes = collections.Counter(
        cache[path]["mode"] for path in paths if current_result(cache.get(path), signature(path), "tail")
    )
    coverage = f"{modes['tail'] + modes['full']} of {len(paths)} files checked, {modes['full']} fully decoded"
    return coverage, [f"{path} -- {errors}" for path, errors in current_decode_errors(paths, cache, signature).items()]


# --- Frame rate measurement -------------------------------------------------


def video_default_duration(info: dict[str, Any]) -> int | None:
    """DefaultDuration (ns) of the first video track in `mkvmerge -J` output, None when unset."""
    video = next((t for t in info.get("tracks", []) if t["type"] == "video"), None)
    return video["properties"].get("default_duration") if video else None


def matroska_info(path: str) -> dict[str, Any]:
    out = subprocess.run(["mkvmerge", "-J", path], check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def mean_fps(lines: Iterable[str]) -> float:
    """Mean frame rate from ffprobe `packet=pts_time` CSV lines (0.0 with fewer than two timestamps).

    The timestamp is the first field (packets with side data add more), may
    be negative (edit lists, B-frame delay), and is N/A for packets without one.
    """
    pts = []
    for line in lines:
        try:
            pts.append(float(line.split(",")[0]))
        except ValueError:
            continue  # N/A or a blank line: the packet has no timestamp
    if len(pts) < 2 or max(pts) == min(pts):
        return 0.0
    return (len(pts) - 1) / (max(pts) - min(pts))


def measured_fps(path: str) -> float:
    """Mean frame rate over the whole file from video packet timestamps."""
    out = subprocess.run(
        [*FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time", "-of", "csv=p=0", path],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return mean_fps(out.splitlines())


# The nearest standard rate is trusted only this close to the measured one,
# and only when the next nearest is at least twice as far: 24 and 24000/1001
# are 0.1% apart, well inside the tolerance.
FPS_TOLERANCE = 0.005


def nearest_standard_fps(measured: float) -> tuple[int, int] | None:
    """The standard rate (num, den) clearly nearest measured, within FPS_TOLERANCE; else None."""
    if not measured:
        return None
    nearest, runner_up = sorted(STANDARD_FPS, key=lambda rate: abs(rate[0] / rate[1] - measured))[:2]
    distance = abs(nearest[0] / nearest[1] - measured)
    if distance > FPS_TOLERANCE * measured or 2 * distance > abs(runner_up[0] / runner_up[1] - measured):
        return None
    return nearest


def fps_findings(conn: sqlite3.Connection) -> list[str]:
    findings = []
    query = f"select i.Title, i.Path, v.RealFrameRate from items i join v on v.ItemId = i.Id where {ODD_FPS} order by 1"
    for title, path, declared in conn.execute(query):
        measured = measured_fps(path)
        rate = nearest_standard_fps(measured)
        if not rate:
            findings.append(
                f"{title}: declared {declared:.3f}, measured {measured:.3f}, no clearly nearest standard rate"
            )
            continue
        num, den = rate
        line = f"{title}: declared {declared:.3f}, measured {measured:.3f} (~{num}/{den})"
        if path.lower().endswith(".mkv"):
            current = video_default_duration(matroska_info(host_path(path)))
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


def print_section(key: str, title: str, lines: list[str], limit: int, accepted: int = 0) -> None:
    print(f"\n== {key}: {title} ({len(lines)}{f', {accepted} accepted' if accepted else ''})")
    shown = lines if limit <= 0 else lines[:limit]
    for line in shown:
        print(f"   {line}")
    if len(shown) < len(lines):
        print(f"   ... {len(lines) - len(shown)} more (--limit 0 for all)")


def existing_paths(conn: sqlite3.Connection) -> list[str]:
    return [path for (path,) in conn.execute("select Path from items order by Path") if os.path.exists(host_path(path))]


def decode(args: argparse.Namespace, conn: sqlite3.Connection) -> None:
    deadline = time.monotonic() + args.decode_minutes * 60
    today = datetime.date.today().isoformat()
    mode = "full" if args.decode_full else "tail"
    checked = run_decode_check(existing_paths(conn), DECODE_CACHE, deadline, today, mode)
    print(f"Decode check: {checked} files given a {mode} decode in this run")


def journal_history(since: str) -> dict[str, list[str]]:
    """Transcode jobs and playback clients from Jellyfin's journal since `since`."""
    journal = subprocess.Popen(
        ["journalctl", "-u", "jellyfin", "-o", "json", "--no-pager", "--since", since],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert journal.stdout is not None
    history = journal_findings(journal.stdout)
    if journal.wait():
        raise RuntimeError(f"journalctl exited {journal.returncode}")
    return history


class Context:
    """What checks share: the database, the arguments, the config, and results several sections read."""

    def __init__(self, conn: sqlite3.Connection, args: argparse.Namespace, config: Config):
        self.conn, self.args, self.config = conn, args, config
        self._shared: dict[str, tuple[Any, Exception | None]] = {}

    def shared(self, name: str, compute: Callable[[], Any]) -> Any:
        """compute() once per run. A failure is kept too, so every section that needs it fails without retrying."""
        if name not in self._shared:
            try:
                self._shared[name] = (compute(), None)
            except Exception as error:
                self._shared[name] = (None, error)
        value, error = self._shared[name]
        if error:
            raise error
        return value

    @property
    def arr(self) -> ArrLibrary:
        return self.shared("arr", lambda: ArrLibrary.fetch(self.config))

    @property
    def language(self) -> dict[str, list[str]]:
        return self.shared(
            "language", lambda: original_language_findings(audio_tracks(self.conn), self.arr.original_language)
        )

    @property
    def jellyfin_paths(self) -> dict[str, str]:
        return self.shared("paths", lambda: dict(self.conn.execute("select Path, Show from items")))

    @property
    def tracking(self) -> dict[str, list[str]]:
        return self.shared("tracking", lambda: tracking_findings(self.jellyfin_paths, self.arr))

    @property
    def files(self) -> dict[str, list[str]]:
        return self.shared("files", lambda: file_findings(self.jellyfin_paths))

    @property
    def videos(self) -> list[str]:
        return self.shared("videos", lambda: library_videos(self.conn))

    @property
    def sonarr(self) -> tuple[list[EpisodeFile], dict[str, list[dict[str, Any]]]]:
        return self.shared("sonarr", lambda: sonarr_episode_files(self.config["sonarr"]))

    @property
    def history(self) -> dict[str, list[str]]:
        return self.shared("history", lambda: journal_history(self.args.since))

    @property
    def policy_items(self) -> list[PolicyItem]:
        return self.shared("policy_items", lambda: list(policy_items(self.conn)))

    @property
    def users(self) -> list[UserSettings]:
        return self.shared("users", lambda: user_settings(self.conn))


class Check(NamedTuple):
    """One report section: run returns its finding lines."""

    key: str
    title: str
    run: Callable[[Context], list[str]]
    full: bool = False  # print every line whatever --limit says
    opt_in: bool = False  # slow: runs only when named (--only, or its own flag)


def sql_check(query: str) -> Callable[[Context], list[str]]:
    return lambda ctx: [row[0] for row in ctx.conn.execute(query, sql_params(ctx.args.subtitle_languages.split(",")))]


def metadata_language_check(ctx: Context) -> list[str]:
    titles = ctx.conn.execute(
        """select Name, Path || case when Type like '%.Series' then '/' else '' end, OriginalLanguage from BaseItems
           where (Type like '%.Movie' or Type like '%.Series') and IsVirtualItem = 0"""
    )
    return metadata_language_findings(titles, ctx.arr.original_language)


def metadata_pending_check(ctx: Context) -> list[str]:
    languages = ctx.config.get("metadata_languages") or {}
    targets = metadata_targets(metadata_rows(ctx.conn), languages, load_metadata_pending(METADATA_PENDING))
    return [f"{target.name}: original {target.language}" for target in targets]


def playback_settings(conn: sqlite3.Connection) -> list[str]:
    """Each Jellyfin user's track-selection settings, which decide what plays when a file's flags do not."""

    def on(flag: int | None) -> str:
        return "on" if flag else "off"

    return [
        f"{user}: subtitles {SUBTITLE_MODES.get(mode, mode)} in {sub or 'any language'}; audio"
        f" {audio or 'any language'}, play default track {on(play_default)};"
        f" remember audio choice {on(remember_audio)}, subtitle choice {on(remember_subtitles)}"
        for user, mode, sub, audio, play_default, remember_audio, remember_subtitles in conn.execute(
            """select Username, SubtitleMode, SubtitleLanguagePreference, AudioLanguagePreference,
                      PlayDefaultAudioTrack, RememberAudioSelections, RememberSubtitleSelections
               from Users order by Username"""
        )
    ]


def decode_check(ctx: Context) -> list[str]:
    coverage, failed = decode_findings(existing_paths(ctx.conn), load_decode_cache(DECODE_CACHE), file_signature)
    print(f"Decode check: {coverage}")
    return failed


CHECKS: list[Check] = [
    *(Check(key, title, sql_check(query)) for key, title, query in SQL_CHECKS),
    Check("playback_settings", "Jellyfin users' track selection (media_fix users sets them)",
          lambda ctx: playback_settings(ctx.conn), full=True),
    Check("subtitle_policy", "Subtitle a user's settings turn on is not French with French audio and English"
                             " otherwise, per [users: subtitle mode and language]",
          lambda ctx: subtitle_policy_findings(ctx.users, ctx.policy_items)),
    Check("settings_simulation", "Items each subtitle mode and language would leave breaking the subtitle rule"
                                 " (with original-language audio)",
          lambda ctx: settings_simulation(ctx.users, ctx.policy_items), full=True),
    Check("remembered_choices", "A track a user picked by hand overrides their settings (Jellyfin remembers"
                                " it per item while Remember audio/subtitle selections is on)",
          lambda ctx: remembered_findings(ctx.users, ctx.policy_items, remembered_selections(ctx.conn))),
    Check("playback_info", "Track Jellyfin starts playback with differs from the audit's model of its selection"
                           " (asks Jellyfin for every user and item; slow)",
          playback_info_check, opt_in=True),
    Check("english_subs_french_audio", "English subtitles on items playing French audio"
                                       " (media_fix drop_english_subs)",
          lambda ctx: english_subs_french_audio_findings(ctx.policy_items)),
    Check("fps_measured", "Measured frame rate of the odd_fps files (--measure-fps)",
          lambda ctx: fps_findings(ctx.conn), opt_in=True),
    Check("dubbed_default", "Default audio is not the original language, which is present",
          lambda ctx: ctx.language["dubbed_default"]),
    Check("no_original_audio", "No original-language audio track", lambda ctx: ctx.language["no_original_audio"]),
    Check("untagged_audio", "Audio tracks carry no language, so the original-language check cannot run"
                            " (media_fix tracks --tag-single-untagged tags a lone track)",
          lambda ctx: ctx.language["untagged_audio"]),
    Check("unmapped_language", "Original language name with no code",
          lambda ctx: ctx.language["unmapped_language"], full=True),
    Check("original_language_mismatch", "Jellyfin original language differs from Sonarr/Radarr"
                                        " (fix the TMDB match in Jellyfin or the arr)", metadata_language_check),
    Check("metadata_language_pending", "Titles whose Jellyfin metadata is not yet in their original language"
                                       " (media_language --apply)", metadata_pending_check),
    Check("episode_count", "Release name numbers more or fewer episodes than Sonarr files it as"
                           " (a double filed as single, or the reverse)",
          lambda ctx: episode_count_findings(ctx.sonarr[0])),
    Check("movie_runtime", "Movie file far shorter than Radarr's runtime (a sample, part of a split release,"
                           " or the wrong video)",
          lambda ctx: movie_runtime_findings(ctx.arr.movie_runtimes)),
    Check("episode_runtime", "Episode file far longer or shorter than the episodes Sonarr files it as",
          lambda ctx: runtime_findings(ctx.sonarr[0])),
    Check("episode_title", "Release name titles another episode, or none, of the series",
          lambda ctx: title_findings(*ctx.sonarr)),
    Check("repeated_content", "Episodes of a series that end on the same subtitles, one video filed twice"
                              " (reads the last tenth of each same-length file; slow)",
          lambda ctx: duplicate_findings(ctx.sonarr[0], ending_text), opt_in=True),
    Check("untracked", "In Jellyfin, not tracked by Sonarr/Radarr", lambda ctx: ctx.tracking["untracked"]),
    Check("unscanned", "Tracked by Sonarr/Radarr, not in Jellyfin", lambda ctx: ctx.tracking["unscanned"]),
    Check("mislabelled_container", "Extension does not match the container",
          lambda ctx: ctx.files["mislabelled_container"], full=True),
    Check("missing_file", "In Jellyfin, missing on disk (rescan pending?)", lambda ctx: ctx.files["missing_file"]),
    Check("orphan_trickplay", "Trickplay folders whose media file is gone (media_fix trickplay removes them)",
          lambda ctx: orphan_trickplay(HOST_MEDIA)),
    Check("subtitle_encoding", "Sidecar subtitles that are not UTF-8 (media_fix subtitles converts them)",
          lambda ctx: [rel for rel, _video in non_utf8_subtitles(HOST_MEDIA, ctx.videos)]),
    Check("hi_sidecars", "Sidecar subtitles that read as hearing-impaired but are not named so (media_fix hi tags them)",
          lambda ctx: [f"{path} -- {marked} of {total} cues"
                       for path, marked, total in unflagged_hi_subtitles(HOST_MEDIA, ctx.videos)]),
    Check("subtitle_timing", "Sidecar subtitles whose cues run past the video or stop well before its end"
                             " (wrong cut or frame rate; media_fix redownload_subs replaces them)",
          lambda ctx: [f"{path} -- {problem}" for path, problem in subtitle_timing(HOST_MEDIA, video_runtimes(ctx.conn))]),
    Check("hi_only", "Languages whose only subtitles are hearing-impaired, including HI downloads Bazarr's"
                     " remove_HI saved under a normal name (media_fix replace_hi searches for normal ones)",
          lambda ctx: [
              f"{item.label}: {lang}"
              for item, lang in hi_only_subtitles(ctx.config["bazarr"], BAZARR_LANGUAGES, french_paths(ctx.policy_items))
          ]),
    Check("bazarr_profile", "Bazarr language profile disagrees with the audio a title plays: French titles want"
                            " a French-only profile, others English and French",
          lambda ctx: bazarr_profile_findings(
              bazarr_titles(ctx.config["bazarr"]), bazarr_profiles(ctx.config["bazarr"]), ctx.policy_items
          )),
    Check("decode_errors", "Files ffmpeg could not decode cleanly (media_audit --decode-minutes N checks more)",
          decode_check),
    Check("active_transcodes", "Sessions transcoding now, with Jellyfin's reasons",
          lambda ctx: session_findings(jellyfin_request(ctx.config, "/Sessions?activeWithinSeconds=600")), full=True),
    Check("transcodes", "HLS transcode jobs in the --since window",
          lambda ctx: ctx.history["transcodes"], full=True),
    Check("clients", "Playback sessions by client in the --since window", lambda ctx: ctx.history["clients"], full=True),
]  # fmt: skip
# Sections that describe the library rather than flag a problem: they print
# when non-empty but do not count as findings in the summary.
INFORMATIONAL = {
    "hi10p", "ass_subs", "same_language_forced_subs", "playback_settings", "settings_simulation", "active_transcodes",
    "transcodes", "clients",
}  # fmt: skip


def select_checks(only: list[str], skip: list[str], measure_fps: bool) -> list[Check]:
    """The checks to run, in report order; unknown keys are an error."""
    unknown = sorted((set(only) | set(skip)) - {check.key for check in CHECKS})
    if unknown:
        raise ValueError(f"unknown checks {', '.join(unknown)} (--list-checks shows them)")
    return [
        check
        for check in CHECKS
        if (not only or check.key in only)
        and check.key not in skip
        and (not check.opt_in or check.key in only or (check.key == "fps_measured" and measure_fps))
    ]


Accepted = dict[str, list[re.Pattern[str]]]


def load_accepted(path: str, keys: Iterable[str]) -> Accepted:
    """Findings the operator reviewed and keeps: {check key: [regex, ...]} from a host-local file.

    The file names titles, so it lives on the host, not in the (public)
    repository. A missing file accepts nothing; a malformed one, or one
    naming an unknown check, raises ValueError rather than hide less than meant.
    """
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or not all(
        isinstance(patterns, list) and all(isinstance(p, str) for p in patterns) for patterns in data.values()
    ):
        raise ValueError(f'{path}: expected {{"check key": ["regex", ...]}}')
    unknown = sorted(set(data) - set(keys))
    if unknown:
        raise ValueError(f"{path}: unknown checks {', '.join(unknown)}")
    try:
        return {key: [re.compile(p) for p in patterns] for key, patterns in data.items()}
    except re.error as error:
        raise ValueError(f"{path}: bad pattern {error.pattern!r}: {error}") from error


def split_accepted(lines: list[str], patterns: list[re.Pattern[str]]) -> tuple[list[str], int]:
    """(lines no pattern matches, how many matched)."""
    kept = [line for line in lines if not any(pattern.search(line) for pattern in patterns)]
    return kept, len(lines) - len(kept)


def run_report(ctx: Context, selected: list[Check], accepted: Accepted) -> collections.Counter[str]:
    """Print each selected section; returns counts of findings, clean, informational, failed checks, and accepted lines.

    A check that raises prints FAILED and the report goes on: one service
    being down must not hide the other sections. Accepted lines are hidden
    and counted. Empty sections print only with --all.
    """
    counts: collections.Counter[str] = collections.Counter()
    for check in selected:
        try:
            lines = check.run(ctx)
        except Exception as error:
            counts["failed"] += 1
            print(f"\n== {check.key}: {check.title}\n   FAILED: {type(error).__name__}: {error}")
            continue
        lines, hidden = split_accepted(lines, accepted.get(check.key, []))
        counts["accepted"] += hidden
        if not lines:
            counts["clean"] += 1
        else:
            counts["informational" if check.key in INFORMATIONAL else "findings"] += 1
        if lines or ctx.args.all:
            print_section(check.key, check.title, lines, 0 if check.full else ctx.args.limit, hidden)
    return counts


def summary(counts: collections.Counter[str]) -> str:
    line = f"{counts['findings']} checks with findings, {counts['clean']} clean, {counts['failed']} failed"
    line += f", {counts['informational']} informational" if counts["informational"] else ""
    return line + (f"; {counts['accepted']} accepted findings hidden" if counts["accepted"] else "")


def audit(args: argparse.Namespace) -> int:
    """Run the decode check and the report; returns how many checks failed."""
    if args.list_checks:
        for check in CHECKS:
            print(f"{check.key:28} {check.title}")
        return 0
    try:
        selected = select_checks(args.only, args.skip, args.measure_fps)
        accepted = load_accepted(ACCEPTED, (check.key for check in CHECKS))
    except ValueError as error:
        sys.exit(f"media_audit: {error}")
    conn = connect(JELLYFIN_DB)
    if args.decode_minutes:
        decode(args, conn)
    if args.decode_only:
        return 0
    print(f"Library: {library_summary(conn)}")
    counts = run_report(Context(conn, args, load_config()), selected, accepted)
    print(f"\n{summary(counts)}{'' if args.all else ' (--all shows the clean ones)'}")
    return counts["failed"]


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--since", default="30 days ago", help="journalctl --since window for the transcode and client history"
    )
    parser.add_argument(
        "--subtitle-languages",
        default="eng,fre",
        help="comma-separated ISO 639-2 subtitle languages allowed to be default or forced",
    )
    parser.add_argument("--limit", type=int, default=15, help="lines shown per section (0 = all)")
    parser.add_argument("--all", action="store_true", help="also print the sections with nothing to report")
    parser.add_argument(
        "--only",
        action="extend",
        type=lambda keys: keys.split(","),
        default=[],
        help="run only these checks (comma-separated)",
    )
    parser.add_argument(
        "--skip",
        action="extend",
        type=lambda keys: keys.split(","),
        default=[],
        help="skip these checks (comma-separated)",
    )
    parser.add_argument("--list-checks", action="store_true", help="list the check keys and exit")
    parser.add_argument(
        "--measure-fps",
        action="store_true",
        help="measure the real frame rate of files with an unusual one (reads every video packet; slow)",
    )
    parser.add_argument(
        "--decode-minutes",
        type=int,
        default=0,
        help="first decode the last 30 s of files with no current result, for up to this many minutes"
        " (resumes across runs)",
    )
    parser.add_argument(
        "--decode-full", action="store_true", help="decode whole files instead of their end (hours per file)"
    )
    parser.add_argument("--decode-only", action="store_true", help="run only the decode check, without the report")
    args = parser.parse_args(argv)
    # Flags that would otherwise do nothing, silently.
    if (args.decode_full or args.decode_only) and args.decode_minutes <= 0:
        parser.error("--decode-full and --decode-only need --decode-minutes N")
    if args.decode_only and (args.only or args.skip or args.measure_fps):
        parser.error("--decode-only runs no report: drop --only, --skip, and --measure-fps")
    if args.measure_fps and ("fps_measured" in args.skip or (args.only and "fps_measured" not in args.only)):
        parser.error("--measure-fps reports in fps_measured, which --only or --skip leaves out")
    return args


def main() -> int:
    args = parse_args(sys.argv[1:])
    if os.geteuid() != 0:
        sys.exit("media_audit: run as root (it reads the Jellyfin database and the Sonarr/Radarr API keys)")
    return 1 if audit(args) else 0


if __name__ == "__main__":
    sys.exit(main())
