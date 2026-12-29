"""把要做的事交给客户电脑、等结果回来。对方用 HTTP 长轮询取，所以它在内网也行。

权限由对方在客户端定：每次 poll 都带着最新的 allow，这里记下来给人和模型看，也省得把注定被拒的事交过去。
这一道真正的关卡在客户端，它每次执行前自己判断。聊天里发起的还要过设置那一道（rules.py），在这里拦。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import shutil
import time
from typing import Any, Callable, Dict, List, Optional

from PIL import Image

from app.logger import setup_logger

from . import config, guard, limits, rules, store

logger = setup_logger(__name__)

POLL_SECONDS = 25.0
OFFLINE_SECONDS = 70.0
MAX_TEXT = 200_000
MAX_IMAGE = 6_000_000
MAX_PIXELS = 40_000_000  # 比一块 8K 屏大一点；十几 KB 的图也能声称有几亿像素，解开就把内存撑爆
CONSENT_SECONDS = 60
MAX_RUN_SECONDS = 600
LIVE_AGAIN_SECONDS = 2.0

# 只看不改的查询，由客户端内置，不接受任意命令
QUERIES = {
    "system": "查看系统信息", "disks": "查看磁盘空间", "processes": "查看正在运行的程序", "services": "查看系统服务",
    "network": "查看网络设置", "printers": "查看打印机和打印任务", "events": "查看最近的系统错误", "software": "查看装了哪些软件",
}
# 对方能给的几项权限
ALLOW = config.ALLOW
LEVELS = {"always": "不用再问", "ask": "每次问对方", "never": "没给"}
# 种类 -> (参数, 要哪项权限；None 是不用权限)
KINDS: Dict[str, tuple[Dict[str, type], Optional[str]]] = {
    "query": ({"name": str}, None),
    "list_dir": ({"path": str}, "folder"),
    "read_file": ({"path": str}, "folder"),
    "screenshot": ({}, "screenshot"),  # 参数是一个画面选择，见 check_view
    "windows": ({}, "screenshot"),
    "run": ({"command": str, "timeout": int}, "run"),
    "write_file": ({"path": str, "content": str}, "write_file"),
    "request": ({"want": list}, None),
}
# 算改动对方电脑的。control 是实时操控，由 live 直接记进 store，不从这里交过去
CHANGES = ("run", "write_file", "control")
_TITLES = {"list_dir": "查看文件夹", "read_file": "读取文件", "screenshot": "截取屏幕", "windows": "看开着哪些窗口",
           "run": "运行命令", "write_file": "修改文件", "request": "请你放开几项权限"}

# 实时操控：在等客户端来连时返回 {"id": ...}，没有或已经连上返回 None。由 backend/live.py 提供，没装时一直是 None
live_for: Callable[[str], Optional[Dict[str, Any]]] = lambda assist_id: None
# 协助结束时叫实时操控一起停：(assist_id, reason)
end_live: Callable[[str, str], None] = lambda assist_id, reason: None
# 开始做一件事，实时操控开着时显示在对方的状态条上：(assist_id, 做什么)
say_doing: Callable[[str, str], None] = lambda assist_id, text: None
# 分享收回（gone）或改成只能看时，叫停靠它开的实时操控：(assist_id, share_id, gone, reason)
drop_live: Callable[[str, int, bool, str], None] = lambda assist_id, share_id, gone, reason: None

_seen: Dict[str, float] = {}
_allow: Dict[str, Dict[str, str]] = {}
_waiting: Dict[str, asyncio.Event] = {}
_turn: Dict[str, asyncio.Lock] = {}
_told: Dict[str, tuple[Any, float]] = {}
_doing: Dict[str, tuple[Any, str]] = {}  # 正在做的 -> (靠哪个分享, 种类)
_polls: Dict[str, int] = {}  # 每次协助最新的是第几个 poll


def _bell(key: str) -> asyncio.Event:
    return _waiting.setdefault(key, asyncio.Event())


def wake(assist_id: str) -> None:
    """叫醒正挂着的 poll，让它马上再看一眼有没有事、要不要开实时操控。"""
    _bell(assist_id).set()


def online(assist: Dict[str, Any]) -> bool:
    return assist["state"] == "connected" and time.time() - _seen.get(assist["id"], 0.0) < OFFLINE_SECONDS


def touch(assist_id: str) -> None:
    _seen[assist_id] = time.time()


def seen_at(assist_id: str) -> float:
    """对方上次来问是什么时候。只在内存里，重启后还没来过的是 0。"""
    return _seen.get(assist_id, 0.0)


def set_allow(assist_id: str, given: Dict[str, Any]) -> None:
    """记下对方现在给的权限。没写的、看不懂的都当没给。"""
    _allow[assist_id] = {kind: given[kind] if isinstance(given.get(kind), str) and given[kind] in LEVELS else "never" for kind in ALLOW}


def allow(assist_id: str) -> Dict[str, str]:
    return dict(_allow.get(assist_id) or dict.fromkeys(ALLOW, "never"))


def allowed_text(given: Dict[str, str]) -> str:
    """给人和模型看的一句话。"""
    return "；".join(f"{LEVELS[level]}：{'、'.join(names)}" for level in LEVELS if (names := [ALLOW[kind] for kind in ALLOW if given.get(kind) == level]))


def usable_text(assist: Dict[str, Any], given: Dict[str, str]) -> str:
    """对方给的里面真能用的，加上设置不让用的。"""
    return "。".join(filter(None, (allowed_text({kind: level for kind, level in given.items() if not rules.refused(assist, kind)}), off_text(assist))))


def off_text(assist: Dict[str, Any]) -> str:
    """设置里不让这次协助用的几项；都能用就是空的。"""
    off = [name for kind, name in ALLOW.items() if rules.refused(assist, kind)]
    return f"设置里不让用：{'、'.join(off)}。这几项对方给了也用不了，别去请对方" if off else ""


# ---- 画面选择 ----

_VIEW: Dict[str, tuple[Dict[str, Any], tuple[str, ...]]] = {  # 种类 -> (能带的, 必须带的)
    "screen": ({"screen": str}, ()), "region": ({"rect": 4}, ("rect",)), "window": ({"window": str}, ("window",)),
    "target": ({"rect": 4, "margin": (0, 2000)}, ("rect",)), "cursor": ({"size": 2}, ()),
}
_VIEW_ALWAYS = {"fps": (1, 30), "max": (320, 2560), "quality": (30, 90)}


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def check_view(view: Any) -> None:
    """画面选择写得对不对。空的就是整个主屏。"""
    if view == {}:
        return
    mode = view.get("mode") if isinstance(view, dict) else None
    if mode not in _VIEW:
        raise ValueError(f"画面选择的 mode 只能是 {'、'.join(_VIEW)}")
    can, must = _VIEW[mode]
    can = {**can, **_VIEW_ALWAYS}
    if extra := sorted(set(view) - set(can) - {"mode"}):
        raise ValueError(f"画面选择 {mode} 里没有 {'、'.join(extra)}")
    if missing := [key for key in must if key not in view]:
        raise ValueError(f"画面选择 {mode} 要写 {'、'.join(missing)}")
    for key, value in view.items():
        rule = can.get(key)
        if rule is str and not (isinstance(value, str) and value.strip()):
            raise ValueError(f"{key} 要填 windows 查到的 id")
        if isinstance(rule, tuple) and not (_whole(value) and rule[0] <= value <= rule[1]):
            raise ValueError(f"{key} 是 {rule[0]} 到 {rule[1]} 的整数")
        if isinstance(rule, int) and not (isinstance(value, list) and len(value) == rule and all(map(_whole, value)) and min(value[-2:]) > 0):
            raise ValueError(f"{key} 要写成 {'[x, y, 宽, 高]' if rule == 4 else '[宽, 高]'}，都是整数，宽高大于 0")


def check(assist: Dict[str, Any], kind: str, args: Dict[str, Any], reason: str) -> None:
    if kind not in KINDS:
        raise ValueError(f"没有 {kind} 这种操作")
    wanted, permission = KINDS[kind]
    if kind == "screenshot":
        check_view(args)
    elif set(args) != set(wanted) or any(not isinstance(args[key], kind_) or isinstance(args[key], bool) for key, kind_ in wanted.items()):
        raise ValueError(f"{kind} 的参数要正好是 {'、'.join(wanted) or '（没有）'}")
    if kind == "query" and args["name"] not in QUERIES:
        raise ValueError(f"能查的有：{'、'.join(QUERIES)}")
    if any(not args[key].strip() for key in ("path", "command") if key in args):
        raise ValueError("路径和命令不能是空的")
    if kind == "run" and not 1 <= args["timeout"] <= MAX_RUN_SECONDS:
        raise ValueError(f"timeout 是 1 到 {MAX_RUN_SECONDS} 秒")
    if kind == "request" and (not args["want"] or any(not isinstance(item, str) or item not in ALLOW for item in args["want"])):
        raise ValueError(f"want 从这几项里选：{'、'.join(ALLOW)}")
    if kind in (*CHANGES, "request") and not reason.strip():
        raise ValueError("要写 reason：对方会看着它决定同不同意")
    for item in args["want"] if kind == "request" else filter(None, [permission]):
        if why := rules.refused(assist, item):
            raise ValueError(why)
    if permission and online(assist) and allow(assist["id"])[permission] == "never":
        raise ValueError(f"对方没有给「{ALLOW[permission]}」这项权限，只有对方自己能放开。真需要的话，用 request 去请（want 写 {permission}，reason 写清为什么），对方同意了再做")


async def ask(assist: Dict[str, Any], kind: str, args: Dict[str, Any], *, title: str = "", reason: str = "", impact: str = "", by: Any = None) -> Dict[str, Any]:
    """交给对方做，等到有结果。对方拒绝、超时没理都算有结果。by 是谁要做的（shares.Grant），没有就是网页和调试接口。

    一台电脑一次只交一件：对方那边本来就逐件弹窗，都交过去的话，排在后面的还没轮到就先超时了。"""
    check(assist, kind, args, reason)
    async with _turn.setdefault(assist["id"], asyncio.Lock()):
        current = await asyncio.to_thread(store.get, assist["id"])
        if current is None or current["state"] != "connected":
            raise ValueError("协助已经结束，或者对方还没连上")
        if not online(current):
            raise ValueError("对方的电脑没连着（可能睡眠了、断网了，或者关了窗口）")
        check(current, kind, args, reason)  # 排队的时候对方可能改了权限
        if by is not None and (why := await asyncio.to_thread(by.lost, kind in CHANGES)):
            raise ValueError(why)
        return await _ask(current, kind, args, title, reason, impact, by)


async def _ask(assist: Dict[str, Any], kind: str, args: Dict[str, Any], title: str, reason: str, impact: str, by: Any) -> Dict[str, Any]:
    title = title.strip() or QUERIES.get(str(args.get("name")), "") or _TITLES.get(kind, kind)
    op_id = await asyncio.to_thread(store.add_op, assist["id"], kind, args, title[:80], reason.strip()[:300], impact.strip()[:300], by.who if by else "")
    bell = _bell(op_id)
    if by is not None and by.share_id:
        _doing[op_id] = (by, kind)
        if why := await asyncio.to_thread(by.lost, kind in CHANGES):  # 刚交出去就收回了
            await _call_off(op_id, by, why)
    wake(assist["id"])
    say_doing(assist["id"], title)
    logger.info("[远程协助] %s：%s（%s）", assist["id"], title[:80], kind)
    permission = KINDS[kind][1]
    asks = kind == "request" or (permission is not None and allow(assist["id"])[permission] != "always")
    limit = (CONSENT_SECONDS if asks else 0) + (args["timeout"] if kind == "run" else 60) + 30
    try:
        await asyncio.wait_for(bell.wait(), limit)
    except asyncio.TimeoutError:
        await asyncio.to_thread(store.finish_op, op_id, assist["id"], "failed", "对方的电脑没有回应。命令可能已经跑了，先看看结果再决定要不要重来")
    except asyncio.CancelledError:
        await asyncio.shield(asyncio.to_thread(store.finish_op, op_id, assist["id"], "cancelled", "被叫停"))
        raise
    finally:
        _waiting.pop(op_id, None)
        _doing.pop(op_id, None)
    done = await asyncio.to_thread(store.op, op_id)
    if done is None:
        raise ValueError("协助记录已经删除")
    if by is not None and done["state"] == "done" and (why := await asyncio.to_thread(by.lost, kind in CHANGES)):  # 刚做完就收回了，内容不给
        return {**done, "state": "cancelled", "text": why, "image": ""}
    return done


async def _call_off(op_id: str, by: Any, why: str) -> None:
    await asyncio.to_thread(store.finish_op, op_id, by.assist["id"], "cancelled", f"{why}，这一步停了，已经跑起来的可能做了一部分")
    if bell := _waiting.get(op_id):
        bell.set()


async def drop(share_id: int, reason: str) -> None:
    """分享收回或改小了：靠它正在做的、排着队的都停下。库里要先改好。"""
    for op_id, (by, kind) in list(_doing.items()):
        if by.share_id == share_id and await asyncio.to_thread(by.lost, kind in CHANGES):
            await _call_off(op_id, by, reason)


def _live_due(assist_id: str) -> tuple[Optional[Dict[str, Any]], float]:
    """要不要叫对方来连实时操控，和不用马上说时过多久再看。

    刚说过的同一个先不重复：对方正在连，马上又来问的话会空转。"""
    live = live_for(assist_id)
    if live is None:
        _told.pop(assist_id, None)
        return None, POLL_SECONDS
    told, at = _told.get(assist_id, (None, 0.0))
    left = at + LIVE_AGAIN_SECONDS - time.monotonic()
    if told == live.get("id") and left > 0:
        return None, left
    return live, 0.0


def _now_off(assist_id: str, kind: str) -> bool:
    """这种操作现在的设置还让不让做。"""
    permission, assist = KINDS[kind][1] if kind in KINDS else None, store.get(assist_id)
    return bool(permission and assist and rules.refused(assist, permission))


async def poll(assist_id: str, have: List[str], seconds: Optional[float] = None) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """客户端来问有没有事做，返回（要做的事, 要开的实时操控）；都没有就挂着等一会儿。

    一次协助只留最新的一个：对方断线重来时旧的还挂着，也免得有人拿一个令牌挂几千个。"""
    until = time.monotonic() + (POLL_SECONDS if seconds is None else seconds)
    bell = _bell(assist_id)
    mine = _polls[assist_id] = _polls.get(assist_id, 0) + 1
    bell.set()
    while True:
        touch(assist_id)
        bell.clear()  # 先清再查：查完之后新来的不会漏
        found = await asyncio.to_thread(store.next_op, assist_id, have)
        if _polls.get(assist_id) != mine:  # 刚取到的那件会再发给新的那个
            return None, None
        if found is not None and await asyncio.to_thread(_now_off, assist_id, found["kind"]):  # 排着队的时候设置收紧了
            await asyncio.to_thread(store.finish_op, found["id"], assist_id, "failed", "设置刚改了，这一步没有做")
            if waiting := _waiting.get(found["id"]):
                waiting.set()
            continue
        live, again = _live_due(assist_id)
        left = until - time.monotonic()
        if found is not None or live is not None or left <= 0:
            if live is not None:
                _told[assist_id] = (live.get("id"), time.monotonic())
            return found, live
        current = await asyncio.to_thread(store.get, assist_id)
        if current is None or current["state"] != "connected":
            return None, None
        try:
            await asyncio.wait_for(bell.wait(), min(left, again))
        except asyncio.TimeoutError:
            pass
        if _waiting.get(assist_id) is not bell or _polls.get(assist_id) != mine:  # 结束了，插件停了，或者又来了一个
            return None, None


class _Full(Exception):
    """截图占满了设置里给的地方。"""


def _save_image(assist_id: str, op_id: str, data: str) -> str:
    try:
        raw = base64.b64decode(data, validate=True)
    except binascii.Error as exc:
        raise ValueError("图片内容不对") from exc
    suffix = ".png" if raw.startswith(b"\x89PNG\r\n\x1a\n") else ".jpg" if raw.startswith(b"\xff\xd8\xff") else ""
    if not suffix or len(raw) > MAX_IMAGE:
        raise ValueError("只收 6MB 以内的 PNG 或 JPEG")
    try:
        width, height = Image.open(io.BytesIO(raw), formats=["PNG", "JPEG"]).size  # 只读头，不解码
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("图片内容不对") from exc
    if width * height > MAX_PIXELS:
        raise ValueError("图片太大")
    if store.images_size() + len(raw) > config.load_config().screenshots_mb * 1_000_000:
        raise _Full
    target = store.folder(assist_id)
    target.mkdir(parents=True, exist_ok=True)
    (target / f"{op_id}{suffix}").write_bytes(raw)
    return f"{op_id}{suffix}"


async def finish(assist_id: str, op_id: str, state: str, text: str = "", image: str = "") -> bool:
    if state not in ("done", "failed", "refused"):
        raise ValueError("state 不对")
    found = await asyncio.to_thread(store.op, op_id)
    if found is None or found["assist_id"] != assist_id or found["state"] not in store.OPEN:
        return False
    if image and found["kind"] != "screenshot":
        raise ValueError("这件事不该有图片")
    if state != "refused" and await asyncio.to_thread(_now_off, assist_id, found["kind"]):  # 做的时候设置收紧了：内容不给她，也不留
        text, image = "设置刚改了，这一步的结果没有给" + ("。对方的电脑上可能已经做了" if found["kind"] in CHANGES else ""), ""
    if found["kind"] == "request" and state == "done":
        try:
            given = limits.read_json(text)
        except ValueError:
            given = None
        if not isinstance(given, dict):
            raise ValueError("text 要是新的权限，写成 JSON")
        set_allow(assist_id, given)  # 不等下一次 poll，马上就能接着做
        text = json.dumps(allow(assist_id))
    try:
        name = await asyncio.to_thread(_save_image, assist_id, op_id, image) if image else ""
    except _Full:
        logger.warning("[远程协助] 截图占满了设置里的上限，没有收新的")
        name, state, text = "", "failed", "服务器存截图的地方满了。到网页「远程协助」删掉旧记录，或在「设置 → 远程协助」调大「截图最多占多少 MB」"
    if len(text) > MAX_TEXT:
        text = f"{text[:MAX_TEXT]}\n（太长，后面的没有传回来）"
    saved = await asyncio.to_thread(store.finish_op, op_id, assist_id, state, text, name)
    if name and not saved and await asyncio.to_thread(store.op, op_id) is None:  # 存图的时候记录被删了，别留下没人管的图
        await asyncio.to_thread(shutil.rmtree, store.folder(assist_id), True)
    if bell := _waiting.get(op_id):
        bell.set()
    return saved


async def end(assist_id: str, reason: str) -> None:
    pending = [item["id"] for item in await asyncio.to_thread(store.ops, assist_id) if item["state"] in store.OPEN]
    before = await asyncio.to_thread(store.get, assist_id)
    looking = [session_id for shown_id, session_id in await asyncio.to_thread(store.shown) if shown_id == assist_id]
    await asyncio.to_thread(store.end, assist_id, reason)
    if before is not None and before["state"] == "connected":
        for session_id in (before["session_id"], *looking):
            await asyncio.to_thread(guard.ended, session_id)
    for key in (*pending, assist_id):
        if bell := _waiting.pop(key, None):
            bell.set()
    for kept in (_seen, _allow, _turn, _told, _polls):
        kept.pop(assist_id, None)
    try:
        end_live(assist_id, reason)
    except Exception:
        logger.exception("[远程协助] %s 的实时操控没有停干净", assist_id)
    logger.info("[远程协助] %s 结束：%s", assist_id, reason)


async def close() -> None:
    """插件停用或更新：正等着的都放掉。协助本身留着，重新启用后对方的程序拿着原来的令牌接着用。"""
    await asyncio.to_thread(store.cancel_open, "远程协助插件停用或更新了，这一步没有做完")
    for key in list(_waiting):
        _waiting.pop(key).set()


def known_before(assist: Dict[str, Any]) -> str:
    """这台电脑以前协助过的话，一两句说清做过什么。"""
    past = store.earlier(assist)
    if not past:
        return ""
    lines = []
    for item in past:
        day = time.strftime("%m-%d", time.localtime(item["connected_at"]))
        changed = [f"{op['title']}（{'做完了' if op['state'] == 'done' else '没做成'}）" for op in item["ops"] if op["kind"] in CHANGES and op["state"] in ("done", "failed")]
        looked = list(dict.fromkeys(op["title"] for op in item["ops"] if op["kind"] not in (*CHANGES, "request", "share") and op["state"] == "done"))
        lines.append(f"{day} " + "；".join(part for part in (f"动过：{'、'.join(changed[-6:])}" if changed else "没有改动", f"看过：{'、'.join(looked[:6])}" if looked else "") if part))
    return "以前也协助过这台电脑。" + "。".join(lines) + "。细节用 remote_computer 的 history 看；情况可能已经变了，要用的再查一遍。"


def history_text(assist: Dict[str, Any], limit: int = 16_000) -> str:
    """以前几次的每一步：做了什么、命令、结果开头。"""
    parts: List[str] = []
    for item in store.earlier(assist):
        parts.append(f"== {time.strftime('%Y-%m-%d %H:%M', time.localtime(item['connected_at']))}（{item['end_reason'] or '进行中'}）")
        for op in item["ops"]:
            what = op["args"].get("command") or op["args"].get("path") or ""
            what = what if isinstance(what, str) else ""
            state = {"done": "做完了", "failed": "没做成", "refused": "对方没同意"}.get(op["state"], "没做")
            parts.append(f"- {op['title']}：{state}" + (f"\n  {what[:500]}" if what else "") + (f"\n  结果：{op['text'][:600]}" if op["text"] else ""))
    text = "\n".join(parts)
    return text[:limit] + ("\n（后面的省略了）" if len(text) > limit else "") if text else "没有以前的记录。"
