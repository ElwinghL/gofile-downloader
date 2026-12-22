# gofile-downloader

Download files from https://gofile.io

---

#### Requirements

- Python version 3.10 or newer.
- **[uv](https://docs.astral.sh/uv/getting-started/installation/)**: A blazing-fast Python package and project manager. (If you have pip installed, you can use it to install uv: `pip install uv`)

---

#### Dependencies

With `uv`, you don't need to manually install dependencies or manage virtual environments. The `uv run` command handles everything automatically on the fly.

_(Optional: If you just want to install the dependencies without running the script, use `uv sync`)_

---

#### Usage

```
uv run gofile-downloader.py https://gofile.io/d/contentid
```

If it has password:

```
uv run gofile-downloader.py https://gofile.io/d/contentid password
```

If you have a text file with multiple urls:

```
https://gofile.io/d/contentid1
https://gofile.io/d/contentid2
https://gofile.io/d/contentid3
https://gofile.io/d/contentid4
```

```
uv run gofile-downloader.py my-urls.txt
```

If you specify a password, it is used for every url of the text file that has no password of its own:

```
uv run gofile-downloader.py my-urls.txt password
```

It's possible to provide per link password, separated from the url by spaces; it wins over the global password. Blank lines and lines starting with `#` are skipped.

```
https://gofile.io/d/contentid1 password1
https://gofile.io/d/contentid2
https://gofile.io/d/contentid3
https://gofile.io/d/contentid4 password4
```

---

#### Settings

The script reads its settings from environment variables, or from a `.env` file next to it (loaded by the script itself, with `uv run` as well as `python3`; a variable set in the shell wins over `.env`).

Start from the template, every option is documented there:

```
cp .env.example .env
```

`.env` is ignored by git: it holds your account token, never commit it.

---

#### Download a list of links

`dl.sh` checks the options of `.env` (typos, invalid numbers, download directory, free space), then downloads every link of `my-urls.txt` (also ignored by git):

```
./dl.sh
./dl.sh password
```

It exits with code 1 when something could not be downloaded, so it can be used from cron.

---

#### Progress and logs

A global bar shows the whole download, with one bar per running connection under it. Logs are printed above the bars; set `GF_LOG_LEVEL=DEBUG` to see retries, HTTP status codes and how many connections each file uses.

Large files are downloaded through several connections, added while the speed increases. An interrupted download resumes where it stopped: run the same command again. Files are checked against the size and md5 given by GoFile when available.

---

#### Development

```
uv run ruff check . && uv run ruff format --check .
uv run python tests/test_download.py
uv run python tests/test_resize.py
```

---

#### Subtitles

`subs.sh` writes a `.srt` in the spoken language next to each video of `downloads/` (VLC loads it on its own), with Whisper running locally on the CPU:

```
./subs.sh                       # every video of downloads/, medium model
./subs.sh --model small         # faster, less accurate
./subs.sh --language en film.mkv
```

A `.srt` is made again only when it is missing, incomplete (stopped run) or made by a lighter model; subtitles not made by the script are kept. `--force` redoes everything. The first run downloads the model (about 1.5 GB for medium).
