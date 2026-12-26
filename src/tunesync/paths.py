"""Where the manager keeps its own files."""

import os
from pathlib import Path


def data_dir() -> Path:
    """``$TUNESYNC_HOME``, else ``~/.tunesync``."""
    raw = os.environ.get("TUNESYNC_HOME")
    return Path(raw).expanduser() if raw else Path.home() / ".tunesync"
