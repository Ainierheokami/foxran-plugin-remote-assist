"""只看的一场：网页缩略图和本机接口。假客户端和服务用 test_live.py 的。"""

import asyncio
import io
import logging
import time

import pytest
import test_live
from conftest import ALL_ASK, load
from fastapi import Request
from PIL import Image
from test_live import DESKTOP, stage, until, use  # noqa: F401  后两个是 fixture 和它要的

load()
from remote_assist_plugin_under_test.backend import api, config, feed, live  # noqa: E402

pytestmark = pytest.mark.asyncio
FEED = "/remote-assist/feed"
NAMES = ("list", "start", "windows", "frame", "stop", "caller")
SETTINGS = "/api/v1/plugins/remote_assist"


@pytest.fixture(autouse=True)
def apart(monkeypatch):
    """换个端口，和 test_live.py 能同时跑；常量改小，不真等三十秒。"""
    monkeypatch.setattr(test_live, "PORT", 2441)
    monkeypatch.setattr(test_live, "URL", "ws://127.0.0.1:2441/remote-assist/live")
    monkeypatch.setattr(feed, "TICK_SECONDS", 0.05)
    monkeypatch.setattr(live, "WATCH_SECONDS", 0.05)
    monkeypatch.setattr(api, "WATCH_SECONDS", 0.3)
    yield
    feed._feeds.clear()


def come_from(web, address):
    web._transport.client = (address, 1)


class Local:
    """同一台机器上的程序。"""

    def __init__(self, web, token):
        self.web, self.headers = web, {"X-Feed-Token": token}

    async def __call__(self, name, **body):
        return await self.web.post(f"{FEED}/{name}", json=body, headers=self.headers)


@pytest.fixture
def local(web):
    come_from(web, "127.0.0.1")
    config.save_config(config.RemoteAssistConfig(feed_enabled=True))
    return Local(web, config.load_config().feed_token)


@pytest.fixture
def scene(stage, web, monkeypatch):  # noqa: F811
    """协助连着；结束协助时走的是插件真正登记的那个。"""
    from app.api.endpoints.auth import require_auth

    def logged_in(request: Request):
        request.state.authed = True  # 宿主中间件会记这个，登录过的人才看得到原因

    web.app.dependency_overrides[require_auth] = logged_in
    monkeypatch.setattr(stage.broker, "end_live", feed.end_for)
    stage.id = stage.assist["id"]
    stage.page = f"/api/v1/remote-assist/{stage.id}"
    stage.asked = lambda: [m for m in stage.client.said if m["t"] == "start"]
    stage.now = lambda: live.current(stage.id)
    stage.ready = lambda: stage.now() is not None and stage.now().state == "ready" and stage.now().frame is not None
    return stage


# ---- 门 ----

async def test_the_host_lets_only_these_through(plugin):
    from app.api import public_paths

    public_paths.register_public_webhook(api.FEED, owner="feed-test")
    try:
        assert all(public_paths.is_registered_webhook(f"{FEED}/{name}") for name in NAMES)
        for other in (f"{FEED}/a/start", f"{FEED}er/list", "/remote-assist", "/remote-assist/other", "/api/v1/remote-assist", f"/api{FEED}/list"):
            assert not public_paths.is_registered_webhook(other), other
        assert not public_paths.is_registered_public_get(f"{FEED}/list")
    finally:
        public_paths.unregister_owner("feed-test")


@pytest.mark.parametrize("name", NAMES)
async def test_every_door_checks(web, name):
    url, body = f"{FEED}/{name}", {"id": "没有这个"}

    async def knock(**headers):
        return (await web.post(url, json=body, headers=headers)).status_code

    come_from(web, "127.0.0.1")
    assert await knock() == 404  # 没打开
    config.save_config(config.RemoteAssistConfig(feed_enabled=True))
    token = config.load_config().feed_token
    good = {"X-Feed-Token": token}
    assert len(token) >= 43 and await knock(**good) not in (401, 403)
    assert await knock() == await knock(**{"X-Feed-Token": "x" * 43}) == await knock(Authorization=f"Bearer {token}") == 401
    for header in ("X-Forwarded-For", "X-Real-IP", "Forwarded", "X-Forwarded-Proto"):
        assert await knock(**good, **{header: "127.0.0.1"}) == 403
    assert (await web.post(url, content=b"{", headers={})).status_code == 401  # 没验过之前不读内容
    for address in ("8.8.8.8", "192.168.1.9", "::ffff:192.168.1.9", "testclient"):
        come_from(web, address)
        assert await knock(**good) == 403, address
    for address in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        come_from(web, address)
        assert await knock(**good) not in (401, 403), address
    config.save_config(config.load_config().model_copy(update={"feed_lan": True}))
    for address, allowed in (("192.168.1.9", True), ("10.1.1.1", True), ("fd00::5", True), ("8.8.8.8", False), ("169.254.1.1", False)):
        come_from(web, address)
        assert (await knock(**good) != 403) is allowed, address
    come_from(web, "192.168.1.9")
    assert await knock() == 401 and await knock(**good, **{"X-Forwarded-For": "192.168.1.9"}) == 403


async def test_no_token_means_nobody(web):
    come_from(web, "127.0.0.1")
    path = config._path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("feed_enabled: true\n", encoding="utf-8")  # 直接改文件打开的
    assert (await web.post(f"{FEED}/list", json={}, headers={"X-Feed-Token": ""})).status_code == 401
    config.ensure_token()
    token = config.load_config().feed_token
    assert token and (await web.post(f"{FEED}/list", json={}, headers={"X-Feed-Token": token})).json() == {"sources": []}


async def test_token_settings(web, caplog):
    caplog.set_level(logging.DEBUG)
    assert (await web.get(f"{SETTINGS}/config")).json()["config"]["feed_token"] == ""
    opened = (await web.post(f"{SETTINGS}/config", json={"config": {"feed_enabled": True, "feed_token": "自己填的"}})).json()
    first = opened["config"]["feed_token"]
    assert len(first) >= 43
    renewed = (await web.post(f"{SETTINGS}/feed-token")).json()
    second = renewed["config"]["feed_token"]
    assert set(renewed) == set(opened) and second != first and renewed["config"]["feed_enabled"]
    kept = (await web.post(f"{SETTINGS}/config", json={"config": opened["config"]})).json()  # 开着的旧页面又保存了一次
    assert kept["config"]["feed_token"] == second == config.load_config().feed_token
    assert not any(token in caplog.text or token in repr(config.load_config()) for token in (first, second))
    assert second not in (await web.get(api.DEBUG)).text


# ---- 看 ----

async def test_the_whole_way(scene, web, local):
    assert (await local("frame", id=scene.id)).status_code == 404
    listed = (await local("list")).json()["sources"]
    assert listed == [{"id": scene.id, "name": "客户甲", "online": True, "screen": "always", "live": None, "error": ""}]
    begun = await local("start", id=scene.id)
    assert begun.status_code == 202 and begun.json() == {"state": "calling"}
    early = await local("frame", id=scene.id)
    assert early.status_code == 409 and set(early.json()) == {"detail", "state"}
    assert (await local("windows", id=scene.id)).status_code == 409
    await until(scene.ready)
    assert (await local("start", id=scene.id)).json() == {"state": "ready"}  # 再要一次不会再问对方
    assert len(scene.asked()) == 1 and scene.asked()[0]["control"] is False
    assert scene.asked()[0]["view"] == {"mode": "screen", "fps": 15, "max": 1920, "quality": 80}
    got = await local("frame", id=scene.id)
    assert got.status_code == 200 and got.headers["content-type"] == "image/jpeg"
    assert Image.open(io.BytesIO(got.content)).size == (1920, 1080)
    assert got.headers["x-size"] == "1920,1080" and got.headers["x-rect"] == ",".join(map(str, DESKTOP))
    assert int(got.headers["x-age-ms"]) < 5000 and "x-cursor" not in got.headers
    number = int(got.headers["x-frame"])
    assert (await local("frame", id=scene.id, after=number, wait=0.2)).status_code == 204
    waiting = asyncio.create_task(local("frame", id=scene.id, after=number, wait=5))
    await asyncio.sleep(0.1)
    scene.client.box[0] += 200
    assert int((await waiting).headers["x-frame"]) > number
    seen = (await local("windows", id=scene.id)).json()
    assert [item["title"] for item in seen["windows"]] == ["打印机", "新开的窗口"]
    assert (await local("list")).json()["sources"][0]["live"] == {"state": "ready", "purpose": "watch"}
    for wrong in ({"wait": 9}, {"wait": -1}, {"after": "x"}):
        assert (await local("frame", id=scene.id, **wrong)).status_code == 400
    assert (await local("stop", id=scene.id)).status_code == 200
    assert scene.now() is None and (await local("frame", id=scene.id)).status_code == 404
    await until(lambda: scene.client.said[-1]["t"] == "stop")
    assert not list(scene.store.folder(scene.id).glob("*"))


async def test_the_page(scene, web):
    asked = await web.post(f"{scene.page}/live/watch")
    assert asked.status_code == 200
    assert {key: asked.json()["live"][key] for key in ("state", "purpose", "control")} == {"state": "calling", "purpose": "watch", "control": False}
    await until(scene.ready)
    frame = await web.get(f"{scene.page}/live/frame")
    assert Image.open(io.BytesIO(frame.content)).size == (640, 360)
    assert scene.asked()[0]["view"] == {"mode": "screen", "fps": 2, "max": 640, "quality": 50}
    assert (await web.request("DELETE", f"{scene.page}/live/watch")).status_code == 200
    shown = (await web.get(scene.page)).json()
    assert shown["live"] is None and shown["watch_error"] == ""


async def test_no_permission_or_not_there(scene, web, local):
    scene.broker.set_allow(scene.id, {**ALL_ASK, "screenshot": "never"})
    for refused in (await local("start", id=scene.id), await web.post(f"{scene.page}/live/watch")):
        assert refused.status_code == 409 and "看屏幕" in refused.json()["detail"]
    assert (await local("list")).json()["sources"][0]["screen"] == "never"
    scene.broker.set_allow(scene.id, dict.fromkeys(ALL_ASK, "always"))
    for view in ({"mode": "cursor"}, {"mode": "window"}, {"fps": 100}):
        assert (await local("start", id=scene.id, view=view)).status_code == 409
    scene.client.job.cancel()
    scene.broker._seen.clear()
    assert "没连着" in (await web.post(f"{scene.page}/live/watch")).json()["detail"]
    assert (await local("start", id="没有")).status_code == 404 and not scene.client.said


async def test_refused_says_why_until_asked_again(scene, web, local):
    scene.client.answer = "refused"
    await web.post(f"{scene.page}/live/watch")
    await until(lambda: feed.error(scene.id))
    assert "没有同意" in (await web.get(scene.page)).json()["watch_error"]
    assert "没有同意" in (await local("list")).json()["sources"][0]["error"]
    scene.client.answer = "silent"
    assert (await web.post(f"{scene.page}/live/watch")).json()["live"]
    assert (await web.get(scene.page)).json()["watch_error"] == ""
    await until(lambda: scene.now().state == "asking")
    await web.request("DELETE", f"{scene.page}/live/watch")  # 对方还没点就不看了：弹窗收掉，不算出错
    await until(lambda: not feed._tasks)
    assert scene.now() is None and feed.error(scene.id) == ""


async def test_nobody_answers(scene, web, monkeypatch):
    monkeypatch.setattr(live, "ASK_SECONDS", 0.2)
    scene.client.answer = "silent"
    await web.post(f"{scene.page}/live/watch")
    await until(lambda: feed.error(scene.id))
    assert "没有点同意" in feed.error(scene.id) and scene.now() is None


async def test_something_unexpected_is_told(scene, web, monkeypatch, caplog):
    async def broken(*_args, **_kwargs):
        raise RuntimeError("坏了")

    monkeypatch.setattr(live, "start", broken)
    await web.post(f"{scene.page}/live/watch")
    await until(lambda: feed.error(scene.id))
    assert "出错" in feed.error(scene.id) and "坏了" in caplog.text
    await until(lambda: not feed._tasks)


async def test_stops_when_nobody_looks(scene, web, monkeypatch):
    monkeypatch.setattr(feed, "KEEP_SECONDS", 0.6)
    await web.post(f"{scene.page}/live/watch")
    await until(scene.ready)
    now = scene.now()
    now._used -= 10 * live.IDLE_SECONDS  # 原来那条“太久没动静”不管它
    for _ in range(6):
        await web.get(f"{scene.page}/live/frame", params={"after": 10 ** 9})
        await asyncio.sleep(0.05)
    assert now.state == "ready"
    left = time.monotonic()
    await until(lambda: now.state == "ended")
    assert time.monotonic() - left > 0.3 and "没有人在看" in now.reason and feed.error(scene.id) == ""


async def test_two_watchers_share_the_better_picture(scene, web, local):
    # 同时来要，只开一场、只问一次
    await asyncio.gather(web.post(f"{scene.page}/live/watch"), local("start", id=scene.id), local("start", id=scene.id))
    await until(scene.ready)
    now = scene.now()
    await until(lambda: now.view["max"] == 1920)  # 谁先到不一定，先按小的开了也会换成大的
    assert len(scene.asked()) == 1
    window = {"mode": "window", "window": "0x50a2", "max": 400, "fps": 1, "quality": 30}
    assert (await local("start", id=scene.id, view=window)).status_code == 202
    await until(lambda: now.view == {"mode": "window", "window": "0x50a2", "max": 640, "fps": 2, "quality": 50})  # 范围听本机的，规格取高的
    await until(lambda: now.same_view(now.frame))
    assert (await local("frame", id=scene.id)).headers["x-rect"] == "400,200,800,600"
    await local("start", id=scene.id, view={**window, "window": "0x1"})
    await until(lambda: feed.error(scene.id))
    assert "没有这个窗口" in feed.error(scene.id) and now.state == "ready" and now.view["window"] == "0x50a2"
    await local("stop", id=scene.id)
    await until(lambda: now.view == {"mode": "screen", "max": 640, "fps": 2, "quality": 50})
    assert scene.now() is now and len(scene.asked()) == 1  # 走了一个不停，也不用重新同意
    await local("start", id=scene.id)
    await web.request("DELETE", f"{scene.page}/live/watch")
    assert scene.now() is now
    await local("stop", id=scene.id)
    assert now.state == "ended"


# ---- 和 agent ----

@pytest.mark.parametrize("when", ["ready", "asking"])
async def test_agent_takes_over(scene, web, local, use, when):  # noqa: F811
    if when == "asking":
        scene.client.answer = "silent"
    await local("start", id=scene.id)
    await web.post(f"{scene.page}/live/watch")
    await until(scene.ready if when == "ready" else lambda: scene.now().state == "asking")
    old, number = scene.now(), 0
    if when == "ready":
        number = int((await local("frame", id=scene.id)).headers["x-frame"])
        assert "先 start" in (await use("look")).error  # 只看的那场不是她的
        assert not (await use("stop")).success and scene.now() is old
    scene.client.answer = "ready"
    started = await use("start", title="设默认打印机")
    assert started.success, started.error
    now = scene.now()
    assert old.state == "ended" and now.purpose == "control" and now.control and feed.error(scene.id) == ""
    await until(lambda: not feed._tasks)
    # 看的人直接接着看，编号不和上一场撞；不改她的画面，也不算有人在用
    view, used = now.view, now._used
    got = await local("frame", id=scene.id, after=number)
    assert got.status_code == 200 and int(got.headers["x-frame"]) > number and got.headers["x-size"] == "1280,720"
    assert (await web.get(f"{scene.page}/live/frame")).status_code == 200
    assert (await local("start", id=scene.id, view={"mode": "window", "window": "0x50a2"})).json() == {"state": "ready"}
    assert (await web.post(f"{scene.page}/live/watch")).json()["live"]["purpose"] == "control"
    assert (await local("windows", id=scene.id)).status_code == 200
    assert now.view == view and now._used == used
    await local("stop", id=scene.id)
    await web.request("DELETE", f"{scene.page}/live/watch")
    assert scene.now() is now and now.state == "ready"
    with pytest.raises(live.LiveError, match="已经有一场"):
        await scene.begin()


async def test_agent_start_that_cannot_work_leaves_it_alone(scene, web):
    await web.post(f"{scene.page}/live/watch")
    await until(scene.ready)
    now = scene.now()
    scene.broker.set_allow(scene.id, {**ALL_ASK, "screenshot": "never"})
    with pytest.raises(live.LiveError):
        await scene.begin()
    assert scene.now() is now and now.state == "ready"


# ---- 收尾 ----

async def test_asking_again_right_after_it_stopped(scene, web):
    await web.post(f"{scene.page}/live/watch")
    await until(scene.ready)
    old = scene.now()
    old.stop("对方停了")  # 管它的任务还没来得及知道
    await feed.want(scene.store.get(scene.id), feed.PAGE)
    now = scene.now()
    assert now is not None and now is not old
    await until(scene.ready)
    assert scene.now() is now and feed.error(scene.id) == "" and len(feed._tasks) == 1


async def test_stop_button_and_the_other_side_stopping(scene, web):
    await web.post(f"{scene.page}/live/watch")
    await until(scene.ready)
    assert (await web.post(f"{scene.page}/live/stop")).status_code == 200
    await until(lambda: not feed._tasks)
    assert scene.now() is None and feed.error(scene.id) == ""
    await web.post(f"{scene.page}/live/watch")
    await until(scene.ready)
    await scene.client.say(t="bye", text="对方点了停止")
    await until(lambda: feed.error(scene.id))
    assert "对方点了停止" in feed.error(scene.id)


@pytest.mark.parametrize("how", ["refused", "bye"])
async def test_a_no_is_not_asked_again_by_a_program(scene, web, local, monkeypatch, how):
    async def said_no():
        """本机程序来要，对方不让看。"""
        scene.client.answer = "refused" if how == "refused" else "ready"
        assert (await local("start", id=scene.id)).status_code == 202
        if how == "bye":
            await until(scene.ready)
            await scene.client.say(t="bye", text="对方点了停止")
        await until(lambda: scene.now() is None)

    await said_no()
    asked = len(scene.asked())
    for _ in range(3):
        again = await local("start", id=scene.id)
        assert again.status_code == 409 and again.json()["detail"] == "对方停止了共享，过几分钟再要，或者在网页上重新点看画面"
    assert len(scene.asked()) == asked and scene.now() is None
    scene.client.answer = "ready"
    assert (await web.post(f"{scene.page}/live/watch")).status_code == 200  # 人在网页上点的不受限
    await until(scene.ready)
    await web.request("DELETE", f"{scene.page}/live/watch")
    assert (await local("start", id=scene.id)).status_code == 202  # 限制也跟着清了
    await local("stop", id=scene.id)
    await said_no()
    live.declined[scene.id] -= feed.DECLINED_SECONDS
    scene.client.answer = "ready"
    assert (await local("start", id=scene.id)).status_code == 202  # 过了五分钟


@pytest.mark.parametrize("how", ["nobody looks", "gone", "agent"])
async def test_other_endings_can_be_asked_again(scene, web, local, monkeypatch, how):
    await local("start", id=scene.id)
    await until(scene.ready)
    now = scene.now()
    if how == "nobody looks":
        monkeypatch.setattr(feed, "KEEP_SECONDS", 0.0)
    elif how == "gone":
        monkeypatch.setattr(live, "LOST_SECONDS", 0.0)
        scene.client.ws.transport.abort()
    else:
        (await scene.begin()).stop()
    await until(lambda: now.state == "ended")
    monkeypatch.setattr(feed, "KEEP_SECONDS", 30.0)
    assert (await local("start", id=scene.id)).status_code == 202


@pytest.mark.parametrize("answer", ["ready", "silent"])
async def test_ending_the_assist(scene, web, answer):
    scene.client.answer = answer
    await web.post(f"{scene.page}/live/watch")
    await until(scene.ready if answer == "ready" else lambda: scene.now().state == "asking")
    await web.post(f"{scene.page}/end")
    await until(lambda: not feed._tasks)
    assert scene.now() is None and scene.id not in feed._feeds and scene.id not in live._pics
    assert (await web.post(f"{scene.page}/live/watch")).status_code == 409


@pytest.mark.parametrize("answer", ["ready", "silent"])
async def test_turning_the_plugin_off(scene, web, answer):
    scene.client.answer = answer
    await web.post(f"{scene.page}/live/watch")
    await until(scene.ready if answer == "ready" else lambda: scene.now().state == "asking")
    await feed.shutdown()
    assert scene.now() is None and not feed._tasks and not feed._feeds
    await until(lambda: scene.client.said[-1]["t"] == "stop")


async def test_the_plugin_registers_the_door(plugin, web, monkeypatch):
    from app.api import public_paths

    config.save_config(config.RemoteAssistConfig(feed_enabled=True))
    kept = plugin.broker.live_for, plugin.broker.end_live
    await plugin.enable()
    try:
        assert all(public_paths.is_registered_webhook(f"{FEED}/{name}") for name in NAMES) and plugin.broker.end_live is feed.end_for
    finally:
        await plugin.disable()
        plugin.broker.live_for, plugin.broker.end_live = kept
    assert not public_paths.is_registered_webhook(f"{FEED}/list")
