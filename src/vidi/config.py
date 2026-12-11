"""User preferences, persisted to a small JSON file under the config dir."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path


def _config_dir(environ: Mapping[str, str], windows: bool) -> Path:
    """The folder for the settings file."""
    if environ.get("XDG_CONFIG_HOME"):
        return Path(environ["XDG_CONFIG_HOME"]) / "vidi"
    if windows and environ.get("APPDATA"):
        return Path(environ["APPDATA"]) / "vidi"
    return Path.home() / ".config" / "vidi"


CONFIG_DIR = _config_dir(os.environ, os.name == "nt")
CONFIG_PATH = CONFIG_DIR / "config.json"


def _load() -> dict:
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _set_many(values: dict[str, object]) -> None:
    """Persist preferences, ignoring write failures."""
    try:
        prefs = _load()
        prefs.update(values)
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(prefs, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def _set(key: str, value: object) -> None:
    _set_many({key: value})


def load_theme() -> str | None:
    """The persisted theme name, or None if nothing was saved."""
    value = _load().get("theme")
    return value if isinstance(value, str) else None


def save_theme(name: str) -> None:
    _set("theme", name)


def load_graph_browse() -> bool:
    """Whether the graph waits for Enter to select a day."""
    return bool(_load().get("graph_browse", False))


def save_graph_browse(value: bool) -> None:
    _set("graph_browse", bool(value))


def load_transparent_background() -> bool:
    """Whether the app uses the terminal's background."""
    return bool(_load().get("transparent_background", False))


def save_transparent_background(value: bool) -> None:
    _set("transparent_background", bool(value))


def load_wrap_file_view() -> bool:
    """Whether the file view wraps long lines."""
    return bool(_load().get("wrap_file_view", False))


def save_wrap_file_view(value: bool) -> None:
    _set("wrap_file_view", bool(value))


def load_wrap_diffs() -> bool:
    """Whether diffs and patches wrap long lines."""
    return bool(_load().get("wrap_diffs", True))


def save_wrap_diffs(value: bool) -> None:
    _set("wrap_diffs", bool(value))


def load_fetch_missing_files() -> bool:
    """Whether git may fetch files missing from a partial clone."""
    return bool(_load().get("fetch_missing_files", False))


def save_fetch_missing_files(value: bool) -> None:
    _set("fetch_missing_files", bool(value))


def _str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def load_language_settings() -> dict:
    """The persisted language-scan settings, falling back to sensible defaults."""
    prefs = _load()
    mode = prefs.get("language_mode")
    return {
        "language_mode": mode if mode in ("bytes", "files") else "bytes",
        "exclude_languages": _str_list(prefs.get("exclude_languages")),
        "ignore_dirs": _str_list(prefs.get("ignore_dirs")),
    }


def save_language_settings(
    language_mode: str, exclude_languages: list[str], ignore_dirs: list[str]
) -> None:
    _set_many(
        {
            "language_mode": language_mode if language_mode in ("bytes", "files") else "bytes",
            "exclude_languages": list(exclude_languages),
            "ignore_dirs": list(ignore_dirs),
        }
    )
