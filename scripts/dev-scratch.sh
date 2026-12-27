#!/usr/bin/env bash
# dev-scratch.sh - a scratch labctl environment, away from production (#113)
#
# Usage:
#   s="$(scripts/dev-scratch.sh)" && eval "$s" && labctl list     # new temp dir
#   s="$(scripts/dev-scratch.sh DIR)" && eval "$s" && labctl list # DIR, made if missing
#
# Always this form: it checks this script's exit status, so labctl doesn't
# run on the default (production) config when the script refuses, fails or
# isn't found. A bare `eval "$(...)"` of empty output succeeds; never split
# the chain with `;` or a new line either.
#
# Writes DIR/config.yaml (database, logs and listening ports all scratch:
# database_path inside DIR, ports a free block in 20000-32767, never 5000
# or 8080) and
# DIR/scratch.env, then prints on stdout an `unset` of labctl's other
# environment overrides (LABCTL_DEV_DIR, LABCTL_PROXY_*, ...), which would
# beat the config file, and these exports:
#
#   LABCTL_CONFIG=DIR/config.yaml   the config to load
#   LABCTL_CONFIG_EXCLUSIVE=1       ...and only that file: no fallback to
#                                   ~/.config/labctl or /etc/labctl
#   LABCTL_SYSTEM_CONFIG=DIR/no-system-config.yaml
#                                   a file that doesn't exist, replacing
#                                   /etc/labctl/config.yaml in the search
#                                   order for any code that skips the above
#   LABCTL_DATABASE_PATH=DIR/labctl.db
#                                   overrides any database path inherited
#                                   from the caller's environment
#   LABCTL_ALLOW_DEV_MIGRATION=DIR
#                                   lets labctl run from this checkout
#                                   upgrade the schema of a database in DIR
#                                   (only there: it replaces any inherited
#                                   value; #112)
#   LABCTL_RUNTIME_DIR=DIR/run      where MCP servers record their build for
#                                   `labctl mcp ps`, instead of /run (#138),
#                                   and where the locks of power cycles are
#   LABCTL_SCRATCH_DIR, LABCTL_SCRATCH_WEB_PORT, LABCTL_SCRATCH_MCP_PORT
#                                   for `labctl web --port` / `labctl mcp
#                                   --http`, which take ports as options
#
# Run again on the same DIR, it changes nothing and prints the same
# exports. On failure it prints a message on stderr and `false` on stdout,
# so the eval fails too. It writes nothing outside DIR, never overwrites a
# file it did not write (nor reuses a config or scratch.env edited since
# it wrote them), and refuses the production directories and your ~/.config/labctl
# (also as TMPDIR), a DIR with a `$` in it (labctl expands variables in
# paths), symlinks among the files the config names, and a database that
# is already there in a new scratch DIR or has other hard links.
# It does not run labctl: the database is created on first use.

set -euo pipefail
# A relative DIR means ./DIR, never a match found through CDPATH.
unset CDPATH

# A second guard for callers that eval without checking the status: on any
# failure (a refusal, or an unexpected error under set -e) stdout ends with
# `false`, so the eval fails too. It can't help if this script never runs.
fail_closed() {
    local rc=$?
    if [ "$rc" -ne 0 ]; then
        echo false
    fi
}
trap fail_closed EXIT

MARKER="# labctl scratch config, written by scripts/dev-scratch.sh"
PRODUCTION_PORTS=" 5000 8080 "

die() {
    echo "dev-scratch.sh: $*" >&2
    exit 1
}

if [ $# -gt 1 ]; then
    die "usage: dev-scratch.sh [DIR]"
fi
command -v python3 >/dev/null || die "python3 is required"

# The user's own labctl config directory comes before /etc/labctl in the
# search order: a scratch config.yaml there would be every plain labctl
# call's config from then on. Same rule as labctl's _default_config_dir().
user_config_dir=""
if [ -n "${XDG_CONFIG_HOME:-}" ]; then
    user_config_dir="$(realpath -m -- "$XDG_CONFIG_HOME/labctl")"
elif [ -n "${HOME:-}" ]; then
    user_config_dir="$(realpath -m -- "$HOME/.config/labctl")"
fi

refuse_production() {
    case "$1/" in
        /etc/labctl/* | /var/lib/labctl/* | /etc/ | /var/lib/ | //)
            die "refusing $1: that is (or holds) the production configuration"
            ;;
    esac
    if [ -n "$user_config_dir" ]; then
        case "$1/" in
            "$user_config_dir"/*)
                die "refusing $1: that is (or is in) your labctl config directory, which plain labctl calls read"
                ;;
        esac
    fi
}

if [ $# -eq 1 ]; then
    [ -n "$1" ] || die "DIR is empty"
    # Checked before anything is created, and again once DIR exists.
    refuse_production "$(realpath -m -- "$1")"
    mkdir -p -- "$1"
    dir="$(cd -- "$1" && pwd -P)"
else
    refuse_production "$(realpath -m -- "${TMPDIR:-/tmp}")"
    dir="$(mktemp -d -t labctl-scratch.XXXXXX)"
    dir="$(cd -- "$dir" && pwd -P)"
fi
refuse_production "$dir"

# labctl expands $VAR (and a leading ~) in database_path and the other
# paths, so a DIR with a `$` in it could resolve somewhere else entirely.
case "$dir" in
    *'$'*) die "refusing $dir: a \$ in the path would be expanded by labctl" ;;
esac

config="$dir/config.yaml"
envfile="$dir/scratch.env"
system_config="$dir/no-system-config.yaml"

# Files this script owns must be regular files (no symlinks pointing out
# of DIR) and, if present, its own.
for f in "$config" "$envfile"; do
    if [ -L "$f" ]; then
        die "refusing $f: it is a symlink"
    fi
    if [ -e "$f" ] && [ ! -f "$f" ]; then
        die "refusing $f: not a regular file"
    fi
done
if [ -e "$system_config" ] || [ -L "$system_config" ]; then
    die "$system_config exists; it must not, so that no system config can load"
fi

# Everything the config points labctl at must be really in DIR: none may
# be a symlink (labctl.db -> /var/lib/labctl/labctl.db would open, and
# migrate, production), and the database files must be plain files with no
# other hard link.
db="$dir/labctl.db"
for f in "$db" "$db-wal" "$db-shm" "$db-journal" "$dir/logs" "$dir/dev" "$dir/run" \
    "$dir/ser2net.yaml" "$dir/alerts.log"; do
    if [ -L "$f" ]; then
        die "refusing $f: it is a symlink"
    fi
done
for f in "$db" "$db-wal" "$db-shm" "$db-journal"; do
    if [ -e "$f" ]; then
        if [ ! -f "$f" ]; then
            die "refusing $f: not a regular file"
        fi
        if [ "$(stat -c %h -- "$f")" -ne 1 ]; then
            die "refusing $f: it has other hard links"
        fi
    fi
done

# JSON strings are valid YAML: quote every path that way.
q() { python3 -c 'import json, sys; print(json.dumps(sys.argv[1]))' "$1"; }

valid_port() {
    case "$1" in
        '' | *[!0-9]* | 0*) return 1 ;;
    esac
    if [ "$1" -lt 1024 ] || [ "$1" -gt 65000 ]; then
        return 1
    fi
    case "$PRODUCTION_PORTS" in
        *" $1 "*) return 1 ;;
    esac
}

# The block of ports: web, MCP, then the proxy's port_range (10) and the
# ser2net assignments (100; base_tcp_port upwards). All of it lies in
# 20000-32767: above 5000 and 8080, below the kernel's ephemeral range.
BLOCK=112
BLOCK_MIN=20000
BLOCK_MAX=$((32768 - BLOCK))

valid_block() {
    valid_port "$1" && [ "$1" -ge "$BLOCK_MIN" ] && [ "$1" -lt "$BLOCK_MAX" ]
}

# What this script writes for DIR and a block, exactly: a reused DIR must
# match it byte for byte, so an edited config (a path out of DIR, ser2net
# enabled on /etc/ser2net.yaml, a production port) is never reused.
write_config() { # write_config FILE BLOCK
    cat >"$1" <<EOF
$MARKER
# Everything this config writes stays in this directory. The web and MCP
# servers take their port as an option: use the ports in scratch.env.
# Don't edit it: dev-scratch.sh refuses to reuse an edited config.
database_path: $(q "$dir/labctl.db")
log_level: WARNING
serial:
  dev_dir: $(q "$dir/dev")
  base_tcp_port: $(($2 + 12))
ser2net:
  config_file: $(q "$dir/ser2net.yaml")
  enabled: false
proxy:
  port_base: $(($2 + 2))
  port_range: 10
  log_dir: $(q "$dir/logs")
health:
  alert_log_path: $(q "$dir/alerts.log")
power_sampling:
  enabled: false
EOF
}

write_envfile() { # write_envfile FILE BLOCK
    printf 'LABCTL_SCRATCH_PORT_BLOCK=%s\nLABCTL_SCRATCH_WEB_PORT=%s\nLABCTL_SCRATCH_MCP_PORT=%s\n' \
        "$2" "$2" $(($2 + 1)) >"$1"
}

if [ -e "$config" ] || [ -e "$envfile" ]; then
    # Existing DIR: reuse it only if both files are exactly what this
    # script writes for it.
    if [ ! -f "$config" ] || [ ! -f "$envfile" ]; then
        die "$dir has only one of config.yaml and scratch.env; not a scratch dir from this script"
    fi
    [ "$(head -n 1 -- "$config")" = "$MARKER" ] ||
        die "refusing $config: not written by this script"
    block="$(sed -n 's/^LABCTL_SCRATCH_PORT_BLOCK=//p' "$envfile")"
    if ! valid_block "$block"; then
        die "$envfile holds no valid scratch ports"
    fi
    tmp="$(mktemp -- "$dir/.check.XXXXXX")"
    write_config "$tmp" "$block"
    if ! cmp -s -- "$tmp" "$config"; then
        rm -f -- "$tmp"
        die "refusing $config: it has been edited since this script wrote it (use a new DIR)"
    fi
    write_envfile "$tmp" "$block"
    if ! cmp -s -- "$tmp" "$envfile"; then
        rm -f -- "$tmp"
        die "$envfile holds no valid scratch ports (edited since this script wrote it)"
    fi
    rm -f -- "$tmp"
else
    # A fresh scratch dir starts without a database: one already here was
    # not made through this config (a copy of production, say).
    for f in "$db" "$db-wal" "$db-shm" "$db-journal"; do
        if [ -e "$f" ]; then
            die "refusing $dir: it already holds $(basename -- "$f") but no scratch config"
        fi
    done

    block="$(python3 -c '
import random, socket, sys
lo, hi, size = (int(a) for a in sys.argv[1:])
for _ in range(200):
    base = random.randrange(lo, hi)
    socks = []
    try:
        for port in range(base, base + size):
            s = socket.socket()
            socks.append(s)
            s.bind(("127.0.0.1", port))
    except OSError:
        continue
    finally:
        for s in socks:
            s.close()
    print(base)
    sys.exit(0)
sys.exit(1)
' "$BLOCK_MIN" "$BLOCK_MAX" "$BLOCK")" || die "could not find a block of free ports in 20000-32767"
    valid_block "$block" || die "could not pick a free port block (got $block)"

    tmp="$(mktemp -- "$dir/.config.yaml.XXXXXX")"
    write_config "$tmp" "$block"
    mv -f -- "$tmp" "$config"

    tmp="$(mktemp -- "$dir/.scratch.env.XXXXXX")"
    write_envfile "$tmp" "$block"
    mv -f -- "$tmp" "$envfile"
fi
web_port=$block
mcp_port=$((block + 1))

# Environment overrides beat the config file: drop any inherited from the
# caller, so the config above is what applies.
echo "unset LABCTL_DEV_DIR LABCTL_BASE_TCP_PORT LABCTL_DATABASE_TIMEOUT" \
    "LABCTL_LOG_LEVEL LABCTL_PROXY_ENABLED LABCTL_PROXY_PORT_BASE" \
    "LABCTL_PROXY_WRITE_POLICY LABCTL_PROXY_LOG_DIR"
emit() { printf 'export %s=%q\n' "$1" "$2"; }
emit LABCTL_CONFIG "$config"
emit LABCTL_CONFIG_EXCLUSIVE 1
emit LABCTL_SYSTEM_CONFIG "$system_config"
emit LABCTL_DATABASE_PATH "$dir/labctl.db"
# Development code upgrades a database's schema only inside the listed
# directories (#112): this DIR, and nothing inherited from the caller.
emit LABCTL_ALLOW_DEV_MIGRATION "$dir"
# Where MCP servers record their build (labctl mcp ps, #138): scratch
# servers don't appear among the real ones, nor the other way round.
emit LABCTL_RUNTIME_DIR "$dir/run"
emit LABCTL_SCRATCH_DIR "$dir"
emit LABCTL_SCRATCH_WEB_PORT "$web_port"
emit LABCTL_SCRATCH_MCP_PORT "$mcp_port"

echo "dev-scratch.sh: scratch labctl environment in $dir" >&2
echo "  web: labctl web --port $web_port    mcp: labctl mcp --http $mcp_port" >&2
