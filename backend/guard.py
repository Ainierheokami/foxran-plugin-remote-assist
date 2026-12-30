"""防着对方电脑是坏人的：连过别人电脑的对话，她做什么先看放行名单，不在名单上的先问超管。

对方能在文件、命令输出、窗口标题、画面里写话来指使她，提示词拦不住，所以在执行前由程序拦（宿主的 app.tools.gates）。
标记从对方连上（或者她翻出以前的记录）开始，存在库里，重启不丢。协助结束、她也说完了，就把这期间的工作过程从她的上下文里拿掉，
随即解除（tidy）；拿不掉的，结束后留 24 小时。没有标记的对话直接放过。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import sqlite3
import time
import unicodedata
import uuid
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Union
from urllib.parse import urlsplit

from app.logger import setup_logger

from . import config, rules, store

logger = setup_logger(__name__)

OWNER = __name__
KEEP_SECONDS = 24 * 3600
TIDY_SECONDS = 20.0   # 多久看一次有没有结束了、可以拿掉的
SETTLE_SECONDS = 60.0  # 结束后先等这么久：断开的提醒、最后几句话都在这时候
NOTED = 8  # 问的时候最多列几条她读过本机的什么

Params = Dict[str, Any]
Rule = Callable[[Any, "Mark", Params], Awaitable[bool]]


class Mark:
    """一个对话的标记。read：她经允许在本机做过什么，做过以后再往对方电脑送东西要问。"""

    def __init__(self, session_id: str, until: float, read: Optional[List[str]] = None, since: float = 0) -> None:
        self.session_id, self.until, self.read = session_id, until, read or []
        self.since = since  # 从什么时候开始标的，之后的过程都要拿掉；0 是旧版本留下的，不知道，等满 24 小时
        self.over: Optional[float] = None  # 什么时候发现已经没有连着的了
        self.stuck = False  # 拿不掉，不再试
        self.windows: Set[str] = set()  # 标记以后她自己新开的浏览器窗口：里面没有以前的登录状态
        self.warned: Set[tuple] = set()  # 哪一轮的哪个工具，已经提醒过它动的是服务器
        self.asking = asyncio.Lock()  # 一次只问一件，免得回一句「允许」对上了另一件


_marks: Dict[str, Mark] = {}
_DID = {"query": "查系统信息", "list_dir": "看文件夹", "read_file": "读文件", "screenshot": "截屏", "windows": "看开着的窗口",
        "run": "运行命令", "write_file": "改文件", "control": "实时操作"}
_TABLE = "CREATE TABLE IF NOT EXISTS guards(session_id TEXT PRIMARY KEY, until REAL NOT NULL, read TEXT NOT NULL DEFAULT '[]', since REAL NOT NULL DEFAULT 0)"


# ---- 标记 ----

def _write(sql: str, *values: Any) -> None:
    with store._lock, closing(store._connect()) as db, db:
        db.execute(_TABLE)
        db.execute(sql, values)


def _save(mark: Mark) -> None:
    _write("INSERT INTO guards(session_id,until,read,since) VALUES (?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET until=excluded.until, read=excluded.read, since=excluded.since",
           mark.session_id, mark.until, json.dumps(mark.read, ensure_ascii=False), mark.since)


def _owner(session_id: Any) -> str:
    """重放、子代理的临时会话都算原来那个对话的。"""
    from app.runtime import private_sessions

    return private_sessions.owner(session_id)


def of(session_id: Any) -> Optional[Mark]:
    if not _marks:
        return None
    mark = _marks.get(_owner(session_id))
    return mark if mark is not None and mark.until > time.time() else None


def put(session_id: str, until: float, since: Optional[float] = None) -> None:
    """标上，或者往后延。先记在内存里：就算库写不进去，也已经开始拦了。"""
    from app.runtime import private_sessions

    if not session_id:
        return
    session_id = _owner(session_id)
    mark = of(session_id)
    if mark is None:
        mark = _marks[session_id] = Mark(session_id, until, since=time.time() if since is None else since)
    mark.over = None
    mark.until = max(mark.until, until)
    private_sessions.hold_learning(session_id, owner=OWNER)
    _save(mark)


def _connected_until(session_id: str) -> float:
    """这个对话还连着的协助最晚到几点，分享来的也算；没有就是 0。"""
    shown = store.shown()
    return max((item["ends_at"] for item in store.connected() if item["session_id"] == session_id or (item["id"], session_id) in shown), default=0.0)


def joined(assist: Dict[str, Any]) -> None:
    put(assist["session_id"], assist["ends_at"] + KEEP_SECONDS)


def shared(assist: Dict[str, Any], session_id: str, share_id: int) -> None:
    """靠分享用这台电脑的对话，看到对方任何东西之前叫：和协助自己的对话一样标上。"""
    session_id, until = _owner(session_id), assist["ends_at"] + KEEP_SECONDS
    store.show_to(assist["id"], session_id, share_id)
    mark = of(session_id)
    if mark is None or mark.until < until:
        put(session_id, until)


def looked_back(session_id: str) -> None:
    """她要读以前的协助记录了：那里面也有对方电脑上的字。"""
    put(session_id, time.time() + KEEP_SECONDS)


def ended(session_id: str) -> None:
    """协助提前结束：从现在起再留 24 小时。"""
    mark = _marks.get(session_id)
    if mark is not None:
        mark.until = max(time.time(), _connected_until(session_id)) + KEEP_SECONDS
        _save(mark)


class StillConnected(Exception):
    pass


def release(session_id: str) -> bool:
    """解除。还连着的不行；没有标记返回 False。"""
    from app.runtime import private_sessions

    if session_id not in _marks:
        return False
    if _connected_until(session_id):
        raise StillConnected
    # 行留着，只记下解除的时间：之前说的话重启以后也不能拿去学
    now = time.time()
    _write("UPDATE guards SET until=?, read='[]' WHERE session_id=?", min(now, _marks[session_id].until), session_id)
    _marks.pop(session_id)
    private_sessions.release_learning(session_id, now)
    logger.info("[远程协助] 对话 %s 的防护解除了", session_id)
    return True


def forget(session_id: str) -> None:
    """对话删掉了。"""
    if _marks.pop(session_id, None) is not None:
        _write("DELETE FROM guards WHERE session_id=?", session_id)


def sweep() -> None:
    for session_id, mark in list(_marks.items()):
        if mark.until <= time.time():
            try:
                release(session_id)
            except StillConnected:
                ended(session_id)


def _what_was_done(mark: Mark) -> str:
    """拿掉以后留给她的一段。只写次数：标题、路径、电脑名里都可能有对方写的字。"""
    shown = store.shown()
    counts: Dict[str, List[int]] = {}
    for assist in store.list_assists():
        if assist["session_id"] != mark.session_id and (assist["id"], mark.session_id) not in shown:
            continue
        for op in store.ops(assist["id"]):
            if op["created_at"] >= mark.since and op["state"] in ("done", "failed", "refused") and op["kind"] in _DID:
                count = counts.setdefault(op["kind"], [0, 0])
                count[0] += 1
                count[1] += op["state"] != "done"
    done = "、".join(f"{_DID[kind]} {total} 次" + (f"（{bad} 次没做成）" if bad else "") for kind, (total, bad) in counts.items())
    return ("【系统说明：远程协助】这个对话里的协助已经结束，中间看到的内容和操作过程不再留在你的上下文里，你跟用户说过的话还在。"
            + (f"这期间你在对方电脑上：{done}。" if done else "")
            + "问起细节，以你说过的话为准，没说过的别猜；能用 remote_computer 的 history 就翻记录，翻不了就让用户到网页「远程协助」里看。")


async def tidy() -> None:
    """结束了的：把看过对方电脑的过程从她的上下文里拿掉，拿掉了就解除防护。正忙着就下次再来。"""
    from app.context.withhold import BUSY, DONE, withhold_work

    for mark in list(_marks.values()):
        if not mark.since or mark.stuck:
            continue
        if await asyncio.to_thread(_connected_until, mark.session_id):
            mark.over = None
            continue
        if mark.over is None:
            mark.over = time.monotonic()
        if time.monotonic() - mark.over < SETTLE_SECONDS:
            continue
        try:
            note = await asyncio.to_thread(_what_was_done, mark)
            if mark.over is None or _marks.get(mark.session_id) is not mark:  # 刚又连上了，或者已经解除了
                continue
            result = await withhold_work(mark.session_id, mark.since, note)
            if result == DONE:
                release(mark.session_id)  # 中间不能有 await，免得夹进来一轮
            elif result != BUSY:
                mark.stuck = True
                logger.info("[远程协助] 对话 %s 的过程没法全部拿掉，防护留到时间", mark.session_id)
        except StillConnected:
            mark.over = None
        except Exception:
            logger.exception("[远程协助] 对话 %s 的过程没有拿掉，防护先留着", mark.session_id)


def load() -> None:
    from app.runtime import private_sessions

    with store._lock, closing(store._connect()) as db, db:
        db.execute(_TABLE)
        if "since" not in {row["name"] for row in db.execute("PRAGMA table_info(guards)")}:  # 3.9.0 以前没有
            db.execute("ALTER TABLE guards ADD COLUMN since REAL NOT NULL DEFAULT 0")
        db.execute("DELETE FROM guards WHERE until<?", (time.time() - store.KEEP_SECONDS,))
        rows = db.execute("SELECT * FROM guards").fetchall()
    from . import game

    _marks.clear()
    for row in rows:
        if row["until"] > time.time():
            read = [what for what in json.loads(row["read"]) if not game.only_lists(what)]  # 3.6.0 以前把脚本清单也算进去了
            _marks[row["session_id"]] = Mark(row["session_id"], row["until"], read, row["since"])
            private_sessions.hold_learning(row["session_id"], owner=OWNER)
        else:
            private_sessions.release_learning(row["session_id"], row["until"])
    for assist in store.connected():  # 从没有防护的旧版更新上来时，正连着的也要标上
        put(assist["session_id"], assist["ends_at"] + KEEP_SECONDS, 0)
    ends = {assist["id"]: assist["ends_at"] for assist in store.connected()}
    for assist_id, session_id in store.shown():
        if assist_id in ends:
            put(session_id, ends[assist_id] + KEEP_SECONDS, 0)


def listing() -> List[Dict[str, Any]]:
    """给协助页面看的。"""
    items = store.connected()
    ids = {item["id"] for item in items}
    connected = {item["session_id"] for item in items} | {session for assist_id, session in store.shown() if assist_id in ids}
    return [{"session_id": mark.session_id, "until": mark.until, "connected": mark.session_id in connected}
            for mark in list(_marks.values()) if mark.until > time.time()]


def start() -> None:
    from app.tools.gates import register_gate

    load()
    register_gate(gate, owner=OWNER)


def stop() -> None:
    from app.runtime import private_sessions
    from app.tools.gates import unregister_gates

    unregister_gates(OWNER)
    private_sessions.forget_owner(OWNER)
    _marks.clear()


# ---- 放行名单用到的判断 ----

async def _sandboxed(ctx: Any, _: Mark, args: Params) -> bool:
    """没绑项目时，文件和命令都在这个对话自己的沙盒里；绑了项目、指定了 SSH 目标就是真的机器。"""
    from app.projects.workspace import resolve_workspace

    return not args.get("target") and not resolve_workspace(ctx.session_id).is_project


def _public(address: str) -> bool:
    ip: Any = ipaddress.ip_address(address.split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    # 198.18/15 是有些代理软件给公网域名编的假地址，内网不会用
    return ip.is_global or ip in ipaddress.ip_network("198.18.0.0/15")


async def _public_url(url: Any) -> bool:
    """公开网页：http(s)，而且域名查出来的都不是本机和内网地址。"""
    from app.agent.compression.url_mapper import url_mapper

    try:
        parts = urlsplit(str(url_mapper.key_to_text(str(url))).strip().strip("\"'").replace("&amp;", "&"))
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return False
        found = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(parts.hostname, parts.port or 443), 10)
        return bool(found) and all(_public(item[4][0]) for item in found)
    except (OSError, ValueError, asyncio.TimeoutError):
        return False


async def _media(ctx: Any, values: Any) -> bool:
    """图和视频：对话里的、公开网址的可以；本机别处的文件、内网地址不行。"""
    from app.media.errors import MediaInputError
    from app.media.references import normalize_media_references
    from app.runtime.paths import MEDIA_CACHE_DIR
    from app.tools.file_resolver import session_sandbox_root

    if not values:
        return True
    try:
        sources = normalize_media_references(values, ctx)
    except MediaInputError:
        return False
    allowed = [Path(MEDIA_CACHE_DIR).resolve(), session_sandbox_root(session_ctx=ctx)]
    for source in sources:
        if source.startswith("data:") or source.startswith("/api/media/cache/") and ".." not in source:
            continue
        if "://" in source:
            if not await _public_url(source):
                return False
        elif not any(root in Path(source).resolve().parents for root in allowed):
            return False
    return True


async def _seeing(ctx: Any, _: Mark, args: Params) -> bool:
    blocks = [part for part in args.get("content") or [] if isinstance(part, dict) and part.get("type") not in ("text", "input_text")]
    return await _media(ctx, [value for value in (args.get("image_identifier"), args.get("image_identifiers"), args.get("images"), blocks) if value])


_BROWSE = {"search", "goto", "click", "type", "press", "scroll", "back", "refresh", "wait_for_change", "screenshot", "get_content", "get_dom_tree",
           "form_snapshot", "quiz_snapshot", "list_assets", "switch_tab", "next_page", "previous_page", "close"}


def _window(ctx: Any, args: Params) -> str:
    """浏览器工具实际会用哪个窗口，和它自己的算法一致。"""
    from app.tools.plugins.web_browser import tools as browser

    asked = browser._clean_optional_str(args.get("session_id"))
    if getattr(ctx, "is_subagent", False) and asked in (None, "", "default"):
        return f"{ctx.session_id}_browser"
    return str(asked or browser.get_browser_search_text(("browser", "default_session_id"), "default", env_name="FOXRAN_BROWSER_DEFAULT_SESSION_ID"))


async def _browsing(ctx: Any, mark: Mark, args: Params) -> bool:
    """看公开网页：窗口是标记以后新开的，没有登录过什么；现在停着的和要去的都是公开地址。"""
    from app.tools.plugins.web_browser.browser_manager import get_browser_manager

    steps = args.get("steps") or [] if args.get("action") == "batch" else [args]
    if not isinstance(steps, list) or not steps or not all(isinstance(step, dict) and step.get("action") in _BROWSE for step in steps):
        return False
    window = _window(ctx, args)
    manager = await get_browser_manager()
    data = manager._active_sessions.get(window)
    if window not in mark.windows and (data is not None or manager.get_session_state_path(window).exists()):
        return False
    here = data["page"].url if data is not None else ""
    if here and here != "about:blank" and not await _public_url(here):
        return False
    for step in steps:
        if step["action"] == "goto" and not all([await _public_url(step[key]) for key in ("text", "url", "value", "parameter") if step.get(key)]):
            return False
    mark.windows.add(window)
    return True


async def _own_job(ctx: Any, mark: Mark, args: Params) -> bool:
    """只能查这个对话自己的后台任务。"""
    from app.projects.background import BackgroundJobError, get_jobs

    if args.get("action") != "list":
        try:
            job = await asyncio.to_thread(get_jobs().get, str(args.get("job_id") or ""))
        except BackgroundJobError:
            return True  # 没有这个任务，工具自己会说
        if _owner(job.get("session_id")) != mark.session_id:
            return False
    await _note(mark, "看了本机后台任务的输出")
    return True


async def _own_tool_job(ctx: Any, mark: Mark, args: Params) -> bool:
    from app.tools.core.job_manager import _job_dir, _read_json, _safe_job_id

    if args.get("action") == "list":
        return False  # 它列的是所有对话的
    try:
        job = await asyncio.to_thread(_read_json, _job_dir(_safe_job_id(str(args.get("job_id") or ""))) / "job.json", {})
    except ValueError:
        return False
    return _owner(job.get("session_id")) == mark.session_id


def _only(*actions: str) -> Rule:
    async def check(_: Any, __: Mark, args: Params) -> bool:
        return args.get("action") in actions

    return check


# ---- 名单：不在里面的一律先问，新装的工具也是 ----

# 工具名 -> (什么情况下直接放行，为什么可以)。True 是都放行
ALLOWED: Dict[str, tuple[Union[bool, Rule], str]] = {
    "remote_computer": (True, "协助本身；能做什么由对方定，往对方送本机内容另外问"),
    "remote_control": (True, "同上"),
    "bring_helper": (True, "用户点名请来接手的；交代的话里有没有本机内容在请的时候问；它自己碰不到本机"),
    "sandbox": (_sandboxed, "没绑项目时在这个对话自己的容器里跑"),
    "run_command": (_sandboxed, "同上；绑了项目或指定 SSH 目标就是真的机器，要问"),
    "read_file": (_sandboxed, "没绑项目时只看得到这个对话的沙盒"),
    "list_files": (_sandboxed, "同上"),
    "search_files": (_sandboxed, "同上"),
    "extract_archive": (_sandboxed, "同上"),
    "workspace_files": (_sandboxed, "没绑项目时只改得到这个对话的沙盒"),
    "edit_file": (_sandboxed, "同上"),
    "vision_understanding": (_seeing, "看对话里的和公开网址的图；本机别处的文件、内网地址要问"),
    "web_search": (_seeing, "搜公开网页；附的图同上"),
    "image_search": (True, "按文字搜公开的图"),
    "browser_interact": (_browsing, "用没登录过的新窗口看公开网页；登录过的窗口、内网地址、下载、存登录状态要问"),
    "read_chat_file": (True, "只读得到这个对话里发过的文件，存进沙盒"),
    "read_tool_result": (True, "只读得到这个对话里工具已经给过的结果"),
    "expand_url_ref": (True, "把网址写全，不访问"),
    "load_more_tools": (True, "只加载工具说明，用的时候照样过名单"),
    "skill_manager": (_only("list_skills", "get_skill_details", "activate_skill", "deactivate_skill"), "只读说明；装、改、跑脚本要问"),
    "background_job": (_own_job, "查和停这个对话自己的任务，任务本身起的时候问过了"),
    "job_manager": (_own_tool_job, "同上；列出全部会看到别的对话的，要问"),
    "list_watches": (True, "只看这个对话在盯什么"),
    "session_usage": (True, "只看这个对话用了多少"),
    "reply_policy": (_only("view"), "只看这个对话的回话设置；改要问"),
}
# 计划里的动作（不是工具）。tool_use、add_memory 会变成工具调用，到那里再判断
ACTIONS: Dict[str, tuple[Union[bool, Rule], str]] = {
    **dict.fromkeys(("thought_process", "decision", "grounding", "pass", "wait", "sleep", "task_op", "update_memory", "affect_update",
                     "concern_update", "followup_control"), (True, "只动这个对话自己的内部状态；要进长期记忆的那部分由宿主按标记拦掉")),
    **dict.fromkeys(("tool_use", "add_memory"), (True, "真正执行时按工具再判断一次")),
    "send": (True, "只发到这个对话里"),
    "defer": (True, "最多过一小时在这个对话里接着做，到时候照样过名单"),
}


async def _cron(_: Any, __: Mark, args: Params) -> bool:
    return args.get("operation") == "list"


ACTIONS["cron"] = (_cron, "只看排了什么；定时任务会一直自己跑下去，加和取消要问")

_MEMORY = {"add_memory", "delete_memory", "update_self_model", "open_cognition_review", "resolve_cognition_review"}
# 只往外做、不带回本机内容的：允许过也不算读过本机
_NOTHING_BACK = {"cron", "subscribe", "end_watch", "delete_msg", "poke", "reply_policy", "image_generation", "song_generation", "video_gen", *_MEMORY}


async def _passes(rules: Dict[str, tuple[Union[bool, Rule], str]], ctx: Any, mark: Mark, name: str, args: Params) -> bool:
    rule = rules.get(name, (False, ""))[0]
    return rule if isinstance(rule, bool) else await rule(ctx, mark, args)


def _helping(ctx: Any) -> bool:
    """请来的帮手在用工具：交代给它的话已经问过了，它自己读不到本机，手上不会有别的本机内容。"""
    from app.tasks.core.inline_vision import IMAGE_SINK

    return (getattr(ctx, "session_notes", None) or {}).get(IMAGE_SINK) is not None


def _sends(name: str, args: Params) -> bool:
    """这一下会不会把字送到对方电脑上：命令、文件、打字，还有给对方看的说明、要打开的路径。"""
    if name == "bring_helper":  # 交代的话会发给外部服务，也可能被写到对方电脑上
        return True
    if name == "remote_control":
        steps = args.get("steps") or []
        return bool(args.get("title") or args.get("goal")) or args.get("action") == "act" and any(not isinstance(step, dict) or step.get("do") in ("type", "key") for step in steps)
    if name == "remote_computer":
        return args.get("action") in ("start", "run", "write_file", "request", "list_dir", "read_file") or any(args.get(key) for key in ("title", "reason", "impact"))
    return False


# ---- 问 ----

def visible(text: str) -> str:
    """看不见的、会改变显示顺序的字符写成编号，不让人看到的和实际的不一样。"""
    return "".join(char if char in "\n\t" or unicodedata.category(char) not in ("Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp") else f"<U+{ord(char):04X}>" for char in text)


def full(name: str, args: Params) -> str:
    """完整的参数。值里换的行都缩进，冒充不了另一项。"""
    lines = [f"工具：{name}"]
    for key, value in args.items():
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=1, default=str)
        lines.append(f"{key}：" + "\n    ".join(visible(text).split("\n")))
    return "\n".join(lines)


async def _ask(mark: Mark, name: str, args: Params, summary: str, where: str = "") -> Optional[str]:
    from app.projects.approval import ApprovalRequest, approval_manager, denial_message

    async with mark.asking:
        outcome = await approval_manager.request(ApprovalRequest(
            approval_id=uuid.uuid4().hex[:12], session_id=mark.session_id, project_name="", kind="guard",
            summary=summary, detail=full(name, args), cwd="", rule="", once_only=True))
    return None if outcome.approved else f"「{name}」没有执行。{f'它动的是{where}。' if where else ''}{denial_message(outcome)}"


async def _note(mark: Mark, what: str) -> None:
    if what not in mark.read:
        mark.read = [*mark.read, what][-NOTED:]
        await asyncio.to_thread(_save, mark)


# ---- GameSight 的票据：放行和发哪种票是同一次调用里定的（为什么见 game.py） ----

@dataclass
class _Let:
    """关卡刚放过的那一次调用。"""

    session_id: str
    name: str
    remote: bool  # 真是没问人就放行的，票据只限远程；假是超管点过允许的
    used: bool = False


# 关卡和工具在同一个协程里先后跑，所以跟着这一次调用走，同时来几个也不会拿错
_let: ContextVar[Optional[_Let]] = ContextVar("remote_assist_let", default=None)


def only_remote(session_id: str, server: str, tool: str) -> bool:
    """这一次 MCP 调用的票据要不要写成只限远程。

    打开了设置、会话在防护中时，只有超管刚点过的那一次不限；对不上号的、没经过关卡的（宿主代查进度）都限。"""
    let = _let.get()
    if let is not None and (let.session_id, let.name) == (session_id, f"{server}_{tool}".replace("-", "_")):
        if let.remote:
            return True
        if not let.used:
            let.used = True
            return False
    settings = config.load_config()
    return settings.guard_game and settings.feed_enabled and settings.guard_game_server in ("", server) and of(session_id) is not None


async def _game(ctx: Any, turn: rules.Turn, mark: Mark, name: str, args: Params) -> bool:
    settings = config.load_config()
    if not settings.feed_enabled:
        return False
    from . import game

    if not await game.passes(turn, bool(mark.read), name, args):
        return False
    _let.set(_Let(str(ctx.session_id), name, True))
    return True


async def gate(ctx: Any, name: str, args: Params, action: bool) -> Optional[str]:
    _let.set(None)
    turn = rules.turn_of(ctx)  # 每一步都看：叫醒的那一轮要在有人插话之前记下是谁的
    if action and name == "cron" and args.get("operation", "add") == "add" and rules.borrowed(turn):
        return "定时任务没有加：这一轮在做别人托付的事，现在加会记在刚插话的人名下。让要加的人自己单独说一次。"
    if not _marks:
        return None
    mark = of(getattr(ctx, "session_id", ""))
    if mark is None:
        if name == "browser_interact":  # 别的对话也用了同名的窗口，里面可能登录了
            for other in _marks.values():
                other.windows.discard(_window(ctx, args))
        return None
    if action:
        if await _passes(ACTIONS, ctx, mark, name, args):
            return None
    elif _sends(name, args) and mark.read and not _helping(ctx):
        known = "；".join(mark.read)
        return await _ask(mark, name, args, f"要把下面的内容送到对方电脑上。她在这个对话里看过本机的东西（{known}），确认里面没有不该给对方的")
    elif await _passes(ALLOWED, ctx, mark, name, args) or await _game(ctx, turn, mark, name, args):
        return None
    from . import game

    where = await game.where(turn, name, args)
    this = (tuple(sorted(str(one) for one in (getattr(ctx, "session_notes", None) or {}).get("current_task_message_ids") or [])), name)
    if this not in mark.warned and (wrong := await game.wrong_computer(turn, where)):
        mark.warned = {one for one in mark.warned if one[0] == this[0]} | {this}
        return f"「{name}」{wrong}"
    refused = await _ask(mark, name, args, f"她想用「{name}」{f'，动的是{where}' if where else ''}。这个对话连过别人的电脑，这一步可能是对方电脑上的文字指使的", where)
    if refused is None:
        _let.set(_Let(str(ctx.session_id), name, False))
        mark.windows.clear()  # 经允许的操作可能在窗口里登录了什么
        if name in _MEMORY:
            from app.runtime import private_sessions

            private_sessions.let_through()
        if name not in _NOTHING_BACK and not game.only_lists(name):
            await _note(mark, " ".join(visible(f"{name} {args.get('action') or args.get('command') or args.get('path') or args.get('prompt') or ''}").split())[:60])
    return refused
