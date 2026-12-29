"""告诉她：这个会话连着谁的电脑、对方给了什么权限。宿主拼提示词时来问。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import broker, guard, rules, shares, store
from .rules import plain


def describe(assist: Dict[str, Any], grant: Optional[shares.Grant] = None) -> List[str]:
    """第一句是哪台、连没连着，后面是权限和要注意的。grant 是靠分享用的，没写就是协助自己的会话。"""
    if grant is not None and not grant.share_id:
        grant = None
    online = broker.online(assist)
    state = {"waiting": "还没连上", "ended": f"已经结束（{assist['end_reason']}）"}.get(assist["state"]) or ("连着" if online else "暂时没连着")
    system = "，".join(value for key in ("os", "user") if (value := plain(assist["info"].get(key))))
    facts = [f"「{assist['name']}」，正在接受远程协助的别人的电脑，{state}。{system}"]
    if grant is not None:
        facts.append(f"这是{shares.owner_name(assist)}发起的协助，分享给{'这个群，群里谁开口都能让你做' if grant.group else '这个人'}，"
                     f"{'只能看文件、看屏幕、查信息，不能改动' if grant.level != 'operate' else '能看也能操作'}。结束、再分享、请对方放权只听主人的，主人收回就用不了了。"
                     + ("你说出来的查到的内容，群里的人都看得到。" if grant.group else ""))
    elif given := store.shares(assist["id"]):
        facts.append("主人分享给了：" + "、".join(f"{shares.titled(item)}（{shares.LEVELS[item['level']]}）" for item in given) + "。")
    if online:
        ask = "" if grant is not None else "，缺哪项可以用 request 去请"
        facts.append(f"对方给的权限——{broker.usable_text(assist, broker.allow(assist['id']))}。对方给的只有对方能改{ask}。不用再问不等于可以随便动，照样只做和问题有关的。")
    elif assist["state"] != "ended" and (off := broker.off_text(assist)):
        facts.append(f"{off}。")
    facts.append("它读不到宿主机和沙盒的文件，反过来也一样。")
    if assist["info"].get("admin") == "否":
        facts.append("对方的程序没有管理员权限，重启服务、改系统设置会失败。真需要时重新发起一次协助，让对方在同意页点「用管理员身份重新打开」。")
    if guard.of(grant.session_id if grant is not None else assist["session_id"]) is not None:
        facts.append("这个对话连过别人的电脑，正在防护：协助自己的工具、沙盒、看图、搜索、用没用过的 session_id 开浏览器看公开网页，都直接能用；别的工具每次先问超管，没同意就停下来说明，别换法子。")
    if grant is None and (known := broker.known_before(assist)):
        facts.append(known)
    return facts


def helper_kit(session_id: str) -> Optional[Any]:
    """用户点名请帮手接手时，能交出去的就是这次协助的工具；发起、结束、分享和请对方放权还归她。只在网页聊天里请得到。"""
    from app.council.helper import Kit
    from app.tasks.core.wake import platform_of_session

    try:
        grant = shares.reach(rules.Turn(session_id, platform_of_session(session_id)))
    except shares.CannotUse:
        return None
    if not broker.online(grant.assist):
        return None
    return Kit("操作对方的电脑", "\n".join(describe(grant.assist, grant)), ["remote_computer", "remote_control"],
               {"remote_computer": ["start", "end", "request", "share", "unshare"]})


def assisted_place(session_ctx: Any) -> Optional[Any]:
    from app.projects.environments import Place

    turn = rules.turn_of(session_ctx)
    items = [shares.shown(grant) for grant in shares.grants(turn)]
    if not items:
        return None
    first, *more = [item for item in items if item.assist["state"] != "ended"] or items
    facts = describe(first.assist, first)
    if turn.platform == "webui" and broker.online(first.assist):
        facts.append("用户点名要 codex、agy 这样的帮手来弄时，用 bring_helper 交给 TA 做到底；没点名就自己做。")
    if more:
        facts.append(f"这里还能用别人分享来的：{shares.listed(more)}。用哪台写 device，没说清是哪台就先问。")
    return Place("remote_computer", "对方的电脑", "remote_computer", facts)
