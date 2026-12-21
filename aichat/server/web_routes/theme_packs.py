"""Local theme files. The browser compiles the CSS before applying it."""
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

    def folder(root: Annotated[Path, Depends(data_directory)]):
        directory = root / "theme-packs"
        if directory.resolve() != root.resolve() / "theme-packs" or directory.is_symlink():
            raise HTTPException(400, "Invalid theme folder")
        return directory

    def target(name: str, directory: Annotated[Path, Depends(folder)]):
        if not valid_name(name) or (directory / name).is_symlink():
            raise HTTPException(400, "Invalid theme filename")
        return directory / name

    @router.get("")
    def names(directory: Annotated[Path, Depends(folder)]):
        return sorted(p.name for p in directory.glob("*") if valid_name(p.name)
                      and not p.is_symlink() and p.is_file() and p.stat().st_size <= MAX_BYTES)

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
