"""Plan, apply or roll back an offline aiChat MCP settings migration."""

import argparse
import json
import sys
from pathlib import Path

import tomlkit

from aichat.common.mcp_settings import migrate_room_key, read_json_settings, write_settings


def _read(path: Path) -> str:
    # Binary-mode input preserves BOMs and line endings for rollback.
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeError:
        raise ValueError(str(path)) from None


def _rewrite(path: Path, source: str, previous_name: str) -> str:
    body = source.removeprefix("\ufeff")
    bom = "\ufeff" if body != source else ""
    if path.suffix.casefold() == ".json":
        data = read_json_settings(source, path)
        if migrate_room_key(data.get("mcpServers", {}), path, previous_name):
            output = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            if "\r\n" in body:
                output = output.replace("\n", "\r\n")
            return bom + output
        return source
    if path.suffix.casefold() == ".toml":
        try:
            data = tomlkit.parse(body)
            if migrate_room_key(data.get("mcp_servers", {}), path, previous_name):
                return bom + tomlkit.dumps(data)
            return source
        except (ValueError, TypeError, AttributeError, tomlkit.exceptions.TOMLKitError):
            raise ValueError(str(path)) from None
    raise ValueError(str(path))


def migrate(paths: list[Path], journal: Path, *, action: str, previous_name: str) -> list[Path]:
    """Rehearse offline. The journal must live in a private, git-ignored directory."""
    files = list(dict.fromkeys(path.resolve() for path in paths))
    journal = journal.resolve()
    if journal in files:
        raise ValueError(str(journal))

    if journal.exists() and action != "plan":
        try:
            changes = json.loads(_read(journal))
        except json.JSONDecodeError:
            raise ValueError(str(journal)) from None
        if not isinstance(changes, dict) or set(map(str, files)) != set(changes):
            raise ValueError(str(journal))
        if any(
            not isinstance(pair, list) or len(pair) != 2 or any(not isinstance(text, str) for text in pair)
            for pair in changes.values()
        ):
            raise ValueError(str(journal))
    elif action == "rollback":
        raise ValueError(str(journal))
    else:
        originals = {str(path): _read(path) for path in files}
        changes = {name: [source, _rewrite(Path(name), source, previous_name)] for name, source in originals.items()}

    current = {path: _read(path) for path in files}
    for path, source in current.items():
        if source not in changes[str(path)]:
            raise ValueError(str(path))

    target_index = 0 if action == "rollback" else 1
    changed = [path for path, source in current.items() if source != changes[str(path)][target_index]]
    if action == "plan" or not changed:
        return changed

    # Write the complete journal before modifying the first file. On retry,
    # accept only the original or fully migrated bytes recorded for each path.
    if action == "apply" and not journal.exists():
        write_settings(journal, json.dumps(changes, ensure_ascii=False))
    for path in changed:
        if _read(path) != current[path]:
            raise ValueError(str(path))
        write_settings(path, changes[str(path)][target_index])
    return changed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "apply", "rollback"))
    parser.add_argument("--previous-name", required=True)
    parser.add_argument("--journal", type=Path, required=True, help="Path inside a private, git-ignored directory.")
    parser.add_argument("files", type=Path, nargs="+")
    args = parser.parse_args()
    try:
        for path in migrate(args.files, args.journal, action=args.action, previous_name=args.previous_name):
            print(path)
    except OSError as error:
        print(error.filename or args.journal, file=sys.stderr)
        return 1
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
