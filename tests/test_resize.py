"""
Runs the progress bars in a pseudo terminal and resizes it: the redraw must not crash.
It relies on rich private attributes, so run it after each rich update: uv run python tests/test_resize.py
"""

import fcntl
import importlib.util
import logging
import os
import pty
import signal
import struct
import termios
import time
from pathlib import Path

log: logging.Logger = logging.getLogger("test_resize")
SCRIPT = Path(__file__).resolve().parent.parent / "gofile-downloader.py"


def child() -> None:
    spec = importlib.util.spec_from_file_location("gd", SCRIPT)
    gd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gd)
    signal.signal(signal.SIGWINCH, gd.redraw_on_resize)

    # Before the bars start, a resize must leave the screen alone
    os.kill(os.getpid(), signal.SIGWINCH)
    print("BEFORE_START", flush=True)

    gd.progress.update(gd.overall, total=100)
    gd.progress.start()
    task = gd.progress.add_task("  chunk [1]", total=100)
    for i in range(20):
        gd.progress.advance(task, 5)
        gd.progress.advance(gd.overall, 5)
        if i in (5, 12):
            os.kill(os.getpid(), signal.SIGWINCH)
        time.sleep(0.05)
    gd.progress.stop()
    print("RESIZE_OK", flush=True)


def main() -> None:
    pid, fd = pty.fork()
    if pid == 0:
        # The script is loaded in the child only, so rich sees the pseudo terminal
        code: int = 1
        try:
            child()
            code = 0
        except Exception:
            log.exception("The child failed")
        finally:
            os._exit(code)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 60, 0, 0))
    out = b""
    while True:
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        out += data
    _, status = os.waitpid(pid, 0)

    assert os.waitstatus_to_exitcode(status) == 0, out.decode(errors="replace")
    assert b"RESIZE_OK" in out, out.decode(errors="replace")
    before = out.split(b"BEFORE_START")[0]
    assert b"\x1b[2J" not in before, "screen cleared before the bars started"
    assert out.count(b"\x1b[2J") == 2, out.count(b"\x1b[2J")
    print("ok")


if __name__ == "__main__":
    main()
