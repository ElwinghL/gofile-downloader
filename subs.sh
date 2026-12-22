#!/usr/bin/env bash
# Writes a .srt in the spoken language next to each video of downloads/ (or of the paths given).
# Usage: ./subs.sh [--model small|medium|large-v3] [--language en] [--force] [folder or video ...]
set -euo pipefail

# downloads/ and subtitles.py are read from the project directory
cd "$(dirname "$(readlink -f "$0")")"

command -v uv >/dev/null || { echo "✗ uv is not installed" >&2; exit 1; }

# Python 3.13 with the GIL: ctranslate2 has no free-threaded build and does its own threading.
# The dependencies come from the header of subtitles.py, the downloader's environment is untouched.
exec uv run --no-project --python 3.13 subtitles.py "$@"
