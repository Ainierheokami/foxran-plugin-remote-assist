"""在宿主仓库里跑：``.venv/bin/python -m pytest <插件目录>/tests``。

``plugin`` 是整个插件包；``web`` 是接好路由的假网页兼假客户端，数据都在临时目录里。
"""

import asyncio
import importlib.util
import sys
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from starlette.exceptions import HTTPException as StarletteHTTPException

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
NAME = "remote_assist_plugin_under_test"
C = "/remote-assist/client"
ALL_ASK = dict.fromkeys(("folder", "screenshot", "run", "write_file", "control"), "ask")


def load():
    if NAME in sys.modules:
        return sys.modules[NAME]
    spec = importlib.util.spec_from_file_location(NAME, PLUGIN_ROOT / "__init__.py", submodule_search_locations=[str(PLUGIN_ROOT)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[NAME] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def plugin():
    return load()


@pytest.fixture
def web(plugin, tmp_path, monkeypatch):
    from app.api.endpoints.auth import get_current_user_id, require_auth
    from app.runtime import paths
    from app.server import custom_http_exception_handler

    api, broker, guard, notify, program, store = (sys.modules[f"{NAME}.backend.{name}"] for name in ("api", "broker", "guard", "notify", "program", "store"))
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path)
    monkeypatch.setattr(paths, "CONFIG_DIR", tmp_path / "config")
    for kept in ("_seen", "_waiting", "_allow", "_turn", "_told", "_polls"):
        monkeypatch.setattr(broker, kept, {})
    monkeypatch.setattr(broker, "POLL_SECONDS", 0.3)
    monkeypatch.setattr(program, "warm", lambda: None)
    monkeypatch.setattr(program, "_failed", None)
    for kept in (api._wrong, api._downloads, api._calls, store._alive, guard._marks):
        kept.clear()
    monkeypatch.setattr(notify, "_since", 0.0)
    made, woken = [], []

    async def fake_wake(assist, text):
        woken.append((assist["session_id"], text))

    monkeypatch.setattr(notify, "_wake", fake_wake)

    async def fake_session(request, user_id):
        made.append(request)

    monkeypatch.setattr(api, "create_session", fake_session)
    app = FastAPI()
    app.include_router(plugin.router)
    app.add_exception_handler(StarletteHTTPException, custom_http_exception_handler)  # 宿主会清空没登录的人看到的原因
    app.dependency_overrides[require_auth] = lambda: True
    app.dependency_overrides[get_current_user_id] = lambda: "admin"
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("8.8.8.8", 1)), base_url="http://test")
    client.made = made
    client.woken = woken  # 叫醒了哪个会话、说了什么；先等 told()
    client.app = app
    return client


async def join(web, code, allow=ALL_ASK, device="", **info):
    """客户那边：填配对码、点同意。返回之后要带的请求头。"""
    joined = await web.post(f"{C}/join", json={"code": code, "info": {"os": "Windows 11", **info}, "device": device, "allow": allow, "protocol": 2})
    assert joined.status_code == 200, joined.text
    return {"Authorization": f"Bearer {joined.json()['token']}"}


async def connect(web, allow=ALL_ASK, device="", **more):
    made = (await web.post("/api/v1/remote-assist", json={"name": "客户甲", "operator": "小林", **more})).json()
    return made, await join(web, made["code"], allow, device)


async def told(web):
    """等后台的叫醒都做完，取走到现在为止的。"""
    notify = sys.modules[f"{NAME}.backend.notify"]
    while notify._tasks:
        await asyncio.gather(*notify._tasks)
        await asyncio.sleep(0)
    said = list(web.woken)
    web.woken.clear()
    return said


async def answer(web, auth, allow=ALL_ASK, **result):
    """客户那边：取一件事，回结果。"""
    for _ in range(20):
        got = (await web.post(f"{C}/poll", json={"allow": allow}, headers=auth)).json()
        if got.get("op"):
            await web.post(f"{C}/result", json={"op_id": got["op"]["id"], **result}, headers=auth)
            return got["op"]
    raise AssertionError("没等到要做的事")
