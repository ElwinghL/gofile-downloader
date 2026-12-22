#! /usr/bin/env python3
# /// script
# requires-python = ">=3.14"
# dependencies = ["faster-whisper>=1.2", "rich>=15.0.0", "av<17"]
# # av 17 dropped the metadata_errors argument faster-whisper 1.2 passes to av.open
# ///
"""Write a .srt next to each video, in the spoken language, with Whisper running on the CPU.

VLC loads a .srt with the same name as the video on its own.
A .srt is made again only when it is missing, incomplete, or made by a lighter model:
each .srt made here has a hidden ".<video>.srt.json" beside it with its model and whether it is complete.
Run it: ./subs.sh [folder or video ...] (defaults to the downloads folder)
"""

import argparse
import logging
import os
from json import dumps, loads
from pathlib import Path
from typing import TYPE_CHECKING, Any

import av
from faster_whisper import WhisperModel
from rich.highlighter import NullHighlighter
from rich.logging import RichHandler
from rich.progress import BarColumn, Progress, TaskID, TextColumn, TimeElapsedColumn, TimeRemainingColumn

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mkv", ".mp4", ".avi", ".mov", ".webm", ".m4v", ".wmv", ".flv", ".ts"})

# Heavier is more accurate; an English only model (".en") weighs as much as its multilingual one
MODEL_WEIGHT: dict[str, int] = {
    "tiny": 0,
    "base": 1,
    "small": 2,
    "medium": 3,
    "distil-large-v3": 4,
    "large-v3-turbo": 4,
    "turbo": 4,
    "large-v1": 5,
    "large-v2": 6,
    "large-v3": 7,
    "large": 7,
}

# Whisper can stretch a line over the silence after it: a line stays at most this long on screen
READING_SPEED: float = 12.0  # characters per second
MIN_DURATION: float = 1.5  # seconds

log: logging.Logger = logging.getLogger("subtitles")


def find_videos(paths: Iterable[Path]) -> Iterator[Path]:
    """Yield the videos given or found in the folders given, sorted.

    :param paths: videos and folders.
    :return: the videos.
    """
    for path in paths:
        if path.is_dir():
            yield from sorted(p for p in path.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS)
        elif path.suffix.lower() in VIDEO_EXTENSIONS:
            yield path
        else:
            log.warning("%s is not a video or a folder, skipped", path)


def state_file(video: Path) -> Path:
    """Return the hidden file that tells how the .srt of a video was made."""
    return video.with_name(f".{video.stem}.srt.json")


def weight(model: str) -> int | None:
    """Return how heavy a model is, None if unknown."""
    return MODEL_WEIGHT.get(model.removesuffix(".en"))


def needs_srt(video: Path, model: str) -> str | None:
    """Tell why the .srt of a video must be made, None if the existing one is good enough.

    :param video: the video.
    :param model: the model of this run.
    :return: the reason, or None.
    """
    if not video.with_suffix(".srt").exists():
        return "no subtitles"

    try:
        state: dict[str, Any] = loads(state_file(video).read_text())
    except OSError, ValueError:
        # Not made by this script (VLSub, a release...): kept
        return None

    if not state.get("complete"):
        return "incomplete subtitles"

    old, new = weight(str(state.get("model"))), weight(model)
    if old is not None and new is not None and new > old:
        return f"subtitles made by {state['model']}"
    return None


def duration(video: Path) -> float:
    """Return the length of a video in seconds, 0 if unknown."""
    try:
        with av.open(str(video)) as container:
            return (container.duration or 0) / av.time_base
    except OSError, av.FFmpegError:
        return 0.0


def srt_time(seconds: float) -> str:
    """Format seconds as an SRT timestamp.

    :param seconds: time from the start of the video.
    :return: HH:MM:SS,mmm
    """
    ms: int = round(seconds * 1000)
    hours, ms = divmod(ms, 3_600_000)
    minutes, ms = divmod(ms, 60_000)
    secs, ms = divmod(ms, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02},{ms:03}"


def srt_block(index: int, start: float, end: float, text: str) -> str:
    """Format one subtitle, no longer on screen than needed to read it.

    :param index: number of the subtitle, from 1.
    :param start: start time in seconds.
    :param end: end time in seconds.
    :param text: the text.
    :return: the SRT block, ending with a blank line.
    """
    text = text.strip()
    end = min(end, start + max(MIN_DURATION, len(text) / READING_SPEED))
    return f"{index}\n{srt_time(start)} --> {srt_time(end)}\n{text}\n\n"


class Bars:
    """A bar for all the videos and one for the video being transcribed."""

    def __init__(self, progress: Progress, total: float) -> None:
        """Add the global bar.

        :param progress: the rich display.
        :param total: seconds of video to transcribe.
        :return:
        """
        self._progress: Progress = progress
        self._total: TaskID = progress.add_task("Total", total=total or None)
        self._video: TaskID | None = None
        self._length: float = 0.0
        self._done: float = 0.0

    def start(self, name: str, seconds: float) -> None:
        """Add the bar of a video."""
        self._video = self._progress.add_task(f"  {name}", total=seconds)
        self._length, self._done = seconds, 0.0

    def advance(self, position: float) -> None:
        """Move both bars to a position in the current video, in seconds."""
        if self._video is None:
            return
        self._progress.update(self._video, completed=position)
        self._progress.advance(self._total, position - self._done)
        self._done = position

    def finish(self) -> None:
        """Remove the bar of the video, counting its end (silence, credits) in the global bar."""
        if self._video is None:
            return
        self._progress.advance(self._total, max(0.0, self._length - self._done))
        self._progress.remove_task(self._video)
        self._video = None


def transcribe(model: WhisperModel, model_name: str, video: Path, language: str | None, bars: Bars) -> None:
    """Write the .srt of a video.

    It is written aside then renamed, so a better .srt being replaced stays until the new one is complete.
    A stopped run still leaves what it transcribed when the video had no .srt, marked incomplete.

    :param model: the loaded Whisper model.
    :param model_name: its name, saved with the .srt.
    :param video: the video.
    :param language: the spoken language, None to detect it.
    :param bars: the progress bars.
    :return:
    """
    srt: Path = video.with_suffix(".srt")
    tmp: Path = video.with_suffix(".srt.tmp")
    had_srt: bool = srt.exists()
    complete: bool = False

    # word_timestamps: the first word gives a more accurate start than the segment
    segments, info = model.transcribe(str(video), language=language, vad_filter=True, word_timestamps=True)
    confidence: float = info.language_probability * 100
    log.info("%s: %s (%.0f%%), %.0f min", video.name, info.language, confidence, info.duration / 60)

    bars.start(video.name, info.duration)
    try:
        with tmp.open("w", encoding="utf-8") as f:
            for index, segment in enumerate(segments, 1):
                start: float = segment.words[0].start if segment.words else segment.start
                f.write(srt_block(index, start, segment.end, segment.text))
                bars.advance(segment.end)
        complete = True
    finally:
        bars.finish()
        if complete or not had_srt:
            tmp.replace(srt)
            state_file(video).write_text(dumps({"model": model_name, "complete": complete}))
        tmp.unlink(missing_ok=True)

    log.info("Done: %s", srt)


def main() -> None:
    """Transcribe the videos given on the command line."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="*", type=Path, default=[Path("downloads")], help="videos or folders")
    parser.add_argument("--model", default="medium", help="tiny, base, small, medium, large-v3 (default: medium)")
    parser.add_argument("--language", help="spoken language, like en or fr (default: detected for each video)")
    parser.add_argument("--force", action="store_true", help="redo every video, even with good subtitles")
    args = parser.parse_args()

    progress = Progress(
        TextColumn("{task.description}", style="bold"),
        BarColumn(bar_width=None),
        TextColumn("{task.percentage:>3.0f}%"),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        # The silences skipped by the VAD make the position jump: estimate the speed over the whole video
        speed_estimate_period=24 * 3600,
    )
    # No highlighter: it colors the numbers inside file names (2026, 2.0...), not the names
    handler = RichHandler(console=progress.console, show_path=False, highlighter=NullHighlighter())
    # The other libraries (faster-whisper, huggingface) only show their warnings, theirs info repeat ours
    logging.basicConfig(level=logging.WARNING, format="%(message)s", handlers=[handler])
    log.setLevel(logging.INFO)

    if weight(args.model) is None:
        log.warning("Unknown weight for the %s model: existing subtitles are only redone if incomplete", args.model)

    videos: list[Path] = []
    for video in find_videos(args.paths):
        reason: str | None = "--force" if args.force else needs_srt(video, args.model)
        if reason:
            log.info("%s: %s", video.name, reason)
            videos.append(video)

    if not videos:
        log.info("Every video already has good enough subtitles")
        return

    log.info("Videos to do: %s, loading the %s model (downloaded on the first run)", len(videos), args.model)
    # No Nvidia GPU here: int8 on every core keeps the medium model around 2 GB of RAM
    model = WhisperModel(args.model, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4)

    with progress:
        bars = Bars(progress, sum(duration(v) for v in videos))
        for video in videos:
            transcribe(model, args.model, video, args.language, bars)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.warning("Stopped, run it again to finish")
        raise SystemExit(130) from None
