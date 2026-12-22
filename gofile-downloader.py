#! /usr/bin/env python3
"""Download the files and folders of GoFile links, with resume and several connections per file."""

import logging
import os
import signal as signal_module
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import suppress
from dataclasses import dataclass
from errno import ENOSPC
from hashlib import md5, sha256
from http import HTTPStatus
from itertools import count
from json import dumps, loads
from os import cpu_count, getenv, name
from pathlib import Path
from shutil import disk_usage
from signal import SIG_IGN, SIGINT, signal
from sys import argv, stderr, stdout
from threading import Event, Lock
from time import perf_counter, time
from types import FrameType
from typing import Any, BinaryIO, NoReturn, TextIO, cast
from urllib.parse import ParseResult, urlparse

from requests import RequestException, Response, Session, Timeout
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict
from rich.logging import RichHandler
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TaskID,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)

NEW_LINE: str = "\n" if name != "nt" else "\r\n"

# Files are never split in segments smaller than this (in bytes)
MIN_SEGMENT_SIZE: int = 8 * 1024**2

# Seconds between two throughput measures when adding connections to a file
ADAPT_INTERVAL: float = 3.0

# Links from a text file downloaded at the same time
MAX_CONCURRENT_LINKS: int = 2

# Seconds between two saves of the state of a segmented download
SAVE_INTERVAL: float = 2.0

# Answers telling that the server has too many connections for now
THROTTLED: tuple[int, ...] = (HTTPStatus.TOO_MANY_REQUESTS, HTTPStatus.SERVICE_UNAVAILABLE)

# Longest file path shown in the interactive list
MAX_FILENAME_CHARACTERS: int = 100

log: logging.Logger = logging.getLogger("gofile-downloader")


# One global bar, then one bar per running chunk; logs are printed above them
progress: Progress = Progress(
    TextColumn("{task.description}", style="bold"),
    BarColumn(bar_width=None),
    DownloadColumn(),
    TransferSpeedColumn(),
    TimeRemainingColumn(),
)
overall: TaskID = progress.add_task("Total", total=None)


def redraw_on_resize(*_: object) -> None:
    """Clear the screen and redraw the bars after a terminal resize.

    Otherwise the old bars wrap and stay on screen as garbage lines.

    :return:
    """
    # Before the bars start the screen may hold the interactive file list
    if not progress.live.is_started:
        return

    # shortcut: uses rich private attributes (Live._lock, LiveRender._shape), recheck on a rich major update
    with progress.live._lock:  # noqa: SLF001
        progress.live._live_render._shape = None  # noqa: SLF001
        progress.console.clear()
        progress.refresh()


_overall_lock: Lock = Lock()


def add_to_overall(size: int) -> None:
    """Add bytes to download to the global bar.

    :param size: number of bytes.
    :return:
    """
    with _overall_lock:
        task = next(t for t in progress.tasks if t.id == overall)
        progress.update(overall, total=(task.total or 0) + size)


def short_name(filename: str, width: int = 32) -> str:
    """Shorten a file name to fit a bar label.

    :param filename: the file name.
    :param width: maximum number of characters.
    :return: the name, cut in the middle if too long.
    """
    return filename if len(filename) <= width else f"{filename[: width // 2 - 1]}…{filename[-(width // 2) :]}"


def load_env_file(path: Path) -> None:
    """Load KEY=VALUE lines from a .env file, without overriding variables already set.

    So the settings apply with "python3" as well as "uv run".

    :param path: the .env file.
    :return:
    """
    if not path.is_file():
        return

    for raw in path.read_text().splitlines():
        line: str = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        value = value.strip()
        # Only a matching pair of quotes is removed, like dl.sh does
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def _print(msg: str, *, error: bool = False) -> None:
    """Print a message.

    :param msg: a string to be printed.
    :param error: if the error stream output should be used instead of the standard output.
    :return:
    """
    output: TextIO = stderr if error else stdout
    output.write(msg)
    output.flush()


def die(msg: str) -> NoReturn:
    """Display a message of error and exit.

    :param msg: a string to be printed.
    :return:
    """
    _print(f"{msg}{NEW_LINE}", error=True)
    raise SystemExit(-1)


def safe_name(remote_name: str) -> str:
    """Keep only the last path component of a name given by the API, so it can't leave its directory.

    :param remote_name: a file or folder name from the API.
    :return: a name usable as a single path component.
    """
    remote_name = remote_name.replace("\\", "/").split("/")[-1].strip()
    if name == "nt":
        remote_name = remote_name.replace(":", "_")
    return "_" if remote_name in ("", ".", "..") else remote_name


def generate_website_token(user_agent: str, account_token: str) -> str:
    """Generate the dynamic X-Website-Token required by GoFile API."""
    time_slot = int(time()) // 14400
    raw = f"{user_agent}::en-US::{account_token}::{time_slot}::12af056dacea0b"
    return sha256(raw.encode()).hexdigest()


def count_in_overall(file_info: dict[str, Any], size: int, done: int) -> None:
    """Count a file in the global bar once its size is known, with the bytes already on disk.

    :param file_info: a dictionary containing file details.
    :param size: the file size.
    :param done: bytes already downloaded by a previous run.
    :return:
    """
    if file_info.get("in_overall"):
        return

    file_info["in_overall"] = True
    if not file_info.get("size"):
        add_to_overall(size)
    progress.advance(overall, done)


@dataclass(frozen=True)
class Settings:
    """Settings shared by every link and every file."""

    root_dir: Path
    max_workers: int
    number_retries: int
    timeout: float
    chunk_size: int
    connections_per_file: int
    stop_event: Event
    session: Session


class SegmentedDownload:
    """Fill a preallocated ".mpart" file through several connections, each one fetching its own byte range.

    The progress is kept in a ".mpart.json" file so an interrupted download can be resumed.
    Connections start at 2 and are added while the throughput increases.
    """

    def __init__(self, settings: Settings, url: str, filepath: Path, total: int) -> None:
        """Resume the saved state of the file, or reserve the space for a new download.

        :param settings: the shared settings.
        :param url: the file download URL.
        :param filepath: the final file path.
        :param total: the file size, from the server.
        :return:
        """
        self._settings: Settings = settings
        self._url: str = url
        self._name: str = filepath.name
        self._total: int = total
        self.data_file: Path = filepath.with_name(filepath.name + ".mpart")
        self.state_file: Path = filepath.with_name(filepath.name + ".mpart.json")
        self._tmp_state: Path = filepath.with_name(filepath.name + ".mpart.json.tmp")
        self._lock: Lock = Lock()
        self._throttled: Event = Event()
        self._last_save: float = perf_counter()
        # id(segment) -> (bar, first byte of the segment when its bar was created)
        self._bars: dict[int, tuple[TaskID, int]] = {}
        self._labels: Iterator[int] = count(1)
        self._data_fd: int = -1
        # Measures of the adaptive pass
        self._best_rate: float = 0.0
        self._last_time: float = 0.0
        self._last_left: int = 0
        # Each segment is [next byte to download, end (exclusive)]
        self._segments: list[list[int]] = self._load_state() or self._allocate()
        self.left_at_start: int = self._left()
        log.debug("%s: %s bytes in %s segments", self._name, total, len(self._segments))

    def _load_state(self) -> list[list[int]]:
        """Read the segments saved by an interrupted run.

        :return: the segments, empty if there is nothing valid to resume.
        """
        try:
            state: dict[str, Any] = loads(self.state_file.read_text())
            if state["total"] == self._total and self.data_file.stat().st_size == self._total:
                log.info("Resuming %s", self._name)
                return state["segments"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return []

    def _allocate(self) -> list[list[int]]:
        """Reserve the space of the whole file and split it in the first segments.

        :return: the segments.
        """
        n: int = max(1, min(self._start_connections(), self._total // MIN_SEGMENT_SIZE))
        self.state_file.unlink(missing_ok=True)
        with self.data_file.open("wb") as f:
            try:
                # Really reserves the space: a full disk fails now and the file is less fragmented
                os.posix_fallocate(f.fileno(), 0, self._total)
            except AttributeError:
                # Windows and macOS: sparse file
                f.truncate(self._total)
            except OSError as e:
                if e.errno == ENOSPC:
                    f.close()
                    self.data_file.unlink(missing_ok=True)
                    raise
                f.truncate(self._total)
        return [[self._total * i // n, self._total * (i + 1) // n] for i in range(n)]

    def _start_connections(self) -> int:
        """Return the number of connections of the first pass."""
        return min(2, self._settings.connections_per_file)

    def _left(self) -> int:
        """Return the number of bytes still to download."""
        with self._lock:
            return sum(end - pos for pos, end in self._segments)

    def run(self) -> bool:
        """Download the missing segments.

        :return: True if the whole file is on disk.
        """
        start: int = self._start_connections()
        # Kept open to flush the data written by all the connections
        self._data_fd = os.open(self.data_file, os.O_RDWR | getattr(os, "O_BINARY", 0))

        try:
            # If the server refused some of the connections, finish what is left one at a time.
            for target, adaptive in ((start, self._settings.connections_per_file > start), (1, False)):
                if self._settings.stop_event.is_set() or not self._left():
                    break
                try:
                    self._run_pass(target, adaptive=adaptive)
                finally:
                    self._save_state()
        finally:
            os.close(self._data_fd)
            # Bars of the connections still running when stopped
            for bar, _ in self._bars.values():
                progress.remove_task(bar)

        return not self._left()

    def _save_state(self) -> None:
        """Save the segments, after the data they count is on disk."""
        with self._lock:
            snapshot: str = dumps({"total": self._total, "segments": self._segments})
        # The bytes counted in the snapshot must be on disk before the state says they are
        os.fsync(self._data_fd)
        # Written aside then renamed, so a crash never leaves a truncated state
        self._tmp_state.write_text(snapshot)
        self._tmp_state.replace(self.state_file)

    def _on_chunk(self, segment: list[int], size: int) -> None:
        """Count bytes written by a connection, and save the state from time to time.

        :param segment: the segment the bytes belong to.
        :param size: the number of bytes written.
        :return:
        """
        with self._lock:
            before: int = segment[0]
            # A split may have moved the end below the bytes just written, they are the same bytes
            segment[0] = min(segment[0] + size, segment[1])
            bar, first = self._bars[id(segment)]
            progress.update(bar, completed=segment[0] - first)
            progress.advance(overall, segment[0] - before)
            now: float = perf_counter()
            save: bool = now - self._last_save > SAVE_INTERVAL
            if save:
                self._last_save = now

        if save:
            self._save_state()

    def _split_largest(self, running: list[list[int]]) -> list[int] | None:
        """Give the second half of the largest running segment to a new connection.

        :param running: the segments being downloaded.
        :return: the new segment, None if no segment is large enough.
        """
        with self._lock:
            candidates: list[list[int]] = [s for s in running if s[1] - s[0] >= MIN_SEGMENT_SIZE * 2]
            if not candidates:
                return None
            segment: list[int] = max(candidates, key=lambda s: s[1] - s[0])
            new: list[int] = [(segment[0] + segment[1]) // 2, segment[1]]
            segment[1] = new[0]
            self._segments.append(new)
            bar, first = self._bars[id(segment)]
            progress.update(bar, total=segment[1] - first)
            return new

    def _run_pass(self, target: int, *, adaptive: bool) -> None:
        """Keep `target` connections busy until no segment is left or the download stops.

        :param target: the number of connections.
        :param adaptive: add connections while the throughput increases.
        :return:
        """
        running: dict[Future, list[int]] = {}
        failed: list[list[int]] = []
        self._best_rate, self._last_time, self._last_left = 0.0, perf_counter(), self._left()

        with ThreadPoolExecutor(max_workers=self._settings.connections_per_file) as executor:
            while not self._settings.stop_event.is_set():
                self._start_segments(executor, running, failed, target)
                if not running:
                    break

                done, _ = wait(running, timeout=ADAPT_INTERVAL)
                for future in done:
                    segment: list[int] = running.pop(future)
                    with self._lock:
                        progress.remove_task(self._bars.pop(id(segment))[0])
                    if segment[0] < segment[1]:
                        failed.append(segment)

                if adaptive and perf_counter() - self._last_time >= ADAPT_INTERVAL:
                    target, adaptive = self._adapt(target)

    def _start_segments(
        self, executor: ThreadPoolExecutor, running: dict[Future, list[int]], failed: list[list[int]], target: int
    ) -> None:
        """Start connections up to `target`: waiting segments first, then split the largest one.

        :param executor: the pool of the connections.
        :param running: the running connections and their segment, updated.
        :param failed: segments that failed in this pass, left for the next one.
        :param target: the number of connections.
        :return:
        """
        while len(running) < target:
            busy: list[list[int]] = [*running.values(), *failed]
            segment: list[int] | None = next(
                (s for s in self._segments if s[0] < s[1] and all(s is not b for b in busy)), None
            ) or self._split_largest(list(running.values()))
            if segment is None:
                return
            with self._lock:
                label: str = f"  {short_name(self._name)} [{next(self._labels)}]"
                self._bars[id(segment)] = (progress.add_task(label, total=segment[1] - segment[0]), segment[0])
            running[executor.submit(self._download_segment, segment)] = segment

    def _adapt(self, target: int) -> tuple[int, bool]:
        """Measure the throughput and decide the number of connections.

        :param target: the current number of connections.
        :return: the new number of connections, and whether to keep adapting.
        """
        now: float = perf_counter()
        left: int = self._left()
        rate: float = (self._last_left - left) / (now - self._last_time)
        self._last_time, self._last_left = now, left

        if self._throttled.is_set():
            target = max(1, target - 1)
            log.info("%s: server throttling, staying at %s connections", self._name, target)
            return target, False

        if rate > self._best_rate * 1.1 and target < self._settings.connections_per_file:
            self._best_rate = rate
            log.debug("%s: %sMB/s, trying %s connections", self._name, round(rate / 1024**2, 1), target + 1)
            return target + 1, True

        log.debug("%s: %s connections (%sMB/s)", self._name, target, round(rate / 1024**2, 1))
        return target, False

    def _download_segment(self, segment: list[int]) -> None:
        """Download one byte range, retrying from the last written byte on failure.

        :param segment: [next byte to download, end (exclusive)], updated through _on_chunk.
        :return:
        """
        settings: Settings = self._settings
        failures: int = 0

        with self.data_file.open("r+b", buffering=0) as f:
            while segment[0] < segment[1] and failures < settings.number_retries:
                before: int = segment[0]
                # Read once: a split can lower segment[1] while the request runs
                byte_range: str = f"{segment[0]}-{segment[1] - 1}"

                try:
                    with settings.session.get(
                        self._url,
                        headers={"Range": f"bytes={byte_range}", "Accept-Encoding": "identity"},
                        stream=True,
                        timeout=settings.timeout,
                    ) as response:
                        # Only a 206 answer for exactly this range has this header
                        if response.headers.get("Content-Range") != f"bytes {byte_range}/{self._total}":
                            if response.status_code in THROTTLED:
                                self._throttled.set()
                            log.debug("Segment %s-%s got status %s", segment[0], segment[1], response.status_code)
                        elif not self._write(f, segment, response):
                            return
                except RequestException as e:
                    log.debug("Segment %s-%s failed: %s", segment[0], segment[1], e)

                # Only consecutive attempts without any progress count as failures
                failures = 0 if segment[0] > before else failures + 1

                if segment[0] < segment[1] and settings.stop_event.wait(min(2**failures, 15)):
                    return

    def _write(self, f: BinaryIO, segment: list[int], response: Response) -> bool:
        """Write the body of a range response at its place in the file.

        :param f: the data file.
        :param segment: the segment being downloaded.
        :param response: the 206 response for the segment.
        :return: False if the download was stopped.
        """
        f.seek(segment[0])
        for chunk in response.iter_content(chunk_size=self._settings.chunk_size):
            if self._settings.stop_event.is_set():
                return False
            f.write(chunk)
            self._on_chunk(segment, len(chunk))
            if segment[0] >= segment[1]:
                break
        return True


class Downloader:
    """Download the files of one GoFile link."""

    def __init__(self, settings: Settings, url: str, password: str | None = None, *, interactive: bool = False) -> None:
        """Download the files of one link concurrently and write them to disk.

        :settings: The shared settings.
        :url: The content url to download.
        :password: The content password if it's protected.
        :interactive: Ask which files to download (disabled while batch downloading from a text file).
        """
        # Files to download by index (the largest index is the top most file),
        # each one with its path, filename, link, size and md5
        self._files_info: dict[str, dict[str, Any]] = {}

        self._settings: Settings = settings
        self._max_workers: int = settings.max_workers
        self._number_retries: int = settings.number_retries
        self._timeout: float = settings.timeout
        self._interactive: bool = interactive
        self._chunk_size: int = settings.chunk_size
        self._password: str | None = password
        self._session: Session = settings.session
        self._stop_event: Event = settings.stop_event
        self._root_dir: Path = settings.root_dir
        self._url: str = url
        self._connections_per_file: int = settings.connections_per_file
        # False as soon as something could not be downloaded
        self._ok: bool = True

    def run(self) -> bool:
        """Request to start downloading files.

        :return: True if every file was downloaded.
        """
        # Ignores a trailing slash, a query string and a fragment
        parts: list[str] = urlparse(self._url).path.rstrip("/").split("/")

        if parts[-2:-1] != ["d"]:
            log.error("The url probably doesn't have an id in it: %s", self._url)
            return False

        content_id: str = parts[-1]

        # The id becomes a directory name
        if not content_id.isalnum():
            log.error("%s doesn't seem a valid url", self._url)
            return False

        _password: str | None = sha256(self._password.encode()).hexdigest() if self._password else None
        content_dir: Path = self._root_dir / content_id

        # creates the content directory. all files must go within the root-directory/<content-id>
        # and never in the root-directory/.
        self._create_dirs(content_dir)

        self._build_content_tree_structure(content_dir, content_id, _password)

        # removes the root content directory if there's no file or subdirectory
        if content_dir.exists() and not any(content_dir.iterdir()) and not self._files_info:
            log.warning("Empty directory for url: %s, nothing done", self._url)
            self._remove_dir(content_dir)
            return self._ok

        if self._interactive:
            self._do_interactive(content_dir)

        self._threaded_downloads()
        return self._ok

    def _get_response(self, **kwargs: object) -> Response | None:
        """Auxiliary function for the requests.session.get.

        :param kwargs: arguments for the requests.session.get function.
        :return: requests.Response or None on requests.Timeout.
        """
        for attempt in range(1, self._number_retries + 1):
            try:
                return self._session.get(timeout=self._timeout, **kwargs)
            except Timeout:  # noqa: PERF203 - a retry loop, one try per network request
                log.debug("Timeout (%s/%s) on %s", attempt, self._number_retries, kwargs.get("url"))

        return None

    def _threaded_downloads(self) -> None:
        """Parallelize the downloads.

        :return:
        """
        add_to_overall(sum(i.get("size") or 0 for i in self._files_info.values()))
        progress.start()

        with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
            futures: dict[Future, dict[str, Any]] = {
                executor.submit(self._download_content, item): item for item in self._files_info.values()
            }

        for future, item in futures.items():
            if future.exception():
                log.error("Couldn't download %s", item["filename"], exc_info=future.exception())

        missing: int = sum(1 for i in self._files_info.values() if not (i["path"] / i["filename"]).is_file())
        self._ok = self._ok and not missing
        log.info("%s: %s of %s files downloaded", self._url, len(self._files_info) - missing, len(self._files_info))

    @staticmethod
    def _create_dirs(dirname: Path) -> None:
        """Create a directory and its subdirectories recursively if they don't exist.

        :param dirname: name of the directory to be created.
        :return:
        """
        dirname.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _remove_dir(dirname: Path) -> None:
        """Remove a directory if it's empty ignoring any throw.

        :param dirname: name of the directory to be created.
        :return:
        """
        with suppress(OSError):
            dirname.rmdir()

    def _download_content(self, file_info: dict[str, Any]) -> None:
        """Request the contents of the file and writes it.

        :param file_info: a dictionary with information about a file to be downloaded.
        :return:
        """
        filepath: Path = cast("Path", file_info["path"]) / file_info["filename"]

        if self._should_skip_download(filepath, file_info.get("size")):
            progress.advance(overall, file_info.get("size") or 0)
            return

        tmp_file: Path = filepath.with_name(filepath.name + ".part")
        mpart_file: Path = filepath.with_name(filepath.name + ".mpart")

        if not self._has_disk_space(filepath, file_info.get("size"), tmp_file, mpart_file):
            return

        # A ".part" file comes from a single connection download, let it resume that way,
        # and a started segmented download resumes as one even with GF_CONNECTIONS_PER_FILE=1.
        started: bool = mpart_file.with_name(mpart_file.name + ".json").is_file()
        if (self._connections_per_file > 1 or started) and not tmp_file.is_file():
            try:
                if self._segmented_download(file_info):
                    return
            except OSError:
                log.exception("Couldn't download %s", filepath.name)
                return

        self._single_download(file_info, filepath, tmp_file)

    @staticmethod
    def _has_disk_space(filepath: Path, size: int | None, *parts: Path) -> bool:
        """Check that the disk can hold what is left to download of a file.

        :param filepath: the final file path.
        :param size: the file size from the API, if any.
        :param parts: the temporary files of the download, if they exist.
        :return: False if the disk is too full.
        """
        # shortcut: files downloading at the same time each see the same free space, the segmented
        # download reserves its space with fallocate, the single connection one can still fill the disk.
        # A ".mpart" already holds the space of the whole file
        done: int = sum(p.stat().st_size for p in parts if p.is_file())
        if size and disk_usage(filepath.parent).free < size - done:
            log.error("Not enough disk space for %s (%s bytes)", filepath.name, size)
            return False
        return True

    def _single_download(self, file_info: dict[str, Any], filepath: Path, tmp_file: Path) -> None:
        """Download a file through one connection, resuming its ".part" file after a drop.

        :param file_info: a dictionary with information about a file to be downloaded.
        :param filepath: the final file path.
        :param tmp_file: the ".part" file.
        :return:
        """
        url: str = cast("str", file_info["link"])
        headers: dict[str, str] = {}

        for attempt in range(1, self._number_retries + 1):
            try:
                part_size: int = 0

                if tmp_file.is_file():
                    part_size = tmp_file.stat().st_size
                    headers = {"Range": f"bytes={part_size}-"}

                has_size: str | None = self._perform_download(file_info, url, tmp_file, headers, part_size)
            except RequestException as e:
                # A drop in the middle of the transfer raises ConnectionError, not Timeout
                log.debug("Attempt %s/%s failed for %s: %s", attempt, self._number_retries, filepath.name, e)
                if self._stop_event.wait(min(2**attempt, 15)):
                    return
                continue

            if not has_size or self._stop_event.is_set():
                return
            # The server may close the connection early without an error: resume from where it stopped
            if tmp_file.stat().st_size < int(has_size) and attempt < self._number_retries:
                log.debug("%s: stream ended early, resuming (%s/%s)", filepath.name, attempt, self._number_retries)
                continue
            self._finalize_download(file_info, tmp_file, has_size)
            return

    def _probe_size(self, url: str) -> int | None:
        """Ask for a single byte to find out the file size and if the server supports ranges.

        :param url: the file download URL.
        :return: the file size in bytes, None if the file can't be split.
        """
        for attempt in range(self._number_retries):
            try:
                response: Response | None = self._get_response(
                    url=url, headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"}, stream=True
                )
                if response is None:
                    return None

                with response:
                    # Too many connections for now, wait for the other files to release some
                    if response.status_code not in THROTTLED:
                        total: str = response.headers.get("Content-Range", "").split("/")[-1]
                        partial: bool = response.status_code == HTTPStatus.PARTIAL_CONTENT
                        return int(total) if partial and total.isdigit() else None
                    log.debug("Probe got %s for %s, backing off", response.status_code, url)
            except RequestException as e:
                log.debug("Probe failed for %s: %s", url, e)

            if self._stop_event.wait(min(2**attempt, 15)):
                return None

        return None

    def _segmented_download(self, file_info: dict[str, Any]) -> bool:
        """Download a file through several connections, then check it and move it in place.

        :param file_info: a dictionary with information about the file to be downloaded.
        :return: False if the file isn't suitable and must be downloaded with a single connection.
        """
        filepath: Path = cast("Path", file_info["path"]) / file_info["filename"]

        if self._stop_event.is_set():
            return True

        total: int | None = self._probe_size(cast("str", file_info["link"]))

        if total is None or total < MIN_SEGMENT_SIZE * 2:
            log.debug("%s: no range support or too small, single connection", filepath.name)
            return False

        start_time: float = perf_counter()
        download = SegmentedDownload(self._settings, cast("str", file_info["link"]), filepath, total)
        count_in_overall(file_info, total, total - download.left_at_start)

        if not download.run():
            if not self._stop_event.is_set():
                log.warning("%s is incomplete, run the script again to resume it", filepath.name)
            return True

        if not self._verify_md5(file_info, download.data_file):
            download.state_file.unlink(missing_ok=True)
            return True

        download.data_file.replace(filepath)
        download.state_file.unlink(missing_ok=True)
        log.info(
            "Done: %s (%s bytes, %sMB/s)",
            filepath.name,
            total,
            round(total / (perf_counter() - start_time) / 1024**2, 1),
        )
        return True

    @staticmethod
    def _should_skip_download(filepath: Path, size: int | None) -> bool:
        """Check if a file already exists with the size given by the API (or a non-zero size if unknown).

        :param filepath: filepath.
        :param size: expected size from the API, if any.
        :return: True if download should be skipped, False otherwise.
        """
        if not filepath.exists() or filepath.stat().st_size == 0:
            return False

        if size and filepath.stat().st_size != size:
            log.warning("%s has %s bytes instead of %s, downloading it again", filepath, filepath.stat().st_size, size)
            return False

        log.info("%s already exist, skipping", filepath)
        return True

    def _verify_md5(self, file_info: dict[str, Any], downloaded: Path) -> bool:
        """Compare a downloaded file with the md5 given by the API, removing it when they differ.

        :param file_info: a dictionary containing file details.
        :param downloaded: the downloaded (temporary) file.
        :return: False if the file is corrupted.
        """
        expected: str | None = file_info.get("md5")

        if not expected:
            log.debug("%s: no md5 from the API, not verified", file_info["filename"])
            return True

        digest = md5(usedforsecurity=False)
        with downloaded.open("rb") as f:
            while chunk := f.read(8 * 1024**2):
                digest.update(chunk)

        if digest.hexdigest() == expected.lower():
            log.debug("%s: md5 verified", file_info["filename"])
            return True

        log.error("%s is corrupted (md5 mismatch), removed, run the script again", file_info["filename"])
        downloaded.unlink(missing_ok=True)
        self._ok = False
        return False

    def _perform_download(
        self,
        file_info: dict[str, Any],
        url: str,
        tmp_file: Path,
        headers: dict[str, str],
        part_size: int,
    ) -> str | None:
        """Execute the HTTP GET request, processes file chunks, and tracks progress.

        :param file_info: a dictionary containing file details.
        :param url: the file download URL.
        :param tmp_file: temporary file path for partial downloads.
        :param headers: request headers.
        :param part_size: the current partial file size.
        :return: the total file size (if available).
        """
        if self._stop_event.is_set():
            return None

        response: Response | None = self._get_response(url=url, headers=headers, stream=True)

        if not response:
            log.error("Couldn't download the file, failed to get a response from %s", url)
            return None

        with response:
            status_code: int = response.status_code

            if not self._is_valid_response(response.status_code, part_size):
                log.error("Couldn't download the file from %s (status code: %s)", url, status_code)
                return None

            has_size: str | None = self._extract_file_size(response.headers, part_size)

            if not has_size:
                log.error("Couldn't find the file size from %s (status code: %s)", url, status_code)
                return None

            count_in_overall(file_info, int(has_size), part_size)
            self._write_chunks(
                response.iter_content(chunk_size=self._chunk_size),
                tmp_file,
                part_size,
                float(has_size),
                cast("str", file_info["filename"]),
            )

            return has_size

    @staticmethod
    def _is_valid_response(status_code: int, part_size: int) -> bool:
        """Validate HTTP status code based on partial download state.

        :param status_code: the HTTP status code.
        :param part_size: the current partial file size.
        :return: True if status code is acceptable, False otherwise.
        """
        if part_size == 0:
            return status_code in (HTTPStatus.OK, HTTPStatus.PARTIAL_CONTENT)
        return status_code == HTTPStatus.PARTIAL_CONTENT

    @staticmethod
    def _extract_file_size(headers: CaseInsensitiveDict[str], part_size: int) -> str | None:
        """Retrieve the file size from HTTP headers.

        :param headers: the HTTP response headers.
        :param part_size: the current partial file size.
        :return: the total file size as a string, or None if unavailable.
        """
        content_length: str | None = headers.get("Content-Length")
        content_range: str | None = headers.get("Content-Range")
        has_size: str | None = (
            content_length if part_size == 0 else content_range.split("/")[-1] if content_range else None
        )

        return has_size

    def _write_chunks(
        self, chunks: Iterator[Any], tmp_file: Path, part_size: int, total_size: float, filename: str
    ) -> None:
        """Iterate over download chunks and writes them to disk, updating progress.

        :param chunks: a generator of byte chunks.
        :param tmp_file: temporary file path.
        :param part_size: number of bytes already downloaded.
        :param total_size: total file size in bytes.
        :param filename: the file's name.
        :return:
        """
        bar: TaskID = progress.add_task(f"  {short_name(filename)}", total=total_size, completed=part_size)

        try:
            with tmp_file.open("ab") as f:
                for chunk in chunks:
                    if self._stop_event.is_set():
                        return

                    f.write(chunk)
                    progress.advance(bar, len(chunk))
                    progress.advance(overall, len(chunk))
        finally:
            progress.remove_task(bar)

    def _finalize_download(self, file_info: dict[str, Any], tmp_file: Path, has_size: str) -> None:
        """Verify the final file size and moves the temporary file to its destination.

        :param file_info: a dictionary containing file details.
        :param tmp_file: temporary file path.
        :param has_size: expected file size.
        :return:
        """
        if tmp_file.stat().st_size == int(has_size):
            if self._verify_md5(file_info, tmp_file):
                log.info("Done: %s (%s bytes)", file_info["filename"], has_size)
                tmp_file.replace(cast("Path", file_info["path"]) / file_info["filename"])
        else:
            log.warning(
                "%s is incomplete (%s of %s bytes), run the script again to resume it",
                file_info["filename"],
                tmp_file.stat().st_size,
                has_size,
            )

    def _register_file(self, file_index: count, filepath: Path, remote: dict[str, Any]) -> None:
        """Register a file (sequential index, path, filename and download url) in the files info dictionary.

        :param file_index: an itertools.count object used to sequentially index discovered files.
                           Acts as a mutable counter local to the parsing thread context.
                           Should not be modified outside this function.
        :param filepath: absolute or relative path to the file on the local filesystem.
        :param remote: the file as described by the API (link, size and md5).
        :return:
        """
        # Last guard against names escaping the download directory
        if not filepath.resolve().is_relative_to(self._root_dir.resolve()):
            log.error("Refusing %s: outside of %s", filepath, self._root_dir)
            self._ok = False
            return

        self._files_info[str(next(file_index))] = {
            "path": filepath.parent,
            "filename": filepath.name,
            "link": remote["link"],
            "size": remote.get("size"),
            "md5": remote.get("md5"),
        }

    @staticmethod
    def _resolve_naming_collision(
        pathing_count: dict[str, int],
        absolute_parent_dir: Path,
        child_name: str,
        *,
        is_dir: bool = False,
    ) -> Path:
        """Ensure unique file or directory paths with a naming collision tracker.

        If a collision is detected, appends a numeric suffix to the name to
        avoid overwriting existing paths.

        :param pathing_count: dictionary used to track the number of naming collisions
                              for each path encountered during traversal.
        :param absolute_parent_dir: absolute path to the parent directory where the child
                                    (file or directory) will be created.
        :param child_name: original name of the file or directory.
        :param is_dir: boolean flag indicating whether the child is a directory, defaults to False.
        :return: a unique filepath string with a numeric suffix appended if needed.
        """
        filepath: Path = absolute_parent_dir / safe_name(child_name)
        filepath_str: str = str(filepath)

        if filepath_str in pathing_count:
            pathing_count[filepath_str] += 1
        else:
            pathing_count[filepath_str] = 0

        if pathing_count and pathing_count[filepath_str] > 0 and is_dir:
            return filepath.with_name(f"{filepath.name}({pathing_count[filepath_str]})")

        if pathing_count and pathing_count[filepath_str] > 0:
            return filepath.with_name(f"{filepath.stem}({pathing_count[filepath_str]}){filepath.suffix}")

        return filepath

    def _build_content_tree_structure(
        self,
        parent_dir: Path,
        content_id: str,
        password: str | None = None,
        pathing_count: dict[str, int] | None = None,
        file_index: count | None = None,
    ) -> None:
        """Walk a remote content structure and build the local directory tree, registering the files.

        Naming collisions are handled on the way.

        :param parent_dir: absolute path to the parent directory where the current content
                           directory or file should be created.
        :param content_id: content identifier.
        :param password: optional password to access protected content.
        :param pathing_count: pointer-like dictionary used internally to track naming collisions
                              for file and directory paths. Should not be modified outside this function.
        :param file_index: an itertools.count object used to sequentially index discovered files.
                           Acts as a mutable counter local to the parsing thread context.
                           Should not be modified outside this function.
        :return:
        """
        # "is None": an empty dict passed by the caller must stay shared with it
        if pathing_count is None:
            pathing_count = {}

        # A default count() would be shared by every Downloader
        if file_index is None:
            file_index = count()

        data: dict[str, Any] | None = self._fetch_content(content_id, password)

        if data is None:
            self._ok = False
            return

        if data["type"] != "folder":
            filepath: Path = self._resolve_naming_collision(pathing_count, parent_dir, data["name"])
            self._register_file(file_index, filepath, data)
            return

        folder_name: str = data["name"]

        # Do not create the root directory again when the remote root folder
        # has the same name as the content ID. Otherwise, this would produce:
        # root-directory/<content-id>/<content-id>
        if parent_dir == self._root_dir / safe_name(folder_name):
            absolute_path = parent_dir
        else:
            absolute_path: Path = self._resolve_naming_collision(pathing_count, parent_dir, folder_name)

        self._create_dirs(absolute_path)

        # Checks if there is any children (files and directories) and handle them
        for child in data["children"].values():
            if child["type"] == "folder":
                self._build_content_tree_structure(absolute_path, child["id"], password, pathing_count, file_index)
            else:
                filepath: Path = self._resolve_naming_collision(pathing_count, absolute_path, child["name"])
                self._register_file(file_index, filepath, child)

    def _fetch_content(self, content_id: str, password: str | None) -> dict[str, Any] | None:
        """Ask the API for a file or a folder and its children.

        :param content_id: content identifier.
        :param password: hash of the password, if the content is protected.
        :return: the content, None on error.
        """
        url: str = f"https://api.gofile.io/contents/{content_id}?cache=true&sortField=createTime&sortDirection=1"

        if password:
            url = f"{url}&password={password}"

        user_agent: str = str(self._session.headers.get("User-Agent", "Mozilla/5.0"))
        auth_header: str = str(self._session.headers.get("Authorization", ""))
        account_token: str = auth_header.replace("Bearer ", "") if auth_header else ""
        wt: str = generate_website_token(user_agent, account_token)

        response: Response | None = self._get_response(url=url, headers={"X-Website-Token": wt, "X-BL": "en-US"})
        try:
            json_response: dict[str, Any] = {} if not response else response.json()
        except ValueError:
            # An HTML page, from a proxy or an anti-bot check
            json_response = {}

        if not json_response or json_response["status"] != "ok":
            # Not the url: it carries the password hash
            log.error(
                "Failed to fetch content %s (http: %s, api: %s)",
                content_id,
                response.status_code if response is not None else "no response",
                json_response.get("status"),
            )
            return None

        data: dict[str, Any] = json_response["data"]

        if "password" in data and "passwordStatus" in data and data["passwordStatus"] != "passwordOk":
            log.error("Content %s is password protected, please provide the password", content_id)
            return None

        return data

    def _print_list_files(self) -> None:
        """Display the list of all files for selection.

        :return:
        """
        width: int = max(len(f"[{v}] -> ") for v in self._files_info)

        for k, v in self._files_info.items():
            # Trim the filepath if it's too long
            filepath: str = str(cast("Path", v["path"]) / v["filename"])
            filepath = (
                f"...{filepath[-MAX_FILENAME_CHARACTERS:]}" if len(filepath) > MAX_FILENAME_CHARACTERS else filepath
            )

            text: str = f"{f'[{k}] -> '.ljust(width)}{filepath}"

            _print(f"{text}{NEW_LINE}{'-' * len(text)}{NEW_LINE}")

    def _do_interactive(self, content_dir: Path) -> None:
        """Perform interactive file selection for download.

        :param content_dir: Content root directory.
        :return:
        """
        self._print_list_files()

        # Ensure only valid index strings are stored.
        input_list: set[str] = set(
            input(f"Files to download (Ex: 1 3 7) | or leave empty to download them all{NEW_LINE}:: ").split()
        )
        input_list = set(self._files_info.keys()) if not input_list else input_list & set(self._files_info.keys())

        if not input_list:
            _print(f"Nothing done.{NEW_LINE}")
            self._remove_dir(content_dir)
            return

        keys_to_delete: list[str] = list(set(self._files_info.keys()) - set(input_list))

        for key in keys_to_delete:
            del self._files_info[key]


class Manager:
    """Read the settings and download a link or a list of links."""

    def __init__(self, url_or_file: str, password: str | None = None) -> None:
        """Read the settings and start a Downloader for each link.

        :url_or_file: This may be an existent text file or url.
        :password: Password if the content is protected.
        :return:
        """
        _root_dir: str | None = getenv("GF_DOWNLOAD_DIR")

        # Downloads are I/O bound: defaults to one concurrent download per CPU core, between 2 and 8.
        # shortcut: cores don't measure bandwidth, set GF_MAX_CONCURRENT_DOWNLOADS if GoFile answers 429.
        self._max_workers: int = int(getenv("GF_MAX_CONCURRENT_DOWNLOADS", str(min(8, max(2, cpu_count() or 2)))))
        # Maximum connections per file, defaults to 8 (starts at 2), 1 disables the segmented download
        self._connections_per_file: int = max(1, int(getenv("GF_CONNECTIONS_PER_FILE", "8")))
        # Defaults to 5 retries
        self._number_retries: int = int(getenv("GF_MAX_RETRIES", "5"))
        # Connection and read timeout, defaults to 15 seconds
        self._timeout: float = float(getenv("GF_TIMEOUT", "15"))
        self._user_agent: str | None = getenv("GF_USERAGENT")
        self._interactive: bool = getenv("GF_INTERACTIVE") == "1"
        # The number of bytes it should read into memory
        self._chunk_size: int = int(getenv("GF_CHUNK_SIZE", "2097152"))

        self._password: str | None = password
        self._url_or_file: str = url_or_file

        self._session: Session = Session()
        # Keep enough pooled connections for all the threads (requests defaults to 10)
        self._session.mount(
            "https://",
            HTTPAdapter(pool_maxsize=max(10, MAX_CONCURRENT_LINKS * self._max_workers * self._connections_per_file)),
        )
        self._stop_event: Event = Event()
        self._root_dir: Path = Path(_root_dir) if _root_dir else Path.cwd()
        self._settings: Settings = Settings(
            root_dir=self._root_dir,
            max_workers=self._max_workers,
            number_retries=self._number_retries,
            timeout=self._timeout,
            chunk_size=self._chunk_size,
            connections_per_file=self._connections_per_file,
            stop_event=self._stop_event,
            session=self._session,
        )

        self._session.headers.update(
            {
                "Accept-Encoding": "gzip",
                "User-Agent": self._user_agent or "Mozilla/5.0",
                "Connection": "keep-alive",
                "Accept": "*/*",
                "Origin": "https://gofile.io",
                "Referer": "https://gofile.io/",
            }
        )

    @staticmethod
    def _normalize_http_url(value: str) -> str | None:
        """Normalize value as an url if it's a possible url-like string, otherwise returning None.

        :value: possible url-like string.
        :return: a normalized url or None if it can't be normalized as one.
        """
        value = value.strip()
        parsed: ParseResult = urlparse(value)

        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return value

        if not parsed.scheme and "." in parsed.path:
            candidate: str = f"https://{value}"
            parsed = urlparse(candidate)

            if parsed.netloc:
                return candidate

        return None

    def _parse_url_or_file(self) -> bool:
        """Parse a file or a url for possible links.

        :return: True if every link was fully downloaded.
        """
        source: str = self._url_or_file.strip()
        filepath: Path = Path(source).expanduser()
        url: str | None = self._normalize_http_url(source)

        if not filepath.is_file() and not url:
            die(f"{source} is either a valid url or local url file.")

        if not filepath.is_file() and url:
            return Downloader(self._settings, url, self._password, interactive=self._interactive).run()

        lines: list[str] = filepath.read_text().splitlines()

        # Limited so that the connection pool sized in __init__ is never exceeded.
        ok: bool = True
        futures: dict[Future, str] = {}

        with ThreadPoolExecutor(max_workers=MAX_CONCURRENT_LINKS) as executor:
            for line in lines:
                if self._stop_event.is_set():
                    break

                # Any whitespace separates the url and its password, blank lines and # comments are skipped
                line_parts: list[str] = line.split()
                if not line_parts or line_parts[0].startswith("#"):
                    continue

                source = line_parts[0]
                url = self._normalize_http_url(source)

                if not url:
                    log.error("%s is not a valid url", source)
                    ok = False
                    continue

                # The password written on the line wins over the global one
                password: str | None = line_parts[1] if len(line_parts) > 1 else self._password
                # Never interactive: several links run at the same time
                futures[executor.submit(Downloader(self._settings, url, password).run)] = url

        for future, url in futures.items():
            if future.exception():
                log.error("Couldn't download %s", url, exc_info=future.exception())
            ok = ok and not future.exception() and future.result()

        return ok and not self._stop_event.is_set()

    def run(self) -> bool:
        """Start downloading every link.

        :return: True if everything was downloaded.
        """
        signal(SIGINT, self._handle_sigint)
        log.info(
            "Starting: %s files at once, up to %s connections per file", self._max_workers, self._connections_per_file
        )
        self._set_account_access_token(getenv("GF_TOKEN"))
        return self._parse_url_or_file()

    def _set_account_access_token(self, token: str | None = None) -> None:
        """Get a new access token for the account created or use the token provided for an already existent account.

        :param token: token to be used accross connections if available.
        :return:
        """
        if token:
            self._session.cookies.set("Cookie", f"accountToken={token}")
            self._session.headers.update({"Authorization": f"Bearer {token}"})
            return

        response: dict[Any, Any] = {}
        user_agent: str = str(self._session.headers.get("User-Agent", "Mozilla/5.0"))
        wt: str = generate_website_token(user_agent, "")

        for _ in range(self._number_retries):
            try:
                response = self._session.post(
                    "https://api.gofile.io/accounts",
                    headers={"X-Website-Token": wt, "X-BL": "en-US"},
                    timeout=self._timeout,
                ).json()
            except (RequestException, ValueError) as e:  # noqa: PERF203 - a retry loop, one try per request
                log.debug("Account creation attempt failed: %s", e)
                continue
            else:
                break

        if not response or response.get("status") != "ok":
            die("Account creation failed!")

        self._session.cookies.set("Cookie", f"accountToken={response['data']['token']}")
        self._session.headers.update({"Authorization": f"Bearer {response['data']['token']}"})

    def _stop(self) -> None:
        """Stop all work from continuing.

        :return:
        """
        log.warning("Stopping, please wait...")
        self._stop_event.set()

    def _handle_sigint(self, _: int, __: FrameType | None) -> None:
        """Handle SIGINT (CTRL-C).

        Issues the stop event so that the running tasks can close gracefully,
        ignoring tasks that didn't start yet.

        :param signum:  Signal number received (for this callback usually SIGINT).
        :param frame:   FrameType object representing the current stack frame
                        where the received signal was caught.
        :return:
        """
        if not self._stop_event.is_set():
            self._stop()
            signal(SIGINT, SIG_IGN)


def main() -> None:
    """Download the link or the list of links given on the command line."""
    if len(argv) < 2:  # noqa: PLR2004 - the script name and the url
        die(
            f"Usage:"
            f"{NEW_LINE}"
            f"python gofile-downloader.py https://gofile.io/d/contentid"
            f"{NEW_LINE}"
            f"python gofile-downloader.py https://gofile.io/d/contentid password"
            f"{NEW_LINE}"
            f"GF_PASSWORD=password python gofile-downloader.py https://gofile.io/d/contentid"
        )

    url_or_file, *rest = argv[1:]

    # uv run doesn't read .env by itself
    load_env_file(Path(__file__).with_name(".env"))

    log.addHandler(RichHandler(console=progress.console, show_path=False, log_time_format="%H:%M:%S"))
    log.setLevel(getenv("GF_LOG_LEVEL", "INFO").upper())

    if hasattr(signal_module, "SIGWINCH"):  # no SIGWINCH on Windows
        signal(signal_module.SIGWINCH, redraw_on_resize)

    # GF_PASSWORD keeps the password out of the process list and the shell history
    password: str | None = rest[0] if rest else getenv("GF_PASSWORD")

    try:
        ok: bool = Manager(url_or_file=url_or_file, password=password).run()
    finally:
        progress.stop()

    # Exit code 1 when something was not downloaded, for scripts and cron jobs
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
