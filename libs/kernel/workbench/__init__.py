"""Shared ``workbench`` namespace across libs/{kernel,application,hardware}.

Each lib keeps its own copy of this file.  Extending ``__path__`` lets whichever
copy is imported first resolve every sibling subpackage, regardless of the
caller's ``sys.path`` order.
"""

from pathlib import Path

_LIBS = Path(__file__).resolve().parents[2]
_CANDIDATES = [
    str(_LIBS / "kernel" / "workbench"),
    str(_LIBS / "application" / "workbench"),
    str(_LIBS / "hardware" / "workbench"),
]
__path__ = list(dict.fromkeys(_CANDIDATES))
