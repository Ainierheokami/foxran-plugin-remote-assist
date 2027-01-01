"""这一轮是替谁做的；聊天里发起的协助，谁能指挥、能做哪些事。设置改了马上生效，已经连着的也一样；网页里新建的不受这些限制。

对方在自己电脑上给的权限是另一道，两道都过才行。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List

from . import config, store
from .store import Account


def from_chat(assist: Dict[str, Any]) -> bool:
    """是不是在聊天里发起的。store 读记录时按有没有 starter 标好；没标的说不准，按聊天算。"""
    return assist.get("from_chat") is not False


def refused(assist: Dict[str, Any], kind: str) -> str:
    """设置里不许用这一项就返回原因，能用返回空。kind 是 folder、screenshot、run、write_file、control。"""
    if not from_chat(assist) or kind in config.load_config().chat_kinds:
        return ""
    return (f"设置里没让聊天里发起的协助{config.ALLOW[kind]}，对方给了也用不了，别去请对方。"
            "真需要的话，请超管到「设置 → 远程协助」勾上，或者到网页「远程协助」里新建一次")


@dataclass(frozen=True)
class Turn:
    """这一轮在哪个会话、替谁做的。由程序认，模型说了不算。"""

    session_id: str
    platform: str
    conversation: Any = None
    bot_name: Any = None
    people: tuple[str, ...] = ()  # 在回应谁的话；没有人开口的（叫醒、定时任务）是宿主当时记下的那个账号
    current: str = ""  # 宿主眼里现在说话的人。做到一半有人插话就会变，不能只看它
    spoke: bool = False  # 真有人开口，不是叫醒的
    name: str = ""
    subagent: bool = False
    replay: bool = False
    remote_only: bool = False  # 防护中没问超管就放行的：不管是谁，都碰不到这台服务器

    def may(self, good: Callable[[str], bool]) -> bool:
        """这一轮算不算他们的：在回应的人个个都行才算。别人的话和超管的一句闲话会并在同一轮，不能只看最后说话的。"""
        return bool(self.people) and all(map(good, self.people))

    def admin(self) -> bool:
        """超管自己的，或者超管托付、还在做的。"""
        from app.projects.access import _is_admin

        if self.subagent or self.replay:
            return False
        return self.platform == "webui" or self.may(lambda who: _is_admin(self, self.platform, who))


KEPT_TURNS = 2000
# (会话, 消息或事件的编号) -> (谁的, 是不是真有人开口)。叫醒的那一轮不在聊天记录里，第一次看到时记下，之后有人插话也不改
_whose: "OrderedDict[tuple[str, str], tuple[str, bool]]" = OrderedDict()


def plain(value: Any, most: int = 80) -> str:
    """别人能随便起的名字、对方的程序报来的：压成一行、别太长。"""
    return " ".join("".join(char if char.isprintable() else " " for char in str(value or "")).split())[:most]


REPLAY = "remote_assist"  # 重放时在 allow 里写这个名字，才能用原来那个网页对话连着的电脑


def _lent(session_id: str) -> bool:
    """这次重放是不是点了名，要用那个对话连着的电脑。查不到的不算。"""
    from app.runtime import turn_replay

    try:
        return REPLAY in turn_replay.get_replay(session_id.rsplit("~", 1)[-1]).allow
    except turn_replay.ReplayError:
        return False


def turn_of(session_ctx: Any) -> Turn:
    """和宿主的 access 一样，看这一轮在回应哪几条话，不看最后说话的是谁。"""
    from app.conversation.replay_id import is_replay_session, real_session_id
    from app.message import is_notice_sender

    notes = getattr(session_ctx, "session_notes", None) or {}
    session_id, current = str(getattr(session_ctx, "session_id", "") or ""), str(notes.get("current_user_id") or "")
    anchors = {str(mid) for mid in notes.get("current_task_message_ids") or [] if mid}
    names, said = {current: str(notes.get("current_user_name") or "")}, {}
    for message in reversed(list(getattr(session_ctx, "history", None) or [])[-300:]):
        mid, who = str(getattr(message, "internal_id", "") or ""), str(getattr(message, "user_id", None) or "")
        if mid in anchors and mid not in said and who and getattr(message, "role", None) == "user":
            said[mid] = (who, not is_notice_sender(who))
            names.setdefault(who, str(getattr(message, "user_name", "") or ""))
    for mid in sorted(anchors):
        if mid in said:
            _whose[session_id, mid] = said[mid]
        else:
            said[mid] = _whose.setdefault((session_id, mid), (current, False))
        _whose.move_to_end((session_id, mid))
    while len(_whose) > KEPT_TURNS:
        _whose.popitem(last=False)
    whose = list(said.values()) or [(current, False)]
    people = tuple(sorted({who for who, _ in whose if who}))
    platform = str(getattr(session_ctx, "platform", "") or "")
    replay = is_replay_session(session_id)
    lent = replay and platform == "webui" and not getattr(session_ctx, "is_subagent", False) and _lent(session_id)
    if lent:  # 算他本人那个对话的，但始终碰不到这台服务器
        session_id, replay = real_session_id(session_id), False
    return Turn(session_id, platform, getattr(session_ctx, "conversation", None), getattr(session_ctx, "bot_name", None), people, current,
                bool(people) and all(real for _, real in whose), "、".join(plain(names.get(who) or who, 30) for who in people[:3]) or ("网页" if platform == "webui" else ""),
                bool(getattr(session_ctx, "is_subagent", False)), replay, lent)


def not_theirs(assist: Dict[str, Any], turn: Turn) -> str:
    """这个会话自己的协助，这一轮不能指挥就返回原因，能指挥返回空。

    在群里做的，看这一轮在回应谁的话，插话的、和别人的话并在一起的都不算他的；
    在私聊里做的那里只有他，剩下的只要认出不是他本人的轮次（别的会话传来的话、她自己起意）。
    不用宿主的 access.refuse：它会记住这一步，一小时里连发起人自己要做也拦。"""
    starter = store.starter(assist["id"])
    if not from_chat(assist) or not starter:
        return "" if turn.admin() else "只有超管可以操作对方的电脑。"
    if turn.platform == "webui":  # 网页里只有他自己
        return ""
    owner = store.account(starter)
    if (starter.get("conversation") or {}).get("scope") != "private":  # 留在群里做的
        if not config.load_config().owner_only and turn.admin():
            return ""
        if not is_owner(assist, turn):
            return "这次协助只听发起的人的。这一轮不是他在说话，或者和别人的话并在了一起，让他自己单独说一次。"
    elif [(turn.platform, who) for who in turn.people] != [owner]:
        return "这次协助只听发起的人的。这一轮不是他本人在说话，等他自己在这个私聊里开口。"
    return "发起的人已经不是超管了，不能再操作对方的电脑。" if _demoted(starter, turn) else ""


def _demoted(starter: Dict[str, Any], turn: Turn) -> bool:
    from app.projects.access import _is_admin

    owner = store.account(starter)
    return store.by_admin(starter) and not any(_is_admin(turn, *who) for who in accounts(owner)) and not may_start(owner, False)


def follows(assist: Dict[str, Any], turn: Turn) -> bool:
    """主人在别的聊天里开口，也能用他自己连上的那台。设置里要求内容不进群的，群里不行。"""
    if config.load_config().to_private and getattr(turn.conversation, "scope", "") != "private":
        return False
    return from_chat(assist) and is_owner(assist, turn) and not _demoted(store.starter(assist["id"]), turn)


def is_owner(assist: Dict[str, Any], turn: Turn) -> bool:
    """这一轮只有主人（发起人）本人。网页新建的没有平台账号，在平台上谁都不是。"""
    owner = store.account(store.starter(assist["id"]))
    if not all(owner) or not turn.people or turn.subagent or turn.replay:
        return False
    people = {(turn.platform, who) for who in turn.people}
    return people == {owner} or people <= set(accounts(owner))


def local(turn: Turn) -> bool:
    """能不能用这台服务器上的 GameSight。那也是一台设备，主人是超管。"""
    settings = config.load_config()
    if turn.replay or turn.remote_only:
        return False
    if turn.platform == "webui" or settings.local_use == "anyone":
        return True
    if turn.subagent:  # 子代理不带着在回应谁的话，认不准
        return False
    if settings.local_use != "listed":
        return turn.admin()
    from app.projects.access import _is_admin

    return turn.may(lambda who: _is_admin(turn, turn.platform, who) or _listed((turn.platform, who), settings.local_people))


def borrowed(turn: Turn) -> bool:
    """要排定时任务，而宿主会把它记在最后说话的人名下，那个人能用的比这一轮的人多。"""
    if not turn.people or not turn.current or not config.load_config().feed_enabled:
        return False
    return local(replace(turn, people=(turn.current,))) and not local(turn)


def accounts(who: Account) -> List[Account]:
    """他自己，和已经确认是同一个人的其他账号。

    私聊还没确认的号，只有和本人的号放在同一次 confirmed_people 里查才分得出来，所以不拿两次查询的结果比。"""
    from sqlalchemy.orm import Session

    from app.memory.identity_links import IdentityLinkStore, confirmed_people
    from app.memory.memory_manager import memory_manager

    with Session(bind=memory_manager.db_session.get_bind(), autoflush=False) as db:  # 多半在别的线程里查，不能和宿主共用一个
        person = confirmed_people(db, [who]).get(who)
        if not person:
            return [who]
        known = [(str(item.platform), str(item.external_user_id)) for item in IdentityLinkStore(db).accounts(person)]
        same = confirmed_people(db, {who, *known})
    return [who, *(item for item in known if item != who and same.get(item) == same[who])]


def may_start(who: Account, admin: bool) -> bool:
    """设置里许不许这个人在聊天里发起。"""
    settings = config.load_config()
    if settings.chat_start == "off":
        return False
    return admin or settings.chat_start == "anyone" or settings.chat_start == "listed" and _listed(who, settings.chat_people)


def _listed(who: Account, names: List[str]) -> bool:
    return any(f"{platform.lower()}:{account}" in names for platform, account in accounts(who))


def asker(session_ctx: Any) -> str:
    """是谁要在聊天里发起；分不清就是空的。以后只听这个账号的，设置里说搬到私聊时配对码也只给他。"""
    from app.projects.access import _requesters, superadmin_id

    notes = getattr(session_ctx, "session_notes", None) or {}
    where = getattr(session_ctx, "conversation", None)
    if where is not None and where.scope == "private":
        return str(where.id) if str(notes.get("current_user_id") or "") == str(where.id) else ""
    said = _requesters(session_ctx, notes)  # 这一轮在回应谁
    if len(said) > 1 and config.load_config().chat_start != "admin":  # 只许超管时，剩下的那个超管就是；别的说不准
        return ""
    return next(iter(said)) if len(said) == 1 else superadmin_id(session_ctx) or ""
