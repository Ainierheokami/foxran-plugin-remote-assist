"""聊天里发起的协助，谁能指挥、能做哪些事。设置改了马上生效，已经连着的也一样；网页里新建的不受这些限制。

对方在自己电脑上给的权限是另一道，两道都过才行。
"""

from __future__ import annotations

from typing import Any, Dict, List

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


def not_theirs(assist: Dict[str, Any], session_ctx: Any) -> str:
    """现在说话的人不能指挥这次协助就返回原因，能指挥返回空。

    聊天里发起的多半绑在发起人和她的私聊上：那里只有他，剩下的只要认出不是他本人的轮次（别的会话传来的话、她自己起意）。
    不用宿主的 access.refuse：它会记住这一步，一小时里连发起人自己要做也拦。"""
    from app.conversation.replay_id import is_replay_session
    from app.projects.access import _is_admin, is_superadmin

    if getattr(session_ctx, "is_subagent", False) or is_replay_session(session_ctx.session_id):
        return "子代理和重放不能操作对方的电脑。"
    starter = store.starter(assist["id"])
    if not from_chat(assist) or not starter:
        return "" if is_superadmin(session_ctx) else "只有超管可以操作对方的电脑。"
    if str(session_ctx.platform) == "webui":  # 网页里只有他自己
        return ""
    if (starter.get("conversation") or {}).get("scope") != "private":  # 超管在群里发起，设置里说留在群里
        if config.load_config().owner_only:
            return "设置改成了只听发起的人，协助要在私聊里做。先用 end 结束这一次，再重新发起。"
        return "" if is_superadmin(session_ctx) else "只有超管可以操作对方的电脑，刚才说话的不是超管。"
    owner = store.account(starter)
    if (str(session_ctx.platform), str((session_ctx.session_notes or {}).get("current_user_id") or "")) != owner:
        return "这次协助只听发起的人的。这一轮不是他本人在说话，等他自己在这个私聊里开口。"
    if store.by_admin(starter) and not any(_is_admin(session_ctx, *who) for who in accounts(owner)) and not may_start(owner, False):
        return "发起的人已经不是超管了，不能再操作对方的电脑。"
    return ""


def accounts(who: Account) -> List[Account]:
    """他自己，和已经确认是同一个人的其他账号。

    私聊还没确认的号，只有和本人的号放在同一次 confirmed_people 里查才分得出来，所以不拿两次查询的结果比。"""
    from app.memory.identity_links import IdentityLinkStore, confirmed_people
    from app.memory.memory_manager import memory_manager

    db = memory_manager.db_session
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
    return admin or settings.chat_start == "anyone" or settings.chat_start == "listed" and any(
        f"{platform.lower()}:{account}" in settings.chat_people for platform, account in accounts(who))


def asker(session_ctx: Any) -> str:
    """是谁要在聊天里发起；分不清就是空的。配对码会私聊给这个账号，以后也只听他的。"""
    from app.projects.access import _requesters, superadmin_id

    notes = getattr(session_ctx, "session_notes", None) or {}
    where = getattr(session_ctx, "conversation", None)
    if where is not None and where.scope == "private":
        return str(where.id) if str(notes.get("current_user_id") or "") == str(where.id) else ""
    said = _requesters(session_ctx, notes)  # 这一轮在回应谁
    if len(said) > 1 and config.load_config().chat_start != "admin":  # 只许超管时，剩下的那个超管就是；别的说不准
        return ""
    return next(iter(said)) if len(said) == 1 else superadmin_id(session_ctx) or ""
