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

import media_audit as audit


def retitle(config: audit.Config, target: audit.Retitle, user_id: str) -> None:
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


def admin_user_id(config: audit.Config) -> str:
    """A Jellyfin administrator's id: an API key has no user, and the item endpoint needs one to answer."""
    admins = [u["Id"] for u in audit.jellyfin_request(config, "/Users") if u["Policy"]["IsAdministrator"]]
    if not admins:
        raise RuntimeError("Jellyfin has no administrator to read items as")
    return admins[0]


def run(config: audit.Config, apply: bool) -> tuple[int, int]:
    """Retitle every listed-language title not yet in its language; returns how many were listed and failed.

    An item is recorded in audit.METADATA_PENDING from its language change
    to its refresh, so a run interrupted between the two refreshes it next
    time.
    """
    pending_path = audit.METADATA_PENDING
    pending = audit.load_metadata_pending(pending_path)
    languages = config.get("metadata_languages") or {}
    targets = audit.metadata_targets(audit.metadata_rows(audit.connect(audit.JELLYFIN_DB)), languages, pending)
    user_id, failed = None, 0
    for target in targets:
        country = f", country {target.country}" if target.country else ""
        print(f"{target.name}: metadata in {target.language}{country}" + ("" if apply else " (dry run)"), flush=True)
        if not apply:
            continue
        user_id = user_id or admin_user_id(config)
        audit.save_json_atomic(pending_path, sorted(pending | {target.item_id}))
        try:
            retitle(config, target, user_id)
        except (OSError, RuntimeError) as error:  # urllib's HTTPError and URLError are OSErrors
            print(f"    failed: {error}")
            failed += 1
            pending.add(target.item_id)
            continue
        pending.discard(target.item_id)
        audit.save_json_atomic(pending_path, sorted(pending))
    return len(targets), failed


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="make the changes (default: print the plan)")
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args(sys.argv[1:])
    if os.geteuid() != 0:
        sys.exit("media_language: run as root (it reads the Jellyfin database and its API key)")
    _listed, failed = run(audit.load_config(), args.apply)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
