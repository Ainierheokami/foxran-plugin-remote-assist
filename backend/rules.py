"""聊天里发起的协助，谁能指挥、能做哪些事。设置改了马上生效，已经连着的也一样；网页里新建的不受这些限制。

对方在自己电脑上给的权限是另一道，两道都过才行。
"""

from __future__ import annotations

from typing import Any, Dict


def from_chat(assist: Dict[str, Any]) -> bool:
    """是不是在聊天里发起的。"""
    raise NotImplementedError


def refused(assist: Dict[str, Any], kind: str) -> str:
    """设置里不许用这一项就返回原因，能用返回空。kind 是 folder、screenshot、run、write_file、control。"""
    raise NotImplementedError


def not_theirs(assist: Dict[str, Any], session_ctx: Any) -> str:
    """现在说话的人不能指挥这次协助就返回原因，能指挥返回空。"""
    raise NotImplementedError
