#!/usr/bin/env bash
#MISE description="Read-only audit of the Jellyfin library on lab (media_tools role's media_audit): direct-play risks, track flags, original-language audio, Sonarr/Radarr drift, metadata gaps, recent transcodes"
#USAGE arg "[args]..." help="media_audit flags: --only KEYS, --skip KEYS, --all, --limit N, --since WHEN, --list-checks, --help"
set -euo pipefail

# Quote each argument for the remote shell, so a --since value with spaces survives ssh.
exec ssh "${MEDIA_AUDIT_HOST:-lab}" sudo /usr/local/sbin/media_audit "${@@Q}"
