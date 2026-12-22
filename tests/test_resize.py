"""Run the progress bars in a pseudo terminal and resize it.

The redraw must clear the screen, and only once the bars are shown (before, the screen may hold the interactive
file list).
Run it: uv run python -W error::RuntimeWarning tests/test_resize.py
"""

import fcntl
import logging
import os
import pty
import signal
import struct
import sys
import termios
import time

from support import check, load_script, passed

log: logging.Logger = logging.getLogger("test_resize")

CLEAR_SCREEN: bytes = b"\x1b[2J"
RESIZES: tuple[int, ...] = (5, 12)


def child() -> None:
    """Show bars in the pseudo terminal and resize it before and while they run."""
    gd = load_script("gofile-downloader.py")
    signal.signal(signal.SIGWINCH, gd.redraw_on_resize)

    os.kill(os.getpid(), signal.SIGWINCH)
    sys.stdout.write("BEFORE_START\n")
    sys.stdout.flush()

    gd.progress.update(gd.overall, total=100)
    gd.progress.start()
    task = gd.progress.add_task("  chunk [1]", total=100)
    for i in range(20):
        gd.progress.advance(task, 5)
        gd.progress.advance(gd.overall, 5)
        if i in RESIZES:
            os.kill(os.getpid(), signal.SIGWINCH)
        time.sleep(0.05)
    gd.progress.stop()
    sys.stdout.write("RESIZE_OK\n")
    sys.stdout.flush()


def read_all(fd: int) -> bytes:
    """Read the pseudo terminal until the child closes it."""
    out: bytes = b""
    while True:
        try:
            data: bytes = os.read(fd, 4096)
        except OSError:
            return out
        if not data:
            return out
        out += data


def main() -> None:
    """Run the child in a 60x24 pseudo terminal and check what it drew."""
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
    out: bytes = read_all(fd)
    _, status = os.waitpid(pid, 0)

    check(os.waitstatus_to_exitcode(status) == 0, out.decode(errors="replace"))
    check(b"RESIZE_OK" in out, out.decode(errors="replace"))
    check(CLEAR_SCREEN not in out.split(b"BEFORE_START")[0], "screen cleared before the bars started")
    check(out.count(CLEAR_SCREEN) == len(RESIZES), out.count(CLEAR_SCREEN))
    passed()


if __name__ == "__main__":
    main()
