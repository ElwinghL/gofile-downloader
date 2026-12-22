"""Write the shields.io badges of the CI, as JSON files, from the results of the checks job.

Run by .github/workflows/ci.yml, which pushes the files to the "badges" branch.
Usage: RUFF=<issues> PASSED=<n> TOTAL=<n> python ci/badges.py <folder>
"""

import json
import os
import sys
from pathlib import Path

GREEN: str = "brightgreen"
RED: str = "red"
GREY: str = "lightgrey"


def badge(label: str, message: str, color: str) -> dict[str, object]:
    """Return a shields.io endpoint badge."""
    return {"schemaVersion": 1, "label": label, "message": message, "color": color}


def ruff_badge(issues: str) -> dict[str, object]:
    """Return the ruff badge from the number of issues, empty if ruff did not run."""
    if not issues.isdigit():
        return badge("ruff", "not run", GREY)
    if issues == "0":
        return badge("ruff", "all rules, 0 issues", GREEN)
    return badge("ruff", f"{issues} issues", RED)


def tests_badge(passed: str, total: str) -> dict[str, object]:
    """Return the tests badge from the number of passed and run test scripts, empty if they did not run."""
    if not (passed.isdigit() and total.isdigit() and int(total)):
        return badge("tests", "not run", GREY)
    return badge("tests", f"{passed}/{total} passed", GREEN if passed == total else RED)


def python_badge(python_version: Path) -> dict[str, object]:
    """Return the badge of the Python the project runs and is tested on, from its .python-version."""
    version, _, variant = python_version.read_text().strip().partition("+")
    return badge("python", f"{version} no GIL" if variant == "freethreaded" else version, "blue")


def main() -> None:
    """Write every badge in the folder given."""
    folder = Path(sys.argv[1])
    folder.mkdir(parents=True, exist_ok=True)
    badges: dict[str, dict[str, object]] = {
        "ruff": ruff_badge(os.environ.get("RUFF", "")),
        "tests": tests_badge(os.environ.get("PASSED", ""), os.environ.get("TOTAL", "")),
        "python": python_badge(Path(".python-version")),
    }
    for name, data in badges.items():
        (folder / f"{name}.json").write_text(json.dumps(data))


if __name__ == "__main__":
    main()
