"""Check the logic of subtitles.py that needs no model.

Timestamps, line durations, model weights, which videos to redo, video discovery.
Run it with the dependencies of the script:
PYTHON_GIL=0 uv run --no-project --python 3.14t --with-requirements subtitles.py python tests/test_subtitles.py
"""

import tempfile
from json import dumps
from pathlib import Path

from support import check, load_script, passed

st = load_script("subtitles.py")

# Timestamps
check(st.srt_time(0) == "00:00:00,000")
check(st.srt_time(3661.5) == "01:01:01,500")
check(st.srt_time(59.9996) == "00:01:00,000", st.srt_time(59.9996))

# A line stretched over a silence is cut to its reading time, a short one is left alone
block = st.srt_block(2, 3.48, 204.48, " If your barriers fail, and universes collide. ")
check(block == "2\n00:00:03,480 --> 00:00:07,230\nIf your barriers fail, and universes collide.\n\n", block)
check("00:00:01,000 --> 00:00:01,800" in st.srt_block(1, 1.0, 1.8, "Hi."))

# Model weights
check(st.weight("medium.en") == st.weight("medium") > st.weight("small"))
check(st.weight("whatever") is None)

# Which videos need a .srt
folder = Path(tempfile.mkdtemp())
video = folder / "film.mkv"
video.touch()
srt = video.with_suffix(".srt")


def state(model: str, *, complete: bool) -> None:
    """Write the hidden file of the video, as if subtitles.py made its .srt."""
    st.state_file(video).write_text(dumps({"model": model, "complete": complete}))


check(st.needs_srt(video, "medium") == "no subtitles")
srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n\n")
check(st.needs_srt(video, "large-v3") is None, "subtitles from elsewhere must be kept")
state("medium", complete=False)
check(st.needs_srt(video, "tiny") == "incomplete subtitles")
state("small", complete=True)
check(st.needs_srt(video, "medium") == "subtitles made by small")
check(st.needs_srt(video, "small") is None)
check(st.needs_srt(video, "tiny") is None)
check(st.needs_srt(video, "whatever") is None)
check(st.state_file(video).name == ".film.srt.json")

# Videos found in folders, sorted, other files skipped
(folder / "sub").mkdir()
(folder / "sub" / "b.MP4").touch()
(folder / "notes.txt").touch()
found = [p.relative_to(folder).as_posix() for p in st.find_videos([folder])]
check(found == ["film.mkv", "sub/b.MP4"], found)

passed()
