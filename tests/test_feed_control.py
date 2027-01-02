"""本机程序操作对方的一个窗口。假客户端用 test_live.py 的，门和场景用 test_feed.py 的。"""

import asyncio
import json
import time

import pytest
import test_live
from conftest import ALL_ASK
from test_feed import FEED, Local, apart, api, come_from, config, feed, live, local, scene  # noqa: F401  有几个是 fixture
from test_live import WINDOW, stage, until, use  # noqa: F401

pytestmark = pytest.mark.asyncio
NAMES = ("control", "act", "hold")
W, A = 17, 30  # 扫描码


@pytest.fixture(autouse=True)
def other_port(apart, monkeypatch):  # noqa: F811
    monkeypatch.setattr(test_live, "PORT", 2461)
    monkeypatch.setattr(test_live, "URL", "ws://127.0.0.1:2461/remote-assist/live")
    monkeypatch.setattr(api, "_arriving", asyncio.Lock())
    yield
    feed._jobs.clear()


@pytest.fixture
def game(scene, local):  # noqa: F811
    """设置都开着，对方的程序是新的。对方做动作：scene.did 是做过的每一步，fails 里的 scan 做不成。"""
    config.save_config(config.load_config().model_copy(update={"feed_control": True}))
    client = scene.client
    client.can = ["parts", "game"]
    scene.did, scene.fails, scene.local = [], set(), local

    async def work():
        while True:
            act = await client.acts.get()
            bad = None
            for at, step in enumerate(act["steps"]):
                if client.paused or step.get("scan") in scene.fails:
                    bad = at
                    break
                scene.did.append(step)
                await asyncio.sleep(step["ms"] / 1000 if step["do"] == "wait" else 0)
            if bad is None:
                await client.say(t="done", seq=act["seq"], ok=True)
            else:
                await client.say(t="done", seq=act["seq"], ok=False, step=bad, text="暂停着" if client.paused else "窗口不在最前面")

    async def begin(**more):
        got = await local("control", id=scene.id, window=WINDOW["id"], title="清体力", **more)
        assert got.status_code == 202, got.text
        await until(scene.ready)
        return scene.now()

    async def act(*steps, on=0, wait=True):
        return await local("act", id=scene.id, on=on, steps=list(steps), wait=wait)

    async def finished():
        await until(lambda: not feed._tasks)
        return [op for op in scene.store.ops(scene.id) if op["title"].startswith("GameSight")]

    async def number():
        return int((await local("frame", id=scene.id)).headers["x-frame"])

    client.work, scene.play, scene.act, scene.finished, scene.number = work, begin, act, finished, number
    scene.sent = lambda kind: [m for m in client.said if m["t"] == kind]
    return scene


def press(scan=W):
    return {"do": "press", "scan": scan}


def release(scan=W):
    return {"do": "release", "scan": scan}


# ---- 门 ----

@pytest.mark.parametrize("name", NAMES)
async def test_doors(web, name):
    url = f"{FEED}/{name}"

    async def knock(**headers):
        return await web.post(url, content=b"{", headers=headers)  # 内容是坏的：读了才会 400

    come_from(web, "127.0.0.1")
    config.save_config(config.RemoteAssistConfig(feed_control=True))
    assert (await knock()).status_code == 404  # 光开这个没有用
    config.save_config(config.RemoteAssistConfig(feed_enabled=True))
    good = {"X-Feed-Token": config.load_config().feed_token}
    refused = await knock(**good)
    assert refused.status_code == 403 and "没有打开" in refused.json()["detail"]
    config.save_config(config.load_config().model_copy(update={"feed_control": True}))
    assert (await knock()).status_code == (await knock(**{"X-Feed-Token": "x"})).status_code == 401
    assert (await knock(**good, **{"X-Forwarded-For": "127.0.0.1"})).status_code == 403
    assert (await knock(**good)).status_code == 400
    come_from(web, "8.8.8.8")
    assert (await knock(**good)).status_code == 403


async def test_setting(web):
    shown = (await web.get("/api/v1/plugins/remote_assist/config")).json()
    assert shown["config"]["feed_control"] is shown["defaults"]["feed_control"] is False
    saved = (await web.post("/api/v1/plugins/remote_assist/config", json={"config": {"feed_enabled": True, "feed_control": True}})).json()
    assert saved["config"]["feed_control"] is True


# ---- 开始 ----

async def test_the_whole_way(game):
    got = await game.local("control", id=game.id, window=WINDOW["id"], title="清体力")
    assert got.status_code == 202 and got.json() == {"state": "calling"}
    early = await game.act(press())
    assert early.status_code == 409 and "还没准备好" in early.json()["detail"]
    await until(game.ready)
    assert (await game.local("control", id=game.id, window=WINDOW["id"], title="清体力")).json() == {"state": "ready"}
    assert (await game.local("control", id=game.id, window="0x60", title="别的")).status_code == 409
    asked, = game.asked()
    assert {key: asked[key] for key in ("only", "game", "control", "title")} == {"only": WINDOW["id"], "game": True, "control": True, "title": "清体力"}
    assert asked["view"] == {"mode": "window", "window": WINDOW["id"], "fps": 15, "max": 1920, "quality": 80}
    assert (await game.local("list")).json()["sources"][0]["live"] == {"state": "ready", "purpose": "program"}
    steps = [press(0xE048), {"do": "turn", "dx": 300, "dy": -20, "ms": 120}, {"do": "wait", "ms": 10}, release(0xE048), {"do": "click", "x": 5, "y": 6}]
    done = await game.act(*steps, on=await game.number())
    assert done.status_code == 200 and done.json() == {"ok": True} and game.did == steps
    assert (await game.local("hold", id=game.id)).json() == {"ok": True}
    await until(lambda: game.sent("hold"))
    assert (await game.local("stop", id=game.id)).status_code == 200
    first, last = await game.finished()
    assert game.now() is None and first["state"] == last["state"] == "done"
    assert last["args"]["steps"] == 5 and "一共做了 5 步" in last["text"] and "GameSight 停了" in last["text"]
    assert feed.error(game.id) == "" and (await game.act(press())).json()["detail"] == "现在没有在操作：GameSight 停了"
    await until(lambda: game.sent("stop"))
    assert [m["t"] for m in game.client.said[-2:]] == ["cancel", "stop"]  # 先松开按着的


async def test_cannot_start(game):
    async def why(**body):
        got = await game.local("control", **{"id": game.id, "window": WINDOW["id"], "title": "x", **body})
        return got.status_code, got.json()["detail"]

    for kind, word in (("control", "键盘鼠标"), ("screenshot", "看屏幕")):
        game.broker.set_allow(game.id, {**dict.fromkeys(ALL_ASK, "always"), kind: "never"})
        code, text = await why()
        assert code == 409 and word in text
    assert (await why(id="没有"))[0] == 404 and (await why(window=""))[0] == 400 and not game.asked()
    game.broker.set_allow(game.id, dict.fromkeys(ALL_ASK, "always"))
    game.client.job.cancel()
    game.broker._seen.clear()
    assert "没连着" in (await why())[1]


@pytest.mark.parametrize("how", ["old", "look only"])
async def test_the_other_program_cannot(game, how):
    game.client.can = ["parts"] if how == "old" else ["parts", "game"]
    game.client.answer = "ready" if how == "old" else "look only"
    await game.local("control", id=game.id, window=WINDOW["id"], title="清体力")
    op, = await game.finished()
    word = "重新下载" if how == "old" else "没让动键盘鼠标"
    assert op["state"] == ("failed" if how == "old" else "refused") and word in op["text"]
    assert word in (await game.local("list")).json()["sources"][0]["error"] and game.now() is None
    again = await game.local("control", id=game.id, window=WINDOW["id"], title="清体力")
    assert again.status_code == (202 if how == "old" else 409)  # 版本旧不算对方拒绝


# ---- 动作 ----

@pytest.mark.parametrize("step", [
    {"do": "type", "text": "你好"}, {"do": "key", "keys": ["w"]}, {"do": "until_change", "rect": [1, 1, 5, 5]}, {"do": "click", "part": 3},
    {"do": "press"}, {"do": "press", "scan": 0}, {"do": "press", "scan": 200}, {"do": "press", "scan": True}, {"do": "press", "scan": 0xE05B}, {"do": "release", "scan": "w"},
    {"do": "press", "scan": W, "ms": 5}, {"do": "turn", "dx": 10_001, "dy": 0}, {"do": "turn", "dx": 1.5, "dy": 0}, {"do": "turn", "dx": 1}, {"do": "turn", "dx": 1, "dy": 1, "ms": 5001},
    {"do": "wait", "ms": 5001}, {"do": "click", "x": 9999, "y": 1}, {"do": "move"}])
async def test_steps_that_are_not_allowed(game, step):
    await game.play()
    got = await game.act(press(), step, on=await game.number())
    assert got.status_code == 409 and "第 2 步不对" in got.json()["detail"] and got.json()["sent"] is False
    assert not game.sent("act")


async def test_limits_and_agent_words(game):
    await game.play()
    turn = {"do": "turn", "dx": 1, "dy": 1, "ms": 5000}
    assert "最多 30 秒" in (await game.act(*[turn] * 7)).json()["detail"]
    assert (await game.act(*[press()] * 201)).status_code == 400 and (await game.act()).status_code == 400
    with pytest.raises(live.LiveError, match="do 只能是"):  # agent 那边没有这几种
        live.check_steps([press()], 100, 100)
    live.check_steps([{"do": "type", "text": "x"}], 100, 100)


async def test_numbers_across_sessions(game):
    await game.play()
    old = await game.number()
    await game.local("stop", id=game.id)
    now = await game.play()
    new = await game.number()
    click = {"do": "click", "x": 5, "y": 6}
    assert new > old and now._pics >= old
    for on, word in ((old, "上一场"), (new + 1000, "没有这张图"), (0, "要写 on")):
        got = await game.act(click, on=on)
        assert got.status_code == 409 and word in got.json()["detail"], on
    assert (await game.act(press(), on=old)).status_code == 409
    assert (await game.act(click, on=new)).status_code == 200
    raw = new - now._pics
    assert now.recent[0].n <= game.sent("act")[-1]["on"] <= now.frame.n and now.frame.pic == raw
    game.client.box = [450.0, 250.0]  # 画面变了，旧的那张还记得
    await until(lambda: now.frame.pic != raw)
    assert (await game.act(click, on=new)).status_code == 200 and game.sent("act")[-1]["on"] == raw
    assert (await game.act(release(), {"do": "up"}, on=old)).status_code == 200  # 松开的不看哪张图


async def test_order(game):
    await game.play()
    await asyncio.gather(*(game.act(press(1 + at), wait=at % 3 == 0) for at in range(25)))
    await until(lambda: len(game.did) == 25)
    assert [step["scan"] for step in game.did] == list(range(1, 26))


async def test_a_slow_body_does_not_change_the_order(game):
    await game.play()

    async def slowly():
        whole = json.dumps({"id": game.id, "on": 0, "steps": [press(1)], "wait": False}).encode()
        yield whole[:10]
        await asyncio.sleep(0.2)
        yield whole[10:]

    first = asyncio.create_task(game.local.web.post(f"{FEED}/act", content=slowly(), headers=game.local.headers))
    await asyncio.sleep(0.05)
    assert (await game.act(press(2))).status_code == 200 and (await first).status_code == 200
    assert [step["scan"] for step in game.did] == [1, 2]


async def test_errors_come_with_the_next_one(game):
    await game.play()
    game.fails = {A}
    assert (await game.act(press(), press(A), wait=False)).json() == {"ok": True}
    await until(lambda: feed._jobs[game.id].late)
    told = await game.act(press(5))
    assert told.status_code == 409 and told.json() == {"detail": "之前停在第 2 步：窗口不在最前面。这一串没有发", "step": 1, "paused": "", "sent": False}
    assert (await game.act(press(6))).status_code == 200  # 只说一次
    assert [step["scan"] for step in game.did] == [W, 6]
    failed = await game.act(press(A))  # 等结果的当场说，不再留到后面
    assert failed.json() == {"detail": "停在第 1 步：窗口不在最前面", "step": 0, "paused": "", "sent": True}
    for _ in range(2):
        await game.act({"do": "wait", "ms": 50}, press(A), wait=False)
    await until(lambda: len(feed._jobs[game.id].late) == 2)
    let_go = await game.act(release())  # 松开的照样发，错误也带出来
    assert let_go.status_code == 409 and let_go.json()["sent"] is True and "2 串" in let_go.json()["detail"]
    await until(lambda: game.did[-1] == release())
    assert (await game.act(press(7))).status_code == 200


async def test_an_error_is_kept_when_the_next_one_cannot_go(game):
    await game.play()
    game.fails = {A}
    await game.act(press(A), wait=False)
    await until(lambda: feed._jobs[game.id].late)
    bad = await game.act({"do": "release", "scan": 0})
    assert "第 1 步不对" in bad.json()["detail"]
    assert "窗口不在最前面" in (await game.act(press())).json()["detail"]
    await game.act(press(A), wait=False)
    await until(lambda: feed._jobs[game.id].late)
    await game.local("stop", id=game.id)
    ended = (await game.act(press())).json()["detail"]
    assert "GameSight 停了" in ended and "窗口不在最前面" in ended


async def test_letting_go_is_never_crowded_out(game, monkeypatch):
    monkeypatch.setattr(live, "MAX_PENDING", 2)
    await game.play()
    for _ in range(2):
        await game.act({"do": "wait", "ms": 200}, wait=False)
    assert "还没做完" in (await game.act(press())).json()["detail"]
    assert (await game.act(release())).status_code == 200


@pytest.mark.parametrize("why", ["user", "button", "secure"])
async def test_paused(game, why):
    now = await game.play()
    number = await game.number()
    assert "x-paused" not in (await game.local("frame", id=game.id)).headers
    waiting = asyncio.create_task(game.act({"do": "wait", "ms": 200}, press()))
    await until(lambda: game.did)
    await game.client.pause(why)
    assert (await waiting).json()["paused"] == why
    got = await game.act(press())
    assert got.status_code == 409 and got.json()["paused"] == why
    assert (await game.local("frame", id=game.id)).headers["x-paused"] == why
    same = await game.local("frame", id=game.id, after=number, wait=0)
    assert same.status_code == 204 and same.headers["x-paused"] == why
    await game.client.resume()
    await until(lambda: not now.paused)
    assert (await game.act(press())).status_code == 200


# ---- 谁先谁后 ----

async def test_agent_has_to_wait(game, use):  # noqa: F811
    now = await game.play()
    for action in ("start", "look", "act", "stop"):
        said = await use(action, title="设打印机", steps=[{"do": "click", "x": 1, "y": 1}])
        assert not said.success and "GameSight 正在操作这台电脑，先让它停" in said.error
    with pytest.raises(live.LiveError, match="先让它停"):
        await game.begin()
    assert game.now() is now and now.state == "ready" and not game.sent("act")
    await game.local("stop", id=game.id)
    assert (await use("start", title="设打印机")).success


async def test_agent_came_first(game):
    theirs = await game.begin()
    got = await game.local("control", id=game.id, window=WINDOW["id"], title="清体力")
    assert got.status_code == 409 and "等她停" in got.json()["detail"]
    for name in ("act", "hold"):
        got = await game.local(name, id=game.id, steps=[press()])
        assert got.status_code == 409 and "没有在操作" in got.json()["detail"]
    await game.local("stop", id=game.id)
    assert game.now() is theirs and theirs.state == "ready" and not game.sent("act")


async def test_takes_over_the_watching_one(game, web):
    await web.post(f"{game.page}/live/watch")
    await game.local("start", id=game.id)
    await until(game.ready)
    old = game.now()
    now = await game.play()
    assert old.replaced and now.purpose == "program" and feed.error(game.id) == ""
    assert (await web.get(f"{game.page}/live/frame")).status_code == 200  # 网页接着看
    shown = (await web.post(f"{game.page}/live/watch")).json()["live"]
    assert shown["purpose"] == "program" and shown["control"] is True
    assert (await game.local("start", id=game.id)).json() == {"state": "ready"}
    await web.request("DELETE", f"{game.page}/live/watch")
    assert game.now() is now and len(game.asked()) == 2
    assert (await web.post(f"{game.page}/live/stop")).status_code == 200
    assert "网页上停了" in (await game.finished())[-1]["text"] and game.now() is None


# ---- 停 ----

@pytest.mark.parametrize("how", ["refused", "bye"])
async def test_a_no_lasts_five_minutes(game, web, how):
    if how == "refused":
        game.client.answer = "refused"
        await game.local("control", id=game.id, window=WINDOW["id"], title="清体力")
    else:
        await game.play()
        await game.client.say(t="bye", text="对方点了停止")
    ops = await game.finished()
    assert len(ops) == (1 if how == "refused" else 2) and ("没有同意" if how == "refused" else "对方点了停止") in ops[-1]["text"]
    assert ops[-1]["state"] == ("refused" if how == "refused" else "done")
    asked, game.client.answer = len(game.asked()), "ready"

    async def again(name):
        return (await game.local(name, id=game.id, **({"window": WINDOW["id"], "title": "x"} if name == "control" else {}))).status_code

    assert await again("control") == await again("start") == 409 and len(game.asked()) == asked
    await web.post(f"{game.page}/live/watch")  # 人在网页上点了看画面：只放开看的
    await until(game.ready)
    assert await again("control") == 409 and await again("start") == 202
    live.declined_control[game.id] -= feed.DECLINED_SECONDS
    assert await again("control") == 202


async def test_the_window_closing_is_not_a_no(game):
    await game.play()
    await game.client.say(t="bye", text="那个窗口关了", by="program")
    await game.finished()
    assert (await game.local("control", id=game.id, window=WINDOW["id"], title="再来")).status_code == 202


async def test_a_no_to_watching_counts_too(game):
    await game.local("start", id=game.id)
    await until(game.ready)
    await game.client.say(t="bye", text="对方点了停止")
    await until(lambda: game.now() is None)
    assert (await game.local("control", id=game.id, window=WINDOW["id"], title="x")).status_code == 409


async def test_stops_when_nobody_uses_it(game, web, monkeypatch):
    monkeypatch.setattr(feed, "KEEP_SECONDS", 0.5)
    now = await game.play()
    for _ in range(4):
        await asyncio.sleep(0.2)
        await game.local("frame", id=game.id, wait=0)
    for _ in range(4):
        await asyncio.sleep(0.2)
        await game.act(press())
    await game.act({"do": "wait", "ms": 900})  # 正在做的不算没人用
    assert now.state == "ready"
    left = time.monotonic()
    while now.state == "ready":  # 网页看着、只说按着键，都不算在用
        assert time.monotonic() - left < 3
        await web.get(f"{game.page}/live/frame", params={"after": 0})
        await game.local("hold", id=game.id)
        await asyncio.sleep(0.05)
    assert time.monotonic() - left > 0.3 and "没来取画面" in now.reason
    await until(lambda: game.sent("stop"))
    assert game.client.said[-2]["t"] == "cancel" and feed.error(game.id) == ""
    assert "一共做了 5 步" in (await game.finished())[-1]["text"]


async def test_turning_the_setting_off(game):
    now = await game.play()
    config.save_config(config.load_config().model_copy(update={"feed_control": False}))
    await until(lambda: now.state == "ended")
    assert "没有打开" in (await game.finished())[-1]["text"]


async def test_rules_for_assists_started_in_chat(game, web, monkeypatch):
    monkeypatch.setattr(feed.rules, "from_chat", lambda assist: True)

    async def let(*kinds):
        shown = (await web.get("/api/v1/plugins/remote_assist/config")).json()["config"]
        assert (await web.post("/api/v1/plugins/remote_assist/config", json={"config": {**shown, "chat_kinds": kinds}})).status_code == 200

    await let("screenshot")
    got = await game.local("control", id=game.id, window=WINDOW["id"], title="清体力")
    assert got.status_code == 409 and "操作键盘鼠标" in got.json()["detail"] and not game.asked()
    await let("screenshot", "control")
    now = await game.play()
    await let("screenshot")  # 正在操作时收紧，存的时候就停
    assert now.state == "ended" and "改了设置" in (await game.act(press())).json()["detail"]
    assert "改了设置" in (await game.finished())[-1]["text"]


@pytest.mark.parametrize("answer", ["ready", "silent"])
@pytest.mark.parametrize("how", ["assist ends", "plugin off"])
async def test_everything_ends(game, web, answer, how):
    game.client.answer = answer
    await game.local("control", id=game.id, window=WINDOW["id"], title="清体力")
    await until(game.ready if answer == "ready" else lambda: game.now().state == "asking")
    await until(lambda: answer == "silent" or game.store.ops(game.id))  # 开始那条记上了
    if how == "assist ends":
        await web.post(f"{game.page}/end")
    else:
        await feed.shutdown()
        assert not feed._tasks
    ops = await game.finished()
    assert game.now() is None and not feed._jobs and len(ops) == (2 if answer == "ready" else 1)
    assert ("协助人结束了" if how == "assist ends" else "服务器停了") in ops[-1]["text"]
    await until(lambda: game.client.said[-1]["t"] == "stop")


async def test_reconnecting_keeps_the_window(game):
    now = await game.play()
    before = await game.number()
    game.client.ws.transport.abort()
    await until(lambda: now.state == "lost")
    refused = (await game.act(press())).json()
    assert "断线" in refused["detail"] and refused["state"] == "lost" and refused["sent"] is False
    await until(lambda: len(game.asked()) == 2 and game.ready())
    assert game.now() is now and game.asked()[1]["only"] == WINDOW["id"]
    assert (await game.act({"do": "click", "x": 1, "y": 1}, on=before)).status_code in (200, 409)
    assert (await game.act(press())).status_code == 200
