"""Download from a local fake GoFile (API and file server) through Downloader.run() and Manager.run().

Checks segmented and single connection downloads, resume, md5, free space, names from the API,
the list of links and the .env parsing.
Run it: uv run python -W error::RuntimeWarning tests/test_download.py
"""

import hashlib
import http.server
import json
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path
from threading import Event
from typing import Any, NamedTuple

from requests import Session
from support import check, load_script, passed

gd = load_script("gofile-downloader.py")
gd.MIN_SEGMENT_SIZE = 512 * 1024
gd.ADAPT_INTERVAL = 0.3

blobs: dict[str, bytes] = {"big": os.urandom(6 * 1024**2 + 3), "small": b"hello\n"}
server: dict[str, float] = {"slow": 0.0, "drops": 0}
contents: dict[str, dict[str, Any]] = {}


class Handler(http.server.BaseHTTPRequestHandler):
    """The GoFile API (/contents/<id>) and its file server (/f/<blob>, with ranges)."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *_: object) -> None:
        """Keep the test output quiet."""

    def do_GET(self) -> None:
        """Answer the API or serve a file."""
        path: str = self.path.split("?")[0]
        if path.startswith("/contents/"):
            self.api(path.removeprefix("/contents/"))
        else:
            self.file(blobs[path.removeprefix("/f/")])

    def api(self, content_id: str) -> None:
        """Answer like GoFile for a content."""
        found: dict[str, Any] | None = contents.get(content_id)
        body: bytes = json.dumps({"status": "ok", "data": found} if found else {"status": "error-notFound"}).encode()
        self.send_response(http.server.HTTPStatus.OK)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def file(self, data: bytes) -> None:
        """Serve data, whole or the asked range, dropping the connection halfway when asked."""
        m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        a, b = (int(m[1]), int(m[2]) if m[2] else len(data) - 1) if m else (0, len(data) - 1)
        self.send_response(http.server.HTTPStatus.PARTIAL_CONTENT if m else http.server.HTTPStatus.OK)
        if m:
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
        self.send_header("Content-Length", str(b - a + 1))
        self.end_headers()
        end: int = b + 1
        if server["drops"]:
            server["drops"] -= 1
            end = a + (b + 1 - a) // 2
        try:
            for i in range(a, end, 64 * 1024):
                self.wfile.write(data[i : min(i + 64 * 1024, end)])
                time.sleep(server["slow"])
        except BrokenPipeError, ConnectionResetError:
            pass
        if end <= b:
            self.close_connection = True


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
# The connections the test drops on purpose would print tracebacks
srv.handle_error = lambda *_: None
threading.Thread(target=srv.serve_forever, daemon=True).start()
base: str = f"http://127.0.0.1:{srv.server_port}"
gd.API_URL = base
out = Path(tempfile.mkdtemp())


def remote_file(name: str, blob: str, md5: str | None = None) -> dict[str, Any]:
    """Describe a file like the GoFile API does."""
    data: bytes = blobs[blob]
    digest: str = md5 or hashlib.md5(data, usedforsecurity=False).hexdigest()
    return {"type": "file", "name": name, "link": f"{base}/f/{blob}", "size": len(data), "md5": digest}


def folder(content_id: str, name: str, *children: dict[str, Any]) -> None:
    """Add a folder to the fake API, under its id."""
    contents[content_id] = {
        "type": "folder",
        "name": name,
        "id": content_id,
        "children": {str(i): child for i, child in enumerate(children)},
    }


def run(content_id: str, conns: int, stop: Event | None = None, link: str | None = None) -> bool:
    """Download a content of the fake API, like the script does for one link."""
    settings = gd.Settings(out, 2, 3, 5, 64 * 1024, conns, stop or Event(), Session())
    return gd.Downloader(settings, link or f"https://gofile.io/d/{content_id}").run()


def leftovers() -> list[Path]:
    """Return the temporary files left in the download directory."""
    return [p for p in out.rglob("*") if p.suffix in {".part", ".mpart", ".json", ".tmp"}]


big: bytes = blobs["big"]

# Names from the API can't leave the download directory
check(gd.safe_name("../../.bashrc") == ".bashrc" and gd.safe_name("/etc/passwd") == "passwd")
check(gd.safe_name("..") == "_" and gd.safe_name("a\\..\\b") == "b")
folder("names", "names", remote_file("../../evil.txt", "small"))
check(run("names", 1), "names")
check((out / "names" / "evil.txt").read_bytes() == blobs["small"] and not (out.parent / "evil.txt").exists())
check(run("x", 1, link="https://gofile.io/d/..") is False, "a url without id is refused")

# md5 good and bad, segmented and single connection
for conns in (4, 1):
    folder(f"ok{conns}", f"ok{conns}", remote_file("data.bin", "big"))
    check(run(f"ok{conns}", conns), "good md5", conns)
    check((out / f"ok{conns}" / "data.bin").read_bytes() == big, conns)
    folder(f"bad{conns}", f"bad{conns}", remote_file("data.bin", "big", "0" * 32))
    check(run(f"bad{conns}", conns) is False, "bad md5", conns)
    check(not list((out / f"bad{conns}").iterdir()), "corrupt file kept", conns)
check(not leftovers(), leftovers())

# An existing file with the wrong size is downloaded again, a complete one is skipped
(out / "ok4" / "data.bin").write_bytes(b"short")
check(run("ok4", 4) and (out / "ok4" / "data.bin").read_bytes() == big, "wrong size")
check(run("ok4", 4, link="https://gofile.io/d/ok4/?x=1"), "trailing slash and query string")

# Single connection: a dropped connection is retried and resumed
folder("drop", "drop", remote_file("data.bin", "big"))
server["drops"] = 2
check(run("drop", 1) and (out / "drop" / "data.bin").read_bytes() == big, "drops")
check(not leftovers(), leftovers())

# Interrupted segmented download, then resumed
folder("resume", "resume", remote_file("data.bin", "big"))
server["slow"] = 0.05
stop = Event()
threading.Timer(0.6, stop.set).start()
check(run("resume", 4, stop) is False, "stopped download reported")
check((out / "resume" / "data.bin.mpart.json").is_file(), "no state to resume from")
server["slow"] = 0.0


class Usage(NamedTuple):
    """What shutil.disk_usage returns, as far as the script reads it."""

    free: int


# The free space check counts the space a .mpart already holds
real_disk_usage = gd.disk_usage
gd.disk_usage = lambda _: Usage(1)
folder("nospace", "nospace", remote_file("data.bin", "big"))
check(run("nospace", 1) is False and not (out / "nospace" / "data.bin").exists(), "downloaded without free space")
# GF_CONNECTIONS_PER_FILE=1 still resumes a started segmented download
check(run("resume", 1) and (out / "resume" / "data.bin").read_bytes() == big, "resume")
gd.disk_usage = real_disk_usage
check(not leftovers(), leftovers())

# Two remote folders with the same name are kept apart
contents["dupx1"] = {"type": "folder", "name": "X", "children": {"f": remote_file("a.txt", "small")}}
contents["dupx2"] = {"type": "folder", "name": "X", "children": {"f": remote_file("a.txt", "small")}}
folder("dup", "dup", {"type": "folder", "id": "dupx1"}, {"type": "folder", "id": "dupx2"})
check(run("dup", 1), "same-named folders")
found: list[str] = sorted(p.relative_to(out).as_posix() for p in (out / "dup").rglob("*.txt"))
check(found == ["dup/X(1)/a.txt", "dup/X/a.txt"], found)

# List of links: blank lines and comments skipped, the line's password wins over the global one
calls: list[tuple[str, str | None]] = []


class FakeDownloader:
    """Records the links the Manager would download."""

    def __init__(self, _settings: object, link: str, password: str | None = None, **_: object) -> None:
        """Record the link and its password."""
        calls.append((link, password))

    def run(self) -> bool:
        """Pretend the download worked."""
        return True


links = out / "links.txt"
links.write_text("\n# comment\nhttps://gofile.io/d/a  pw1\n\nhttps://gofile.io/d/b\n")
os.environ["GF_TOKEN"] = secrets.token_hex(8)  # any token: no guest account to create
real_downloader, gd.Downloader = gd.Downloader, FakeDownloader
check(gd.Manager(str(links), "global").run() is True, "list of links")
gd.Downloader = real_downloader
check(sorted(calls) == [("https://gofile.io/d/a", "pw1"), ("https://gofile.io/d/b", "global")], calls)

# .env: only a matching pair of quotes is removed
env = out / "env"
env.write_text('GF_T1="a b"\nexport GF_T2=\'x\'\nGF_T3="it\'s"\nGF_T4=a"\n# GF_T5=no\n')
gd.load_env_file(env)
values: list[str | None] = [os.environ.get(f"GF_T{i}") for i in range(1, 6)]
check(values == ["a b", "x", "it's", 'a"', None], values)

gd.progress.stop()
passed()
