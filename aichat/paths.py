"""Paths relative to the aiChat installation."""

from pathlib import Path


INSTALL_ROOT = Path(__file__).resolve().parents[1]


def _instance_folder(data_dir: Path, name: str) -> Path:
    """Keep overrides isolated. A standard data/ directory shares its installation root."""
    data = Path(data_dir).absolute()
    base = data.parent if data.name.casefold() == "data" else data
    folder = base / name
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def config_dir(data_dir: Path) -> Path:
    return _instance_folder(data_dir, "config")


def logs_dir(data_dir: Path) -> Path:
    return _instance_folder(data_dir, "logs")
