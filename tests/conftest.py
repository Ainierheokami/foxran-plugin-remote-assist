"""在宿主仓库里跑：``.venv/bin/python -m pytest <插件目录>/tests``。

``plugin`` 是整个插件包；``web`` 是接好路由的假网页兼假客户端，数据都在临时目录里。
"""

import asyncio
import base64
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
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


def sealing():
    return sys.modules[f"{NAME}.backend.seal"]


class Side:
    """客户那边连上以后手里的东西：编号、钥匙、请求数到第几个。"""

    def __init__(self, sid, link):
        self.sid, self.link, self.n = sid, link, 0


class Browser(httpx.AsyncClient):
    """网页和客户的程序共用。发给 client/* 的 json 按协议封好，回来的解开；headers 传 join() 给的。

    raw=True 原样发，用来装成乱发的人和中间的人。"""

    async def post(self, url, *, raw=False, **kwargs):
        name = str(url).removeprefix(C + "/")
        if raw or not str(url).startswith(C) or "json" not in kwargs:
            return await super().post(url, **kwargs)
        return await getattr(self, f"_{name}" if name in ("look", "join") else "_call")(name, kwargs["json"], kwargs.get("headers"))

    _keys = {}  # 算一次要零点几秒，同一个码不重复算

    @classmethod
    def _key(cls, code):
        if code not in cls._keys:
            cls._keys[code] = cls._stretch(code)
        return cls._keys[code]

    @staticmethod
    def _stretch(code):
        return sealing().stretch("".join(char for char in code.upper() if char.isalnum()))

    @staticmethod
    def _opened(got, key, aad):
        if got.status_code != 200:
            return got
        said = sealing().Box(key).open_json(aad, got.json()["box"])
        return httpx.Response(410, json={"detail": said["over"]}) if "over" in said else httpx.Response(200, json=said)

    async def _look(self, _name, said, _side):
        seal, key = sealing(), self._key(said["code"])
        return self._opened(await super().post(f"{C}/look", json={"v": 3, "tag": seal.tag(key), "n": "a" * 32}), seal.sub(key, "look"), "look|" + "a" * 32)

    async def _join(self, _name, said, _side):
        seal, key = sealing(), self._key(said.pop("code"))
        mine = ec.generate_private_key(ec.SECP256R1())
        pub = base64.b64encode(mine.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)).decode()
        got = await super().post(f"{C}/join", json={"v": 3, "tag": seal.tag(key), "pub": pub, "box": seal.Box(seal.sub(key, "join")).close_json(f"join|{pub}", said)})
        if got.status_code != 200:
            return got
        theirs = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), base64.b64decode(got.json()["pub"]))
        link = seal.sub(key, f"session|{pub}|{got.json()['pub']}|{hashlib.sha256(mine.exchange(ec.ECDH(), theirs)).hexdigest()}")
        opened = self._opened(got, seal.sub(link, "joined"), "joined")
        opened.side = Side(opened.json()["sid"], link)
        return opened

    async def _call(self, name, said, side):
        body, aad = self.sealed(name, said, side)
        return self._opened(await super().post(f"{C}/{name}", json=body), sealing().sub(side.link, "s2c"), aad)

    @staticmethod
    def sealed(name, said, side, n=None):
        """封好的请求，和它的 aad。"""
        seal, side.n = sealing(), n or side.n + 1
        aad = f"{name}|{side.sid}|{side.n}"
        return {"sid": side.sid, "n": side.n, "box": seal.Box(seal.sub(side.link, "c2s")).close_json(aad, said)}, aad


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
    for kept in ("_seen", "_waiting", "_allow", "_turn", "_told", "_polls", "_doing"):
        monkeypatch.setattr(broker, kept, {})
    monkeypatch.setattr(broker, "POLL_SECONDS", 0.3)
    monkeypatch.setattr(program, "warm", lambda: None)
    monkeypatch.setattr(program, "_failed", None)
    for kept in (api._wrong, api._downloads, api._calls, store._alive, api._once, guard._marks,
                 sys.modules[f"{NAME}.backend.rules"]._whose, sys.modules[f"{NAME}.backend.caller"]._tickets):
        kept.clear()
    monkeypatch.setattr(notify, "_since", 0.0)
    made, woken = [], []

    async def fake_wake(assist, text, recheck=None):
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
    client = Browser(transport=httpx.ASGITransport(app=app, client=("8.8.8.8", 1)), base_url="http://test")
    client.made = made
    client.woken = woken  # 叫醒了哪个会话、说了什么；先等 told()
    client.app = app
    return client


async def join(web, code, allow=ALL_ASK, device="", **info):
    """客户那边：填配对码、点同意。返回之后每次要带的 Side。"""
    joined = await web.post(f"{C}/join", json={"code": code, "info": {"os": "Windows 11", **info}, "device": device, "allow": allow})
    assert joined.status_code == 200, joined.text
    return joined.side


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


class Line:
    """客户那头的实时通道。方向和服务器那边相反，所以自己数。"""

    def __init__(self, side, live_id, a, b):
        seal = sealing()
        key, both = seal.sub(side.link, "live"), f"{side.sid}|{live_id}|{a}|{b}"
        self._up, self._down, self.sent, self.got = seal.Box(seal.sub(key, "up|" + both)), seal.Box(seal.sub(key, "down|" + both)), 0, 0

    def close(self, data, kind=0):
        self.sent += 1
        return self._up.close((self.sent - 1).to_bytes(8, "big"), bytes([kind]) + data)

    def open(self, data):
        self.got += 1
        return json.loads(self._down.open((self.got - 1).to_bytes(8, "big"), data)[1:])


async def greet(ws, side, live_id):
    await ws.send(json.dumps({"t": "hello", "sid": side.sid, "id": live_id, "a": "a" * 32}))
    line = Line(side, live_id, "a" * 32, json.loads(await ws.recv())["b"])
    await ws.send(line.close(b'{"t":"here"}'))
    return line
