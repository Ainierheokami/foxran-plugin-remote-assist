"""告诉她：这个会话连着谁的电脑、对方给了什么权限。宿主拼提示词时来问。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import broker, config, guard, rules, shares, store
from .rules import plain


# 有两台电脑时她最容易弄错的几处。只说有哪几台、各自什么情况，怎么做由她定
WHICH = ("动手前先认准是哪台：你所在的服务器和他自己的电脑是两台，可能装着同样的游戏。他没说清、从前面的对话也看不出是哪台时，这一轮只回一句问清楚（哪台，还是两台都要），"
         "先不加载工具、不查、不做；说两边都有，只是在讲哪里装了，不等于两边都要做。前面正在说的就是哪台，或者他说了，就别再问。"
         "说起上面的情况（游戏做没做完、开没开着）要带上是哪台：先前用 GameSight 跑的，没写明远程的都是服务器上的，不算他电脑上的；没在那台上查过就说没查过。")
AWAY = ("他自己的电脑现在没连着，你看不到也动不了。他要你在他电脑上做事，第一步就是用 remote_computer 的 start 把配对链接发给他：直接发，不用先问要不要，"
        "也别先去查服务器上的 GameSight。")
HERE = ("链接和配对码由程序直接发在你们说话的这个聊天里，群里也一样，可以放心发：配对码不是开他电脑的钥匙，谁填了，连上来的就是谁自己的电脑，"
        "还要他在自己电脑上点同意，别人拿去碰不到他的电脑。所以别因为在群里就让人去私聊，也别主动私聊别人。")


def unlinked() -> str:
    return AWAY if config.load_config().to_private else AWAY + HERE


def in_group(assist: Dict[str, Any]) -> bool:
    """留在群里做的。"""
    return (store.starter(assist["id"]).get("conversation") or {}).get("scope", "private") != "private"


def describe(assist: Dict[str, Any], grant: Optional[shares.Grant] = None) -> List[str]:
    """第一句是哪台、连没连着，后面是权限和要注意的。grant 是靠分享用的，没写就是协助自己的会话。"""
    here, away = (grant.session_id, grant.away) if grant is not None else (assist["session_id"], False)
    if grant is not None and not grant.share_id:
        grant = None
    online = broker.online(assist)
    state = {"waiting": "还没连上", "ended": f"已经结束（{assist['end_reason']}）"}.get(assist["state"]) or ("连着" if online else "暂时没连着")
    system = "，".join(value for key in ("os", "user") if (value := plain(assist["info"].get(key))))
    facts = [f"「{assist['name']}」，正在接受远程协助的电脑，{state}。{system}"]
    if grant is not None:
        facts.append(f"这是{shares.owner_name(assist)}发起的协助，分享给{'这个群，群里谁开口都能让你做' if grant.group else '这个人'}，"
                     f"{'只能看文件、看屏幕、查信息，不能改动' if grant.level != 'operate' else '能看也能操作'}。结束、再分享、请对方放权只听主人的，主人收回就用不了了。"
                     + ("你说出来的查到的内容，群里的人都看得到。" if grant.group else ""))
    elif given := store.shares(assist["id"]):
        facts.append("主人分享给了：" + "、".join(f"{shares.titled(item)}（{shares.LEVELS[item['level']]}）" for item in given) + "。")
    if away:
        facts.append("这是他自己的电脑，在别的聊天里连上的，现在在这里也能直接用，不用重新配对，也别让他回去说。"
                     "在群里说结果就好，密码、私人文件这类内容别说出来。")
    elif grant is None and in_group(assist):
        facts.append(f"在这个群里做，{'只听' if config.load_config().owner_only else '听超管和'}发起人（{shares.owner_name(assist)}）的，别人要动这台电脑得由他来说。"
                     "你说的群里都看得到：说结果就好，密码、私人文件这类内容别说出来。不用私聊他。")
    if online:
        ask = "" if grant is not None else "，缺哪项可以用 request 去请"
        facts.append(f"对方给的权限——{broker.usable_text(assist, broker.allow(assist['id']))}。对方给的只有对方能改{ask}。不用再问不等于可以随便动，照样只做和问题有关的。")
    elif assist["state"] != "ended" and (off := broker.off_text(assist)):
        facts.append(f"{off}。")
    if online:
        facts.append("他说「我的电脑」「我这台」，指的多半就是它。看它、动它用 remote_computer、remote_control；别的工具默认动的是你所在的服务器，"
                     "GameSight 也一样，要在它上面跑现成的游戏脚本，先在它上面打开游戏，再用 GameSight 的 request_remote_control 接过去；"
                     "GameSight 里还没有这个游戏，就先 list_remote_windows、add_remote_game 登记，再接着写脚本，不用让他去网页上加。")
    elif assist["state"] != "waiting":
        facts.append(unlinked())
    facts.append(WHICH)
    facts.append("它读不到宿主机和沙盒的文件，反过来也一样。")
    if assist["info"].get("admin") == "否":
        facts.append("对方的程序没有管理员权限，重启服务、改系统设置会失败。真需要时让对方点「更改权限」里的「用管理员身份重新打开」，打开后点「接着连接」，不用重新配对；程序是 3.4 以前的没有这一项，要重新发起一次。")
    if guard.of(here) is not None:
        facts.append("这个对话连过别人的电脑，正在防护：协助自己的工具、沙盒、看图、搜索、用没用过的 session_id 开浏览器看公开网页，都直接能用；别的工具你照常直接调用，程序会当场弹出来等超管点，不用你先在聊天里要许可，也别因为“还没授权”停下来等；点一次只管那一次。被拒绝了看理由：说你弄错了地方就改过来接着做，别的就停下来说明，别换法子。")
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


def _none_yet(turn: rules.Turn) -> Optional[Any]:
    """还没连过谁的电脑。她能在这里发起的话，也要让她知道有这回事，不然会拿服务器上的顶替。"""
    from app.projects.environments import Place

    if turn.subagent or turn.replay or config.load_config().chat_start == "off":
        return None
    if (here := store.for_session(turn.session_id)) is not None and here["state"] != "ended":
        if not in_group(here):
            return None
        return Place("remote_computer", "别人发起的远程协助", "remote_computer", [
            f"这个群里正有一次{shares.owner_name(here)}发起的远程协助，只听他的，这一轮用不了。别人也想让你弄自己的电脑，要等这次结束再发起，或者到私聊里跟你说。"])
    return Place("remote_computer", "用户自己的电脑", "remote_computer", [unlinked(), WHICH])


def assisted_place(session_ctx: Any) -> Optional[Any]:
    from app.projects.environments import Place

    turn = rules.turn_of(session_ctx)
    # 主人在别处连着的，这里只提一句有这台；真去用了再标防护，不然他在哪个群说句话，哪个群就跟着防护一天
    items = [grant if grant.away else shares.shown(grant) for grant in shares.grants(turn)]
    if not items:
        return _none_yet(turn)
    first, *more = [item for item in items if item.assist["state"] != "ended"] or items
    facts = describe(first.assist, first)
    if turn.platform == "webui" and broker.online(first.assist):
        facts.append("用户点名要 codex、agy 这样的帮手来弄时，用 bring_helper 交给 TA 做到底；没点名就自己做。")
    if more:
        facts.append(f"这里还能用别人分享来的：{shares.listed(more)}。用哪台写 device，没说清是哪台就先问。")
    return Place("remote_computer", "对方的电脑", "remote_computer", facts)
