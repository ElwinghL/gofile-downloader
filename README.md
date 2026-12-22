# gofile-downloader

[![CI](https://github.com/ElwinghL/gofile-downloader/actions/workflows/ci.yml/badge.svg)](https://github.com/ElwinghL/gofile-downloader/actions/workflows/ci.yml)
[![tests](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/ElwinghL/gofile-downloader/badges/tests.json)](https://github.com/ElwinghL/gofile-downloader/actions/workflows/ci.yml)
[![ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/ElwinghL/gofile-downloader/badges/ruff.json)](https://docs.astral.sh/ruff/)
[![python](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/ElwinghL/gofile-downloader/badges/python.json)](pyproject.toml)
[![license](https://img.shields.io/github/license/ElwinghL/gofile-downloader)](LICENSE)

Download files and folders from https://gofile.io, then write subtitles for the videos.

Fork of [ltsdw/gofile-downloader](https://github.com/ltsdw/gofile-downloader) that adds:

- **Fast downloads**: large files go through several connections, added while the speed increases.
- **Resume and checks**: an interrupted download resumes where it stopped; files are checked against the size and md5 given by GoFile.
- **Progress bars**: one bar for the whole download, one per running connection.
- **`dl.sh`**: checks the `.env` settings, then downloads a list of links (exit code 1 on failure, for cron).
- **`subs.sh`**: writes `.srt` subtitles for the downloaded videos with Whisper, locally, for VLC.

---

#### Requirements

- **[uv](https://docs.astral.sh/uv/getting-started/installation/)**: it installs Python and the dependencies on the fly, no virtual environment to manage. (If you have pip: `pip install uv`)

The project runs on free-threaded Python 3.14, without the GIL (`.python-version`); uv installs it on the first run.

---

#### Usage

```
uv run gofile-downloader.py https://gofile.io/d/contentid
uv run gofile-downloader.py https://gofile.io/d/contentid password
```

A text file of links downloads them all, two at a time:

```
https://gofile.io/d/contentid1 password1
https://gofile.io/d/contentid2
# a comment
https://gofile.io/d/contentid3
```

```
uv run gofile-downloader.py my-urls.txt
uv run gofile-downloader.py my-urls.txt password
```

A password on a line wins over the one given on the command line. Blank lines and lines starting with `#` are skipped.

Run the same command again to resume what was stopped; files already complete are skipped.

---

#### Settings

The script reads its settings from environment variables, or from a `.env` file next to it (a variable set in the shell wins over `.env`). Start from the template, every option is documented there:

```
cp .env.example .env
```

`.env` is ignored by git: it holds your account token, never commit it.

Set `GF_LOG_LEVEL=DEBUG` to see retries, HTTP status codes and how many connections each file uses.

---

#### Download a list of links

`dl.sh` checks the options of `.env` (typos, invalid numbers, download directory, free space), then downloads every link of `my-urls.txt` (ignored by git):

```
./dl.sh
./dl.sh password
```

---

#### Subtitles

`subs.sh` writes a `.srt` in the spoken language next to each video of `downloads/`, VLC loads it on its own. Whisper runs on the CPU, on every core, nothing is sent anywhere:

```
./subs.sh                         # every video of downloads/, medium model
./subs.sh --model small           # faster, less accurate
./subs.sh --language en film.mkv  # skip the language detection
./subs.sh --force                 # redo everything
```

A `.srt` is made again only when it is missing, incomplete (stopped run) or made by a lighter model; subtitles not made by the script are kept. The first run downloads the model (about 1.5 GB for medium).

---

#### Development

```
uv run ruff check . --ignore-noqa && uv run ruff format --check .
uv run python -W error::RuntimeWarning tests/test_download.py
uv run python -W error::RuntimeWarning tests/test_resize.py
PYTHON_GIL=0 uv run --no-project --python 3.14t --with-requirements subtitles.py python tests/test_subtitles.py
```

ruff runs with every rule enabled and `--ignore-noqa`: no `# noqa` and no `per-file-ignores`: all the code, tests included, follows every rule. The CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs ruff, shellcheck and the tests on free-threaded Python 3.14 at each push and pull request; a module that would turn the GIL back on fails the tests; on `main` it writes the badges above to the `badges` branch.
