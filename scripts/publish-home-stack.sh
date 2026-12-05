#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 ]]; then
    printf 'Usage: %s BUNDLE_DIRECTORY\n' "$0" >&2
    exit 2
fi
bundle=$(realpath -- "$1")
release=${bundle##*/}
if [[ ! -f "$bundle/boot.ipxe" || ! "$release" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]]; then
    printf 'Expected a prepared bundle with a release directory name\n' >&2
    exit 1
fi

# Home Stack can replace the active volume during an image update.
exec 9>/run/home-stack.lock
flock -x 9
webroot=$(podman inspect --type container --format '{{if .State.Running}}{{range .Mounts}}{{if eq .Destination "/usr/share/nginx/html/fleet"}}{{.Source}}{{end}}{{end}}{{end}}' home-stack-pxe-fleet)
if [[ -z "$webroot" || ! -d "$webroot" || -e "$webroot/$release" || -L "$webroot/$release" ]]; then
    printf 'Expected a running pxe-fleet app and an unused release name\n' >&2
    exit 1
fi

# Keep the unfinished transfer outside the HTTP root on the same filesystem.
stage=$(mktemp -d "${webroot%/*}/.pxe-fleet-XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
cp -R -- "$bundle/." "$stage"
chmod -R a+rX -- "$stage"
chmod 0755 -- "$webroot" "$stage"
if [[ -e /sys/fs/selinux/enforce ]]; then
    chcon -hR --reference="$webroot" -- "$stage"
fi
mv -T -- "$stage" "$webroot/$release"
printf 'Published /fleet/%s/boot.ipxe\n' "$release"
