"""发给对方的客户端程序。单独在 foxran-remote-assist 仓库里发布，这里只认写死的那一版：第一次用到时下载，核对后存在数据目录。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from pathlib import Path
from typing import Any, Optional

import httpx

from app.logger import setup_logger
from app.runtime import paths
from app.runtime.proxy import current_proxy

logger = setup_logger(__name__)

# 升级时两个一起改。校验值不对就不发给对方：这是要在别人电脑上跑的程序
VERSION = "3.4"
SHA256 = "3ca5af50f9f7f02b43001d4f16cde7c1b0884e3c2d5b7735d7ce1f33b7e336bd"
URL = f"https://github.com/Ainierheokami/foxran-remote-assist/releases/download/v{VERSION}/FoxranAssist.exe"
MAX_BYTES = 20_000_000
RETRY_SECONDS = 30.0  # 刚失败过就先不再去下，免得来一个请求就往外连一次
_lock = asyncio.Lock()
_checked: Any = None  # 核对过的那份文件的样子，没变就不用每次重算
_failed: Optional[tuple[float, str]] = None
_warming: set[asyncio.Task[None]] = set()


class Unavailable(Exception):
    """拿不到程序，内容可以直接给人看。"""


def cached() -> Path:
    return paths.DATA_DIR / "remote_assist_client" / f"FoxranAssist-{VERSION}.exe"


def _good(path: Path) -> bool:
    global _checked
    try:
        stat = path.stat()
        look = (path, SHA256, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
        if _checked != look:
            if hashlib.sha256(path.read_bytes()).hexdigest() != SHA256:
                return False
            _checked = look
    except OSError:
        return False
    return True


async def _download() -> bytes:
    proxy = (await asyncio.to_thread(current_proxy))[0]
    data = bytearray()
    async with httpx.AsyncClient(proxy=proxy or None, trust_env=False, follow_redirects=True, timeout=httpx.Timeout(30.0, connect=10.0)) as client:
        async with client.stream("GET", URL) as reply:
            reply.raise_for_status()
            async for chunk in reply.aiter_bytes():
                data += chunk
                if len(data) > MAX_BYTES:
                    raise Unavailable("下载到的程序大小不对")
    return bytes(data)


def _save(data: bytes, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(".part")
    part.write_bytes(data)
    os.replace(part, target)


async def ready() -> Path:
    """本机有就直接给，没有才下载；同时来几个人只下一次。"""
    global _failed
    target = cached()
    async with _lock:
        if await asyncio.to_thread(_good, target):
            return target
        if _failed and time.monotonic() - _failed[0] < RETRY_SECONDS:
            raise Unavailable(_failed[1])
        try:
            data = await _download()
        except httpx.HTTPError as exc:
            logger.warning("[远程协助] 下载客户端程序失败：%s", exc or type(exc).__name__)
            _failed = (time.monotonic(), f"服务器暂时拿不到程序，过一会儿再试。也可以从 {URL} 下载")
            raise Unavailable(_failed[1]) from exc
        if hashlib.sha256(data).hexdigest() != SHA256:
            logger.error("[远程协助] 客户端程序的校验值不对，没有保存：%s", URL)
            _failed = (time.monotonic(), "下载到的程序和记录的不一致，为安全起见没有提供")
            raise Unavailable(_failed[1])
        await asyncio.to_thread(_save, data, target)
        logger.info("[远程协助] 客户端程序 %s 已下载", VERSION)
        return target


def warm() -> None:
    """新建协助时先在后台备好，对方点下载就不用等。没成也不要紧，下载时会再试。"""
    async def go() -> None:
        try:
            await ready()
        except Unavailable:
            pass  # 原因 ready 里已经记了

    task = asyncio.create_task(go())
    _warming.add(task)
    task.add_done_callback(_warming.discard)
