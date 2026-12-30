"""谁能让她用哪台电脑：主人自己的，和主人分享来的。

提示词、两个工具、请帮手、本机程序的票据都问这里的 :func:`grants` 或 :func:`reach`，不各认各的。
对方在自己电脑上给的权限、每场亲手同意，分享放不大。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from app.logger import setup_logger

from . import broker, config, guard, rules, store
from .rules import Turn, plain

logger = setup_logger(__name__)

LEVELS = {"watch": "只能看", "operate": "能操作"}
WATCH = ("query", "list_dir", "read_file", "screenshot", "windows")  # 只能看的也能做的
GONE, LOWERED = "分享收回了", "分享改成了只能看"
NONE = "这个会话没有连着别人的电脑。之前搬到私聊里做的，要到那个私聊里接着做；还没发起就用 start，或者让用户在网页「远程协助」里新建一次。"
# 主人的话往回找多久、几条
SAID_SECONDS, SAID_MESSAGES = 3600, 8


class CannotUse(Exception):
    """用不了，内容可以直接给她或人看。"""


@dataclass(frozen=True)
class Grant:
    """这一轮能用的一台。"""

    assist: Dict[str, Any]
    session_id: str
    level: str = "operate"
    share_id: int = 0  # 0 是这个会话自己的，不是分享来的
    mine: bool = False  # 这一轮就是主人本人
    group: bool = False
    name: str = ""  # 替谁做的
    away: bool = False  # 主人在别的聊天里连上的，在这里接着用

    def lost(self, operate: bool = False) -> str:
        """分享还在不在、还够不够；没问题返回空。"""
        level = store.share_level(self.share_id) if self.share_id else "operate"
        return GONE if not level else LOWERED if operate and level != "operate" and not self.mine else ""

    @property
    def who(self) -> str:
        """记在操作记录里的；主人自己的会话里做的不记。"""
        return self.name if self.share_id else ""


def owner_name(assist: Dict[str, Any], starter: Optional[Dict[str, Any]] = None) -> str:
    if starter is None:
        starter = store.starter(assist["id"])
    return plain(starter.get("user_name") or starter.get("user_id"), 30) or "网页上的协助人"


def owner(assist: Dict[str, Any], starter: Dict[str, Any]) -> Dict[str, str]:
    """主人是谁、在哪用；现在用不了的，note 里写原因。给网页的总览看。"""
    platform, user_id = store.account(starter)
    said = {"name": owner_name(assist, starter), "account": f"{platform}:{user_id}" if platform and user_id else ""}
    if not said["account"]:
        return {**said, "note": "在网页的对话里用"}
    saved = starter["conversation"]
    from app.inbound.events import ConversationRef

    turn = Turn(assist["session_id"], platform, ConversationRef(**saved), people=(user_id,), current=user_id, spoke=True)
    group = f"在群 {saved.get('id')} 里用，{'只听他的' if config.load_config().owner_only else '那里的超管也能指挥'}"
    return {**said, "note": rules.not_theirs(assist, turn) or ("在和她的私聊里用" if saved.get("scope") == "private" else group)}


def own(turn: Turn) -> tuple[Optional[Grant], str]:
    """这个会话自己的那台，和这一轮用不了它的原因。"""
    if turn.subagent or turn.replay or (assist := store.for_session(turn.session_id)) is None:
        return None, NONE
    if why := rules.not_theirs(assist, turn):
        return None, why
    return Grant(assist, turn.session_id, mine=turn.platform == "webui" or rules.is_owner(assist, turn), name=turn.name), ""


def _reaches(share: Dict[str, Any], turn: Turn) -> bool:
    where = turn.conversation
    if where is None or not turn.people or share["platform"] != turn.platform.lower():
        return False
    if share["kind"] == "group":  # 要真有人在群里开口：叫醒的、定时的不知道是替谁做的
        return where.scope == "group" and str(where.id) == share["target"] and turn.spoke
    if where.scope != "private":
        return False
    return {(turn.platform, who) for who in (*turn.people, str(where.id))} <= set(rules.accounts((turn.platform, share["target"])))


def _shared(turn: Turn) -> List[Grant]:
    if turn.subagent or turn.replay or turn.platform == "webui":
        return []
    found: Dict[str, Grant] = {}
    for share, assist in store.live_shares():
        if not _reaches(share, turn):
            continue
        mine = rules.is_owner(assist, turn)
        grant = Grant(assist, turn.session_id, "operate" if mine else share["level"], share["id"], mine, share["kind"] == "group", turn.name)
        if assist["id"] not in found or found[assist["id"]].level == "watch":
            found[assist["id"]] = grant
    return list(found.values())


def grants(turn: Turn) -> List[Grant]:
    """这一轮能用的，先用哪台的排在前面：这个聊天里连着的、主人在别处连着的、这个聊天里没连上或结束了的、别人分享来的。"""
    found: Dict[str, Grant] = {}
    for item in sorted([*filter(None, [own(turn)[0]]), *followed(turn), *_shared(turn)], key=_order):
        found.setdefault(item.assist["id"], item)
    return list(found.values())


def _order(item: Grant) -> int:
    if item.share_id:
        return 3
    return 1 if item.away else 0 if item.assist["state"] == "connected" else 2


def followed(turn: Turn) -> List[Grant]:
    """主人自己在别的聊天里连上、现在还连着的。没人开口的轮次（定时的、后台做完叫醒的），要他已经在这个聊天里用过。"""
    if turn.subagent or turn.replay or turn.platform == "webui" or not turn.people:
        return []
    used = set() if turn.spoke else store.shown()
    return [Grant(assist, turn.session_id, mine=True, away=True, name=turn.name) for assist in store.connected()
            if assist["session_id"] != turn.session_id and (turn.spoke or (assist["id"], turn.session_id) in used) and rules.follows(assist, turn)]


def listed(items: List[Grant]) -> str:
    return "；".join(f"「{plain(item.assist['name'], 40)}」（{item.assist['id']}）" for item in items)


def reach(turn: Turn, device: str = "") -> Grant:
    """用哪一台。写了 device 就按名字或编号找；没写就用自己的，没有自己的再看分享来的。用不了抛 CannotUse。"""
    items, device = grants(turn), device.strip()
    if device:
        if picked := [item for item in items if device == item.assist["id"]] or [item for item in items if device.casefold() == item.assist["name"].strip().casefold()]:
            items = picked
        elif items:
            raise CannotUse(f"没有「{plain(device, 40)}」。能用的：{listed(items)}")
    if not items:
        raise CannotUse(own(turn)[1])
    if len(items) > 1 and not device:
        if not items[0].share_id and not items[0].away and items[0].assist["state"] != "ended":
            return items[0]
        items = [item for item in items if item.away] or [item for item in items if item.share_id]  # 这个聊天自己的已经结束了
    if len(items) > 1:
        raise CannotUse(f"能用的不止一台，先问清楚是哪台，再写 device（名字或编号）：{listed(items)}")
    return items[0]


def shown(grant: Grant) -> Grant:
    """要给她看这台电脑的东西之前叫：不是在这个会话里连上的，也标上防护。"""
    if grant.share_id or grant.away:
        guard.shared(grant.assist, grant.session_id, grant.share_id)
    return grant


def label(grant: Grant) -> str:
    """靠分享用的，每次结果前面写清是谁的。宿主只在超管开口时才把执行位置写进提示词，不能只靠那边。"""
    if not grant.share_id:
        return ""
    return f"（{owner_name(grant.assist)}分享给{'这个群' if grant.group else '他'}的「{plain(grant.assist['name'], 40)}」，{LEVELS[grant.level]}）\n"


# ---- 分享、收回 ----

def titled(share: Dict[str, Any]) -> str:
    return ("群 " if share["kind"] == "group" else "") + plain(share["name"] or share["target"], 40)


def _checked(assist: Dict[str, Any], kind: str, platform: str, target: str, level: str) -> tuple[str, str]:
    """平台和号写整齐；不能分享的抛 ValueError。"""
    if kind not in ("person", "group") or level not in LEVELS:
        raise ValueError("分享给人还是群、能做到哪一步，写得不对")
    platform, _, target = config.person(f"{platform}:{target}").partition(":")
    if platform == "webui":
        raise ValueError("网页上的人不用分享，能登录就能用")
    owner = store.account(store.starter(assist["id"]))
    if kind == "person" and all(owner) and (platform, target) == (owner[0].lower(), owner[1]):
        raise ValueError("这就是主人自己，不用分享")
    return platform, target


async def add(assist: Dict[str, Any], kind: str, platform: str, target: str, name: str, level: str, by: str) -> Dict[str, Any]:
    """分享出去，已经分享过的改成新的 level。写得不对抛 ValueError，协助结束了抛 CannotUse。"""
    platform, target = _checked(assist, kind, platform, target, level)
    share = await asyncio.to_thread(store.share, assist["id"], kind, platform, target, plain(name, 40), level, plain(by, 40))
    if share is None:
        raise CannotUse("协助已经结束，不能分享了")
    if level == "watch":
        await _stop(share, False, LOWERED)
    await _record(share, f"分享给{titled(share)}（{LEVELS[level]}）", by)
    return share


async def remove(assist_id: str, share_id: int, by: str) -> Optional[Dict[str, Any]]:
    """收回：先从库里删掉，再停下正在做的。没有这一条返回 None。"""
    gone = await asyncio.to_thread(store.unshare, assist_id, share_id)
    if gone is None:
        return None
    share, sessions = gone
    await _stop(share, True, GONE)
    for session_id in sessions:
        await asyncio.to_thread(guard.ended, session_id)
    await _record(share, f"收回给{titled(share)}的分享", by)
    return share


async def _stop(share: Dict[str, Any], gone: bool, reason: str) -> None:
    try:
        broker.drop_live(share["assist_id"], share["id"], gone, reason)
    except Exception:
        logger.exception("[远程协助] %s 收回分享时实时操控没有停干净", share["assist_id"])
    await broker.drop(share["id"], reason)


async def _record(share: Dict[str, Any], title: str, by: str) -> None:
    args = {key: share[key] for key in ("kind", "platform", "target", "name", "level")}
    await asyncio.to_thread(store.record, share["assist_id"], "share", title, {**args, "by": plain(by, 40)}, "done")
    logger.info("[远程协助] %s %s", share["assist_id"], "收回一个分享" if title.startswith("收回") else "分享了一次")


# ---- 聊天里让她分享、收回 ----

def _said(ctx: Any, turn: Turn) -> List[str]:
    """主人自己最近说的话。对方屏幕上的字、别人说的、系统叫醒她的都不在里面。"""
    messages = [*(getattr(ctx, "history", None) or []), *(getattr(ctx, "pending_messages", None) or [])]
    said = [message for message in messages if message.role == "user" and time.time() - message.timestamp <= SAID_SECONDS
            and not (getattr(message, "metadata", None) or {}).get("internal_event") and (turn.platform == "webui" or str(message.user_id or "") in turn.people)]
    return ["".join(message.segments.plain_text().split()) for message in said[-SAID_MESSAGES:]]


def _mentions(text: str, number: str) -> bool:
    """整个号在话里，不是更长的号里的一截。"""
    at = text.find(number)
    while at >= 0:
        around = text[at - 1:at] + text[at + len(number):at + len(number) + 1]
        if not any(char.isascii() and char.isalnum() for char in around):
            return True
        at = text.find(number, at + 1)
    return False


async def ask(ctx: Any, turn: Turn, grant: Grant, on: bool, person: str, group: str, level: str, words: str) -> str:
    """她替主人分享（on）或收回。只有主人本人刚开口要的才行；做不了抛 CannotUse。"""
    assist = grant.assist
    if not (grant.mine and turn.spoke):
        raise CannotUse("分享和收回只听主人本人的，要他自己开口。超管可以在网页的协助详情里弄。")
    if on and config.load_config().share == "admin" and not turn.admin():
        raise CannotUse("设置里只许超管分享。请超管在网页的协助详情里弄。")
    person, group = person.strip(), group.strip()
    if bool(person) == bool(group):
        raise CannotUse("person（账号）和 group（群号）写一个。")
    said, wanted = _said(ctx, turn), "".join(words.split())
    if not wanted or not any(wanted in text for text in said):
        raise CannotUse("user_words 不是主人最近说过的原话。他没要求就先问一句，答应了再来。")
    kind, target = ("person", person) if person else ("group", group)
    platform, colon, number = target.partition(":")
    platform, number = (platform.strip(), number.strip()) if colon and number.strip() else (turn.platform, target)
    if platform == "webui":
        raise CannotUse("在网页里要写清是哪个平台，如 onebot:12345。")
    here = kind == "group" and getattr(turn.conversation, "scope", "") == "group" and (platform, number) == (turn.platform, str(turn.conversation.id))
    if not on:
        shares = await asyncio.to_thread(store.shares, assist["id"])
        share = next((item for item in shares if (item["kind"], item["platform"], item["target"]) == (kind, platform.lower(), number)), None)
        if share is None or not await remove(assist["id"], share["id"], turn.name):
            now = "、".join(f"{titled(item)}（{item['platform']}:{item['target']}）" for item in shares) or "没有谁"
            raise CannotUse(f"没有分享给这个{'人' if person else '群'}。现在分享给了：{now}")
        return f"收回了，{titled(share)} 不能再用「{assist['name']}」，正在做的也停了。"
    # 号码也要是主人说的：不然他说了句“分享给他吧”，给谁就由别处的字说了算
    if not here and not any(_mentions(text, number) for text in said):
        raise CannotUse(f"主人没有说过 {plain(number, 40)} 这个号。请他自己把{'账号' if person else '群号'}说出来，再分享。")
    try:
        share = await add(assist, kind, platform, number, "", level, turn.name)
    except (ValueError, store.Taken) as exc:
        raise CannotUse(str(exc)) from exc
    done = f"分享好了：{titled(share)} {LEVELS[level]}「{assist['name']}」，协助结束或主人说收回就没了。对方在自己电脑上给的权限照样管着。"
    return done + ("告诉主人：群里谁开口都能用，你在群里说的查到的内容，群里的人都会看到。" if group else "他在和你的私聊里就能用。")
