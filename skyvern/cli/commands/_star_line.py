from __future__ import annotations

import contextlib
import sys

from skyvern.cli.commands._state import STATE_DIR
from skyvern.cli.commands._tty import is_interactive
from skyvern.cli.console import console

STAR_LINE = "If Skyvern is useful to you, please star the repository: https://github.com/Skyvern-AI/skyvern"


def print_star_line_once() -> None:
    """This must never raise: a completed run is still being finished when it is called."""
    with contextlib.suppress(Exception):
        if is_interactive() and sys.stdout.isatty():
            STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            # This fails when the file exists, so the line appears once per machine.
            (STATE_DIR / "star_line_shown").touch(exist_ok=False)
            console.print(STAR_LINE, soft_wrap=True)
