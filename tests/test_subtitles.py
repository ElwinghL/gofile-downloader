"""
Checks the logic of subtitles.py that needs no model: timestamps, line durations, which videos to redo.
Run it with the dependencies of the script: uv run --no-project --with-requirements subtitles.py tests/test_subtitles.py
"""

import importlib.util
import tempfile
from json import dumps
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "subtitles.py"
spec = importlib.util.spec_from_file_location("subtitles", SCRIPT)
st = importlib.util.module_from_spec(spec)
spec.loader.exec_module(st)

# Timestamps
assert st.srt_time(0) == "00:00:00,000"
assert st.srt_time(3661.5) == "01:01:01,500"
assert st.srt_time(59.9996) == "00:01:00,000", st.srt_time(59.9996)

# A line stretched over a silence is cut to its reading time, a short one is left alone
block = st.srt_block(2, 3.48, 204.48, " If your barriers fail, and universes collide. ")
assert block == "2\n00:00:03,480 --> 00:00:07,230\nIf your barriers fail, and universes collide.\n\n", block
assert "00:00:01,000 --> 00:00:01,800" in st.srt_block(1, 1.0, 1.8, "Hi.")

# Model weights
assert st.weight("medium.en") == st.weight("medium") > st.weight("small")
assert st.weight("whatever") is None

# Which videos need a .srt
folder = Path(tempfile.mkdtemp())
video = folder / "film.mkv"
video.touch()
srt = video.with_suffix(".srt")


def state(model: str, *, complete: bool) -> None:
    st.state_file(video).write_text(dumps({"model": model, "complete": complete}))


assert st.needs_srt(video, "medium") == "no subtitles"
srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n\n")
assert st.needs_srt(video, "large-v3") is None, "subtitles from elsewhere must be kept"
state("medium", complete=False)
assert st.needs_srt(video, "tiny") == "incomplete subtitles"
state("small", complete=True)
assert st.needs_srt(video, "medium") == "subtitles made by small"
assert st.needs_srt(video, "small") is None
assert st.needs_srt(video, "tiny") is None
assert st.needs_srt(video, "whatever") is None
assert st.state_file(video).name == ".film.srt.json"

# Videos found in folders, sorted, other files skipped
(folder / "sub").mkdir()
(folder / "sub" / "b.MP4").touch()
(folder / "notes.txt").touch()
found = [p.relative_to(folder).as_posix() for p in st.find_videos([folder])]
assert found == ["film.mkv", "sub/b.MP4"], found

print("ok")
