"""Whole-file JSON documents that are validated on load and replaced atomically on save."""

import json
from pathlib import Path

from aichat.common.atomic_io import atomic_write_text


def read_json_document(path: Path, description: str, parse):
    """Return ``parse(data)``, or None when the file does not exist.

    Malformed content raises ValueError naming the file, which is left unchanged.
    """
    if not path.exists():
        return None
    try:
        return parse(json.loads(path.read_text("utf-8")))
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Cannot load {description} from {path.resolve()}: {exc}. The file was not changed.") from exc


def write_json_document(path: Path, data) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", "utf-8")


def json_list(data) -> list:
    if not isinstance(data, list):
        raise ValueError("expected a JSON list")
    return data
