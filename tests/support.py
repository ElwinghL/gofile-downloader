"""Helpers shared by the tests."""

import importlib.util
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

ROOT: Path = Path(__file__).resolve().parent.parent


class CheckFailedError(AssertionError):
    """A check of a test failed."""


def check(condition: object, *details: object) -> None:
    """Fail the test, showing the details, when the condition is false.

    :param condition: what must be true.
    :param details: values that explain a failure.
    :return:
    """
    if not condition:
        raise CheckFailedError(*details)


def load_script(filename: str) -> ModuleType:
    """Load a script of the project as a module (its name may not be importable, like gofile-downloader.py).

    :param filename: the script file name, in the project directory.
    :return: the module.
    """
    spec = importlib.util.spec_from_file_location(Path(filename).stem.replace("-", "_"), ROOT / filename)
    if spec is None or spec.loader is None:
        msg: str = f"can't load {filename}"
        raise CheckFailedError(msg)
    module: ModuleType = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def passed() -> None:
    """Tell that every check of the test passed."""
    sys.stdout.write("ok\n")
