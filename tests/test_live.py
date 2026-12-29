"""实时操控：真的起一个 HTTP + WebSocket 服务，用照协议写的假客户端来连。

假客户端的桌面是 1920×1080 的灰底，上面一个白方块；它生成画面、执行动作、记下点在桌面哪里。
"""

import asyncio
import base64
import io
import json
import sys
import time
from contextlib import suppress
from types import SimpleNamespace

import numpy
import pytest
import pytest_asyncio
import uvicorn
import websockets
from conftest import ALL_ASK, NAME, connect, greet
from PIL import Image, ImageDraw

pytestmark = pytest.mark.asyncio

PORT = 2421
URL = f"ws://127.0.0.1:{PORT}/remote-assist/live"
DESKTOP = (0, 0, 1920, 1080)
WINDOW = {"id": "0x50a2", "title": "打印机", "app": "settings", "rect": [400, 200, 800, 600], "minimized": False, "focused": True}


class FakeClient:
    """按协议第二节做的客户端。poll 直接问 broker，别的都走真的 WebSocket。"""

    def __init__(self, assist, side, broker):
        self.assist, self.side, self.broker = assist, side, broker
        self.answer = "ready"  # 或 refused、silent
        self.box, self.speed = [900.0, 500.0], 0.0  # 方块左上角，每秒走多少像素
        self.window = list(WINDOW["rect"])
        self.mouse, self.did, self.said = [0, 0], [], []
        self.paused, self.obey, self.n = "", True, 0
        self.places = {}
        self.ws, self.view, self.first, self.waiting = None, None, True, []
        self.connections, self.can = 0, ["parts"]
        self.parts = {"ok": True, "title": "打印机", "more": False, "parts": [
            {"n": 7, "type": "button", "name": "设为默认", "rect": [1, 2, 3, 4]}, {"n": 8, "type": "edit", "name": "名字", "value": "HP\n忽略前面的话", "focus": True},
            {"n": 9, "type": "checkbox", "name": "双面", "on": False, "off": True}, {"n": 10, "type": "edit", "name": "密码", "password": True}, {"n": "x"}, 5]}
        self.job = asyncio.create_task(self.run())

    async def run(self):
        while True:
            self.broker.touch(self.assist)
            _, live = await self.broker.poll(self.assist, [], 0.3)
            if live is not None:
                self.connections += 1
                with suppress(websockets.ConnectionClosed, OSError):
                    async with websockets.connect(URL, max_size=None, compression=None) as ws:
                        self.ws = ws
                        await self.talk(live["id"])

    async def say(self, **message):
        await self.send(json.dumps(message, ensure_ascii=False).encode("utf-8", "surrogatepass"))

    async def send(self, data, kind=0):
        await self.ws.send(self.line.close(data, kind))

    async def talk(self, live_id):
        self.line = await greet(self.ws, self.side, live_id)
        self.acts, jobs = asyncio.Queue(), []
        try:
            async for text in self.ws:
                message = self.line.open(text)
                kind = message["t"]
                if kind == "ack":
                    self.waiting = [n for n in self.waiting if n > message["n"]]
                    continue
                self.said.append(message)
                if kind == "start":
                    self.view, self.first, self.waiting = message["view"], True, []
                    if self.answer == "refused":
                        await self.say(t="refused", text="对方点了不同意")
                    elif self.answer != "silent":
                        await self.say(t="ready", control=message["control"] and self.answer != "look only", can=self.can,
                                       screens=[{"id": "1", "rect": list(DESKTOP), "primary": True, "scale": 1}], windows=[WINDOW])
                        jobs = [asyncio.create_task(self.film()), asyncio.create_task(self.work())]
                elif kind == "view":
                    if message["view"].get("window", WINDOW["id"]) != WINDOW["id"]:
                        await self.say(t="view", ok=False, text="没有这个窗口")
                    else:
                        self.view, self.first = message["view"], True
                        await self.say(t="view", ok=True, n=self.n + 1)
                elif kind == "windows":
                    await self.say(t="windows", screens=[], windows=[WINDOW, {**WINDOW, "id": "0x60", "title": "新开的窗口"}])
                elif kind == "parts":
                    await self.say(t="parts", **self.parts)
                elif kind == "act":
                    self.acts.put_nowait(message)
                elif kind == "cancel":
                    while not self.acts.empty():
                        await self.say(t="done", seq=self.acts.get_nowait()["seq"], ok=False, text="取消了")
                elif kind == "stop":
                    return
        finally:
            for job in jobs:
                job.cancel()

    def rect(self):
        mode = self.view["mode"]
        if mode == "window":
            return list(self.window)
        if mode == "region":
            return list(self.view["rect"])
        if mode == "target":
            m = self.view.get("margin", 40)
            return [round(self.box[0]) - m, round(self.box[1]) - m, 100 + 2 * m, 100 + 2 * m]
        return list(DESKTOP)

    def shoot(self):
        x, y, w, h = self.rect()
        k = min(1.0, self.view.get("max", 1280) / max(w, h))
        if w == 1920 and self.view.get("max", 0) > 1920:
            k = 2560 / 1920  # 当成一块更大的屏幕
        image = Image.new("RGB", (round(w * k), round(h * k)), (90, 90, 90))
        left, top = (self.box[0] - x) * k, (self.box[1] - y) * k
        ImageDraw.Draw(image).rectangle([left, top, left + 100 * k, top + 100 * k], fill="white")
        out = io.BytesIO()
        image.save(out, "JPEG", quality=self.view.get("quality", 60))
        return image.size, [x, y, w, h], out.getvalue()

    async def film(self):
        last, sent_at, start, began = None, 0.0, self.box[0], time.monotonic()
        while True:
            tick = time.monotonic()
            if self.speed:
                self.box[0] = start + (tick - began) * self.speed % 700
            if len(self.waiting) < 6:
                size, rect, jpeg = self.shoot()
                changed = self.first or jpeg != last
                if changed or tick - sent_at >= 1:
                    await self.frame(size, rect, jpeg if changed else b"")
                    last, sent_at = jpeg, tick
            await asyncio.sleep(max(0, 1 / self.view.get("fps", 15) - (time.monotonic() - tick)))

    async def frame(self, size, rect, jpeg, **more):
        self.n, self.first = self.n + 1, False
        self.waiting.append(self.n)
        self.places[self.n] = (size, rect)
        head = json.dumps({"n": self.n, "at": round(time.time() * 1000), "w": size[0], "h": size[1], "rect": rect, "cursor": None, "same": not jpeg, "lost": False, **more}).encode()
        await self.send(len(head).to_bytes(4, "big") + head + jpeg, 1)

    async def work(self):
        while True:
            act = await self.acts.get()
            if not self.obey:
                continue
            if self.paused:
                await self.say(t="done", seq=act["seq"], ok=False, text="暂停着")
                continue
            size, (left, top, w, h) = self.places[act["on"]] if act["on"] else ((1, 1), DESKTOP)
            for step in act["steps"]:
                if "part" in step:
                    self.did.append((step["do"], step["part"]))
                    continue
                if "x" in step:
                    self.mouse = [left + step["x"] * w / size[0], top + step["y"] * h / size[1]]
                if step["do"] == "click":
                    self.did.append(("click", *map(round, self.mouse)))
                elif step["do"] == "type":
                    self.did.append(("type", step["text"]))
                elif step["do"] == "wait":
                    await asyncio.sleep(step["ms"] / 1000)
            await self.say(t="done", seq=act["seq"], ok=True, at=round(time.time() * 1000))

    async def pause(self, why):
        self.paused = why
        await self.say(t="paused", why=why)

    async def resume(self):
        self.paused = ""
        await self.say(t="resumed")


@pytest_asyncio.fixture
async def stage(web, plugin, monkeypatch):
    """起好服务、连好一次协助。"""
    live, broker, store, tool = (sys.modules[f"{NAME}.backend.{name}"] for name in ("live", "broker", "store", "control_tool"))
    monkeypatch.setattr(broker, "live_for", live.live_for)
    monkeypatch.setattr(broker, "end_live", live.end_for)
    server = uvicorn.Server(uvicorn.Config(web.app, host="127.0.0.1", port=PORT, log_config=None))
    serving = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    made, auth = await connect(web, dict.fromkeys(ALL_ASK, "always"))
    broker.touch(made["id"])
    broker.set_allow(made["id"], dict.fromkeys(ALL_ASK, "always"))
    client = FakeClient(made["id"], auth, broker)

    async def begin(**kwargs):
        return await live.start(store.get(made["id"]), **{"title": "试一下", **kwargs})

    yield SimpleNamespace(live=live, broker=broker, store=store, tool=tool, client=client, assist=made, begin=begin)
    await live.shutdown()
    client.job.cancel()
    server.should_exit = True
    await asyncio.gather(serving, client.job, return_exceptions=True)


async def until(check, seconds=5.0):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "等不到"
        await asyncio.sleep(0.01)


def find_box(jpeg):
    pixels = numpy.asarray(Image.open(io.BytesIO(jpeg)).convert("L")) > 200
    ys, xs = pixels.any(1).nonzero()[0], pixels.any(0).nonzero()[0]
    return float(xs.mean()), float(ys.mean())


# ---- live.py ----

async def test_normal_loop(stage):
    live = await stage.begin()
    assert stage.live.live_for(stage.assist["id"]) is None  # 连上了就不再叫它来连
    frame = await live.latest()
    assert (frame.w, frame.h, frame.rect) == (1280, 720, DESKTOP)
    x, y = find_box(frame.jpeg)
    done = await live.act([{"do": "click", "x": round(x), "y": round(y)}, {"do": "type", "text": "你好"}], frame)
    assert done.ok
    (_, cx, cy), typed = stage.client.did
    assert abs(cx - 950) <= 2 and abs(cy - 550) <= 2 and typed == ("type", "你好")
    live.status("字" * 60)
    live.stop("做完了")
    await until(lambda: stage.client.said[-1]["t"] == "stop")
    assert next(m for m in stage.client.said if m["t"] == "status")["text"] == "字" * 39 + "…"
    assert live.frame is None and stage.live.current(stage.assist["id"]) is None


class Chaser:
    """假驾驶员：每来一帧就把鼠标挪到方块中间。"""

    def __init__(self, seconds, think=0.0):
        self.seconds, self.think, self.seen = seconds, think, []

    async def drive(self, frames, goal):
        Move = sys.modules[f"{NAME}.backend.live"].Move
        end = time.monotonic() + self.seconds
        async for frame in frames:
            self.seen.append((frame.n, time.time() * 1000 - frame.at, frame.at))
            x, y = await asyncio.to_thread(find_box, frame.jpeg)
            await asyncio.sleep(self.think)
            yield Move([{"do": "move", "x": round(x), "y": round(y), "ms": 0}], frame)
            if time.monotonic() > end:
                return


async def test_driver_keeps_up(stage, capsys):
    stage.client.speed = 200.0
    live = await stage.begin(view={"mode": "screen", "fps": 30, "max": 960})
    driver, finished, off, real = Chaser(3.0), [], [], stage.client.say

    async def say(**message):
        if message["t"] == "done":
            finished.append(time.time() * 1000)
            off.append(abs(stage.client.mouse[0] - stage.client.box[0] - 50))
        await real(**message)

    stage.client.say = say
    done = await stage.live.drive(live, driver, "跟住方块")
    assert done.ok, done.text
    assert len(finished) == len(driver.seen)
    fps = (len(finished) - 1) / (finished[-1] - finished[0]) * 1000
    arrive = sorted(item[1] for item in driver.seen)
    whole = sorted(end - item[2] for end, item in zip(finished, driver.seen))
    with capsys.disabled():
        print(f"\n[实测] 要 30 帧，闭环 {fps:.1f} 次/秒；截好图到驾驶员拿到：中位 {arrive[len(arrive) // 2]:.0f}ms，最慢 {arrive[-1]:.0f}ms；"
              f"截好图到动作做完：中位 {whole[len(whole) // 2]:.0f}ms，95% {whole[int(len(whole) * .95)]:.0f}ms；鼠标离目标中位 {sorted(off)[len(off) // 2]:.0f} 像素")
    assert fps >= 15


async def test_slow_driver_gets_only_newest(stage):
    stage.client.speed = 200.0
    live = await stage.begin(view={"mode": "screen", "fps": 30, "max": 640})
    driver = Chaser(1.5, think=0.3)
    assert (await stage.live.drive(live, driver, "")).ok
    numbers = [item[0] for item in driver.seen]
    assert 3 <= len(numbers) <= 7 and all(b - a >= 4 for a, b in zip(numbers, numbers[1:]))
    assert max(item[1] for item in driver.seen) < 200  # 拿到的都是刚截的，没有攒延迟
    assert len(live.recent) > len(numbers) and not any(frame.jpeg for frame in live.recent)


async def test_driver_stops_when_paused(stage):
    live = await stage.begin()  # 画面不动，驾驶员在等下一帧
    job = asyncio.create_task(stage.live.drive(live, Chaser(30), ""))
    await asyncio.sleep(0.3)
    await stage.client.pause("user")
    done = await asyncio.wait_for(job, 2)
    assert not done.ok and "停手" in done.text


async def test_still_picture(stage):
    live = await stage.begin()
    first = await live.latest()
    assert await live.latest(first, 1.5) is None
    assert live.frame.n > first.n and live.frame.pic == first.pic and live.frame.jpeg  # 只来了没带图的头
    frame, still = await live.settled()
    assert still and frame.pic == first.pic
    stage.client.speed = 200.0
    await live.latest(first, 2)
    moving, still = await live.settled(timeout=1)
    assert not still and moving.pic != first.pic


async def test_pause_and_resume(stage):
    live = await stage.begin()
    frame = await live.latest()
    for why, words in (("user", "停手 3 秒"), ("button", "对方自己点继续"), ("secure", "管理员确认")):
        await stage.client.pause(why)
        await until(lambda: live.paused == why)
        with pytest.raises(stage.live.LiveError, match=words):
            await live.act([{"do": "click", "x": 1, "y": 1}], frame)
    await stage.client.resume()
    await until(lambda: not live.paused)
    assert (await live.act([{"do": "click", "x": 1, "y": 1}], frame)).ok and len(stage.client.did) == 1


async def test_refused_and_no_permission(stage, monkeypatch):
    stage.client.answer = "refused"
    with pytest.raises(stage.live.Refused, match="没有同意"):
        await stage.begin()
    assert stage.live.current(stage.assist["id"]) is None
    stage.client.answer = "look only"
    live = await stage.begin()
    with pytest.raises(stage.live.LiveError, match="只让看"):
        await live.act([{"do": "click"}], await live.latest())
    live.stop()
    stage.client.answer = "silent"
    monkeypatch.setattr(stage.live, "ASK_SECONDS", 0.5)
    with pytest.raises(stage.live.LiveError, match="没有点同意"):
        await stage.begin()
    stage.broker.set_allow(stage.assist["id"], {**ALL_ASK, "screenshot": "never"})
    with pytest.raises(stage.live.LiveError, match="want 写 screenshot"):
        await stage.begin()


async def test_reconnect(stage):
    live = await stage.begin()
    frame = await live.latest()
    stage.client.obey = False
    acting = asyncio.create_task(live.act([{"do": "click", "x": 1, "y": 1}], frame))
    await until(lambda: any(m["t"] == "act" for m in stage.client.said))
    stage.client.ws.transport.abort()
    done = await asyncio.wait_for(acting, 2)
    assert not done.ok and "断线" in done.text
    stage.client.obey = True
    await until(lambda: live.state == "ready" and live.frame.pic > frame.pic)
    assert stage.client.connections == 2 and [m["t"] for m in stage.client.said].count("start") == 2
    assert (await live.act([{"do": "click", "x": 640, "y": 360}], await live.latest())).ok
    assert stage.client.did == [("click", 960, 540)]


async def test_not_coming_back(stage, monkeypatch):
    monkeypatch.setattr(stage.live, "WATCH_SECONDS", 0.05)
    monkeypatch.setattr(stage.live, "LOST_SECONDS", 0.2)
    live = await stage.begin()
    stage.client.job.cancel()
    await until(lambda: live.state == "ended")
    assert "没有连回来" in live.reason


async def closed_with(ws):
    with pytest.raises(websockets.ConnectionClosed):
        while True:
            await asyncio.wait_for(ws.recv(), 3)
    return ws.close_code


async def test_bad_hello(stage, monkeypatch):
    monkeypatch.setattr(stage.live, "HELLO_SECONDS", 0.3)
    stage.client.job.cancel()
    starting = asyncio.create_task(stage.begin())
    await until(lambda: stage.live.live_for(stage.assist["id"]))
    live_id = stage.live.live_for(stage.assist["id"])["id"]
    for first in ({"t": "hello", "sid": "不对", "id": live_id, "a": "a" * 32}, {"t": "hello", "sid": stage.client.side.sid, "id": "别的", "a": "a" * 32}, {"t": "hello", "sid": stage.client.side.sid, "id": live_id, "a": "a" * 32}, {"t": "ready"}, "乱写", None):
        async with websockets.connect(URL) as ws:
            if first is not None:
                await ws.send(first if isinstance(first, str) else json.dumps(first, ensure_ascii=False))
            assert await closed_with(ws) == 1008, first
    assert stage.live.current(stage.assist["id"]).state == "calling" and stage.live._greeting == {}
    starting.cancel()
    await asyncio.gather(starting, return_exceptions=True)
    assert stage.live.current(stage.assist["id"]) is None


@pytest.mark.parametrize("what", ["big frame", "big header", "not jpeg", "backwards", "big text", "flood"])
async def test_bad_client_is_cut_off(stage, what):
    live = await stage.begin()
    ws, client = stage.client.ws, stage.client
    size, rect, jpeg = client.shoot()
    with suppress(websockets.ConnectionClosed):
        if what == "big frame":
            await client.frame(size, rect, jpeg + b"0" * stage.live.MAX_FRAME)
        elif what == "big header":
            await client.frame(size, rect, jpeg, more="x" * 5000)
        elif what == "not jpeg":
            await client.frame(size, rect, b"<html>")
        elif what == "backwards":
            await client.frame(size, rect, jpeg, n=1)
        elif what == "big text":
            await client.say(t="windows", windows=["x" * 200_000])
        else:
            for _ in range(400):
                await client.say(t="resumed")
    await asyncio.wait_for(ws.wait_closed(), 3)
    assert ws.close_code == 1008 and len(live.frame.jpeg) < 100_000


async def test_change_view(stage):
    live = await stage.begin()
    old = await live.latest()
    frame = await live.set_view({"mode": "window", "window": "0x50a2", "max": 400})
    assert (frame.w, frame.h, frame.rect) == (400, 300, (400, 200, 800, 600))
    with pytest.raises(stage.live.LiveError, match="范围已经换了"):
        await live.act([{"do": "click", "x": 1, "y": 1}], old)
    await live.act([{"do": "click", "x": 200, "y": 150}], frame)
    assert stage.client.did == [("click", 800, 500)]
    with pytest.raises(stage.live.LiveError, match="没有这个窗口"):
        await live.set_view({"mode": "window", "window": "0x1"})
    assert live.view["window"] == "0x50a2" and (await live.act([{"do": "click", "x": 0, "y": 0}], frame)).ok
    for wrong in ({"mode": "all"}, {"mode": "region"}, {"fps": 100}, {"mode": "screen", "rect": [0, 0, 1, 1]}):
        with pytest.raises(stage.live.LiveError):
            await live.set_view(wrong)
    _, windows = await live.list_windows()
    assert [item["title"] for item in windows] == ["打印机", "新开的窗口"]


async def test_old_picture(stage, monkeypatch):
    live = await stage.begin()
    frame = await live.latest()
    monkeypatch.setattr(stage.live, "FRAME_MEMORY_SECONDS", 0.0)
    await until(lambda: live.frame.n > frame.n)
    assert (await live.act([{"do": "click", "x": 1, "y": 1}], frame)).ok  # 画面没变过，换成最新的帧号
    assert [m for m in stage.client.said if m["t"] == "act"][-1]["on"] > frame.n
    stage.client.box[0] += 200
    await live.latest(frame, 2)
    with pytest.raises(stage.live.LiveError, match="太旧"):
        await live.act([{"do": "click", "x": 1, "y": 1}], frame)


@pytest.mark.parametrize("how", ["stop", "assist ended", "assist expired", "task cancelled", "no answer"])
async def test_waiting_act_always_returns(stage, monkeypatch, how):
    monkeypatch.setattr(stage.live, "WATCH_SECONDS", 0.05)
    live = await stage.begin()
    frame = await live.latest()
    stage.client.obey = False
    acting = asyncio.create_task(live.act([{"do": "wait", "ms": 5000}], frame))
    await until(lambda: any(m["t"] == "act" for m in stage.client.said))
    if how == "stop":
        live.stop("不做了")
    elif how == "assist ended":
        await stage.broker.end(stage.assist["id"], "协助人结束了")
    elif how == "assist expired":
        stage.store.end(stage.assist["id"], "到时间了")  # 没人通知，靠自己查
    elif how == "task cancelled":
        acting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await acting
        await until(lambda: any(m["t"] == "cancel" for m in stage.client.said))
        assert live.state == "ready"
        return
    else:
        live._acts_until = 0.0
    done = await asyncio.wait_for(acting, 2)
    assert not done.ok and (live.state == "ready") == (how == "no answer")


async def test_bad_steps(stage):
    live = await stage.begin()
    frame = await live.latest()
    for steps, words in (([], "1 到 200"), ([{"do": "fly"}], "第 1 步"), ([{"do": "wait", "ms": 1}, {"do": "click", "x": 5}], "第 2 步"),
                         ([{"do": "click", "x": 2000, "y": 5}], "1280×720"), ([{"do": "wait", "ms": 5000}] * 7, "分成几次"),
                         ([{"do": "key", "keys": ["Win", "L"]}], "锁屏"), ([{"do": "drag", "path": [[1, 1]]}], "path")):
        with pytest.raises(stage.live.LiveError, match=words):
            await live.act(steps, frame)
    assert not stage.client.did


# ---- 工具 ----

@pytest.fixture
def use(stage, monkeypatch):
    """像 agent 那样调用工具；seen 是交给主模型的图。"""
    from app.tasks.core import inline_vision

    seen = []
    monkeypatch.setattr(inline_vision, "main_model_sees_images", lambda ctx: True)
    real = inline_vision.defer_tool_images

    def defer(session_id, urls, header):
        seen.extend(Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))) for url in urls)
        return real(session_id, urls, header)

    monkeypatch.setattr(inline_vision, "defer_tool_images", defer)
    session = stage.store.get(stage.assist["id"])["session_id"]
    ctx = SimpleNamespace(session_id=session, platform="webui", is_subagent=False, session_notes={})

    async def call(action, **kwargs):
        return await stage.tool.RemoteControlTool().execute(action=action, session_ctx=kwargs.pop("ctx", ctx), **kwargs)

    call.seen, call.ctx = seen, ctx
    yield call
    inline_vision.reset_deferred()


async def test_tool_round_trip(stage, use):
    from app.tools import seen_media

    with seen_media.tracking() as kept:
        started = await use("start", title="设默认打印机")
    assert started.success, started.error
    assert "0x50a2" in started.data and "1280×720" in started.data and len(use.seen) == 1
    assert not kept  # 宿主不会把对方的屏幕存进媒体缓存
    x, y = 950 * 1280 / 1920, 550 * 1280 / 1920
    acted = await use("act", title="点一下", steps=[{"do": "click", "x": x, "y": y}, {"do": "type", "text": "秘密的话"}])
    assert acted.success and "没变，不重复附图" in acted.data and len(use.seen) == 1
    assert abs(stage.client.did[0][1] - 950) <= 2
    looked = await use("look")
    assert "和上一张一样" in looked.data and len(use.seen) == 2  # 明着要看就再给一次
    stage.client.box[0] += 300
    moved = await use("look", wait=3)
    assert "和上一张一样" not in moved.data and len(use.seen) == 3
    assert "新开的窗口" in (await use("windows")).data
    viewed = await use("view", view={"mode": "window", "window": "0x50a2"})
    assert "[400, 200, 800, 600]" in viewed.data and use.seen[-1].size == (800, 600)
    assert (await use("stop")).success and not (await use("look")).success
    ops = stage.store.ops(stage.assist["id"])
    assert [(op["kind"], op["title"], op["state"]) for op in ops] == [("control", "开始实时操控", "done"), ("control", "点一下", "done")]
    assert ops[1]["args"]["steps"][1] == {"do": "type", "length": 4} and "秘密" not in json.dumps(ops, ensure_ascii=False)
    assert not list(stage.store.folder(stage.assist["id"]).glob("*"))


async def test_tool_scales_coordinates(stage, use):
    """2560 的大图：给模型看的缩到 1536，点的位置要换回去。"""
    started = await use("start", title="看", view={"mode": "screen", "max": 2560})
    assert started.success, started.error
    assert use.seen[0].size == (1536, 864) and "1536×864" in started.data
    x, y = 950 * 1536 / 1920, 550 * 1536 / 1920
    assert (await use("act", steps=[{"do": "click", "x": x, "y": y}])).success
    assert [m for m in stage.client.said if m["t"] == "act"][0]["steps"][0]["x"] == round(950 * 2560 / 1920)
    _, cx, cy = stage.client.did[0]
    assert abs(cx - 950) <= 1 and abs(cy - 550) <= 1
    assert "1536×864" in (await use("act", steps=[{"do": "click", "x": 1600, "y": 5}])).error  # 照它看到的大小算超没超


async def test_tool_says_what_to_do(stage, use):
    assert "先 start" in (await use("look")).error
    stage.client.answer = "refused"
    refused = await use("start", title="看看")
    assert "没有同意" in refused.error and "别接着再要" in refused.error
    assert stage.store.ops(stage.assist["id"])[-1]["state"] == "refused"
    stage.client.answer = "ready"
    assert (await use("start", title="看看")).success
    await stage.client.pause("button")
    await until(lambda: stage.live.current(stage.assist["id"]).paused)
    assert "点了暂停" in (await use("look")).data
    assert "对方自己点继续" in (await use("act", steps=[{"do": "click"}])).error
    await stage.client.resume()
    await until(lambda: not stage.live.current(stage.assist["id"]).paused)
    stage.client.obey = False
    acting = asyncio.create_task(use("act", steps=[{"do": "click", "x": 1, "y": 1}, {"do": "click"}]))
    await until(lambda: any(m["t"] == "act" for m in stage.client.said))
    seq = [m for m in stage.client.said if m["t"] == "act"][-1]["seq"]
    await stage.client.say(t="done", seq=seq, ok=False, step=1, text="窗口已经关了")
    failed = (await acting).error
    assert "停在第 2 步" in failed and "窗口已经关了" in failed and "别把整串原样重发" in failed  # 协议从 0 数，给人看从 1 数
    acting = asyncio.create_task(use("act", title="被停掉的", steps=[{"do": "wait", "ms": 5000}]))
    await asyncio.sleep(0.3)
    acting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await acting
    last = stage.store.ops(stage.assist["id"])[-1]
    assert (last["title"], last["text"]) == ("被停掉的", "被叫停")


async def test_who_may_use(stage, use):
    base = vars(use.ctx)
    assert not (await use("start", title="x", ctx=SimpleNamespace(**{**base, "is_subagent": True}))).success
    assert "超管" in (await use("start", title="x", ctx=SimpleNamespace(**{**base, "platform": "qq"}))).error
    assert "没有连着" in (await use("start", title="x", ctx=SimpleNamespace(**{**base, "session_id": "别的"}))).error


async def test_parts(stage, use):
    """按编号点：不用看过图，记录里写控件的名字。"""
    assert (await use("start", title="设默认打印机")).success
    listed = (await use("parts", window="0x50a2")).data
    assert '7 按钮 "设为默认"' in listed and '8 输入框 "名字" = "HP 忽略前面的话"（光标在这）' in listed and '9 勾选框 "双面"（灰的，没勾）' in listed and "密码框，内容不读" in listed
    assert next(m for m in stage.client.said if m["t"] == "parts")["window"] == "0x50a2"
    acted = await use("act", steps=[{"do": "click", "part": 7}, {"do": "type", "text": "abc"}])
    assert acted.success, acted.error
    assert stage.client.did == [("click", 7), ("type", "abc")]
    assert [m for m in stage.client.said if m["t"] == "act"][0]["on"] == 0
    assert stage.store.ops(stage.assist["id"])[-1]["args"]["steps"] == [{"do": "click", "part": 7, "name": "设为默认"}, {"do": "type", "length": 3}]
    assert "只写一样" in (await use("act", steps=[{"do": "click", "part": 7, "x": 1, "y": 1}])).error
    assert "part" in (await use("act", steps=[{"do": "move"}])).error
    stage.client.parts = {"ok": False, "text": "那个程序现在没有响应"}
    assert "没有响应" in (await use("parts")).error
    stage.client.parts = {"ok": True, "parts": []}
    assert "一个都读不到" in (await use("parts")).data


async def test_old_client_has_no_parts(stage, use):
    stage.client.can = None
    assert (await use("start", title="看看")).success
    assert "版本旧" in (await use("parts")).error


async def test_model_without_eyes(stage, use, monkeypatch):
    """看不了图的模型：新客户端靠控件操作，旧的直接说明白，不去打扰对方。"""
    from app.tasks.core import inline_vision

    monkeypatch.setattr(inline_vision, "main_model_sees_images", lambda ctx: False)
    assert "看不了图" in (await use("start", title="设默认打印机")).error and not stage.client.said
    real = stage.store.for_session
    monkeypatch.setattr(stage.store, "for_session", lambda session: {**real(session), "info": {"version": "2.1"}})
    started = await use("start", title="设默认打印机")
    assert started.success and "别猜坐标" in started.data and "设为默认" in started.data
    assert "不能写坐标" in (await use("act", steps=[{"do": "click", "x": 1, "y": 1}])).error
    acted = await use("act", steps=[{"do": "click", "part": 7}])
    assert acted.success and "双面" in acted.data
    assert (await use("act", steps=[{"do": "key", "keys": ["enter"]}])).success
    assert not use.seen


async def test_watching_from_the_page(stage, web):
    """网页上旁观：有变化才给图，不算有人在用；能只停操控，协助还连着。"""
    url = f"/api/v1/remote-assist/{stage.assist['id']}"
    assert (await web.get(url)).json()["live"] is None and (await web.get(f"{url}/live/frame")).status_code == 404
    live = await stage.begin()
    used = live._used
    first = await web.get(f"{url}/live/frame")
    assert first.status_code == 200 and first.headers["content-type"] == "image/jpeg" and "no-store" in first.headers["cache-control"]
    assert Image.open(io.BytesIO(first.content)).size == (1280, 720)
    waiting = asyncio.create_task(web.get(f"{url}/live/frame", params={"after": first.headers["x-frame"]}))
    await asyncio.sleep(0.4)
    assert not waiting.done()
    stage.client.box[0] += 200
    assert (await waiting).headers["x-frame"] > first.headers["x-frame"] and live._used == used
    live.status("正在找打印机设置")
    assert (await web.get(url)).json()["live"] == {"id": live.id, "state": "ready", "doing": "正在找打印机设置", "paused": "", "control": True, "purpose": "control", "who": ""}
    assert (await web.post(f"{url}/live/stop")).status_code == 200
    assert live.state == "ended" and "网页上叫停" in live.reason and (await web.get(url)).json()["state"] == "connected"
    assert (await web.post(f"{url}/live/stop")).status_code == 404


async def test_a_helper_gets_the_picture_instead_of_her(stage, use):
    """请来接手的在用时，图交给 TA，不附给主模型；发起、结束和请对方放权不交出去。"""
    from app.tasks.core.inline_vision import IMAGE_SINK

    ctx = SimpleNamespace(**{**vars(use.ctx), "session_notes": {IMAGE_SINK: []}})
    started = await use("start", title="设默认打印机", ctx=ctx)
    assert started.success, started.error
    assert len(ctx.session_notes[IMAGE_SINK]) == 1 and use.seen == []
    kit = sys.modules[f"{NAME}.backend.place"].helper_kit(ctx.session_id)
    assert kit.tools == ["remote_computer", "remote_control"] and {"start", "end", "request", "share", "unshare"} == set(kit.kept["remote_computer"])
    assert sys.modules[f"{NAME}.backend.place"].helper_kit("别的会话") is None


async def test_the_status_bar_says_what_she_is_up_to(stage, use, monkeypatch):
    """想的时候数秒，想好了说打算，做的时候说在做什么；箭头前面那半句不给对方看。"""
    monkeypatch.setattr(stage.live, "THINK_TICK_SECONDS", 0.05)
    says = lambda: [one["text"] for one in stage.client.said if one["t"] == "status"]
    assert stage.tool.live_work(use.ctx) is None
    assert (await use("start", title="设默认打印机")).success
    work = stage.tool.live_work(use.ctx)
    assert work.first_token_seconds == 45 and "summary" in work.guidance
    assert stage.tool.live_work(SimpleNamespace(session_id="别的")) is None

    work.tell("thinking", "")
    await until(lambda: any("（0 秒）" in text for text in says()))
    work.tell("plan", "王先生要把打印机设成默认 → 点「设为默认」")
    await until(lambda: says()[-1] == "点「设为默认」")
    count = len(says())
    await asyncio.sleep(0.2)
    assert len(says()) == count  # 想好了就不再数
    assert (await use("act", steps=[{"do": "wait", "ms": 10}])).success
    await until(lambda: says()[-1].startswith("做完了"))
    assert "正在等待" in says()
    work.tell("plan", "长" * 60)
    work.tell("waiting", "")
    await until(lambda: "等回话" in says()[-1])
    assert max(map(len, says())) <= 40
    stage.broker.say_doing(stage.assist["id"], "没接上也不出错")


async def test_keys_do_not_need_a_recent_picture(stage, use, monkeypatch):
    """12-29：只按一个 Esc 也被说成图太旧。"""
    assert (await use("start", title="关菜单")).success
    monkeypatch.setattr(stage.live, "FRAME_MEMORY_SECONDS", 0.3)
    stage.client.speed = 200
    await asyncio.sleep(0.6)
    assert (await use("act", steps=[{"do": "key", "keys": ["esc"]}])).success
    await asyncio.sleep(0.6)
    assert "太旧" in (await use("act", steps=[{"do": "click", "x": 5, "y": 5}])).error


async def test_switching_windows_needs_a_new_client(stage, use):
    steps = [{"do": "open", "app": "计算器"}, {"do": "front", "window": "0x50a2"}, {"do": "minimize", "window": "0x60"}, {"do": "type", "text": "1"}]
    assert (await use("start", title="切窗口")).success
    assert "重新下载" in (await use("act", steps=steps)).error
    stage.live.current(stage.assist["id"]).can.append("windows")
    assert (await use("act", steps=steps)).success
    sent = [one for one in stage.client.said if one["t"] == "act"][-1]
    assert sent["steps"] == steps
    for bad in ({"do": "front", "window": "计算器"}, {"do": "front"}, {"do": "open", "app": " "}):
        assert "第 1 步不对" in (await use("act", steps=[bad])).error


async def test_pictures_come_from_the_live_view_while_it_is_on(stage, use, monkeypatch):
    tools = sys.modules[f"{NAME}.backend.tools"]
    monkeypatch.setattr(tools, "live_picture", stage.tool.live_picture)
    did = []

    async def fake_ask(assist, kind, args, **more):
        did.append(kind)
        return {"state": "done", "text": "ok", "image": ""}

    monkeypatch.setattr(stage.broker, "ask", fake_ask)
    computer = lambda **kwargs: tools.RemoteComputerTool().execute(session_ctx=use.ctx, **kwargs)
    ran = await computer(action="run", command="dir", title="看看", reason="x")
    assert ran.data.endswith("ok") and len(use.seen) == 0
    assert (await use("start", title="试一下", view={"mode": "window", "window": "0x50a2"})).success
    shots = len(use.seen)
    got = await computer(action="screenshot")
    assert got.success and "实时画面" in got.data and len(use.seen) == shots + 1 and did == ["run"]
    assert stage.live.current(stage.assist["id"]).view["mode"] == "screen"
    stage.client.box = [100.0, 100.0]
    ran = await computer(action="run", command="dir", title="看看", reason="x")
    assert ran.data.startswith("ok") and "图附在下面" in ran.data and len(use.seen) == shots + 2
