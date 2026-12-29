"""聊天里发起的协助，谁能指挥、能做哪些事。设置改了马上生效，已经连着的也一样；网页里新建的不受这些限制。

对方在自己电脑上给的权限是另一道，两道都过才行。
"""

from __future__ import annotations

from typing import Any, Dict

from . import config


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
    """现在说话的人不能指挥这次协助就返回原因，能指挥返回空。"""
    raise NotImplementedError
