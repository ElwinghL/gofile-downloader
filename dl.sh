#!/usr/bin/env bash
# Checks the options of .env, then downloads every link of my-urls.txt.
# Usage: ./dl.sh [password]
set -euo pipefail

# .env, my-urls.txt and a relative GF_DOWNLOAD_DIR are all read from the project directory
cd "$(dirname "$(readlink -f "$0")")"

URLS="my-urls.txt"
KNOWN="GF_DOWNLOAD_DIR GF_INTERACTIVE GF_TOKEN GF_PASSWORD GF_MAX_CONCURRENT_DOWNLOADS
       GF_CONNECTIONS_PER_FILE GF_MAX_RETRIES GF_TIMEOUT GF_CHUNK_SIZE GF_USERAGENT GF_LOG_LEVEL"
errors=0
err()  { echo "✗ $*" >&2; errors=$((errors + 1)); }
warn() { echo "! $*" >&2; }

# Same parsing as the Python script: KEY=VALUE, optional "export " and quotes, # comments.
# A variable already set in the shell wins over .env, like in the script.
declare -A conf=()
if [[ -f .env ]]; then
    while IFS= read -r line || [[ -n $line ]]; do
        line="${line#"${line%%[![:space:]]*}"}"
        [[ -z $line || $line == \#* || $line != *=* ]] && continue
        line="${line#export }"
        key="${line%%=*}"; key="${key//[[:space:]]/}"
        if [[ ! $key =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
            err ".env: invalid option name '$key'"
            continue
        fi
        value="${line#*=}"; value="${value#"${value%%[![:space:]]*}"}"; value="${value%"${value##*[![:space:]]}"}"
        # Only a matching pair of quotes is removed, like the Python script does
        if [[ $value =~ ^\"(.*)\"$ || $value =~ ^\'(.*)\'$ ]]; then value="${BASH_REMATCH[1]}"; fi
        if [[ $key == GF_* && " ${KNOWN//$'\n'/ } " != *" $key "* ]]; then
            err ".env: unknown option $key (typo?), it is ignored"
        fi
        conf[$key]="${!key-$value}"
    done < .env
else
    warn "no .env file, default settings are used"
fi

get() { echo "${conf[$1]-${!1-}}"; }

check_int() {
    local v; v="$(get "$1")"
    [[ -z $v || $v =~ ^[1-9][0-9]*$ ]] || err "$1=$v must be a whole number ≥ 1"
}
for key in GF_MAX_CONCURRENT_DOWNLOADS GF_CONNECTIONS_PER_FILE GF_MAX_RETRIES GF_CHUNK_SIZE; do
    check_int "$key"
done

v="$(get GF_TIMEOUT)"
[[ -z $v || $v =~ ^([0-9]+\.?[0-9]*|\.[0-9]+)$ && ! $v =~ ^0*\.?0*$ ]] || err "GF_TIMEOUT=$v must be a number of seconds > 0"

v="$(get GF_INTERACTIVE)"
[[ -z $v || $v == 0 || $v == 1 ]] || err "GF_INTERACTIVE=$v must be 0 or 1"
[[ $v == 1 ]] && warn "GF_INTERACTIVE=1 has no effect with a list of links"

v="$(get GF_LOG_LEVEL)"
[[ -z $v || ${v^^} =~ ^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$ ]] || err "GF_LOG_LEVEL=$v must be DEBUG, INFO, WARNING or ERROR"

v="$(get GF_CHUNK_SIZE)"
[[ -n $v && $v =~ ^[0-9]+$ && $v -lt 65536 ]] && warn "GF_CHUNK_SIZE=$v is very small, downloads will use more CPU"

v="$(get GF_CONNECTIONS_PER_FILE)"
[[ -n $v && $v =~ ^[0-9]+$ && $v -gt 16 ]] && warn "GF_CONNECTIONS_PER_FILE=$v is high, GoFile may answer 429"

v="$(get GF_TOKEN)"
[[ -z $v ]] && warn "no GF_TOKEN, a guest account is created"
[[ -n $v && ! $v =~ ^[A-Za-z0-9]+$ ]] && warn "GF_TOKEN has characters other than letters and digits, check the copy"

v="$(get GF_USERAGENT)"
[[ $v == *... ]] && warn "GF_USERAGENT ends with '...' (copied from the README example?), put a full user agent or remove the line"

dir="$(get GF_DOWNLOAD_DIR)"
if [[ -z $dir ]]; then
    warn "no GF_DOWNLOAD_DIR, files go to $(pwd)"
else
    mkdir -p -- "$dir" 2>/dev/null || err "GF_DOWNLOAD_DIR=$dir can't be created"
    [[ -d $dir && -w $dir ]] || err "GF_DOWNLOAD_DIR=$dir is not writable"
    [[ -d $dir ]] && echo "→ downloading to $(readlink -f -- "$dir") ($(df -h --output=avail -- "$dir" | tail -1 | tr -d ' ') free)"
fi

[[ -s $URLS ]] || err "$URLS is missing or empty"
command -v uv >/dev/null || err "uv is not installed"

if ((errors)); then
    echo "$errors error(s) in the settings, nothing downloaded." >&2
    exit 1
fi

exec uv run gofile-downloader.py "$URLS" "$@"
