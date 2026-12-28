"""``config/remote_assist.yaml``：对外网址、协助人名字、默认时长。"""

from __future__ import annotations

import ipaddress
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ValidationError

from app.logger import setup_logger

logger = setup_logger(__name__)

TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "config_template.yaml"
FILE = "remote_assist.yaml"
MIN_MINUTES, MAX_MINUTES = 10, 8 * 60


class RemoteAssistConfig(BaseModel):
    site_url: str = ""
    operator: str = ""
    minutes: int = 120


def _path() -> Path:
    from app.runtime import paths

    return paths.CONFIG_DIR / FILE


def load_config() -> RemoteAssistConfig:
    from app.utils.yaml_utils import load_yaml_file

    path = _path()
    if not path.exists():
        return RemoteAssistConfig()
    try:
        return validate(load_yaml_file(path) or {})
    except Exception as exc:
        logger.warning("读取 %s 失败，用默认值：%s", path, exc)
        return RemoteAssistConfig()


def _site_problem(url: str) -> str:
    """这个网址发给别人能不能用；能用返回空。"""
    try:
        parts = urlsplit(url)
        host, _ = parts.hostname or "", parts.port
    except ValueError:
        return "网址写得不对"
    if parts.scheme not in ("http", "https") or not host or parts.path.strip("/") or parts.query or parts.fragment or parts.username:
        return "网址要写成 https://help.example.com 这样，后面不带路径"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if host == "localhost" or (address is not None and (address.is_loopback or address.is_unspecified)):
        return "这是服务器自己的地址，别的电脑打不开"
    if parts.scheme == "http" and not (address is not None and address.is_private):
        return "公网地址要用 https，对方的程序不连不加密的公网地址"
    return ""


def validate(raw: dict) -> RemoteAssistConfig:
    if unknown := sorted(set(raw) - set(RemoteAssistConfig.model_fields)):
        raise ValueError(f"未知配置项: {', '.join(map(str, unknown))}")
    try:
        cfg = RemoteAssistConfig(**raw)
    except ValidationError as exc:
        raise ValueError(f"{exc.errors()[0]['loc'][0]} 填得不对") from exc
    cfg.site_url, cfg.operator = cfg.site_url.strip().rstrip("/"), cfg.operator.strip()
    if cfg.site_url and (problem := _site_problem(cfg.site_url)):
        raise ValueError(f"对方打开的网址：{problem}")
    if len(cfg.operator) > 30:
        raise ValueError("协助人名字最多 30 个字")
    if not MIN_MINUTES <= cfg.minutes <= MAX_MINUTES:
        raise ValueError(f"默认时长是 {MIN_MINUTES} 到 {MAX_MINUTES} 分钟")
    return cfg


def save_config(cfg: RemoteAssistConfig) -> None:
    from app.utils.yaml_utils import dump_yaml_preserving_comments

    path = _path()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(TEMPLATE_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    dump_yaml_preserving_comments(path, cfg.model_dump())


def site() -> tuple[str, str]:
    """在聊天里发起时写进说明的网址，和不能用的原因（能用就是空的）。"""
    from app.config.web_api_config import get_public_base_url

    url = load_config().site_url or get_public_base_url().rstrip("/")
    problem = _site_problem(url)
    return url, f"现在的对外网址是 {url}：{problem}。到「设置 → 远程协助」填「对方打开的网址」" if problem else ""
