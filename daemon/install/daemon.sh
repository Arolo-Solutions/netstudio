#!/bin/sh
# NetStudio daemon installer. NetStudio serves it at /install/daemon.sh with
# its own address and version filled in (the __NETSTUDIO_*__ values below), so it is run
# from the command shown on the host page:
#
#   curl -fsSL <NetStudio>/install/daemon.sh | sudo sh -s -- --token <enrollment token>
#   curl -fsSL <NetStudio>/install/daemon.sh | sudo sh -s -- --upgrade
#
# A NetStudio whose certificate comes from a private authority (Caddy's internal one when it
# has no public DNS name) needs that authority's certificate on the host, for curl and for the
# daemon:
#
#   curl -fsSL --cacert <ca.crt> <NetStudio>/install/daemon.sh |
#       sudo sh -s -- --token <enrollment token> --ca-cert <ca.crt>
#
# Install: checks the prerequisites (Linux x86_64 or arm64, systemd, Docker running),
# downloads the daemon binary of the NetStudio version and checks its SHA-256, installs it to
# /usr/local/bin, writes /etc/netstudio-daemon/config.yaml, enrolls with the token, then
# enables and starts the netstudio-daemon systemd unit.
# Upgrade: the same without enrollment; the credential of the first install is kept.
# A host installed before the agent was renamed the daemon (netstudio-agent unit, binary,
# /etc/netstudio-agent, /var/lib/netstudio-agent) is migrated on the way: the old service is
# stopped and removed, its folders move to the new names, /var/lib/netstudio-agent stays as a
# link to /var/lib/netstudio-daemon (running labs keep their paths). The labs keep running.
# Remove: `sudo netstudio-daemon uninstall`.
set -eu

SERVER_URL=__NETSTUDIO_URL__
SERVER_VERSION=__NETSTUDIO_VERSION__
MIN_DOCKER_MAJOR=__MIN_DOCKER_VERSION__

BIN=/usr/local/bin/netstudio-daemon
CONF_DIR=/etc/netstudio-daemon
UNIT_NAME=netstudio-daemon.service
UNIT=/etc/systemd/system/$UNIT_NAME
DATA_DIR=/var/lib/netstudio-daemon
DOCKER_SOCKET=/var/run/docker.sock
# Copy of the --ca-cert file, named by ca_file in config.yaml.
CA_FILE=$CONF_DIR/ca.pem
# Names of an install made before the rename (netstudio-agent).
OLD_BIN=/usr/local/bin/netstudio-agent
OLD_CONF_DIR=/etc/netstudio-agent
OLD_UNIT_NAME=netstudio-agent.service
OLD_UNIT=/etc/systemd/system/$OLD_UNIT_NAME
OLD_DATA_DIR=/var/lib/netstudio-agent

say() { echo "netstudio-daemon install: $*"; }
die() {
    echo "netstudio-daemon install: error: $*" >&2
    exit 1
}

# docker_engine_version: reads the JSON of Docker's GET /version on stdin, prints the version of
# the "Engine" component (the others are containerd, runc...), or the top-level "Version" (the
# same value) when the components are missing. Key order and spaces do not matter: each JSON
# object goes on its own line, then the Engine one is picked.
docker_engine_version() {
    objects="$(tr '{' '\n' | tr '}' '\n')"
    version="$(printf '%s\n' "$objects" | grep '"Name" *: *"Engine"' | head -1 |
        sed -n 's/.*"Version" *: *"\([^"]*\)".*/\1/p')"
    if [ -z "$version" ]; then
        version="$(printf '%s\n' "$objects" | grep -v '"Name" *:' | tr ',' '\n' |
            sed -n 's/^ *"Version" *: *"\([^"]*\)".*/\1/p' | head -1)"
    fi
    printf '%s\n' "$version"
}

# migrate_agent_install: moves an install made before the rename to the new names. Each step
# checks the state first, so that a second run (or a run after an interrupted one) finishes the
# work and changes nothing else. Stopping the service leaves the containers of the labs running.
migrate_agent_install() {
    if [ -f "$OLD_UNIT" ] || systemctl is-active --quiet "$OLD_UNIT_NAME"; then
        say "stopping the netstudio-agent service, replaced by $UNIT_NAME (the labs keep running)"
        systemctl disable --now "$OLD_UNIT_NAME" >/dev/null 2>&1 || systemctl stop "$OLD_UNIT_NAME" || true
        systemctl reset-failed "$OLD_UNIT_NAME" >/dev/null 2>&1 || true
    fi
    if [ -d "$OLD_CONF_DIR" ] && [ ! -L "$OLD_CONF_DIR" ]; then
        if [ ! -e "$CONF_DIR" ]; then
            mv "$OLD_CONF_DIR" "$CONF_DIR"
            say "moved $OLD_CONF_DIR to $CONF_DIR"
        else
            # Both there (an interrupted run, a fresh install over an old one): the new
            # folder wins, it only takes the files it lacks.
            for file in credentials config.yaml; do
                if [ ! -f "$CONF_DIR/$file" ] && [ -f "$OLD_CONF_DIR/$file" ]; then
                    mv "$OLD_CONF_DIR/$file" "$CONF_DIR/$file"
                fi
            done
            rm -rf "$OLD_CONF_DIR"
            say "removed $OLD_CONF_DIR ($CONF_DIR is there)"
        fi
    fi
    if [ -d "$OLD_DATA_DIR" ] && [ ! -L "$OLD_DATA_DIR" ]; then
        # An empty new folder (left by a failed run) does not block the move.
        rmdir "$DATA_DIR" 2>/dev/null || true
        if [ ! -e "$DATA_DIR" ]; then
            mv "$OLD_DATA_DIR" "$DATA_DIR"
            say "moved $OLD_DATA_DIR to $DATA_DIR"
        else
            say "warning: $OLD_DATA_DIR and $DATA_DIR both hold files: the daemon keeps $OLD_DATA_DIR"
            old_data_kept=1
        fi
    fi
    if [ ! -e "$OLD_DATA_DIR" ] && [ ! -L "$OLD_DATA_DIR" ] && [ -d "$DATA_DIR" ]; then
        # Running labs name their files under the old path (containerlab labels, topology).
        ln -s "$DATA_DIR" "$OLD_DATA_DIR"
        say "linked $OLD_DATA_DIR to $DATA_DIR"
    fi
    if [ -f "$OLD_UNIT" ]; then
        rm -f "$OLD_UNIT"
        say "removed $OLD_UNIT"
    fi
    if [ -f "$OLD_BIN" ]; then
        rm -f "$OLD_BIN"
        say "removed $OLD_BIN"
    fi
}

# config_data_dir: prints the data_dir of the config.yaml at $1 (nothing when it has none),
# moved from the old data folder to the new one.
config_data_dir() {
    [ -f "$1" ] || return 0
    dir="$(sed -n "s/^data_dir:[[:space:]]*//p" "$1" | head -1 |
        sed "s/[[:space:]]*\$//; s/^[\"']\(.*\)[\"']\$/\1/")"
    case "$dir" in
        "$OLD_DATA_DIR" | "$OLD_DATA_DIR"/*)
            [ "$old_data_kept" -eq 1 ] || dir="$DATA_DIR${dir#"$OLD_DATA_DIR"}"
            ;;
    esac
    printf '%s\n' "$dir"
}

# config_ca_file: prints the ca_file of the config.yaml at $1 (nothing when it has none).
config_ca_file() {
    [ -f "$1" ] || return 0
    sed -n "s/^ca_file:[[:space:]]*//p" "$1" | head -1 |
        sed "s/[[:space:]]*\$//; s/^[\"']\(.*\)[\"']\$/\1/"
}

# check_ca_cert: dies unless $1 is a readable file of PEM certificates, with no private key.
# The daemon parses each certificate when it starts; this catches a wrong file early.
check_ca_cert() {
    [ -f "$1" ] || die "--ca-cert $1: no such file"
    [ -r "$1" ] || die "--ca-cert $1: cannot read it"
    grep -q '^-----BEGIN CERTIFICATE-----' "$1" ||
        die "--ca-cert $1 holds no PEM certificate (no -----BEGIN CERTIFICATE----- line)"
    if grep -q '^-----BEGIN .*PRIVATE KEY-----' "$1"; then
        die "--ca-cert $1 holds a private key: pass the certificate only"
    fi
}

# fetch: curl that also trusts the CA certificate of the install, when there is one.
fetch() {
    if [ -n "$curl_ca" ]; then
        curl --cacert "$curl_ca" "$@"
    else
        curl "$@"
    fi
}

usage() {
    cat <<USAGE
usage: daemon.sh --token <enrollment token> [--insecure-http | --ca-cert <file>]
       daemon.sh --upgrade [--insecure-http | --ca-cert <file>]

  --token <token>    install and register the host (token from the host page)
  --upgrade          replace the daemon with the version of NetStudio, keep its registration
  --insecure-http    accept a NetStudio address in plain http:// (development only)
  --ca-cert <file>   trust this PEM file of CA certificates for NetStudio, on top of the
                     system ones (a server with a private authority); --upgrade keeps the
                     one of the install when it is not passed
USAGE
}

token=""
old_data_kept=0
upgrade=0
insecure=0
ca_cert=""
curl_ca=""
while [ $# -gt 0 ]; do
    case "$1" in
        --token)
            [ $# -ge 2 ] || die "--token needs a value"
            token="$2"
            shift 2
            ;;
        --token=*)
            token="${1#--token=}"
            shift
            ;;
        --upgrade)
            upgrade=1
            shift
            ;;
        --insecure-http)
            insecure=1
            shift
            ;;
        --ca-cert)
            [ $# -ge 2 ] && [ -n "$2" ] || die "--ca-cert needs a file"
            ca_cert="$2"
            shift 2
            ;;
        --ca-cert=*)
            ca_cert="${1#--ca-cert=}"
            [ -n "$ca_cert" ] || die "--ca-cert needs a file"
            shift
            ;;
        -h | --help)
            usage
            exit 0
            ;;
        *)
            usage >&2
            die "unknown option $1"
            ;;
    esac
done

case "$SERVER_URL" in
    __*__) die "this is the template of the script: download it from NetStudio (/install/daemon.sh)" ;;
esac
if [ -n "$token" ] && [ "$upgrade" -eq 1 ]; then
    die "pass --token (install) or --upgrade, not both"
fi
if [ -z "$token" ] && [ "$upgrade" -eq 0 ]; then
    usage >&2
    die "no enrollment token: copy the install command from the host page in NetStudio"
fi
if [ -n "$ca_cert" ]; then
    [ "$insecure" -eq 0 ] || die "pass --ca-cert (https:// with a private authority) or --insecure-http, not both"
    case "$SERVER_URL" in
        https://*) ;;
        *) die "--ca-cert is for a NetStudio in https://, not $SERVER_URL" ;;
    esac
    check_ca_cert "$ca_cert"
fi

# --- Prerequisites ---------------------------------------------------------------------
[ "$(id -u)" -eq 0 ] || die "run it as root (sudo sh)"
[ "$(uname -s)" = Linux ] || die "the daemon runs on Linux only, not $(uname -s)"
case "$(uname -m)" in
    x86_64 | amd64) goarch=amd64 ;;
    aarch64 | arm64) goarch=arm64 ;;
    *) die "unsupported architecture $(uname -m): x86_64 or arm64 only" ;;
esac
if [ ! -d /run/systemd/system ] || ! command -v systemctl >/dev/null 2>&1; then
    die "systemd is not running on this host: the daemon runs as a systemd service"
fi
command -v sha256sum >/dev/null 2>&1 || die "sha256sum is missing (coreutils)"
# The daemon binary, its checksum and the unit are downloaded with curl, which also asks Docker
# its version: without it the install would stop on a bare "curl: not found".
command -v curl >/dev/null 2>&1 || die "curl is missing: install it (apt install curl, dnf install curl), then run the command again"
# Packet captures run tcpdump 4.99 or newer in the namespace of a node
# with nsenter: without them the daemon works, only captures fail.
command -v tcpdump >/dev/null 2>&1 || say "warning: tcpdump is missing: packet captures will fail (apt install tcpdump)"
command -v nsenter >/dev/null 2>&1 || say "warning: nsenter is missing: packet captures will fail (util-linux)"
case "$SERVER_URL" in
    https://*) ;;
    http://*)
        [ "$insecure" -eq 1 ] || die "NetStudio is at $SERVER_URL in plain HTTP: pass --insecure-http to accept it (development only)"
        say "warning: NetStudio is reached in plain HTTP ($SERVER_URL), for development only"
        ;;
    *) die "unexpected NetStudio address $SERVER_URL" ;;
esac

[ -S "$DOCKER_SOCKET" ] || die "Docker is not running: no socket $DOCKER_SOCKET"
docker_json="$(curl -fsS --max-time 10 --unix-socket "$DOCKER_SOCKET" http://localhost/version)" ||
    die "Docker does not answer on $DOCKER_SOCKET"
docker_version="$(printf '%s' "$docker_json" | docker_engine_version)"
docker_major="${docker_version%%.*}"
case "$docker_major" in
    '' | *[!0-9]*) say "warning: cannot read the Docker version" ;;
    *)
        if [ "$docker_major" -lt "$MIN_DOCKER_MAJOR" ]; then
            say "warning: Docker $docker_version is older than $MIN_DOCKER_MAJOR: NetStudio needs Docker $MIN_DOCKER_MAJOR or later for lab isolation"
        else
            say "Docker $docker_version"
        fi
        ;;
esac

if [ "$upgrade" -eq 1 ] && [ ! -f "$CONF_DIR/credentials" ] && [ ! -f "$OLD_CONF_DIR/credentials" ]; then
    die "the daemon is not installed on this host ($CONF_DIR/credentials is missing): install it with the command of the host page"
fi

# --- Download ---------------------------------------------------------------------------
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT INT TERM
# The CA certificate: the --ca-cert file, copied now so that what curl trusts is what gets
# installed; else, on an upgrade, the ca_file of the install, kept.
kept_ca=""
if [ -n "$ca_cert" ]; then
    cp "$ca_cert" "$tmp/ca.pem" || die "--ca-cert $ca_cert: cannot copy it"
    curl_ca="$tmp/ca.pem"
elif [ "$upgrade" -eq 1 ]; then
    kept_ca="$(config_ca_file "$CONF_DIR/config.yaml")"
    if [ -n "$kept_ca" ]; then
        [ -f "$kept_ca" ] || die "config.yaml names ca_file $kept_ca, which is missing: pass --ca-cert <file>"
        curl_ca="$kept_ca"
    fi
fi
name="netstudio-daemon-linux-$goarch"
say "downloading daemon $SERVER_VERSION ($name) from $SERVER_URL"
fetch -fsSL --retry 3 -o "$tmp/$name" "$SERVER_URL/install/$name" ||
    die "cannot download $SERVER_URL/install/$name"
fetch -fsSL --retry 3 -o "$tmp/$name.sha256" "$SERVER_URL/install/$name.sha256" ||
    die "cannot download $SERVER_URL/install/$name.sha256"
(cd "$tmp" && sha256sum -c --status "$name.sha256") || die "the downloaded daemon does not match its SHA-256"
fetch -fsSL --retry 3 -o "$tmp/$UNIT_NAME" "$SERVER_URL/install/$UNIT_NAME" ||
    die "cannot download $SERVER_URL/install/$UNIT_NAME"
chmod 0755 "$tmp/$name"
reported="$("$tmp/$name" version)" || die "the downloaded daemon does not run on this host"
# The daemon reports "<version>+<build>": the build does not change the version.
case "$reported" in
    "netstudio-daemon $SERVER_VERSION "* | "netstudio-daemon $SERVER_VERSION+"*) ;;
    *) die "the downloaded daemon reports \"$reported\", expected version $SERVER_VERSION" ;;
esac

# --- Install ----------------------------------------------------------------------------
migrate_agent_install
if systemctl is-active --quiet "$UNIT_NAME"; then
    say "stopping the running daemon (the labs keep running)"
    systemctl stop "$UNIT_NAME"
fi
install -m 0755 "$tmp/$name" "$BIN"
say "installed $BIN"
mkdir -p "$CONF_DIR"
chmod 0700 "$CONF_DIR"
# The config is written again; a data_dir set by hand is kept (on its new path once moved).
data_dir="$(config_data_dir "$CONF_DIR/config.yaml")"
if [ "$old_data_kept" -eq 1 ] && [ -z "$data_dir" ]; then
    data_dir=$OLD_DATA_DIR
fi
ca_file="$kept_ca"
if [ -n "$ca_cert" ]; then
    install -m 0644 -o root -g root "$tmp/ca.pem" "$CA_FILE"
    ca_file=$CA_FILE
    say "installed the CA certificate $ca_cert as $CA_FILE"
elif [ -z "$kept_ca" ]; then
    rm -f "$CA_FILE"
fi
{
    printf 'server_url: %s\n' "$SERVER_URL"
    [ -z "$data_dir" ] || printf 'data_dir: %s\n' "$data_dir"
    [ -z "$ca_file" ] || printf 'ca_file: %s\n' "$ca_file"
} >"$CONF_DIR/config.yaml"
chmod 0600 "$CONF_DIR/config.yaml"
say "wrote $CONF_DIR/config.yaml"

if [ -n "$token" ]; then
    "$BIN" enroll --token "$token" --config "$CONF_DIR/config.yaml" --state-dir "$CONF_DIR/" ||
        die "enrollment failed (see above): generate a new token on the host page and run the new command"
    say "enrolled"
fi

install -m 0644 "$tmp/$UNIT_NAME" "$UNIT"
systemctl daemon-reload
systemctl enable "$UNIT_NAME" >/dev/null 2>&1
systemctl restart "$UNIT_NAME"
sleep 2
systemctl is-active --quiet "$UNIT_NAME" ||
    die "the service did not start: journalctl -u $UNIT_NAME -n 50"
say "the daemon runs ($UNIT_NAME); the host page turns online within a few seconds"
say "logs: journalctl -u $UNIT_NAME -f; remove: sudo netstudio-daemon uninstall"
