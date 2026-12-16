#!/usr/bin/env python3
"""Show titles in their own language in Jellyfin.

Jellyfin fetches metadata in its library's language (English), so a French
film shows its English title and overview. For each movie and series whose
original language (TMDB's, as Jellyfin stores it) is listed under
"metadata_languages" in /etc/media_audit.json, this sets the title's metadata
language to it, and its country when unset, then refreshes the metadata in
full so the title, overview, and episode names come in that language. Edited
metadata on such a title is replaced once, when its language changes; titles
already in their language are left alone.

Run by hand: without --apply it only lists the titles, as a check.
Jellyfin has no rule for this, so newly added titles in a listed language
show up here until it is run with --apply.
"""

import argparse
import os
import sys
from collections.abc import Iterable
from typing import Any, NamedTuple

import media_audit as audit


class Retitle(NamedTuple):
    item_id: str
    name: str
    language: str
    country: str | None  # None: keep the item's own


def metadata_targets(
    rows: Iterable[tuple[str, str, str, str | None, str | None]], languages: dict[str, str]
) -> list[Retitle]:
    """Movies and series whose metadata language is not their original language, when that one is listed.

    rows hold (Id, Name, OriginalLanguage, PreferredMetadataLanguage,
    PreferredMetadataCountryCode); languages maps an ISO 639-1 code to the
    country to set where the item has none.
    """
    targets = []
    for item_id, name, original, language, country in rows:
        original = (original or "").lower()
        if original not in languages or (language or "").lower() == original:
            continue
        targets.append(Retitle(item_id, name, original, None if country else languages[original]))
    return sorted(targets, key=lambda target: target.name)


def jellyfin_rows(path: str) -> list[tuple[str, str, str, str | None, str | None]]:
    conn = audit.connect(path)
    return conn.execute(
        """select Id, Name, OriginalLanguage, PreferredMetadataLanguage, PreferredMetadataCountryCode
           from BaseItems where (Type like '%.Movie' or Type like '%.Series') and IsVirtualItem = 0"""
    ).fetchall()


def retitle(config: dict[str, Any], target: Retitle, user_id: str) -> None:
    # The update endpoint takes the whole item, as Jellyfin's metadata editor
    # sends it: a field missing from the body is cleared.
    item = audit.jellyfin_request(config, f"/Items/{target.item_id}?userId={user_id}")
    # Jellyfin 12 cannot read back the Trickplay map it returns (TrickplayInfoDto
    # has no deserialization constructor: HTTP 500), and the update ignores it.
    item.pop("Trickplay", None)
    item["PreferredMetadataLanguage"] = target.language
    if target.country:
        item["PreferredMetadataCountryCode"] = target.country
    audit.jellyfin_request(config, f"/Items/{target.item_id}", "POST", item)
    # replaceAllMetadata swaps the English text for the new language's; on a
    # series the refresh reaches every season and episode.
    audit.jellyfin_request(
        config,
        f"/Items/{target.item_id}/Refresh?metadataRefreshMode=FullRefresh&imageRefreshMode=Default"
        "&replaceAllMetadata=true&replaceAllImages=false",
        "POST",
    )


def run(config: dict[str, Any], apply: bool) -> int:
    """Retitle every listed-language title not yet in its language; returns how many."""
    targets = metadata_targets(jellyfin_rows(audit.JELLYFIN_DB), config.get("metadata_languages") or {})
    user_id = None
    for target in targets:
        country = f", country {target.country}" if target.country else ""
        print(f"{target.name}: metadata in {target.language}{country}" + ("" if apply else " (dry run)"))
        if not apply:
            continue
        if user_id is None:
            # An API key has no user, and the item endpoint needs one to answer.
            users = audit.jellyfin_request(config, "/Users")
            user_id = next(u["Id"] for u in users if u["Policy"]["IsAdministrator"])
        retitle(config, target, user_id)
    return len(targets)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="make the changes (default: print the plan)")
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args(sys.argv[1:])
    if os.geteuid() != 0:
        sys.exit("media_language: run as root (it reads the Jellyfin database and its API key)")
    run(audit.load_config(), args.apply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
