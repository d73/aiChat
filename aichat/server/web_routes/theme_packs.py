"""Local theme files. The browser compiles the CSS before applying it."""
import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

MAX_BYTES = 10 * 1024 * 1024


def valid_name(name: str) -> bool:
    return bool(
        re.fullmatch(r'[^. <>:"/\\|?*\x00-\x1f][^<>:"/\\|?*\x00-\x1f]{0,175}\.css', name, re.I)
        and not re.match(r"^(con|prn|aux|nul|conin\$|conout\$|com[0-9¹²³]|lpt[0-9¹²³]) *\.", name, re.I)
    )


def write_pack(path: Path, data: bytearray):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            stream.write(data)
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def theme_router(data_directory):
    router = APIRouter(prefix="/api/theme-packs")

    def library(root: Annotated[Path, Depends(data_directory)]):
        root = root.resolve()
        # Standalone installations keep their own library.
        suite = next((base for base in root.parents
                      if (base / "themes/pre-installed").is_dir()
                      and (base / "TermGrid").is_dir() and (base / "aiChat").is_dir()), None)
        if suite is None:
            folders = (root / "theme-packs",)
            aliases = {}
        else:
            folders = (suite / "themes/pre-installed", suite / "themes/user-created")
            # Preserve browser selection names when old libraries differed.
            mapping = root / "theme-names.json"
            aliases = json.loads(mapping.read_text("utf8")) if mapping.is_file() else {}
        if any(p.resolve() != p or p.is_symlink() for p in folders):
            raise HTTPException(400, "Invalid theme folder")
        return folders, aliases

    def target(name: str, request: Request, store=Depends(library)):
        folders, aliases = store
        actual = aliases.get(name, name)
        if not valid_name(name) or not valid_name(actual):
            raise HTTPException(400, "Invalid theme filename")
        path = folders[-1] / actual
        if request.method == "GET" and not path.exists():
            path = folders[0] / actual
        if path.is_symlink() or path.resolve() != path:
            raise HTTPException(400, "Invalid theme filename")
        return path

    @router.get("")
    def names(store=Depends(library)):
        folders, aliases = store
        files = {p.name for directory in folders for p in directory.glob("*")
                 if valid_name(p.name) and not p.is_symlink() and p.is_file()
                 and p.stat().st_size <= MAX_BYTES}
        return sorted((files - aliases.keys()) | {
            name for name, actual in aliases.items() if actual in files and valid_name(name)
        })

    @router.get("/file")
    def read(path: Annotated[Path, Depends(target)]):
        if not path.is_file():
            raise HTTPException(404, "Theme not found")
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise HTTPException(413, "Theme exceeds 10 MiB")
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise HTTPException(400, "Expected UTF-8 CSS") from None

    @router.put("/file")
    async def install(request: Request, path: Annotated[Path, Depends(target)]):
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, "Theme exceeds 10 MiB")
            data.extend(chunk)
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(400, "Expected UTF-8 CSS") from None
        await run_in_threadpool(write_pack, path, data)
        return True

    @router.delete("/file")
    def remove(path: Annotated[Path, Depends(target)]):
        path.unlink(missing_ok=True)
        return True

    return router
