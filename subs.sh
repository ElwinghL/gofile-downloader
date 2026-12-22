#!/usr/bin/env bash
# Writes a .srt in the spoken language next to each video of downloads/ (or of the paths given).
# Usage: ./subs.sh [--model small|medium|large-v3] [--language en] [--force] [folder or video ...]
set -euo pipefail

# downloads/ and subtitles.py are read from the project directory
cd "$(dirname "$(readlink -f "$0")")"

command -v uv >/dev/null || { echo "✗ uv is not installed" >&2; exit 1; }

# Free-threaded Python, like the downloader. ctranslate2 doesn't declare itself safe without the GIL, so Python
# would turn it back on: PYTHON_GIL=0 keeps it off (ctranslate2 computes in its own C++ threads).
# The dependencies come from the header of subtitles.py, the downloader's environment is untouched.
PYTHON_GIL=0 exec uv run --no-project --python 3.14t subtitles.py "$@"
