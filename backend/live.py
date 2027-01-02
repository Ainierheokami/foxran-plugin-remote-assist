"""实时操控：收对方电脑的画面流，把一串键鼠动作发过去。

客户端连 ``/remote-assist/live``，约定见客户端仓库的 docs/protocol.md 第二节。画面只放内存，只留最新一张，结束就清。

这一层不管是谁在操作：现在是 agent 一轮一轮地用（control_tool.py），以后可以是按帧实时推理的模型，
那种实现 :class:`Driver`，交给 :func:`drive` 就行。都跑在宿主的事件循环里，这里不解码图片。
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import secrets
import time
import uuid
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, replace
from typing import Any, AsyncIterator, Callable, Deque, Dict, List, Optional, Protocol, Sequence, Union

from fastapi import APIRouter, WebSocket

from app.logger import setup_logger

from . import broker, limits, rules, seal, store

logger = setup_logger(__name__)
router = APIRouter(tags=["远程协助"])

PATH = "/remote-assist/live"
HELLO_SECONDS = 5.0
# 还没报上令牌的连接最多同时这么多。满了请最早的走，不是不让新的进：正常的一连上就报，不会等到被请走；
# 不让新的进的话，几十条不说话的连接就能把所有人挡住
MAX_GREETING, GREETING_EACH = 30, 5
CALL_SECONDS = 40.0  # 等对方的程序来连
ASK_SECONDS = 90.0  # 等对方点同意
REPLY_SECONDS = 10.0  # 换画面、列窗口的回话
QUIET_SECONDS = 20.0  # 开始后每秒至少有一个画面头，这么久没动静就当断了
LOST_SECONDS = 60.0  # 断线后等它连回来
IDLE_SECONDS = 600.0  # 这么久没人看也没人动，就别再占着对方的屏幕
WATCH_SECONDS = 3.0
THINK_TICK_SECONDS = 2.0
STATUS_CHARS = 40  # 状态条上放得下这么多

MAX_FRAME = 4_000_000
MAX_HEADER = 4_096
MAX_TEXT = 128_000
MAX_SIDE = 2_560
MAX_MESSAGES = 120  # 每秒最多几条
MAX_BYTES = 30_000_000  # 每秒最多收多少，超了先不读，让对方自己慢下来。15 帧的 1280 画面大约 2–3 MB
MAX_OUT = 500  # 发不出去的攒到这么多就断开
MAX_PENDING = 30

MAX_STEPS = 200
MAX_ACT_MS = 30_000
# 协议保证客户端记得 60 秒内的帧，留点余量
FRAME_MEMORY_SECONDS = 50.0

PAUSED = {
    "user": "对方正在自己动键盘鼠标，停手 3 秒后会自动恢复。先别抢，等恢复了看一眼新画面再接着做",
    "button": "对方点了暂停，要对方自己点继续。在聊天里跟人说一声，等对方，别反复试",
    "secure": "对方的电脑停在管理员确认框或锁屏上，那里碰不了。请对方自己处理完再继续",
}

PROGRAM_BUSY = "GameSight 正在操作这台电脑，先让它停"


class LiveError(Exception):
    """做不成的原因，写成能直接给模型或人看的话。"""


class Ended(LiveError):
    """这一场已经结束。"""


class Refused(Ended):
    """对方没有同意。"""


class Replaced(Ended):
    """只看的一场让给了要操控的。"""


class _BadClient(Exception):
    """对方发来的东西不合约定。"""


@dataclass(frozen=True)
class Frame:
    n: int
    at: int  # 对方电脑的时钟，毫秒
    w: int
    h: int
    rect: tuple  # 在对方桌面上的位置，物理像素
    cursor: Optional[tuple]
    lost: bool  # target 模式跟丢了
    pic: int  # 画面内容来自第几帧；没变时 n 往前走，pic 不变
    got: float  # 收到的时刻，time.monotonic()
    jpeg: bytes = b""


@dataclass(frozen=True)
class Done:
    ok: bool
    text: str = ""
    step: Optional[int] = None  # 停在哪一步，从 0 数
    at: int = 0


# ---- 画面选择和动作 ----

def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and abs(value) < 1_000_000


def _numbers(value: Any, count: int) -> bool:
    return isinstance(value, (list, tuple)) and len(value) == count and all(_number(item) for item in value)


def _rect(value: Any) -> bool:
    return _numbers(value, 4) and value[2] > 0 and value[3] > 0


def check_view(view: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    view = {"mode": "screen", **(view or {})}
    for key in ("screen", "window"):
        if isinstance(view.get(key), int):  # 模型常把编号写成数字
            view[key] = str(view[key])
    for key in ("rect", "size"):
        if isinstance(view.get(key), (list, tuple)):  # 从图上换算来的常带小数
            view[key] = [round(item) if _number(item) else item for item in view[key]]
    try:
        broker.check_view(view)
    except ValueError as exc:
        raise LiveError(str(exc)) from exc
    return view


# 动作 -> (必填, 可选)
_STEPS = {
    "move": (set(), {"x", "y", "part", "ms"}), "click": (set(), {"x", "y", "part", "button", "count"}),
    "down": (set(), {"button"}), "up": (set(), {"button"}), "drag": ({"path"}, {"ms", "button"}),
    "scroll": (set(), {"x", "y", "part", "dx", "dy"}), "type": ({"text"}, {"cps"}), "key": ({"keys"}, {"ms"}),
    "wait": ({"ms"}, set()), "until_change": ({"rect"}, {"ms"}),
    "front": ({"window"}, set()), "minimize": ({"window"}, set()), "open": ({"app"}, set()),
}
_DESK_STEPS = ("front", "minimize", "open")  # 3.2 起的客户端才会
_STEP_RANGES = {"ms": (0, MAX_ACT_MS), "count": (1, 3), "cps": (1, 500), "dx": (-100, 100), "dy": (-100, 100)}
_FORBIDDEN = ({"win", "l"}, {"ctrl", "alt", "del"}, {"ctrl", "alt", "delete"})

# 本机程序操作一个窗口时能用的：不能打字、不能按组合键，多了按扫描码按住松开、转视角
_PROGRAM_STEPS = {
    **{do: (must, may - {"part"}) for do, (must, may) in _STEPS.items() if do in ("move", "click", "down", "up", "drag", "scroll", "wait")},
    "press": ({"scan"}, set()), "release": ({"scan"}, set()), "turn": ({"dx", "dy"}, {"ms"}),
}
_TURN_MOST = 10_000
_WIN_KEYS = (0xE05B, 0xE05C)


def _whole(value: Any, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def _bad_step(step: Any, w: int, h: int, program: bool = False) -> str:
    """这一步哪里不对；没问题返回空。"""
    can = _PROGRAM_STEPS if program else _STEPS
    if not isinstance(step, dict) or not isinstance(step.get("do"), str) or step["do"] not in can:
        return f"do 只能是 {'、'.join(can)}"
    do = step["do"]
    must, may = can[do]
    given = set(step) - {"do"}
    if missing := must - given:
        return f"{do} 要写 {'、'.join(sorted(missing))}"
    if extra := given - must - may:
        return f"{do} 没有 {'、'.join(sorted(extra))} 这个参数"
    if do in ("press", "release"):
        if not (_whole(step["scan"], 1, 0x7F) or _whole(step["scan"], 0xE001, 0xE07F)):
            return "scan 是键的扫描码，1 到 127，扩展键加 0xE000"
        return "不能按 Win 键" if step["scan"] in _WIN_KEYS else ""
    if do == "turn":
        if not (_whole(step["dx"], -_TURN_MOST, _TURN_MOST) and _whole(step["dy"], -_TURN_MOST, _TURN_MOST)):
            return f"dx、dy 是 -{_TURN_MOST} 到 {_TURN_MOST} 的整数"
        return "" if _whole(step.get("ms", 0), 0, 5000) else "ms 是 0 到 5000 的整数"
    if ("x" in step) != ("y" in step):
        return "x、y 要么都写，要么都不写"
    if "part" in step and (not isinstance(step["part"], int) or isinstance(step["part"], bool) or not 0 < step["part"] < 2 ** 31):
        return "part 是 parts 列出来的控件编号"
    if "part" in step and "x" in step:
        return "part 和 x、y 只写一样"
    if do in ("move", "scroll") and "part" not in step and "x" not in step:
        return f"{do} 要写 part，或者 x、y"
    for key, (low, high) in _STEP_RANGES.items():
        if key in step and not (_number(step[key]) and low <= step[key] <= high):
            return f"{key} 是 {low} 到 {high}"
    if do == "wait" and step["ms"] > 5000:
        return "wait 最多 5000 毫秒；等界面变化用 until_change"
    if step.get("button", "left") not in ("left", "right", "middle"):
        return "button 是 left、right 或 middle"
    if do == "type" and not (isinstance(step["text"], str) and 0 < len(step["text"]) <= 5000):
        return "text 是 1 到 5000 个字"
    if do == "key":
        keys = step["keys"]
        if not (isinstance(keys, list) and 1 <= len(keys) <= 6 and all(isinstance(key, str) and 0 < len(key) <= 20 for key in keys)):
            return "keys 是按键名的列表，如 [\"ctrl\", \"s\"]"
        if {key.lower() for key in keys} in _FORBIDDEN:
            return "锁屏和 Ctrl+Alt+Del 不能替对方按"
    if do in ("front", "minimize") and not (isinstance(step["window"], str) and re.fullmatch(r"0x[0-9a-fA-F]{1,16}", step["window"])):
        return "window 是 windows 列出来的窗口编号，如 0x50a2"
    if do == "open" and not (isinstance(step["app"], str) and 0 < len(step["app"].strip()) <= 100 and "\\" not in step["app"]):
        return "app 只写开始菜单里的程序名，不能写路径；已经开着的用 front 切过去"
    if do == "until_change" and not _rect(step["rect"]):
        return "rect 是图里的 [x, y, 宽, 高]"
    points = step.get("path", [])
    if do == "drag" and not (isinstance(points, list) and 2 <= len(points) <= 200 and all(_numbers(point, 2) for point in points)):
        return "path 是 2 到 200 个 [x, y]"
    if "x" in step:
        if not (_number(step["x"]) and _number(step["y"])):
            return "x、y 要是数字"
        points = [(step["x"], step["y"])]
    if do == "until_change":
        points = [step["rect"][:2]]
    if any(not (0 <= x <= w and 0 <= y <= h) for x, y in points):
        return f"坐标超出了那张图（{w}×{h}）"
    return ""


def _step_ms(step: Dict[str, Any]) -> float:
    if step["do"] == "type":
        return len(step["text"]) * 1000 / step.get("cps", 25)
    return step.get("ms", {"move": 300, "drag": 500, "until_change": 3000, "key": 40, "turn": 0, "front": 500, "minimize": 300, "open": 6000}.get(step["do"], 50))


def check_steps(steps: Any, w: int, h: int, program: bool = False) -> float:
    """不对就说清是第几步；对的话返回大约要做多少毫秒。"""
    if not isinstance(steps, (list, tuple)) or not 1 <= len(steps) <= MAX_STEPS:
        raise LiveError(f"steps 要有 1 到 {MAX_STEPS} 步")
    for number, step in enumerate(steps, 1):
        if problem := _bad_step(step, w, h, program):
            raise LiveError(f"第 {number} 步不对：{problem}。这一串都没有做")
    total = sum(_step_ms(step) for step in steps)
    if total > MAX_ACT_MS:
        raise LiveError(f"这一串加起来约 {total / 1000:.0f} 秒，一次最多 {MAX_ACT_MS // 1000} 秒，分成几次。这一串都没有做")
    return total


def by_part(steps: Sequence[Dict[str, Any]]) -> bool:
    """整串都不看图上的坐标：有按控件点的，别的也都不带位置。"""
    return any("part" in step for step in steps) and not placed(steps)


def placed(steps: Sequence[Dict[str, Any]]) -> bool:
    """有没有哪一步写了图上的位置。"""
    return any("x" in step or "path" in step or "rect" in step for step in steps)


def lets_go(steps: Any) -> bool:
    """整串都是松开按键、松开鼠标。"""
    return isinstance(steps, list) and bool(steps) and all(isinstance(step, dict) and step.get("do") in ("release", "up") for step in steps)


def scale_steps(steps: Sequence[Dict[str, Any]], kx: float, ky: float) -> List[Dict[str, Any]]:
    """给人看的图缩小过时，把上面的坐标换回原图。"""
    out = []
    for step in steps:
        step = dict(step)
        if "x" in step:
            step["x"], step["y"] = round(step["x"] * kx), round(step["y"] * ky)
        if "path" in step:
            step["path"] = [[round(x * kx), round(y * ky)] for x, y in step["path"]]
        if "rect" in step:
            x, y, w, h = step["rect"]
            step["rect"] = [round(x * kx), round(y * ky), max(1, round(w * kx)), max(1, round(h * ky))]
        out.append(step)
    return out


# ---- 一场操控 ----

class _Link:
    """一条连接。要发的都排进队列由一个任务发，谁也不用等对方收。"""

    def __init__(self, ws: WebSocket, channel: seal.Channel) -> None:
        self.ws = ws
        self.channel = channel
        self.out: "asyncio.Queue[Optional[bytes]]" = asyncio.Queue()
        self.stuck = asyncio.Event()
        self.why = ""  # 为什么断的，只进日志
        self.since = time.monotonic()

    def send(self, **message: Any) -> None:
        if self.out.qsize() >= MAX_OUT:
            self.why = self.why or "发给对方的积压太多"
            self.stuck.set()
            return
        self.out.put_nowait(seal.even(message))

    def finish(self) -> None:
        self.out.put_nowait(None)

    async def write(self) -> None:
        while (text := await self.out.get()) is not None:
            await asyncio.wait_for(self.ws.send_bytes(self.channel.close(b"\0" + text)), QUIET_SECONDS)


class Live:
    """一次协助里的一场操控。用 :func:`start` 开。"""

    def __init__(self, assist_id: str, view: Dict[str, Any], control: bool, title: str, purpose: str = "control", only: str = "") -> None:
        self.id = uuid.uuid4().hex[:12]
        self.assist_id = assist_id
        self.view = self._wanted = view
        self.control = control
        self.purpose = purpose  # control 是 agent 开的；watch 是只看的，program 是本机程序在操作，这两种什么时候停由 feed.py 管
        self.only = only  # 只能操作这一个窗口，由对方的程序强制
        self.no_control = ""  # 设置里不让动键鼠、只分享了看时的原因
        self.by: Any = None  # 谁要开的（shares.Grant）；网页和本机程序不带票据的没有
        self.title = title
        self.state = "calling"  # calling 等客户端来连 / asking 等对方同意 / ready / lost 断线 / ended
        self.paused = ""
        self.reason = ""
        self.refused = self.replaced = False
        self._pics = _pics.get(assist_id, 0)
        self.screens: List[Dict[str, Any]] = []
        self.windows: List[Dict[str, Any]] = []
        self.can: List[str] = []  # 对方的程序会哪些后来加的本事
        self.names: Dict[int, str] = {}  # 最近列过的控件叫什么，写记录用
        self.doing = self.title
        self.hands: Any = None  # 正替她操作的小循环（hands.py）
        self.frame: Optional[Frame] = None
        self.recent: Deque[Frame] = deque(maxlen=round(FRAME_MEMORY_SECONDS) * 30)  # 只有位置和时间，不带图
        self._view_from = 0  # 从第几帧起是现在的画面范围
        self._link: Optional[_Link] = None
        self._bell = asyncio.Event()
        self._seq = 0
        self._acts: Dict[int, "asyncio.Future[Done]"] = {}
        self._acts_until = 0.0
        self._replies: Dict[str, "asyncio.Future[Dict[str, Any]]"] = {}
        self._turn = asyncio.Lock()
        self._used = self._lost_at = time.monotonic()
        self._thinking_since: Optional[float] = None
        self._watcher = asyncio.create_task(self._watch())
        self._counter = asyncio.create_task(self._count())

    # -- 给上层用的 --

    async def latest(self, after: Optional[Frame] = None, timeout: float = 5.0) -> Optional[Frame]:
        """最新的画面。给了 after 就等到画面和它不一样；等不到返回 None。"""
        self._used = time.monotonic()
        return self.frame if await self._until(lambda: self._fresh(after), timeout) else None

    async def watch(self, after: int, timeout: float) -> Optional[Frame]:
        """给网页上旁观的人：内容和第 after 帧不同了就给。不算“有人在用”，不会因为开着网页就一直占着对方。"""
        fresh = lambda: self.frame is not None and self.picture(self.frame) != after
        return self.frame if await self._until(fresh, timeout) else None

    def picture(self, frame: Frame) -> int:
        """给旁观的人用的画面编号：换了一场也接着往上走，不会和上一场的撞上。"""
        return self._pics + frame.pic

    def frame_at(self, number: int) -> Frame:
        """旁观的人说的编号换回这一场的那一帧。上一场的、没给过的、太旧的都不认。"""
        n = number - self._pics
        if n < 1:
            raise LiveError("那张图是上一场的，坐标不能用了。先取新的画面再做")
        if self.frame is not None and self.frame.pic == n:
            return self.frame  # 内容没变，用最新的位置：窗口可能挪过
        for frame in reversed(self.recent):
            if frame.n == n:
                return frame
        raise LiveError("没有这张图，或者太旧了。先取新的画面再做")

    async def until(self, ready: Callable[[], bool], timeout: float) -> bool:
        """等到 ready 为真，或者到时间。这一场停了就抛 Ended。"""
        return await self._until(ready, timeout)

    def nudge(self) -> None:
        """叫醒在等的，让它们再看一眼。"""
        self._ring()

    def same_view(self, frame: Frame) -> bool:
        """这张图拍的是不是现在的画面范围。"""
        return frame.n >= self._view_from

    def _fresh(self, after: Optional[Frame]) -> bool:
        return self.state == "ready" and self.frame is not None and self.same_view(self.frame) and (after is None or self.frame.pic != after.pic)

    async def frames(self, until: Callable[[], bool] = lambda: False) -> AsyncIterator[Frame]:
        """画面一变就给最新的；来不及看的直接跳过。这一场结束，或者 until 为真时停。"""
        last: Optional[Frame] = None
        with suppress(Ended):
            while True:
                await self._until(lambda: until() or self._fresh(last), IDLE_SECONDS)
                if until():
                    return
                if self._fresh(last) and self.frame is not None:
                    last = self.frame
                    yield last

    async def settled(self, quiet: float = 0.4, timeout: float = 4.0) -> tuple[Optional[Frame], bool]:
        """等画面停下来：quiet 秒没有新图就算停了。返回 (画面, 停没停)。"""
        quiet = max(quiet, 2.5 / self.view.get("fps", 15))
        end = time.monotonic() + max(timeout, quiet)
        frame = await self.latest()
        while frame is not None and (left := end - time.monotonic()) > 0:
            newer = await self.latest(frame, min(quiet, left))
            if newer is None:
                return self.frame, left >= quiet
            frame = newer
        return frame, False

    def send_act(self, steps: Sequence[Dict[str, Any]], on: Optional[Frame]) -> "asyncio.Future[Done]":
        """发出去就回来，结果在返回的 Future 里；它一定会有结果，不会一直挂着。"""
        link = self._ready()
        if not self.control:
            raise LiveError(self.no_control or "这一场对方只让看，没让动键盘鼠标")
        if self.paused:
            raise LiveError(PAUSED[self.paused])
        if self.purpose != "program" and "windows" not in self.can and any(isinstance(step, dict) and step.get("do") in _DESK_STEPS for step in steps):
            raise LiveError("对方的程序版本旧，还不会 front、minimize、open。用 remote_computer 的 run，或者按键、点任务栏来做；要用的话请对方重新下载最新的程序")
        now = time.monotonic()
        program = self.purpose == "program"
        if on is None:
            spent, number = check_steps(steps, *((MAX_SIDE, MAX_SIDE) if program else (0, 0)), program), 0
            if placed(steps):
                raise LiveError("写了坐标就要写 on：是哪张图上的" if program else "还没看过画面，不能写坐标，先 look")
        else:
            if not self.same_view(on):
                raise LiveError("画面范围已经换了，这些坐标是旧图上的，看了新图再做")
            spent, number = check_steps(steps, on.w, on.h, program), on.n
        if on is not None and now - on.got > FRAME_MEMORY_SECONDS:
            # 想得太久，对方已经不记得那一帧了。画面一直没变的话，用最新的帧号是一回事
            if self.frame is None or self.frame.pic != on.pic:
                raise LiveError("那张图太旧了，画面后来变过。先看新的画面再做")
            number = self.frame.n
        if len(self._acts) >= MAX_PENDING and not (program and lets_go(steps)):  # 松开的一定要发得出去
            raise LiveError("前面的动作还没做完，等一等再发")
        self._used = now
        self._seq += 1
        self._acts_until = max(self._acts_until, now) + spent / 1000 + 15
        future: "asyncio.Future[Done]" = asyncio.get_running_loop().create_future()
        self._acts[self._seq] = future
        link.send(t="act", seq=self._seq, on=number, steps=list(steps))
        return future

    async def act(self, steps: Sequence[Dict[str, Any]], on: Optional[Frame], wait: bool = True) -> Union[Done, "asyncio.Future[Done]"]:
        """做一串动作。wait 为假时不等做完，返回 Future。等的过程中被取消，对方那边也会停手、松开按键。"""
        future = self.send_act(steps, on)
        if not wait:
            return future
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            self.cancel("被叫停了")
            raise

    def cancel(self, why: str = "已经取消") -> None:
        """放弃没做完的动作，松开按着的键。等着的马上有结果。"""
        if self._link is not None and self.state == "ready":
            self._link.send(t="cancel")
        self._drop_acts(why)

    def hold(self) -> None:
        """还按着键：对方的程序 3 秒没听到动静就会全部松开。"""
        self._ready().send(t="hold")

    async def set_view(self, view: Dict[str, Any]) -> Frame:
        """换画面范围，返回新范围的第一张图。没换成就保持原来的。"""
        view = check_view(view)
        async with self._turn:
            answer = await self._ask("view", view=view)
            if answer.get("ok") is not True:
                raise LiveError(f"画面没换成，还是原来的范围：{answer['text'] or '对方的程序没说原因'}")
            frame = await self.latest(timeout=REPLY_SECONDS)
        if frame is None:
            raise LiveError("范围换了，但新画面一直没来")
        return frame

    async def list_windows(self, using: bool = True) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """现在的屏幕和窗口。旁观的人来问时 using 为假，不算有人在用。"""
        async with self._turn:
            used = self._used
            await self._ask("windows")
            if not using:
                self._used = used
        return self.screens, self.windows

    async def list_parts(self, window: str = "") -> Dict[str, Any]:
        """一个窗口里的按钮、输入框、文字。不写窗口就是最前面的。"""
        self._ready()
        if "parts" not in self.can:
            raise LiveError("对方的程序版本旧，还不会读控件，只能看图操作。要用的话请对方重新下载最新的程序")
        async with self._turn:
            answer = await self._ask("parts", **({"window": window} if window else {}))
        if answer.get("ok") is not True:
            raise LiveError(f"读不到控件：{answer['text'] or '对方的程序没说原因'}")
        for part in answer["parts"]:
            self.names[part["n"]] = part["name"]
        while len(self.names) > 2000:
            del self.names[next(iter(self.names))]
        return answer

    def status(self, text: str) -> None:
        """对方状态条上的一句话。"""
        self._thinking_since = None
        self._show_status(text)

    def _show_status(self, text: str) -> None:
        self.doing = " ".join(text.split())[:80]
        if self._link is not None and self.state == "ready":
            shown = self.doing if len(self.doing) <= STATUS_CHARS else self.doing[:STATUS_CHARS - 1] + "…"
            self._link.send(t="status", text=shown)

    def told(self, stage: str, text: str) -> None:
        """宿主说她到哪一步了（app/tasks/core/live_work.py）。"""
        if stage == "thinking":
            if self._thinking_since is None:  # 重写一次接着算，别又从 0 数
                self._thinking_since = time.monotonic()
                self._show_status("正在想下一步")
        elif stage == "plan" and text:
            self.status(text.rpartition("→")[2].strip() or text)  # 箭头前面是对方想要什么，后面才是要做什么
        elif stage == "waiting":
            self.status("这一步做完了，在聊天里等回话")

    async def _count(self) -> None:
        """想的时候隔两秒报一次想了多久，看得出没卡住。"""
        while True:
            await asyncio.sleep(THINK_TICK_SECONDS)
            if self._thinking_since is not None:
                self._show_status(f"正在想下一步（{time.monotonic() - self._thinking_since:.0f} 秒）")

    def stop(self, reason: str = "做完了") -> None:
        self._end(reason)

    # -- 里面的 --

    def _ended(self) -> Ended:
        if self.replaced:
            return Replaced(self.reason)
        what = "画面停了" if self.purpose == "watch" else "实时操控已经结束"
        return Refused(f"对方没有同意：{self.reason}") if self.refused else Ended(f"{what}：{self.reason}")

    def _ready(self) -> _Link:
        if self.state == "ended":
            raise self._ended()
        if self.state != "ready" or self._link is None:
            raise LiveError("对方的电脑断线了，正在等它连回来" if self.state == "lost" else "对方还没准备好")
        return self._link

    def _ring(self) -> None:
        bell, self._bell = self._bell, asyncio.Event()
        bell.set()

    async def _until(self, ready: Callable[[], bool], timeout: float) -> bool:
        end = time.monotonic() + timeout
        while True:
            if self.state == "ended":
                raise self._ended()
            if ready():
                return True
            left = end - time.monotonic()
            if left <= 0:
                return False
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._bell.wait(), left)

    async def _ask(self, kind: str, **message: Any) -> Dict[str, Any]:
        link = self._ready()
        self._used = time.monotonic()
        future = self._replies[kind] = asyncio.get_running_loop().create_future()
        if kind == "view":
            self._wanted = message["view"]
        link.send(t=kind, **message)
        try:
            return await asyncio.wait_for(future, REPLY_SECONDS)
        except asyncio.TimeoutError:
            raise LiveError("对方的程序没有回话，过一会儿再试") from None
        finally:
            self._replies.pop(kind, None)

    def _reply(self, kind: str, answer: Dict[str, Any]) -> bool:
        future = self._replies.get(kind)
        if future is None or future.done():
            return False
        future.set_result(answer)
        return True

    def _drop_acts(self, why: str) -> None:
        acts, self._acts, self._acts_until = self._acts, {}, 0.0
        for future in acts.values():
            if not future.done():
                future.set_result(Done(False, why))

    def _drop_replies(self, why: str) -> None:
        for future in self._replies.values():
            if not future.done():
                future.set_exception(LiveError(why))

    def _end(self, reason: str, refused: bool = False) -> None:
        if self.state == "ended":
            return
        self.state, self.reason, self.refused = "ended", reason, refused
        if _lives.get(self.assist_id) is self:
            del _lives[self.assist_id]
        if self._link is not None:
            if self.purpose == "program":
                self._link.send(t="cancel")  # 先把按着的键松开
            self._link.send(t="stop", reason=reason[:200])
            self._link.finish()
            self._link = None
        self._drop_acts(f"实时操控结束了：{reason}")
        self._drop_replies(f"实时操控结束了：{reason}")
        self.frame = None
        if self.recent:
            _pics[self.assist_id] = self._pics + self.recent[-1].n
        self.recent.clear()
        if self._watcher is not asyncio.current_task():
            self._watcher.cancel()
        self._counter.cancel()
        self._ring()
        logger.info("[远程协助] %s 实时操控结束：%s", self.assist_id, reason)

    async def _watch(self) -> None:
        """兜底：协助结束、断线太久、没人用、动作没回话，都不能一直挂着。"""
        while self.state != "ended":
            await asyncio.sleep(WATCH_SECONDS)
            now = time.monotonic()
            if self._acts and now > self._acts_until:
                self.cancel("对方的程序没有回话，不知道做了没有，先看看画面")
            if self.state == "lost" and now - self._lost_at > LOST_SECONDS:
                self._end("对方断线后没有连回来")
            elif self.purpose == "control" and now - self._used > IDLE_SECONDS and not self._acts:
                self._end("太久没有动静，自动停了")
            try:
                assist = await asyncio.to_thread(store.get, self.assist_id)
            except Exception:
                logger.warning("[远程协助] 查协助状态失败", exc_info=True)
                continue
            by = self.by
            if by is not None and (why := await asyncio.to_thread(by.lost, self.control)):
                self._end(why)
            elif assist is None or assist["state"] != "connected":
                self._end((assist or {}).get("end_reason") or "协助已经结束")
            else:
                self.follow_rules(assist)

    def follow_rules(self, assist: Dict[str, Any]) -> None:
        """设置收紧了就停。不悄悄降成只看：对方的状态条上还写着在操作，和实际对不上。要接着看就重新开一场。"""
        for kind in ("screenshot", *(["control"] if self.control else [])):
            if rules.refused(assist, kind):
                self._end(f"协助人改了设置，不能再{broker.ALLOW[kind]}")  # 对方也会看到这句

    # -- 连接 --

    def _attach(self, link: _Link) -> None:
        old, self._link = self._link, link
        if old is not None:
            self._drop_acts("对方重新连了一次，不知道做到哪了，先看看画面")
            self._drop_replies("对方重新连了一次，再试一次")
            old.stuck.set()  # 旧的多半已经断了，不等它把话发完
        self.state, self.paused = "asking", ""
        link.send(t="start", id=self.id, title=self.title, control=self.control, view=self.view, **({"only": self.only, "game": True} if self.only else {}))
        self._ring()

    def _detach(self, link: _Link) -> None:
        if self._link is not link:
            return  # 已经换成新的连接，或者这一场已经结束
        self._link, self.state, self.paused, self._lost_at = None, "lost", "", time.monotonic()
        self._drop_acts("对方的电脑断线了，不知道做到哪了，等它连回来先看看画面")
        self._drop_replies("对方的电脑断线了")
        self._ring()
        logger.info("[远程协助] %s 实时操控断线，等它连回来：连了 %.0f 秒，%s", self.assist_id, time.monotonic() - link.since, link.why or "发不出去")

    def _on_frame(self, link: _Link, data: bytes) -> None:
        head, jpeg = _split(data)
        if self.state != "ready":
            return
        last = self.frame
        if self.recent and head["n"] <= self.recent[-1].n:
            raise _BadClient("帧号没有往前走")
        link.send(t="ack", n=head["n"])
        rect, cursor = tuple(head["rect"]), tuple(head["cursor"]) if head["cursor"] is not None else None
        place = {"n": head["n"], "at": head["at"], "rect": rect, "cursor": cursor, "lost": head.get("lost") is True, "got": time.monotonic()}
        if head.get("same") is True:
            if last is None:
                return
            self.frame = replace(last, **place)
        else:
            self.frame = Frame(**place, w=head["w"], h=head["h"], pic=head["n"], jpeg=jpeg)
        self.recent.append(replace(self.frame, jpeg=b""))
        self._ring()

    def _on_text(self, text: str) -> None:
        message = _json(text, MAX_TEXT)
        kind = message.get("t")
        if kind == "ready" and self.state == "asking":
            self.state, self.control = "ready", self.control and message.get("control") is True
            self._list(message)
            can = message.get("can")
            self.can = [item for item in can if isinstance(item, str)][:20] if isinstance(can, list) else []
            if self.purpose == "program":
                if "game" not in self.can:  # 老程序不认识 only，不能让它放开整个桌面
                    self._end("对方的程序版本太旧，不会只操作一个窗口，请对方重新下载")
                elif not self.control:
                    self._declined()
                    self._end("只让看，没让动键盘鼠标", refused=True)
        elif kind == "here" and (why := _words(message)):  # 3.5 起，重连回来会说上次是怎么断的
            logger.info("[远程协助] %s 连回来了，那边说上次断开是：%s", self.assist_id, why)
        elif kind == "refused":
            if message.get("by") != "program":  # 窗口关了、权限没开这些不是主人不愿意
                self._declined()
            self._end(_words(message) or "没说原因", refused=True)
        elif kind == "bye":
            if message.get("by") != "program":  # 窗口关了、权限没开这些不是主人不愿意
                self._declined()
            self._end(_words(message) or "对方停止了操控")
        elif kind == "paused":
            self.paused = message["why"] if message.get("why") in list(PAUSED) else "button"
        elif kind == "resumed":
            self.paused = ""
        elif kind == "done":
            seq = message.get("seq")
            future = self._acts.pop(seq, None) if isinstance(seq, int) else None
            if future is not None and not future.done():
                step, at = message.get("step"), message.get("at")
                future.set_result(Done(message.get("ok") is True, _words(message), step if isinstance(step, int) else None, at if isinstance(at, int) else 0))
        elif kind == "view":
            if message.get("ok") is True:
                if not isinstance(message.get("n"), int):
                    raise _BadClient("换画面的回话少了 n")
                self.view, self._view_from = self._wanted, message["n"]
                self._reply("view", {"ok": True})
            else:
                self._reply("view", {"ok": False, "text": _words(message)})
        elif kind == "windows":
            self._list(message)
            self._reply("windows", {})
        elif kind == "parts":
            self._reply("parts", _parts(message) if message.get("ok") is True else {"ok": False, "text": _words(message)})
        self._ring()

    def _declined(self) -> None:
        """是对方自己不让看的，不是断线、没人看这些。当场就记，免得别的程序抢在收尾前又来要。"""
        if self.purpose != "control":
            declined[self.assist_id] = time.monotonic()
        if self.purpose == "program":
            declined_control[self.assist_id] = time.monotonic()

    def _list(self, message: Dict[str, Any]) -> None:
        for key, most in (("screens", 16), ("windows", 200)):
            items = message.get(key)
            setattr(self, key, [item for item in items if isinstance(item, dict)][:most] if isinstance(items, list) else [])


def _words(message: Dict[str, Any]) -> str:
    text = message.get("text")
    return " ".join(text.split())[:200] if isinstance(text, str) else ""


def _line(value: Any, most: int) -> str:
    return " ".join(value.split())[:most] if isinstance(value, str) else ""


def _parts(message: Dict[str, Any]) -> Dict[str, Any]:
    """只留认得的几样，长短都收住。"""
    kept: List[Dict[str, Any]] = []
    items = message.get("parts")
    for item in items[:300] if isinstance(items, list) else []:
        number = item.get("n") if isinstance(item, dict) else None
        if not isinstance(number, int) or isinstance(number, bool) or not 0 < number < 2 ** 31:
            continue
        kept.append({"n": number, "type": _line(item.get("type"), 20), "name": _line(item.get("name"), 100), "value": _line(item.get("value"), 200),
                     **{key: item[key] for key in ("on", "open", "off", "focus", "password") if isinstance(item.get(key), bool)}})
    return {"ok": True, "title": _line(message.get("title"), 80), "parts": kept, "more": message.get("more") is True}


class _Tampered(_BadClient):
    """不是对方发错了，是路上被动过。"""


def _json(text: Union[str, bytes], limit: int) -> Dict[str, Any]:
    if len(text) > limit:
        raise _BadClient("消息太大")
    try:
        found = limits.read_json(text)
    except ValueError as exc:
        raise _BadClient("不是 JSON") from exc
    if not isinstance(found, dict):
        raise _BadClient("不是 JSON 对象")
    return found


def _split(data: bytes) -> tuple[Dict[str, Any], bytes]:
    if len(data) > MAX_FRAME:
        raise _BadClient("一帧太大")
    size = int.from_bytes(data[:4], "big")
    if not 2 <= size <= min(MAX_HEADER, len(data) - 4):
        raise _BadClient("帧头长度不对")
    head = _json(data[4:4 + size], MAX_HEADER)
    whole = lambda key, low, high: isinstance(head.get(key), int) and not isinstance(head[key], bool) and low <= head[key] <= high
    head.setdefault("cursor", None)
    if not (whole("n", 1, 2 ** 53) and whole("at", 0, 2 ** 53) and whole("w", 1, MAX_SIDE) and whole("h", 1, MAX_SIDE)
            and _rect(head.get("rect")) and (head["cursor"] is None or _numbers(head["cursor"], 2))):
        raise _BadClient("帧头内容不对")
    jpeg = data[4 + size:]
    if head.get("same") is not True and not jpeg.startswith(b"\xff\xd8\xff"):
        raise _BadClient("画面不是 JPEG")
    return head, jpeg


_lives: Dict[str, Live] = {}
declined: Dict[str, float] = {}  # 只看的、本机程序操作的一场被对方拒绝或停掉的时刻，feed.py 用
declined_control: Dict[str, float] = {}  # 其中本机程序操作的；网页上点了看画面，这个也不清
_pics: Dict[str, int] = {}  # 上一场的画面编到了多少
_greeting: Dict["asyncio.Task[Optional[Live]]", str] = {}  # 正在核对的连接 -> 来源，先来的在前


def current(assist_id: str) -> Optional[Live]:
    """正在进行的那一场。"""
    return _lives.get(assist_id)


def of_session(session_id: str) -> Optional[Live]:
    """她在这个会话里正操控着的那一场。"""
    return next((live for live in _lives.values() if live.purpose == "control" and live.by is not None and live.by.session_id == session_id
                 and live.state in ("ready", "lost")), None)


def doing(assist_id: str, text: str) -> None:
    """操控着的时候又跑了命令、看了文件：状态条上也说一声。"""
    live = _lives.get(assist_id)
    if live is not None and live.purpose == "control":
        live.status(text)


def showing(assist_id: str) -> Optional[Dict[str, Any]]:
    """给网页看的：正在操控就说在做什么。"""
    live = _lives.get(assist_id)
    return {"id": live.id, "state": live.state, "doing": live.doing, "paused": live.paused, "control": live.control, "purpose": live.purpose,
            "who": live.by.who if live.by is not None else ""} if live is not None else None


def live_for(assist_id: str) -> Optional[Dict[str, Any]]:
    """放进 poll 的回答：只在等客户端来连（或断线后连回来）时有。"""
    live = _lives.get(assist_id)
    return {"id": live.id} if live is not None and live.state in ("calling", "lost") else None


async def follow_rules() -> None:
    """设置刚改过：正在进行的都马上照新的来。直接改文件的，_watch 几秒内也会看到。"""
    for live in list(_lives.values()):
        if assist := await asyncio.to_thread(store.get, live.assist_id):
            live.follow_rules(assist)


def end_for(assist_id: str, reason: str) -> None:
    """协助结束时叫停。没有在操控就什么都不做。"""
    if live := _lives.get(assist_id):
        live.stop(reason)
    _pics.pop(assist_id, None)
    declined.pop(assist_id, None)
    declined_control.pop(assist_id, None)


async def shutdown() -> None:
    """插件停用：告诉对方停了，给一点时间把话发出去。"""
    for greet in list(_greeting):
        greet.cancel()
    if _lives:
        for assist_id in list(_lives):
            end_for(assist_id, "服务器停了")
        await asyncio.sleep(0.2)


async def start(assist: Dict[str, Any], view: Optional[Dict[str, Any]] = None, control: bool = True, title: str = "", purpose: str = "control", only: str = "",
                by: Any = None) -> Live:
    """开一场，等到对方同意、第一张画面到了才返回。设置里不让动键鼠的、分享来只能看的，开成只看的，和对方只让看一样。by 是谁要开的（shares.Grant）。"""
    view = check_view(view)
    if assist["state"] != "connected":
        raise LiveError("协助已经结束，或者对方还没连上")
    before = _lives.get(assist["id"])
    if before is not None and (before.purpose != "watch" or purpose == "watch"):
        raise LiveError(PROGRAM_BUSY if before.purpose == "program" else "这次协助已经有一场实时操控在进行")
    if not broker.online(assist):
        raise LiveError("对方的电脑没连着（可能睡眠了、断网了，或者关了窗口）")
    if why := rules.refused(assist, "screenshot"):
        raise LiveError(why)
    no_control = rules.refused(assist, "control") or ("主人只分享了看，没分享操作" if by is not None and by.level != "operate" else "")
    if broker.allow(assist["id"])["screenshot"] == "never":
        more = "" if no_control else "，要操作再加 control"
        raise LiveError(f"对方没有给看屏幕的权限，只有对方自己能放开。真需要就用 remote_computer 的 request 去请（want 写 screenshot{more}）")
    if by is not None and (why := by.lost(control and not no_control)):  # 从这里到登记新的之间不能有 await：刚收回的停不到，别人也会插进来
        raise LiveError(why)
    if before is not None:
        before.replaced = True
        before.stop("协助人要开始操控，换成新的一场")
    live = _lives[assist["id"]] = Live(assist["id"], view, control and not no_control, " ".join(title.split())[:80], purpose, only)
    live.no_control, live.by = no_control, by
    broker.wake(assist["id"])
    try:
        if not await live._until(lambda: live.state != "calling", CALL_SECONDS):
            raise LiveError("对方的程序没有来连。可能断网、睡眠了，或者程序版本太旧不支持实时操控")
        if not await live._until(lambda: live.state == "ready", ASK_SECONDS):
            raise LiveError("对方一直没有点同意。在聊天里问问对方在不在")
        if await live.latest(timeout=REPLY_SECONDS) is None:
            raise LiveError("对方同意了，但画面一直没来")
    except BaseException as exc:
        live.stop(str(exc) or "被叫停了")
        raise
    return live


@router.websocket(PATH)
async def live_socket(ws: WebSocket) -> None:
    who = limits.source(ws)
    same = [greet for greet, its in _greeting.items() if who and its == who]
    if len(same) >= GREETING_EACH or len(_greeting) >= MAX_GREETING:
        oldest = same[0] if len(same) >= GREETING_EACH else next(iter(_greeting))
        _greeting.pop(oldest)
        oldest.cancel()
    greet = asyncio.create_task(_greet(ws))
    _greeting[greet] = who
    try:
        await asyncio.wait([greet])
    finally:
        _greeting.pop(greet, None)
        greet.cancel()
    # 被请走的回 1013，客户端会再连；1008 是不认，它就不再连了
    live, channel = (None, None) if greet.cancelled() or greet.exception() or greet.result() is None else greet.result()
    if live is None or channel is None or _lives.get(live.assist_id) is not live:  # 核对完到这里之间可能刚好结束了
        await _close(ws, 1013 if greet.cancelled() else 1008)
        return
    link = _Link(ws, channel)
    live._attach(link)
    tasks = [asyncio.create_task(job) for job in (_read(ws, live, link), link.write(), link.stuck.wait())]
    code = 1000
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if tasks[0].done() and isinstance(tasks[0].exception(), _BadClient):
            logger.warning("[远程协助] %s 发来的内容不对，断开：%s", live.assist_id, tasks[0].exception())
            code = 1013 if isinstance(tasks[0].exception(), _Tampered) else 1008  # 路上被动过的，让它换一条连接再来
        elif live.state == "ended":
            # 是它自己说停的：读的那边先结束，把要发的 stop 发完
            await asyncio.wait(tasks[1:2], timeout=1.0)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        live._detach(link)
        await _close(ws, code)


async def _close(ws: WebSocket, code: int) -> None:
    """对方不收数据时关连接也会一直等，所以限个时间。"""
    with suppress(Exception):
        await asyncio.wait_for(ws.close(code), 5.0)


async def _greet(ws: WebSocket) -> Optional[tuple[Live, seal.Channel]]:
    """认人：找到是哪一场，再让对方用钥匙封一句话。解开了才算，光知道编号的顶不掉正在用的连接。"""
    await ws.accept()
    try:
        return await asyncio.wait_for(_prove(ws), HELLO_SECONDS)
    except (asyncio.TimeoutError, _BadClient, seal.Forged):
        return None


async def _prove(ws: WebSocket) -> Optional[tuple[Live, seal.Channel]]:
    hello = _json((await ws.receive()).get("text") or "", MAX_HEADER)
    sid, salt = hello.get("sid"), hello.get("a")
    if hello.get("t") != "hello" or not isinstance(sid, str) or not isinstance(salt, str) or len(salt) != 32 or not store.could_be(sid):
        return None
    found = await asyncio.to_thread(store.by_sid, sid)
    live = _lives.get(found[0]["id"]) if found and found[0]["state"] == "connected" else None
    if found is None or live is None or live.id != hello.get("id"):
        return None
    ours = secrets.token_hex(16)
    channel = seal.Channel(found[1], sid, live.id, salt, ours)
    await ws.send_text(json.dumps({"t": "hi", "b": ours}))
    here = channel.open((await ws.receive()).get("bytes"))
    return (live, channel) if here[:1] == b"\0" and _json(here[1:], MAX_HEADER).get("t") == "here" else None


async def _read(ws: WebSocket, live: Live, link: _Link) -> None:
    since, count, size = time.monotonic(), 0, 0
    while live._link is link:
        try:
            message = await asyncio.wait_for(ws.receive(), QUIET_SECONDS if live.state == "ready" else ASK_SECONDS)
        except asyncio.TimeoutError:
            link.why = f"{QUIET_SECONDS:.0f} 秒没有动静"
            return
        if message["type"] == "websocket.disconnect" or live._link is not link:
            link.why = link.why or f"连接关了（{message.get('code', '没说')}）"
            return
        now = time.monotonic()
        if now - since >= 2:
            since, count, size = now, 0, 0
        count += 1
        if count > MAX_MESSAGES * 2:
            raise _BadClient("消息太密")
        if (data := message.get("bytes")) is not None:
            size += len(data)
            if len(data) > MAX_FRAME + 1000:
                raise _BadClient("一帧太大")
            try:
                plain = link.channel.open(data)
            except seal.Forged as exc:
                raise _Tampered("有一条解不开，路上可能被动过") from exc
            if plain[:1] == b"\1":
                live._on_frame(link, plain[1:])
            else:
                live._on_text(plain[1:].decode("utf-8", "replace"))
            if size > MAX_BYTES * 2:
                await asyncio.sleep(max(0.0, since + 2 - time.monotonic()))
        else:
            raise _Tampered("来了一条没加密的")


# ---- 驾驶员 ----

@dataclass(frozen=True)
class Move:
    """驾驶员的一次决定。"""

    steps: Sequence[Dict[str, Any]]
    on: Frame  # 坐标是照哪张画面定的
    instead: bool = False  # 真：前面没做完的不要了，直接做这个


class Driver(Protocol):
    """看着画面流操作的一方。frames 只给最新的画面，想得慢就自动跳帧；不再给动作就是做完了。"""

    def drive(self, frames: AsyncIterator[Frame], goal: str) -> AsyncIterator[Move]: ...


async def drive(live: Live, driver: Driver, goal: str) -> Done:
    """让驾驶员一直开到做完。暂停、断线、哪一步没做成都会停下来交回去，不会自己重试。"""
    sent: List["asyncio.Future[Done]"] = []

    def problem() -> Optional[Done]:
        if live.paused:
            return Done(False, PAUSED[live.paused])
        return next((future.result() for future in sent if future.done() and not future.result().ok), None)

    moves = driver.drive(live.frames(lambda: problem() is not None), goal)
    try:
        async for move in moves:
            if move.instead and any(not future.done() for future in sent):
                live.cancel("换了别的动作")
                sent = []
            if found := problem():
                return found
            sent = [future for future in sent if not future.done()]
            sent.append(live.send_act(move.steps, move.on))
        if sent:
            await asyncio.wait(sent)
        return problem() or (Done(False, live.reason) if live.state == "ended" else Done(True))
    except LiveError as exc:
        return Done(False, str(exc))
    finally:
        if any(not future.done() for future in sent):
            live.cancel("驾驶员停了")
        if close := getattr(moves, "aclose", None):
            await close()
