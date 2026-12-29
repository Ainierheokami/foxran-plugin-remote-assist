"""告诉她：这个会话连着谁的电脑、对方给了什么权限。宿主拼提示词时来问。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import broker, guard, store


def _plain(value: Any) -> str:
    """对方的程序报来的，压成一行、别太长：不让它在提示词里另起一段。"""
    return " ".join(str(value or "").split())[:80]


def describe(assist: Dict[str, Any]) -> List[str]:
    """第一句是哪台、连没连着，后面是权限和要注意的。"""
    online = broker.online(assist)
    state = {"waiting": "还没连上", "ended": f"已经结束（{assist['end_reason']}）"}.get(assist["state"]) or ("连着" if online else "暂时没连着")
    system = "，".join(value for key in ("os", "user") if (value := _plain(assist["info"].get(key))))
    facts = [f"「{assist['name']}」，正在接受远程协助的别人的电脑，{state}。{system}"]
    if online:
        facts.append(f"对方给的权限——{broker.usable_text(assist, broker.allow(assist['id']))}。对方给的只有对方能改，缺哪项可以用 request 去请。不用再问不等于可以随便动，照样只做和问题有关的。")
    elif assist["state"] != "ended" and (off := broker.off_text(assist)):
        facts.append(f"{off}。")
        facts.append("用户点名要 codex、agy 这样的帮手来弄时，用 bring_helper 交给 TA 做到底；没点名就自己做。")
    facts.append("它读不到宿主机和沙盒的文件，反过来也一样。")
    if assist["info"].get("admin") == "否":
        facts.append("对方的程序没有管理员权限，重启服务、改系统设置会失败。真需要时重新发起一次协助，让对方在同意页点「用管理员身份重新打开」。")
    if guard.of(assist["session_id"]) is not None:
        facts.append("这个对话连过别人的电脑，正在防护：协助自己的工具、沙盒、看图、搜索、用没用过的 session_id 开浏览器看公开网页，都直接能用；别的工具每次先问超管，没同意就停下来说明，别换法子。")
    if known := broker.known_before(assist):
        facts.append(known)
    return facts


def helper_kit(session_id: str) -> Optional[Any]:
    """用户点名请帮手接手时，能交出去的就是这次协助的工具；发起、结束和请对方放权还归她。"""
    from app.council.helper import Kit

    assist = store.for_session(session_id)
    if assist is None or assist["state"] == "ended" or not broker.online(assist):
        return None
    return Kit("操作对方的电脑", "\n".join(describe(assist)), ["remote_computer", "remote_control"], {"remote_computer": ["start", "end", "request"]})


def assisted_place(session_ctx: Any) -> Optional[Any]:
    from app.projects.environments import Place

    assist = store.for_session(str(session_ctx.session_id))
    return None if assist is None else Place("remote_computer", "对方的电脑", "remote_computer", describe(assist))
