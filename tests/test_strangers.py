"""不登录就能碰到的地方：乱试、占位、塞大东西、发坏东西的人，都不能拖垮服务器，也不能连累正常的人。"""

import asyncio
import base64
import json
import sys
import time
from contextlib import suppress

import pytest
import pytest_asyncio
import uvicorn
import websockets
from conftest import ALL_ASK, C, NAME, Side, answer, connect, greet, join, load
from test_remote_assist import URL, fake_release, picture

load()
from remote_assist_plugin_under_test.backend import api, broker, config, limits, live, program, seal, store  # noqa: E402

pytestmark = pytest.mark.asyncio
PORT = 2431
GUESS = {"code": "AAAA-AAAA"}


def come_from(web, monkeypatch, address):
    monkeypatch.setattr(web._transport, "client", (address, 1))


async def made_code(web):
    return (await web.post(URL, json={"name": "甲", "operator": "乙"})).json()["code"]


async def test_guessing_all_at_once_does_not_get_more_tries(web):
    got = await asyncio.gather(*(web.post(f"{C}/look", json=GUESS) for _ in range(60)))
    assert sum(reply.status_code == 404 for reply in got) == config.RemoteAssistConfig().tries_per_source


async def test_one_ipv6_home_is_one_source(web, monkeypatch):
    seen = []
    for tail in range(1, 15):
        come_from(web, monkeypatch, f"2400:1:2:3::{tail}")
        seen.append((await web.post(f"{C}/look", json=GUESS)).status_code)
    assert seen.count(404) == 10
    come_from(web, monkeypatch, "2400:1:2:4::1")
    assert (await web.post(f"{C}/look", json=GUESS)).status_code == 404


async def test_nobody_can_lock_the_others_out(web, monkeypatch):
    code = await made_code(web)
    for address in ("127.0.0.1", "8.8.8.8"):
        come_from(web, monkeypatch, address)
        for _ in range(200):
            await web.post(f"{C}/look", json=GUESS)
    assert (await web.post(f"{C}/look", json={"code": code})).status_code == 429  # 乱试的那个
    for address in ("127.0.0.1", "9.9.9.9"):
        come_from(web, monkeypatch, address)
        assert (await web.post(f"{C}/look", json={"code": code})).status_code == 200


async def test_right_codes_and_malformed_requests_are_not_wrong_guesses(web):
    code = await made_code(web)
    for _ in range(15):
        assert (await web.post(f"{C}/look", json={"code": code})).status_code == 200
        assert (await web.post(f"{C}/join", json={"code": code}, raw=True)).status_code == 400  # 旧版程序
        assert (await web.post(f"{C}/look", content=b"{")).status_code == 400
    await join(web, code)


async def test_a_code_taken_by_many_at_once_opens_for_one(web, monkeypatch):
    code = await made_code(web)
    come_from(web, monkeypatch, "127.0.0.1")
    got = await asyncio.gather(*(web.post(f"{C}/join", json={"code": code}) for _ in range(20)))
    assert sorted({reply.status_code for reply in got}) == [200, 404] and sum(reply.status_code == 200 for reply in got) == 1


async def test_made_up_codes_and_tokens_do_not_touch_the_database(web, monkeypatch):
    made, auth = await connect(web)
    come_from(web, monkeypatch, "127.0.0.1")

    def opened():
        raise AssertionError("开库了")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_connect", opened)
        assert (await web.post(f"{C}/look", json=GUESS)).status_code == 404
        assert (await web.post(f"{C}/join", json={**GUESS})).status_code == 404
        assert (await web.post(f"{C}/poll", json={}, headers=Side("made-up", b"x"))).status_code == 410
    store._alive.clear()  # 重启之后原来的编号还认
    api._once.clear()
    assert (await web.post(f"{C}/poll", json={}, headers=auth)).status_code == 200


async def test_big_deep_and_broken_bodies(web):
    code = await made_code(web)
    assert (await web.post(f"{C}/look", content=b" " * 30_000)).status_code == 413
    deep = b'{"op_id":' + b"[" * 200_000
    assert (await web.post(f"{C}/look", content=deep[:15_000])).status_code == 400
    bad = {"code": code, "info": {"os": "Win \ud800", "user": "😀", "notice": "请重新登录"}}
    side = (await web.post(f"{C}/join", json=bad)).side
    assert store.by_sid(side.sid)[0]["info"] == {"os": "Win ?", "user": "😀"}  # notice 只有服务器自己能写
    assert (await web.post(f"{C}/result", content=deep)).status_code == 400
    assert (await web.post(f"{C}/poll", content=b"\xff")).status_code == 400
    assert (await web.post(f"{C}/poll", json={"have": 5}, headers=side)).status_code == 400


# ---- 中间的人 ----

async def test_the_middle_cannot_forge_replay_or_downgrade(web):
    made, side = await connect(web)
    await web.post(f"{C}/poll", json={"allow": ALL_ASK}, headers=side)
    waiting = asyncio.create_task(broker.ask(store.get(made["id"]), "run", {"command": "whoami", "timeout": 5}, title="看看", reason="看看"))
    await asyncio.sleep(0.05)
    op = (await web.post(f"{C}/poll", json={"allow": ALL_ASK}, headers=side)).json()["op"]
    good, _ = web.sealed("result", {"op_id": op["id"], "state": "done", "text": "真的"}, side)
    box = bytearray(base64.b64decode(good["box"]))
    box[40] ^= 1
    for name, body, status in (
        ("result", {**good, "box": base64.b64encode(box).decode()}, 403),  # 改一位
        ("result", {**good, "n": good["n"] + 1}, 403), ("leave", good, 403), ("poll", good, 403),  # 换编号、挪去别处用
        ("result", {**good, "box": ""}, 403), ("result", {**good, "box": "不是"}, 403),
        ("result", {"op_id": op["id"], "state": "done", "text": "假的"}, 400), ("poll", {"allow": dict.fromkeys(ALL_ASK, "always")}, 400),  # 不加密的老写法
        ("poll", web.sealed("poll", {}, Side(side.sid, b"x" * 32))[0], 403),  # 只知道编号
    ):
        assert (await web.post(f"{C}/{name}", json=body, raw=True)).status_code == status, name
    assert not waiting.done() and store.get(made["id"])["state"] == "connected"
    assert (await web.post(f"{C}/result", json=good, raw=True)).status_code == 200
    assert (await waiting)["text"] == "真的"
    assert (await web.post(f"{C}/result", json=good, raw=True)).status_code == 503  # 重放
    api._once.clear()  # 服务器重启后再放，也不行
    assert (await web.post(f"{C}/result", json=good, raw=True)).status_code == 503
    assert (await web.post(f"{C}/poll", json={}, headers=side)).status_code == 200


async def test_a_held_back_request_cannot_bring_old_permissions_back(web):
    made, side = await connect(web)
    old, _ = web.sealed("poll", {"allow": dict.fromkeys(ALL_ASK, "always")}, side)
    await web.post(f"{C}/poll", json={"allow": dict.fromkeys(ALL_ASK, "never")}, headers=side)
    assert (await web.post(f"{C}/poll", json=old, raw=True)).status_code == 200
    assert broker.allow(made["id"])["run"] == "never"


async def test_a_swapped_join_does_not_use_up_the_code(web):
    code = await made_code(web)
    key = web._key(code)
    tag = seal.tag(key)
    for body in ({"v": 3, "tag": tag, "pub": "AAAA", "box": "AAAA"}, {"v": 3, "tag": tag, "pub": "A" * 88, "box": seal.Box(seal.sub(key, "join")).close_json("join|" + "A" * 88, {})}):
        assert (await web.post(f"{C}/join", json=body, raw=True)).status_code == 403
    assert (await web.post(f"{C}/join", json={"code": code, "allow": ALL_ASK})).status_code == 200


async def test_the_end_is_told_under_seal_then_forgotten(web, monkeypatch):
    made, side = await connect(web)
    await broker.end(made["id"], "协助人结束了")
    got = await web.post(f"{C}/poll", json={}, headers=side)
    assert got.status_code == 410 and got.json()["detail"] == "协助人结束了"
    now = time.time()
    monkeypatch.setattr(store.time, "time", lambda: now + store.ENDED_SECONDS + 1)
    assert store.by_sid(side.sid) is None and side.link.hex().encode() not in b"".join(path.read_bytes() for path in store.paths.DATA_DIR.glob("remote_assist.db"))


async def test_one_token_holds_one_poll(web, monkeypatch):
    monkeypatch.setattr(broker, "POLL_SECONDS", 5.0)
    made, auth = await connect(web)
    polls = []
    for _ in range(6):
        polls.append(asyncio.create_task(web.post(f"{C}/poll", json={"allow": ALL_ASK}, headers=auth)))
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.5)  # 机器忙的时候，前面的收尾会慢一点
    assert [poll.done() for poll in polls] == [True] * 5 + [False]
    asked = asyncio.create_task(broker.ask(store.get(made["id"]), "query", {"name": "disks"}))
    op = (await asyncio.wait_for(polls[-1], 2)).json()["op"]  # 事交给最新的那个
    assert op["kind"] == "query" and all(poll.result().json()["op"] is None for poll in polls[:-1])
    await web.post(f"{C}/result", json={"op_id": op["id"], "state": "done", "text": "好"}, headers=auth)
    assert (await asked)["text"] == "好"


async def test_one_token_cannot_flood(web, monkeypatch):
    monkeypatch.setattr(broker, "POLL_SECONDS", 0.0)
    monkeypatch.setattr(api, "CALLS_A_MINUTE", 5)
    (_, auth), (_, other) = await connect(web), await connect(web)
    got = [(await web.post(f"{C}/poll", json={}, headers=auth)).status_code for _ in range(7)]
    assert got == [200] * 5 + [503] * 2  # 5xx 客户端会再试，不会丢结果
    assert (await web.post(f"{C}/poll", json={}, headers=other)).status_code == 200


@pytest.mark.parametrize("width,height,why", [(12_000, 12_000, "太大"), (65_000, 65_000, "不对")])
async def test_a_tiny_file_cannot_claim_a_huge_picture(web, width, height, why):
    made, auth = await connect(web)
    asked = asyncio.create_task(broker.ask(store.get(made["id"]), "screenshot", {}))
    op = (await web.post(f"{C}/poll", json={"allow": ALL_ASK}, headers=auth)).json()["op"]
    sent = {"op_id": op["id"], "state": "done", "image": base64.b64encode(picture(width, height)).decode()}
    refused = await web.post(f"{C}/result", json=sent, headers=auth)
    assert refused.status_code == 400 and why in refused.json()["detail"] and not store.images_size()
    asked.cancel()
    await asyncio.gather(asked, return_exceptions=True)


async def test_live_picture_claiming_to_be_huge_is_an_ordinary_failure():
    tool = sys.modules[f"{NAME}.backend.control_tool"]
    huge = b"\xff\xd8\xff\xc0\x00\x11\x08\xfd\xe8\xfd\xe8\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00\xff\xda\x00\x02"
    frame = live.Frame(n=1, at=0, w=16, h=16, rect=(0, 0, 1, 1), cursor=None, lost=False, pic=1, got=0, jpeg=huge)
    with pytest.raises(live.LiveError, match="大小不一样"):
        tool._fit(frame)


async def test_screenshots_stop_at_the_limit(web, monkeypatch):
    made, auth = await connect(web)
    monkeypatch.setattr(config, "load_config", lambda: config.RemoteAssistConfig(screenshots_mb=0))
    asked = asyncio.create_task(broker.ask(store.get(made["id"]), "screenshot", {}))
    await answer(web, auth, state="done", image=base64.b64encode(picture(4, 4)).decode())
    done = await asyncio.wait_for(asked, 2)
    assert done["state"] == "failed" and "满了" in done["text"] and not store.images_size()


async def test_only_so_many_assists_at_a_time(web):
    config.save_config(config.RemoteAssistConfig(max_open=2))
    first, _ = await connect(web)
    await made_code(web)
    full = await web.post(URL, json={"name": "甲", "operator": "乙"})
    assert full.status_code == 409 and len(web.made) == 2  # 没留下空会话
    await web.post(f"{URL}/{first['id']}/end")
    await made_code(web)


async def test_downloads_are_limited_by_source(web, monkeypatch):
    fake_release(monkeypatch, b"MZ1")
    config.save_config(config.RemoteAssistConfig(downloads_per_source=5, site_url="https://help.example.com"))
    url = f"{api.DOWNLOAD}/windows"
    got = [await web.get(url, headers={"x-forwarded-host": "evil.example"}) for _ in range(6)]
    assert [reply.status_code for reply in got] == [200] * 5 + [429] and "十分钟" in got[-1].json()["detail"]
    assert "help.example.com" in got[0].headers["content-disposition"]  # 填了网址就不看请求头
    come_from(web, monkeypatch, "9.9.9.9")
    with api._downloading.hold("", 99, 99), suppress(limits.Busy):
        monkeypatch.setattr(config, "load_config", lambda: config.RemoteAssistConfig(downloads_at_once=1))
        assert (await web.get(url)).status_code == 503
    assert (await web.get(url)).status_code == 200 and not api._downloading._held


async def test_the_program_is_hashed_once(web, monkeypatch):
    fake_release(monkeypatch, b"MZ1")
    await program.ready()
    await program.ready()
    monkeypatch.setattr(program.hashlib, "sha256", None)
    await program.ready()


async def test_memory_for_sources_is_bounded(monkeypatch):
    monkeypatch.setattr(limits, "MAX_SOURCES", 3)
    tally = limits.Tally(60)
    for who in "abcde":
        tally.add(who)
    assert [tally.count(who) for who in "abcde"] == [0, 0, 1, 1, 1]


# ---- 真的起服务 ----

@pytest_asyncio.fixture
async def served(web, monkeypatch):
    monkeypatch.setattr(broker, "live_for", live.live_for)
    monkeypatch.setattr(broker, "end_live", live.end_for)
    server = uvicorn.Server(uvicorn.Config(web.app, host="127.0.0.1", port=PORT, log_config=None))
    serving = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    yield web
    await live.shutdown()
    server.should_exit = True
    await serving


def socket(who=""):
    """反向代理带来的真实地址；不给就是代理没带。"""
    return websockets.connect(f"ws://127.0.0.1:{PORT}{live.PATH}", additional_headers={"X-Forwarded-For": who} if who else {})


async def closed(ws):
    with suppress(websockets.ConnectionClosed):
        await asyncio.wait_for(ws.recv(), 3)
    return ws.close_code


async def test_a_half_sent_body_is_given_up(served, monkeypatch):
    monkeypatch.setattr(api, "SMALL", (16_000, 0.3))
    reader, writer = await asyncio.open_connection("127.0.0.1", PORT)
    writer.write(f"POST {C}/look HTTP/1.1\r\nHost: a\r\nContent-Length: 100\r\n\r\n{{".encode())
    assert b" 408 " in await asyncio.wait_for(reader.readline(), 3)
    writer.close()


@pytest.mark.parametrize("who,most", [("", "MAX_GREETING"), ("8.8.8.8", "GREETING_EACH")])
async def test_silent_connections_do_not_keep_others_out(served, who, most):
    made, auth = await connect(served, dict.fromkeys(ALL_ASK, "always"))
    broker.touch(made["id"])
    room = getattr(live, most)
    silent = [await socket(who) for _ in range(room)]
    starting = asyncio.create_task(live.start(store.get(made["id"])))
    await asyncio.sleep(0.05)
    async with socket(who) as ws:
        line = await greet(ws, auth, live.current(made["id"]).id)
        assert line.open(await asyncio.wait_for(ws.recv(), 3))["t"] == "start"
        assert await closed(silent[0]) == 1013 and len(live._greeting) == room - 1
        starting.cancel()
        await asyncio.gather(starting, return_exceptions=True)
    await asyncio.gather(*(ws.close() for ws in silent))
    await asyncio.sleep(0.1)
    assert not live._greeting


@pytest.mark.parametrize("said", ['{"t":"hello","sid":"\\ud800","id":"1","a":""}', "[" * 4000, '{"t":"hello","sid":1,"a":2}', b"\0"])
async def test_a_bad_hello_is_turned_away(served, said, caplog):
    await connect(served)
    async with socket() as ws:
        await ws.send(said)
        assert await closed(ws) == 1008
    assert not live._greeting and "Traceback" not in caplog.text


async def test_turning_it_off_sends_the_waiting_ones_away(served):
    async with socket() as ws:
        await asyncio.sleep(0.05)
        started = time.monotonic()
        await live.shutdown()
        assert await closed(ws) == 1013 and time.monotonic() - started < 2


# ---- 哪些不用登录、停用后还剩什么 ----

OPEN = {f"{C}/look", f"{C}/join", f"{C}/poll", f"{C}/result", f"{C}/leave", f"{C}/back", f"{api.DOWNLOAD}/windows", f"{api.DOWNLOAD}/start", live.PATH,
        *(f"{api.FEED}/{name}" for name in ("list", "start", "windows", "frame", "stop", "control", "act", "hold", "caller"))}  # feed 自己验令牌，见 test_feed.py


async def test_everything_else_needs_a_login(plugin):
    from app.api.endpoints.auth import require_auth
    from app.utils.route_utils import leaf_routes

    def needs_login(route):
        return any(item.call is require_auth for item in getattr(getattr(route, "dependant", None), "dependencies", ()))

    routes = list(leaf_routes(plugin.router.routes))
    assert {path for path, route in routes if not needs_login(route)} == OPEN
    assert len(routes) > len(OPEN) + 8


async def test_turning_it_off_removes_every_way_in(web):
    """宿主停用插件时按模块撤路由，这里走它的同一段。"""
    from app.utils.route_utils import remove_routes, route_paths

    assert OPEN <= route_paths(web.app.router.routes)
    remove_routes(web.app.router, lambda endpoint: endpoint.__module__.startswith(NAME))
    assert not any("remote" in path for path in route_paths(web.app.router.routes))
    assert (await web.post(f"{C}/look", json=GUESS)).status_code == 404
    # 同一个 router 之后还要给别的测试用
    assert OPEN <= route_paths(load().router.routes)


async def test_the_address_cannot_be_made_up():
    from starlette.requests import HTTPConnection
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    async def seen(peer, *forwarded):
        got = []

        async def app(scope, receive, send):
            got.append(limits.source(HTTPConnection(scope)))

        headers = [(b"x-forwarded-for", value.encode()) for value in forwarded]
        await ProxyHeadersMiddleware(app, "127.0.0.1")({"type": "http", "client": (peer, 1), "headers": headers, "scheme": "http"}, None, None)
        return got[0]

    assert await seen("9.9.9.9", "8.8.8.8") == "9.9.9.9"  # 直连的，头不算
    assert await seen("127.0.0.1", "1.1.1.1, 8.8.8.8") == "8.8.8.8"  # nginx 追加在最后的才算
    assert await seen("127.0.0.1", "::ffff:8.8.8.8") == "8.8.8.8"
    assert await seen("127.0.0.1") == await seen("127.0.0.1", "192.168.1.9") == await seen("127.0.0.1", "x") == ""
