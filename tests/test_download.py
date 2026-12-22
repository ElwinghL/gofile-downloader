"""
Downloads from a local HTTP server and checks the results: segmented and single connection downloads,
resume, md5, names from the API, the list of links and the .env parsing.
Run it: uv run python tests/test_download.py
"""

import hashlib
import http.server
import importlib.util
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from threading import Event
from typing import Any, NamedTuple

from requests import Session

SCRIPT = Path(__file__).resolve().parent.parent / "gofile-downloader.py"
spec = importlib.util.spec_from_file_location("gd", SCRIPT)
gd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gd)
gd.MIN_SEGMENT_SIZE = 512 * 1024
gd.ADAPT_INTERVAL = 0.3
logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

data = os.urandom(6 * 1024**2 + 3)
good = hashlib.md5(data, usedforsecurity=False).hexdigest()
server = {"slow": 0.0, "drops": 0}


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_: object) -> None:
        """Keep the test output quiet."""

    def do_GET(self) -> None:
        """Serve `data`, whole or the asked range."""
        m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        a, b = (int(m[1]), int(m[2]) if m[2] else len(data) - 1) if m else (0, len(data) - 1)
        self.send_response(206 if m else 200)
        if m:
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
        self.send_header("Content-Length", str(b - a + 1))
        self.end_headers()
        # Drops the connection in the middle of the body, like a flaky network
        end = b + 1
        if server["drops"]:
            server["drops"] -= 1
            end = a + (b + 1 - a) // 2
        try:
            for i in range(a, end, 64 * 1024):
                self.wfile.write(data[i : min(i + 64 * 1024, end)])
                time.sleep(server["slow"])
        except (BrokenPipeError, ConnectionResetError):
            pass
        if end <= b:
            self.close_connection = True


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
# The connections the test drops on purpose would print tracebacks
srv.handle_error = lambda *_: None
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{srv.server_port}/f"
out = Path(tempfile.mkdtemp())


def downloader(conns: int = 1, stop: Event | None = None, link: str = url) -> Any:  # noqa: ANN401 - gd is loaded at runtime
    settings = gd.Settings(out, 2, 3, 5, 64 * 1024, conns, stop or Event(), Session())
    return gd.Downloader(settings, link)


def dl(conns: int, name: str, md5: str | None = None, size: int | None = None, stop: Event | None = None) -> Any:  # noqa: ANN401 - gd is loaded at runtime
    d = downloader(conns, stop)
    d._download_content({"path": out, "filename": name, "link": url, "md5": md5, "size": size})
    return d


def leftovers() -> list[Path]:
    return list(out.glob("*.mpart*")) + list(out.glob("*.part"))


# Names from the API can't leave the download directory
assert gd.safe_name("../../.bashrc") == ".bashrc" and gd.safe_name("/etc/passwd") == "passwd"
assert gd.safe_name("..") == "_" and gd.safe_name("a\\..\\b") == "b"
d = downloader()
d._register_file(iter([0]), out.parent / "evil", {"link": url})
assert not d._files_info and not d._ok, "outside path accepted"
assert downloader(link="https://gofile.io/d/..").run() is False

# Naming collisions
pc = {}
names = [gd.Downloader._resolve_naming_collision(pc, out, "a.txt").name for _ in range(3)]
assert names == ["a.txt", "a(1).txt", "a(2).txt"], names

# md5 good and bad, segmented and single connection
for conns in (4, 1):
    n = f"ok{conns}.bin"
    assert dl(conns, n, good, len(data))._ok and (out / n).read_bytes() == data
    n = f"bad{conns}.bin"
    d = dl(conns, n, "0" * 32)
    assert not d._ok and not (out / n).exists() and not list(out.glob(n + "*")), f"corrupt kept {conns}"

# An existing file with the wrong size is downloaded again
(out / "ok4.bin").write_bytes(b"short")
dl(4, "ok4.bin", good, len(data))
assert (out / "ok4.bin").read_bytes() == data

# Single connection: a dropped connection is retried and resumed
server["drops"] = 2
assert dl(1, "drop.bin", good, len(data))._ok and (out / "drop.bin").read_bytes() == data
assert not leftovers(), leftovers()

# Interrupted segmented download, then resumed
server["slow"] = 0.05
stop = Event()
threading.Timer(0.6, stop.set).start()
dl(4, "resume.bin", good, len(data), stop)
assert (out / "resume.bin.mpart.json").is_file() and not (out / "resume.bin").exists()
server["slow"] = 0.0

# The disk check counts the space the .mpart already holds
real_disk_usage = gd.disk_usage


class Usage(NamedTuple):
    free: int


gd.disk_usage = lambda _: Usage(1)
dl(1, "nospace.bin", good, len(data))
assert not (out / "nospace.bin").exists(), "downloaded without free space"
# GF_CONNECTIONS_PER_FILE=1 still resumes a started segmented download
assert dl(1, "resume.bin", good, len(data))._ok and (out / "resume.bin").read_bytes() == data
gd.disk_usage = real_disk_usage
assert not leftovers(), leftovers()


# Two remote folders with the same name are kept apart
class Fake(NamedTuple):
    status_code: int
    json: Callable[[], dict[str, Any]]


tree = {
    "root": {
        "type": "folder",
        "name": "root",
        "children": {"x1": {"type": "folder", "id": "x1"}, "x2": {"type": "folder", "id": "x2"}},
    },
    "x1": {"type": "folder", "name": "X", "children": {"f": {"type": "file", "name": "a.txt", "link": url}}},
    "x2": {"type": "folder", "name": "X", "children": {"f": {"type": "file", "name": "a.txt", "link": url}}},
}
d = downloader()
d._get_response = lambda url, **_: Fake(200, lambda: {"status": "ok", "data": tree[url.split("/")[-1].split("?")[0]]})
d._build_content_tree_structure(out / "root", "root")
paths = sorted(str((i["path"] / i["filename"]).relative_to(out)) for i in d._files_info.values())
assert paths == ["root/X(1)/a.txt", "root/X/a.txt"], paths

# The content id is found despite a trailing slash or a query string
seen = []
d = downloader(link="https://gofile.io/d/abc123/?x=1")
d._build_content_tree_structure = lambda _parent, content_id, _password: seen.append(content_id)
d.run()
assert seen == ["abc123"], seen

# List of links: blank lines and comments skipped, the line's password wins over the global one
calls = []


class FakeDownloader:
    def __init__(self, _settings: object, link: str, password: str | None = None, **_: object) -> None:
        calls.append((link, password))

    def run(self) -> bool:
        return True


links = out / "links.txt"
links.write_text("\n# comment\nhttps://gofile.io/d/a  pw1\n\nhttps://gofile.io/d/b\n")
manager = gd.Manager(str(links), "global")
real_downloader, gd.Downloader = gd.Downloader, FakeDownloader
assert manager._parse_url_or_file() is True
gd.Downloader = real_downloader
assert sorted(calls) == [("https://gofile.io/d/a", "pw1"), ("https://gofile.io/d/b", "global")], calls

# .env: only a matching pair of quotes is removed
env = out / "env"
env.write_text('GF_T1="a b"\nexport GF_T2=\'x\'\nGF_T3="it\'s"\nGF_T4=a"\n# GF_T5=no\n')
gd.load_env_file(env)
assert [os.environ.get(f"GF_T{i}") for i in range(1, 6)] == ["a b", "x", "it's", 'a"', None]

print("ok")
