"""Offline migration for the default installation. Dry run unless explicitly requested."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aichat.common.atomic_io import atomic_write_text
from aichat.common.config_file_access import copy_access, installation_control_lock, verify_access
from aichat.common.config_loader import load_config
from aichat.common.web_ports import WebPortError, WebPortStore, _check_available
from aichat.paths import INSTALL_ROOT
from tools.migrate_config_layout import _copy_verified, _status

BACKUP = Path("config/.migration-v2")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check_offline(root, name):
    for relative in ("config/web-port.json", f".{name}-web-port.json", "config/config.toml",
                     "config/config.local.toml"):
        _status(root, relative)
    config = load_config(root)
    server = config["server"]
    ports = [server["port"]]
    if "http_port" in config.get("mcp", {}):
        ports.append(config["mcp"]["http_port"])
    for path in (root / "config/web-port.json", root / f".{name}-web-port.json"):
        store = WebPortStore(root)
        store.path = path
        state = store.read()
        if "attempt" in state:
            raise ValueError("Recover the interrupted port switch first")
        ports.extend(state[key] for key in ("active_port", "pending_from_port", "pending_web_port")
                     if key in state)
    ipv6 = ":" in server.get("host", "")
    for marker in (Path("data/web-port-runtime.json"), Path("logs/web-port-runtime.json"),
                   Path("logs/retired-web-port-runtime.json")):
        if _status(root, marker):
            runtime = json.loads((root / marker).read_text("utf8"))
            ports.append(runtime["port"])
            if "mcp_port" in runtime:
                ports.append(runtime["mcp_port"])
            ipv6 = ipv6 or ":" in runtime.get("host", "")
    for port in ports:
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Invalid listener port")
        try:
            _check_available("0.0.0.0", port)
            if ipv6:
                _check_available("::", port)
        except (OSError, WebPortError) as error:
            raise ValueError("Stop all listeners and verify configured ports before migration") from error


def paths(root, name):
    data = Path("data")
    for suffix in ("", ".next-id"):
        yield data / (name + "_log.jsonl" + suffix), data / ("messages.jsonl" + suffix)
    yield Path(f".{name}-web-port.json"), Path("config/web-port.json")
    for kind in ("web-port", "server-control"):
        yield Path(f".{name}-{kind}.lock"), Path(f"logs/retired-{kind}.lock")
    for item in ("web-port-runtime.json", "quota-wake.lock"):
        yield data / item, Path("logs") / ("retired-" + item)
    for item in ("settings.json", "hats.json", "decision_email.html"):
        yield data / item, Path("config") / item
    for item in ("server-startup.stderr.log", "server-startup.stdout.log", "team-server.log",
                 "plugins.log", "server.log", ".server-startup.stderr.log.started",
                 ".server-startup.stdout.log.started"):
        yield data / item, Path("logs") / item
    for folder, dest in (("provider-config", "config/provider-config"), ("logs", "logs"),
                         ("archive", "data/archive")):
        directory = data / folder
        _status(root, directory / ".check")
        for file in sorted((root / directory).glob("*")):
            if folder == "archive" and not re.fullmatch(r"(messages|jobs)-[\d-]+\.zip", file.name):
                continue
            yield directory / file.name, Path(dest) / file.name


def archive(source, name, target=None):
    member = "jobs.json" if source.name.startswith("jobs-") else "messages.jsonl"
    with zipfile.ZipFile(source) as z:
        if z.namelist() != [member, "manifest.json"] or z.getinfo("manifest.json").file_size > 16 << 20:
            raise ValueError(f"Unexpected archive: {source}")
        meta = json.loads(z.read("manifest.json"))
        if (meta["product"] != name or meta["rotation_version"] != 1
                or meta["member"] != member or meta["kind"] != member.split(".")[0]):
            raise ValueError(f"Unexpected manifest: {source}")
        with z.open(member) as payload:
            checksum = hashlib.sha256()
            while chunk := payload.read(1024 * 1024):
                checksum.update(chunk)
            if checksum.hexdigest() != meta["sha256"]:
                raise ValueError(f"Corrupt payload: {source}")
        if target:
            meta["product"] = "aichat"
            with target.open("xb") as stream:
                copy_access(source, target)
                with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as output:
                    with z.open(member) as src, output.open(member, "w", force_zip64=True) as dst:
                        shutil.copyfileobj(src, dst)
                    output.writestr("manifest.json", json.dumps(meta))
                stream.flush()
                os.fsync(stream.fileno())
            verify_access(source, target)
            archive(target, "aichat")


def plan(root, name):
    if any((root / "data").glob(".*.rotation")) or any((root / "data/logs").glob(".*.rotation")):
        raise ValueError("Recover the pending rotation before migration")
    if any(p.name != name + "_log.jsonl" for p in (root / "data").glob("*_log.jsonl")):
        raise ValueError("Check previous name against existing history")
    result = {}
    for src, dst in paths(root, name):
        info = _status(root, src)
        if not info:
            continue
        if info.st_nlink != 1 or (src != dst and _status(root, dst)):
            raise ValueError(f"Linked source or destination conflict: {src}")
        if src == dst:
            archive(root / src, name)
        if dst in result.values():
            raise ValueError(f"Duplicate destination: {dst}")
        result[src] = dst
    return result


def rollback(root, name):
    backup = root / BACKUP
    _status(root, BACKUP / "inventory.json")
    saved = json.loads((backup / "inventory.json").read_text("utf8"))
    _status(root, BACKUP / "original/data/.check")
    _status(root, BACKUP / "restore/.check")
    files = plan(backup / "original", name)
    if saved["name"] != name or sorted(saved["files"]) != sorted(p.as_posix() for p in files):
        raise ValueError("Incomplete backup or wrong previous name")
    for src, dst in files.items():
        before, after = saved["files"][src.as_posix()]
        if digest(backup / "original" / src) != before:
            raise ValueError(f"Changed backup: {src}")
        if _status(root, src) and digest(root / src) not in ([before, after] if src == dst else [before]):
            raise ValueError(f"Changed original: {src}")
        if _status(root, dst) and digest(root / dst) not in ([before, after] if src == dst else [after]):
            raise ValueError(f"Changed destination: {dst}")
    (backup / "pending").touch()
    for src, dst in files.items():
        if not (root / src).exists() or src == dst:
            stage = backup / "restore" / src
            original = backup / "original" / src
            info = _status(root, stage.relative_to(root))
            if info:
                if info.st_nlink != 1 or digest(stage) != digest(original):
                    raise ValueError(f"Inspect interrupted restore: {stage}")
                verify_access(original, stage)
            else:
                _copy_verified(original, stage, backup)
            stage.replace(root / src)
        if src != dst:
            (root / dst).unlink(missing_ok=True)
    (backup / "pending").unlink()
    return files


def migrate(root, name, action="plan"):
    if not re.fullmatch("[a-z][a-z0-9]{0,39}", name):
        raise ValueError("Invalid previous name")
    for path in (BACKUP / "pending", Path("logs/server-control.lock"), Path("data/.check")):
        _status(root, path)
    check_offline(root, name)
    if action == "plan":
        return plan(root, name)
    backup = root / BACKUP
    with installation_control_lock(root):
        check_offline(root, name)
        if action == "rollback":
            return rollback(root, name)
        if action != "apply":
            raise ValueError("Unknown migration action")
        files = plan(root, name)
        if not files:
            return files
        backup.mkdir(mode=0o700, parents=True)
        inventory = {}
        for src, dst in files.items():
            original = backup / "original" / src
            _copy_verified(root / src, original, backup)
            stage = backup / "new" / dst
            stage.parent.mkdir(parents=True, exist_ok=True)
            if src == dst:
                archive(original, name, stage)
            else:
                _copy_verified(original, stage, backup)
            inventory[src.as_posix()] = [digest(original), digest(stage)]
        atomic_write_text(backup / "inventory.json", json.dumps({"name": name, "files": inventory}))
        (backup / "pending").touch()
        for src, dst in files.items():
            if digest(root / src) != inventory[src.as_posix()][0]:
                raise ValueError(f"Changed during migration: {src}")
            stage = backup / "new" / dst
            if src == dst:
                stage.replace(root / dst)
            else:
                (root / dst).parent.mkdir(parents=True, exist_ok=True)
                os.link(stage, root / dst)
                stage.unlink()
                (root / src).unlink()
        (backup / "pending").unlink()
        return files


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous-name", required=True)
    parser.add_argument("--action", choices=["plan", "apply", "rollback"], default="plan")
    args = parser.parse_args()
    for old, new in migrate(INSTALL_ROOT, args.previous_name, args.action).items():
        print(old, "->", new)
