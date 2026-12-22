#! /usr/bin/env python3


import os
from os import cpu_count, getcwd, getenv, name
from errno import ENOSPC
from shutil import disk_usage
from sys import argv, exit, stdout, stderr
from typing import Any, Callable, Iterator, NoReturn, TextIO
from types import FrameType
from itertools import count
from requests import Session, Response, Timeout, RequestException
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict
from concurrent.futures import Future, ThreadPoolExecutor, wait
from json import dumps, loads
from threading import Event, Lock
import logging
from rich.logging import RichHandler
from rich.progress import (
    BarColumn, DownloadColumn, Progress, TaskID, TextColumn, TimeRemainingColumn, TransferSpeedColumn
)
from hashlib import md5, sha256
import signal as signal_module
from signal import signal, SIGINT, SIG_IGN
from time import perf_counter, time
from pathlib import Path
from urllib.parse import urlparse, ParseResult
from typing import cast


NEW_LINE: str = "\n" if name != "nt" else "\r\n"

# Files are never split in segments smaller than this (in bytes)
MIN_SEGMENT_SIZE: int = 8 * 1024 ** 2

# Seconds between two throughput measures when adding connections to a file
ADAPT_INTERVAL: float = 3.0

# Links from a text file downloaded at the same time
MAX_CONCURRENT_LINKS: int = 2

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
    """
    redraw_on_resize

    Clears the screen and redraws the bars after a terminal resize, otherwise the old bars wrap
    and stay on screen as garbage lines.

    :return:
    """

    # Before the bars start the screen may hold the interactive file list
    if not progress.live.is_started:
        return

    # shortcut: uses rich private attributes (Live._lock, LiveRender._shape), recheck on a rich major update
    with progress.live._lock:
        progress.live._live_render._shape = None
        progress.console.clear()
        progress.refresh()


_overall_bytes: int = 0
_overall_lock: Lock = Lock()


def add_to_overall(size: int) -> None:
    """
    add_to_overall

    Adds bytes to download to the global bar.

    :param size: number of bytes.
    :return:
    """

    global _overall_bytes

    with _overall_lock:
        _overall_bytes += size
        progress.update(overall, total=_overall_bytes)


def short_name(filename: str, width: int = 32) -> str:
    """
    short_name

    Shortens a file name to fit a bar label.

    :param filename: the file name.
    :param width: maximum number of characters.
    :return: the name, cut in the middle if too long.
    """

    return filename if len(filename) <= width else f"{filename[:width // 2 - 1]}…{filename[-(width // 2):]}"


def load_env_file(path: Path) -> None:
    """
    load_env_file

    Loads KEY=VALUE lines from a .env file, without overriding variables already set,
    so the settings apply with "python3" as well as "uv run".

    :param path: the .env file.
    :return:
    """

    if not path.is_file():
        return

    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        value = value.strip()
        # Only a matching pair of quotes is removed, like dl.sh does
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def _print(msg: str, error: bool = False) -> None:
    """
    _print

    Print a message.

    :param msg: a string to be printed.
    :param error: if the error stream output should be used instead of the standard output.
    :return:
    """

    output: TextIO = stderr if error else stdout
    output.write(msg)
    output.flush()


def die(msg: str) -> NoReturn:
    """
    die

    Display a message of error and exit.

    :param msg: a string to be printed.
    :return:
    """

    _print(f"{msg}{NEW_LINE}", True)
    exit(-1)


def safe_name(remote_name: str) -> str:
    """
    safe_name

    Keeps only the last path component of a name given by the API, so it can't leave its directory.

    :param remote_name: a file or folder name from the API.
    :return: a name usable as a single path component.
    """

    remote_name = remote_name.replace("\\", "/").split("/")[-1].strip()
    if name == "nt":
        remote_name = remote_name.replace(":", "_")
    return "_" if remote_name in ("", ".", "..") else remote_name


def generate_website_token(user_agent: str, account_token: str) -> str:
    """
    generate_website_token

    Generates the dynamic X-Website-Token required by GoFile API.
    """
    time_slot = int(time()) // 14400
    raw = f"{user_agent}::en-US::{account_token}::{time_slot}::12af056dacea0b"
    return sha256(raw.encode()).hexdigest()


class Downloader:
    def __init__(
        self,
        root_dir: Path,
        interactive: bool,
        max_workers: int,
        number_retries,
        timeout: float,
        chunk_size: int,
        stop_event: Event,
        session: Session,
        url: str,
        password: str | None = None,
        connections_per_file: int = 1,
    ) -> None:
        """
        Downloader

        Downloader class to concurrently manage, download and write files to disk.
        This one does the heavy lifting, the actual working of downloading.

        :root_dir: Directory where files will be saved (defaults to current directory).
        :interactive: Whether download will be interactive or not
                      (it's disabled by default while batch downloading from a text file)
        :max_workers: Maximum number of concurrent workers (tasks).
        :number_retries: The maximum number of connections retries for POST and GET requests.
        :timeout: Maximum number of time to wait until give up on trying to establish a connection.
        :chunk_size: Maximum chunk byte size.
        :stop_event: An Event object to handle the request to stop the program and exit gracefully.
        :session: Session object to handle headers, cookies and allowing reuse of resources and TCP connections.
        :url: The content url to download.
        :password: The content password if it's protected.
        :connections_per_file: Maximum number of simultaneous connections used to download a single file.
        """

        # Dictionary to hold information about file and its directories structure
        # {"index": {"path": "", "filename": "", "link": ""}}
        # where the largest index is the top most file
        self._files_info: dict[str, dict[str, Any]] = {}

        self._max_workers: int = max_workers
        self._number_retries: int = number_retries
        self._timeout: float = timeout
        self._interactive: bool = interactive
        self._chunk_size: int = chunk_size
        self._password: str | None = password
        self._session: Session = session
        self._stop_event: Event = stop_event
        self._root_dir: Path = root_dir
        self._url: str = url
        self._connections_per_file: int = connections_per_file
        # False as soon as something could not be downloaded
        self._ok: bool = True


    def run(self) -> bool:
        """
        run

        Requests to start downloading files.

        :return: True if every file was downloaded.
        """

        # Ignores a trailing slash, a query string and a fragment
        parts: list[str] = urlparse(self._url).path.rstrip("/").split("/")

        if len(parts) < 2 or parts[-2] != "d":
            log.error(f"The url probably doesn't have an id in it: {self._url}")
            return False

        content_id: str = parts[-1]

        # The id becomes a directory name
        if not content_id.isalnum():
            log.error(f"{self._url} doesn't seem a valid url")
            return False

        _password: str | None = sha256(self._password.encode()).hexdigest() if self._password else None
        content_dir: Path = self._root_dir / content_id

        # creates the content directory. all files must go within the root-directory/<content-id>
        # and never in the root-directory/.
        self._create_dirs(content_dir)

        self._build_content_tree_structure(content_dir, content_id, _password)

        # removes the root content directory if there's no file or subdirectory
        if content_dir.exists() and not any(content_dir.iterdir()) and not self._files_info:
            log.warning(f"Empty directory for url: {self._url}, nothing done")
            self._remove_dir(content_dir)
            return self._ok

        if self._interactive:
            self._do_interactive(content_dir)

        self._threaded_downloads()
        return self._ok


    def _get_response(self, **kwargs: Any) -> Response | None:
        """
        _get_response

        Auxiliary function for the requests.session.get.

        :param kwargs: arguments for the requests.session.get function.
        :return: requests.Response or None on requests.Timeout.
        """

        for attempt in range(1, self._number_retries + 1):
            try:
                return self._session.get(timeout=self._timeout, **kwargs)
            except Timeout:
                log.debug(f"Timeout ({attempt}/{self._number_retries}) on {kwargs.get('url')}")


    def _threaded_downloads(self) -> None:
        """
        _threaded_downloads

        Parallelize the downloads.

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
                log.error(f"Couldn't download {item['filename']}", exc_info=future.exception())

        missing: int = sum(1 for i in self._files_info.values() if not (i["path"] / i["filename"]).is_file())
        self._ok = self._ok and not missing
        log.info(f"{self._url}: {len(self._files_info) - missing} of {len(self._files_info)} files downloaded")


    @staticmethod
    def _create_dirs(dirname: Path) -> None:
        """
        _create_dirs

        Creates a directory and its subdirectories recursively if they don't exist.

        :param dirname: name of the directory to be created.
        :return:
        """

        dirname.mkdir(parents=True, exist_ok=True)


    @staticmethod
    def _remove_dir(dirname: Path) -> None:
        """
        _remove_dir

        Removes a directory if it's empty ignoring any throw.

        :param dirname: name of the directory to be created.
        :return:
        """

        try:
            dirname.rmdir()
        except OSError:
            pass


    def _download_content(self, file_info: dict[str, Any]) -> None:
        """
        _download_content

        Requests the contents of the file and writes it.

        :param file_info: a dictionary with information about a file to be downloaded.
        :return:
        """

        filepath: Path = cast(Path, file_info["path"]) / file_info["filename"]

        if self._should_skip_download(filepath, file_info.get("size")):
            progress.advance(overall, file_info.get("size") or 0)
            return

        tmp_file: Path = filepath.with_name(filepath.name + ".part")
        mpart_file: Path = filepath.with_name(filepath.name + ".mpart")
        url: str = cast(str, file_info["link"])
        headers: dict[str, str] = {}

        # shortcut: files downloading at the same time each see the same free space, the segmented
        # download reserves its space with fallocate, the single connection one can still fill the disk.
        size: int | None = file_info.get("size")
        # A ".mpart" already holds the space of the whole file
        part: int = sum(p.stat().st_size for p in (tmp_file, mpart_file) if p.is_file())
        if size and disk_usage(filepath.parent).free < size - part:
            log.error(f"Not enough disk space for {filepath.name} ({size} bytes)")
            return

        # A ".part" file comes from a single connection download, let it resume that way,
        # and a started segmented download resumes as one even with GF_CONNECTIONS_PER_FILE=1.
        started: bool = mpart_file.with_name(mpart_file.name + ".json").is_file()
        if (self._connections_per_file > 1 or started) and not tmp_file.is_file():
            try:
                if self._segmented_download(file_info):
                    return
            except OSError as e:
                log.error(f"Couldn't download {filepath.name}: {e}")
                return

        for attempt in range(1, self._number_retries + 1):
            try:
                part_size: int = 0

                if tmp_file.is_file():
                    part_size = tmp_file.stat().st_size
                    headers = {"Range": f"bytes={part_size}-"}

                has_size: str | None = self._perform_download(
                    file_info,
                    url,
                    tmp_file,
                    headers,
                    part_size
                )
            except RequestException as e:
                # A drop in the middle of the transfer raises ConnectionError, not Timeout
                log.debug(f"Attempt {attempt}/{self._number_retries} failed for {filepath.name}: {e}")
                if self._stop_event.wait(min(2 ** attempt, 15)):
                    return
                continue

            if not has_size or self._stop_event.is_set():
                return
            # The server may close the connection early without an error: resume from where it stopped
            if tmp_file.stat().st_size < int(has_size) and attempt < self._number_retries:
                log.debug(f"{filepath.name}: stream ended early, resuming ({attempt}/{self._number_retries})")
                continue
            self._finalize_download(file_info, tmp_file, has_size)
            return


    @staticmethod
    def _start_overall(file_info: dict[str, Any], size: int, done: int) -> None:
        """
        _start_overall

        Counts a file in the global bar once its size is known, with the bytes already on disk.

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


    def _probe_size(self, url: str) -> int | None:
        """
        _probe_size

        Asks for a single byte to find out the file size and if the server supports ranges.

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
                    if response.status_code not in (429, 503):
                        total: str = response.headers.get("Content-Range", "").split("/")[-1]
                        return int(total) if response.status_code == 206 and total.isdigit() else None
                    log.debug(f"Probe got {response.status_code} for {url}, backing off")
            except RequestException as e:
                log.debug(f"Probe failed for {url}: {e}")

            if self._stop_event.wait(min(2 ** attempt, 15)):
                return None

        return None


    def _segmented_download(self, file_info: dict[str, Any]) -> bool:
        """
        _segmented_download

        Downloads a single file through several connections, each one fetching its own byte range.
        The progress is kept in a ".mpart.json" file so an interrupted download can be resumed.

        :param file_info: a dictionary with information about the file to be downloaded.
        :return: False if the file isn't suitable and must be downloaded with a single connection.
        """

        filepath: Path = cast(Path, file_info["path"]) / file_info["filename"]
        url: str = cast(str, file_info["link"])
        data_file: Path = filepath.with_name(filepath.name + ".mpart")
        state_file: Path = filepath.with_name(filepath.name + ".mpart.json")
        tmp_state: Path = filepath.with_name(filepath.name + ".mpart.json.tmp")

        if self._stop_event.is_set():
            return True

        total: int | None = self._probe_size(url)

        if total is None or total < MIN_SEGMENT_SIZE * 2:
            log.debug(f"{filepath.name}: no range support or too small, single connection")
            return False

        # Each segment is [next byte to download, end (exclusive)]
        segments: list[list[int]] = []

        try:
            state: dict[str, Any] = loads(state_file.read_text())
            if state["total"] == total and data_file.stat().st_size == total:
                segments = state["segments"]
                log.info(f"Resuming {filepath.name}")
        except (OSError, ValueError, KeyError, TypeError):
            pass

        # Starts with 2 connections, run_pass adds more while the throughput increases
        start: int = min(2, self._connections_per_file)

        if not segments:
            n: int = max(1, min(start, total // MIN_SEGMENT_SIZE))
            segments = [[total * i // n, total * (i + 1) // n] for i in range(n)]
            state_file.unlink(missing_ok=True)
            with open(data_file, "wb") as f:
                try:
                    # Really reserves the space: a full disk fails now and the file is less fragmented
                    os.posix_fallocate(f.fileno(), 0, total)
                except AttributeError:
                    # Windows and macOS: sparse file
                    f.truncate(total)
                except OSError as e:
                    if e.errno == ENOSPC:
                        f.close()
                        data_file.unlink(missing_ok=True)
                        raise
                    f.truncate(total)

        log.debug(f"{filepath.name}: {total} bytes in {len(segments)} segments")

        lock: Lock = Lock()
        start_time: float = perf_counter()
        start_left: int = sum(end - pos for pos, end in segments)
        last_save: float = start_time
        # id(segment) -> (bar, first byte of the segment when its bar was created)
        bars: dict[int, tuple[TaskID, int]] = {}
        labels: Iterator[int] = count(1)
        self._start_overall(file_info, total, total - start_left)
        # Kept open to flush the data written by all the connections
        data_fd: int = os.open(data_file, os.O_RDWR | getattr(os, "O_BINARY", 0))

        def save_state() -> None:
            with lock:
                snapshot: str = dumps({"total": total, "segments": segments})
            # The bytes counted in the snapshot must be on disk before the state says they are
            os.fsync(data_fd)
            # Written aside then renamed, so a crash never leaves a truncated state
            tmp_state.write_text(snapshot)
            tmp_state.replace(state_file)

        def on_chunk(segment: list[int], size: int) -> None:
            nonlocal last_save

            with lock:
                before: int = segment[0]
                # A split may have moved the end below the bytes just written, they are the same bytes
                segment[0] = min(segment[0] + size, segment[1])
                bar, first = bars[id(segment)]
                progress.update(bar, completed=segment[0] - first)
                progress.advance(overall, segment[0] - before)
                now: float = perf_counter()
                save: bool = now - last_save > 2
                if save:
                    last_save = now

            if save:
                save_state()

        def split_largest(running: list[list[int]]) -> list[int] | None:
            # Gives the second half of the largest running segment to a new connection
            with lock:
                candidates: list[list[int]] = [s for s in running if s[1] - s[0] >= MIN_SEGMENT_SIZE * 2]
                if not candidates:
                    return None
                segment: list[int] = max(candidates, key=lambda s: s[1] - s[0])
                new: list[int] = [(segment[0] + segment[1]) // 2, segment[1]]
                segment[1] = new[0]
                segments.append(new)
                bar, first = bars[id(segment)]
                progress.update(bar, total=segment[1] - first)
                return new

        def run_pass(target: int, adaptive: bool) -> None:
            running: dict[Future, list[int]] = {}
            failed: list[list[int]] = []
            throttled: Event = Event()
            best_rate: float = 0.0
            last_time: float = perf_counter()
            last_left: int = start_left

            with ThreadPoolExecutor(max_workers=self._connections_per_file) as executor:
                while not self._stop_event.is_set():
                    # Keep `target` connections busy: waiting segments first, then split the largest one
                    while len(running) < target:
                        busy: list[list[int]] = list(running.values()) + failed
                        segment: list[int] | None = next(
                            (s for s in segments if s[0] < s[1] and all(s is not b for b in busy)), None
                        ) or split_largest(list(running.values()))
                        if segment is None:
                            break
                        with lock:
                            bars[id(segment)] = (progress.add_task(
                                f"  {short_name(filepath.name)} [{next(labels)}]", total=segment[1] - segment[0]
                            ), segment[0])
                        running[executor.submit(
                            self._download_segment, url, data_file, segment, total, on_chunk, throttled
                        )] = segment

                    if not running:
                        break

                    done, _ = wait(running, timeout=ADAPT_INTERVAL)
                    for future in done:
                        segment = running.pop(future)
                        with lock:
                            progress.remove_task(bars.pop(id(segment))[0])
                        if segment[0] < segment[1]:
                            failed.append(segment)

                    now: float = perf_counter()
                    if not adaptive or now - last_time < ADAPT_INTERVAL:
                        continue

                    with lock:
                        left: int = sum(end - pos for pos, end in segments)
                    rate: float = (last_left - left) / (now - last_time)
                    last_time, last_left = now, left

                    if throttled.is_set():
                        adaptive, target = False, max(1, target - 1)
                        log.info(f"{filepath.name}: server throttling, staying at {target} connections")
                    elif rate > best_rate * 1.1 and target < self._connections_per_file:
                        best_rate, target = rate, target + 1
                        log.debug(f"{filepath.name}: {round(rate / 1024 ** 2, 1)}MB/s, trying {target} connections")
                    else:
                        adaptive = False
                        log.debug(f"{filepath.name}: {target} connections ({round(rate / 1024 ** 2, 1)}MB/s)")

        try:
            # If the server refused some of the connections, finish what is left one at a time.
            for target, adaptive in ((start, self._connections_per_file > start), (1, False)):
                if self._stop_event.is_set() or not any(pos < end for pos, end in segments):
                    break

                try:
                    run_pass(target, adaptive)
                finally:
                    save_state()
        finally:
            os.close(data_fd)
            # Bars of the connections still running when stopped
            for bar, _ in bars.values():
                progress.remove_task(bar)

        if any(pos < end for pos, end in segments):
            if not self._stop_event.is_set():
                log.warning(f"{filepath.name} is incomplete, run the script again to resume it")
            return True

        if not self._verify_md5(file_info, data_file):
            state_file.unlink(missing_ok=True)
            return True

        data_file.replace(filepath)
        state_file.unlink(missing_ok=True)
        log.info(f"Done: {filepath.name} ({total} bytes, {round(total / (perf_counter() - start_time) / 1024 ** 2, 1)}MB/s)")
        return True


    def _download_segment(
        self,
        url: str,
        data_file: Path,
        segment: list[int],
        total: int,
        on_chunk: Callable[[list[int], int], None],
        throttled: Event
    ) -> None:
        """
        _download_segment

        Downloads one byte range, retrying from the last written byte on failure.

        :param url: the file download URL.
        :param data_file: preallocated file shared by all the segments.
        :param segment: [next byte to download, end (exclusive)], updated through on_chunk.
        :param total: expected size of the whole file.
        :param on_chunk: called after each write with the segment and the number of bytes written.
        :param throttled: set when the server answers 429 or 503.
        :return:
        """

        failures: int = 0

        with open(data_file, "r+b", buffering=0) as f:
            while segment[0] < segment[1] and failures < self._number_retries:
                before: int = segment[0]
                # Read once: a split can lower segment[1] while the request runs
                byte_range: str = f"{segment[0]}-{segment[1] - 1}"

                try:
                    with self._session.get(
                        url,
                        headers={"Range": f"bytes={byte_range}", "Accept-Encoding": "identity"},
                        stream=True,
                        timeout=self._timeout
                    ) as response:
                        expected: str = f"bytes {byte_range}/{total}"

                        if response.status_code == 206 and response.headers.get("Content-Range") == expected:
                            f.seek(segment[0])
                            for chunk in response.iter_content(chunk_size=self._chunk_size):
                                if self._stop_event.is_set():
                                    return
                                f.write(chunk)
                                on_chunk(segment, len(chunk))
                                if segment[0] >= segment[1]:
                                    break
                        else:
                            if response.status_code in (429, 503):
                                throttled.set()
                            log.debug(f"Segment {segment[0]}-{segment[1]} got status {response.status_code}")
                except RequestException as e:
                    log.debug(f"Segment {segment[0]}-{segment[1]} failed: {e}")

                # Only consecutive attempts without any progress count as failures
                failures = 0 if segment[0] > before else failures + 1

                if segment[0] < segment[1] and self._stop_event.wait(min(2 ** failures, 15)):
                    return


    @staticmethod
    def _should_skip_download(filepath: Path, size: int | None) -> bool:
        """
        _should_skip_download

        Checks if a file already exists with the size given by the API (or a non-zero size if unknown).

        :param filepath: filepath.
        :param size: expected size from the API, if any.
        :return: True if download should be skipped, False otherwise.
        """

        if not filepath.exists() or filepath.stat().st_size == 0:
            return False

        if size and filepath.stat().st_size != size:
            log.warning(f"{filepath} has {filepath.stat().st_size} bytes instead of {size}, downloading it again")
            return False

        log.info(f"{filepath} already exist, skipping")
        return True


    def _verify_md5(self, file_info: dict[str, Any], downloaded: Path) -> bool:
        """
        _verify_md5

        Compares a downloaded file with the md5 given by the API, removing it when they differ.

        :param file_info: a dictionary containing file details.
        :param downloaded: the downloaded (temporary) file.
        :return: False if the file is corrupted.
        """

        expected: str | None = file_info.get("md5")

        if not expected:
            log.debug(f"{file_info['filename']}: no md5 from the API, not verified")
            return True

        digest = md5(usedforsecurity=False)
        with open(downloaded, "rb") as f:
            while chunk := f.read(8 * 1024 ** 2):
                digest.update(chunk)

        if digest.hexdigest() == expected.lower():
            log.debug(f"{file_info['filename']}: md5 verified")
            return True

        log.error(f"{file_info['filename']} is corrupted (md5 mismatch), removed, run the script again")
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
        """
        _perform_download

        Executes the HTTP GET request, processes file chunks, and tracks progress.

        :param file_info: a dictionary containing file details.
        :param url: the file download URL.
        :param tmp_file: temporary file path for partial downloads.
        :param headers: request headers.
        :param part_size: the current partial file size.
        :return: the total file size (if available).
        """

        if self._stop_event.is_set():
            return

        response: Response | None = self._get_response(url=url, headers=headers, stream=True)

        if not response:
            log.error(f"Couldn't download the file, failed to get a response from {url}")
            return None

        with response:
            status_code: int = response.status_code

            if not self._is_valid_response(response.status_code, part_size):
                log.error(f"Couldn't download the file from {url} (status code: {status_code})")
                return None

            has_size: str | None = self._extract_file_size(response.headers, part_size)

            if not has_size:
                log.error(f"Couldn't find the file size from {url} (status code: {status_code})")
                return None

            self._start_overall(file_info, int(has_size), part_size)
            self._write_chunks(
                response.iter_content(chunk_size=self._chunk_size),
                tmp_file,
                part_size,
                float(has_size),
                cast(str, file_info["filename"])
            )

            return has_size


    @staticmethod
    def _is_valid_response(status_code: int, part_size: int) -> bool:
        """
        _is_valid_response

        Validates HTTP status code based on partial download state.

        :param status_code: the HTTP status code.
        :param part_size: the current partial file size.
        :return: True if status code is acceptable, False otherwise.
        """

        if status_code in (403, 404, 405, 500):
            return False
        if part_size == 0:
            return status_code in (200, 206)
        if part_size > 0:
            return status_code == 206
        return False


    @staticmethod
    def _extract_file_size(headers: CaseInsensitiveDict[str], part_size: int) -> str | None:
        """
        _extract_file_size

        Retrieves the file size from HTTP headers.

        :param headers: the HTTP response headers.
        :param part_size: the current partial file size.
        :return: the total file size as a string, or None if unavailable.
        """

        content_length: str | None = headers.get("Content-Length")
        content_range: str | None = headers.get("Content-Range")
        has_size: str | None = (
            content_length if part_size == 0
            else content_range.split("/")[-1] if content_range
            else None
        )

        return has_size


    def _write_chunks(
        self,
        chunks: Iterator[Any],
        tmp_file: Path,
        part_size: int,
        total_size: float,
        filename: str
    ) -> None:
        """
        _write_chunks

        Iterates over download chunks and writes them to disk, updating progress.

        :param chunks: a generator of byte chunks.
        :param tmp_file: temporary file path.
        :param part_size: number of bytes already downloaded.
        :param total_size: total file size in bytes.
        :param filename: the file's name.
        :return:
        """

        bar: TaskID = progress.add_task(f"  {short_name(filename)}", total=total_size, completed=part_size)

        try:
            with open(tmp_file, "ab") as f:
                for chunk in chunks:
                    if self._stop_event.is_set():
                        return

                    f.write(chunk)
                    progress.advance(bar, len(chunk))
                    progress.advance(overall, len(chunk))
        finally:
            progress.remove_task(bar)


    def _finalize_download(self, file_info: dict[str, Any], tmp_file: Path, has_size: str) -> None:
        """
        _finalize_download

        Verifies the final file size and moves the temporary file to its destination.

        :param file_info: a dictionary containing file details.
        :param tmp_file: temporary file path.
        :param has_size: expected file size.
        :return:
        """

        if tmp_file.stat().st_size == int(has_size):
            if self._verify_md5(file_info, tmp_file):
                log.info(f"Done: {file_info['filename']} ({has_size} bytes)")
                tmp_file.replace(cast(Path, file_info["path"]) / file_info["filename"])
        else:
            log.warning(
                f"{file_info['filename']} is incomplete ({tmp_file.stat().st_size} of {has_size} bytes), "
                f"run the script again to resume it"
            )


    def _register_file(self, file_index: count, filepath: Path, remote: dict[str, Any]) -> None:
        """
        _register_file

        Registers file information into the internal files info dictionary
        (with sequential index, path, filename and download url).

        :param file_index: an itertools.count object used to sequentially index discovered files.
                           Acts as a mutable counter local to the parsing thread context.
                           Should not be modified outside this function.
        :param filepath: absolute or relative path to the file on the local filesystem.
        :param remote: the file as described by the API (link, size and md5).
        :return:
        """

        # Last guard against names escaping the download directory
        if not filepath.resolve().is_relative_to(self._root_dir.resolve()):
            log.error(f"Refusing {filepath}: outside of {self._root_dir}")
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
        is_dir: bool = False,
    ) -> Path:
        """
        _resolve_naming_collision

        Ensures unique file or directory paths by checking and updating a naming collision
        tracker. If a collision is detected, appends a numeric suffix to the name to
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
        file_index: count = count(start=0, step=1)
    ) -> None:
        """
        _build_content_tree_structure

        Recursively traverses a remote content structure and builds a corresponding
        local directory tree (handling naming collisions), while registering files url.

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

        url: str = f"https://api.gofile.io/contents/{content_id}?cache=true&sortField=createTime&sortDirection=1"

        # "is None": an empty dict passed by the caller must stay shared with it
        if pathing_count is None:
            pathing_count = {}

        if password:
            url = f"{url}&password={password}"

        user_agent: str = str(self._session.headers.get("User-Agent", "Mozilla/5.0"))
        auth_header: str = str(self._session.headers.get("Authorization", ""))
        account_token: str = auth_header.replace("Bearer ", "") if auth_header else ""
        wt: str = generate_website_token(user_agent, account_token)

        response: Response | None = self._get_response(
            url=url,
            headers={
                "X-Website-Token": wt,
                "X-BL": "en-US"
            }
        )
        try:
            json_response: dict[str, Any] = {} if not response else response.json()
        except ValueError:
            # An HTML page, from a proxy or an anti-bot check
            json_response = {}

        if not json_response or json_response["status"] != "ok":
            # Not the url: it carries the password hash
            log.error(
                f"Failed to fetch content {content_id} "
                f"(http: {response.status_code if response is not None else 'no response'}, "
                f"api: {json_response.get('status')})"
            )
            self._ok = False
            return

        data: dict[str, Any] = json_response["data"]

        if "password" in data and "passwordStatus" in data and data["passwordStatus"] != "passwordOk":
            log.error(f"Content {content_id} is password protected, please provide the password")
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


    def _print_list_files(self) -> None:
        """
        _print_list_files

        Helper function to display a list of all files for selection.

        :return:
        """

        MAX_FILENAME_CHARACTERS: int = 100
        width: int = max(len(f"[{v}] -> ") for v in self._files_info.keys())

        for (k, v) in self._files_info.items():
            # Trim the filepath if it's too long
            filepath: str = str(cast(Path, v["path"]) / v["filename"])
            filepath = f"...{filepath[-MAX_FILENAME_CHARACTERS:]}" \
                if len(filepath) > MAX_FILENAME_CHARACTERS \
                else filepath

            text: str =  f"{f'[{k}] -> '.ljust(width)}{filepath}"

            _print(f"{text}{NEW_LINE}"
                   f"{'-' * len(text)}"
                   f"{NEW_LINE}"
            )


    def _do_interactive(self, content_dir: Path) -> None:
        """
        _do_interactive

        Performs interactive file selection for download.

        :param content_dir: Content root directory.
        :return:
        """

        self._print_list_files()

        # Ensure only valid index strings are stored.
        input_list: set[str] = set(input(
            f"Files to download (Ex: 1 3 7) | or leave empty to download them all"
            f"{NEW_LINE}"
            f":: "
        ).split())
        input_list = set(self._files_info.keys()) if not input_list \
                     else input_list & set(self._files_info.keys())

        if not input_list:
            _print(f"Nothing done.{NEW_LINE}")
            self._remove_dir(content_dir)
            return

        keys_to_delete: list[str] = list(set(self._files_info.keys()) - set(input_list))

        for key in keys_to_delete:
            del self._files_info[key]



class Manager:
    def __init__(self, url_or_file: str, password: str | None = None) -> None:
        """
        Manager

        Manager class to handle individual download tasks.

        :url_or_file: This may be an existent text file or url.
        :password: Password if the content is protected.
        :return:
        """

        _root_dir: str | None = getenv("GF_DOWNLOAD_DIR")

        # Downloads are I/O bound: defaults to one concurrent download per CPU core, between 2 and 8.
        # shortcut: cores don't measure bandwidth, set GF_MAX_CONCURRENT_DOWNLOADS if GoFile answers 429.
        self._max_workers: int = int(getenv("GF_MAX_CONCURRENT_DOWNLOADS", min(8, max(2, cpu_count() or 2))))
        # Maximum connections per file, defaults to 8 (starts at 2), 1 disables the segmented download
        self._connections_per_file: int = max(1, int(getenv("GF_CONNECTIONS_PER_FILE", 8)))
        # Defaults to 5 retries
        self._number_retries: int = int(getenv("GF_MAX_RETRIES", 5))
        # Connection and read timeout, defaults to 15 seconds
        self._timeout: float = float(getenv("GF_TIMEOUT", 15.0))
        self._user_agent: str | None = getenv("GF_USERAGENT")
        self._interactive: bool = getenv("GF_INTERACTIVE") == "1"
        # The number of bytes it should read into memory
        self._chunk_size: int = int(getenv("GF_CHUNK_SIZE", 2097152))

        self._password: str | None = password
        self._url_or_file: str = url_or_file

        self._session: Session = Session()
        # Keep enough pooled connections for all the threads (requests defaults to 10)
        self._session.mount("https://", HTTPAdapter(
            pool_maxsize=max(10, MAX_CONCURRENT_LINKS * self._max_workers * self._connections_per_file)
        ))
        self._stop_event: Event = Event()
        self._root_dir: Path = Path(_root_dir) if _root_dir else Path(getcwd())

        self._session.headers.update({
            "Accept-Encoding": "gzip",
            "User-Agent": self._user_agent if self._user_agent else "Mozilla/5.0",
            "Connection": "keep-alive",
            "Accept": "*/*",
            "Origin": "https://gofile.io",
            "Referer": "https://gofile.io/",
        })


    @staticmethod
    def _normalize_http_url(value: str) -> str | None:
        """
        _normalize_http_url

        Normalize value as an url if it's a possible url-like string, otherwise returning None.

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
        """
        _parse_url_or_file

        Parses a file or a url for possible links.

        :return: True if every link was fully downloaded.
        """

        source: str = self._url_or_file.strip()
        filepath: Path = Path(source).expanduser()
        url: str | None = self._normalize_http_url(source)

        if not filepath.is_file() and not url:
            die(f"{source} is either a valid url or local url file.")

        if not filepath.is_file() and url:
            downloader: Downloader = Downloader(
                self._root_dir,
                self._interactive,
                self._max_workers,
                self._number_retries,
                self._timeout,
                self._chunk_size,
                self._stop_event,
                self._session,
                url,
                self._password,
                self._connections_per_file
            )

            return downloader.run()

        with open(filepath, "r") as f:
            lines: list[str] = f.readlines()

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
                    log.error(f"{source} is not a valid url")
                    ok = False
                    continue

                # The password written on the line wins over the global one
                password: str | None = line_parts[1] if len(line_parts) > 1 else self._password
                downloader: Downloader = Downloader(
                    self._root_dir,
                    False, # Disable interactive download when downloading a batch from text file.
                    self._max_workers,
                    self._number_retries,
                    self._timeout,
                    self._chunk_size,
                    self._stop_event,
                    self._session,
                    url,
                    password,
                    self._connections_per_file
                )

                futures[executor.submit(downloader.run)] = url

        for future, url in futures.items():
            if future.exception():
                log.error(f"Couldn't download {url}", exc_info=future.exception())
            ok = ok and not future.exception() and future.result()

        return ok and not self._stop_event.is_set()


    def run(self) -> bool:
        """
        run

        This method starts the download process after the creation of the Downloader object.

        :return: True if everything was downloaded.
        """

        signal(SIGINT, self._handle_sigint)
        log.info(
            f"Starting: {self._max_workers} files at once, "
            f"up to {self._connections_per_file} connections per file"
        )
        self._set_account_access_token(getenv("GF_TOKEN"))
        return self._parse_url_or_file()


    def _set_account_access_token(self, token: str | None = None) -> None:
        """
        _set_account_access_token

        Get a new access token for the account created or use the token provided for an already existent account.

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
                    headers={
                        "X-Website-Token": wt,
                        "X-BL": "en-US"
                    },
                    timeout=self._timeout
                ).json()
            except (RequestException, ValueError) as e:
                log.debug(f"Account creation attempt failed: {e}")
                continue
            else:
                break

        if not response or response.get("status") != "ok":
            die("Account creation failed!")

        self._session.cookies.set("Cookie", f"accountToken={response['data']['token']}")
        self._session.headers.update({"Authorization": f"Bearer {response['data']['token']}"})


    def _stop(self) -> None:
        """
        _stop

        Stops all work from continuing.

        :return:
        """

        log.warning("Stopping, please wait...")
        self._stop_event.set()


    def _handle_sigint(self, _: int, __: FrameType | None) -> None:
        """
        _handle_sigint

        Signal handler triggered when a SIGINT (when pressing CTRL-C) is received.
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


if __name__ == "__main__":
    url_or_file: str | None = None
    password: str | None = None
    argc: int = len(argv)

    if argc > 1:
        url_or_file = argv[1]

        # uv run doesn't read .env by itself
        load_env_file(Path(__file__).with_name(".env"))

        log.addHandler(RichHandler(console=progress.console, show_path=False, log_time_format="%H:%M:%S"))
        log.setLevel(getenv("GF_LOG_LEVEL", "INFO").upper())

        if hasattr(signal_module, "SIGWINCH"):  # no SIGWINCH on Windows
            signal(signal_module.SIGWINCH, redraw_on_resize)

        # GF_PASSWORD keeps the password out of the process list and the shell history
        password = argv[2] if argc > 2 else getenv("GF_PASSWORD")

        manager: Manager = Manager(url_or_file=url_or_file, password=password)

        try:
            ok: bool = manager.run()
        finally:
            progress.stop()

        # Exit code 1 when something was not downloaded, for scripts and cron jobs
        exit(0 if ok else 1)
    else:
        die(f"Usage:"
            f"{NEW_LINE}"
            f"python gofile-downloader.py https://gofile.io/d/contentid"
            f"{NEW_LINE}"
            f"python gofile-downloader.py https://gofile.io/d/contentid password"
            f"{NEW_LINE}"
            f"GF_PASSWORD=password python gofile-downloader.py https://gofile.io/d/contentid"
        )

