#!/bin/sh
set -eu

if unshare --user --map-root-user --net ip link set lo up 2>/dev/null; then
    exec unshare --user --map-root-user --net sh -eu -c '
        ip link set lo up
        exec env -i HOME="$HOME" PATH="$PATH" UV_OFFLINE=1 GOPROXY=off "$@"
    ' sh "$@"
fi

exec sudo -n unshare --net sh -eu -c '
    ip link set lo up
    uid=$1 gid=$2 work_home=$3 work_path=$4
    shift 4
    exec setpriv --reuid="$uid" --regid="$gid" --init-groups \
        env -i HOME="$work_home" PATH="$work_path" UV_OFFLINE=1 GOPROXY=off "$@"
' sh "$(id -u)" "$(id -g)" "$HOME" "$PATH" "$@"
