"""``config/remote_assist.yaml``：对外网址、协助人名字、默认时长。"""

from __future__ import annotations

import ipaddress
import secrets
from pathlib import Path
from typing import Dict, List, Literal, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, ValidationError

from app.logger import setup_logger

logger = setup_logger(__name__)

TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "config_template.yaml"
FILE = "remote_assist.yaml"
MIN_MINUTES, MAX_MINUTES = 10, 8 * 60
# 防恶意的几个上限：设置项 -> (名字, 最小, 最大)。默认值在下面的类里
LIMITS: Dict[str, tuple[str, int, int]] = {
    "max_open": ("同时最多几次协助（含等着连的）", 1, 200),
    "max_connected": ("同时最多连着几台电脑", 1, 200),
    "tries_per_source": ("每个来源十分钟能输错几次配对码", 3, 100),
    "downloads_per_source": ("每个来源十分钟能下载几次程序", 5, 1000),
    "downloads_at_once": ("同时最多几个人在下载", 2, 500),
    "screenshots_mb": ("截图最多占多少 MB", 100, 1_000_000),
}


# 对方能给的几项权限，也是聊天里发起的协助能勾的几项
ALLOW = {"folder": "看文件夹和文件", "screenshot": "看屏幕", "run": "运行命令", "write_file": "改文件", "control": "操作键盘鼠标"}
KINDS = tuple(ALLOW)
MAX_PEOPLE = 200


class RemoteAssistConfig(BaseModel):
    site_url: str = ""
    operator: str = ""
    minutes: int = 120
    chat_start: Literal["off", "admin", "listed", "anyone"] = "admin"  # 谁能让她在聊天里发起
    chat_people: List[str] = []  # listed 时除了超管还有谁，写成 平台:账号
    chat_kinds: List[Literal["folder", "screenshot", "run", "write_file", "control"]] = list(KINDS)
    share: Literal["owner", "admin"] = "owner"  # 谁能把一次协助分享给别人
    owner_only: bool = True  # 留在群里做的，只听发起人的；关掉后超管们也能指挥
    to_private: bool = False  # 群里发起的搬到发起人和她的私聊里做。默认不搬：她主动私聊别人，有的平台会封号
    max_open: int = 20
    max_connected: int = 10
    tries_per_source: int = 10
    downloads_per_source: int = 30
    downloads_at_once: int = 30
    screenshots_mb: int = 2048
    feed_enabled: bool = False
    feed_token: str = Field("", repr=False)
    feed_lan: bool = False
    feed_control: bool = False
    local_use: Literal["admin", "listed", "anyone"] = "admin"  # 聊天里谁能让她用这台服务器上的 GameSight
    local_people: List[str] = []
    guard_game: bool = True  # 用 GameSight 操作对方的电脑，对方在自己电脑上给的权限就算数，不再问超管；动服务器的照旧问
    guard_game_server: str = ""  # GameSight 在宿主 MCP 设置里的名字，空着就自己认

    hands: bool = True  # 小循环：她说清目标，由专门的模型连着操作
    hands_model: str = ""  # 用哪个模型，空着就用排在最前面的能看图的
    hands_effort: Literal["none", "low", "medium", "high"] = "none"

    def shown_operator(self) -> str:
        return self.operator or "Foxran 助手"


_read: Optional[tuple[tuple, RemoteAssistConfig]] = None


def _path() -> Path:
    from app.runtime import paths

    return paths.CONFIG_DIR / FILE


def load_config() -> RemoteAssistConfig:
    from app.utils.yaml_utils import load_yaml_file

    global _read
    path = _path()
    try:
        stat = path.stat()
    except OSError:
        return RemoteAssistConfig()
    key = (path, stat.st_mtime_ns, stat.st_size)
    if _read is None or _read[0] != key:  # 不登录的请求也要看上限，没改过就不重读
        try:
            _read = (key, validate(load_yaml_file(path) or {}))
        except Exception as exc:
            # 手改写错了不能反而放宽：聊天里发起的全关，别的用默认值
            logger.warning("读取 %s 失败，聊天里发起的协助先全关掉，别的用默认值：%s", path, exc)
            _read = (key, RemoteAssistConfig(chat_start="off", chat_kinds=[], share="admin"))
    return _read[1].model_copy()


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


def person(text: str) -> str:
    """「平台:账号」写整齐，写得不对就抛 ValueError。"""
    platform, _, account = (part.strip() for part in text.partition(":"))
    if not platform or not account or len(text) > 200 or any(char.isspace() or not char.isprintable() for char in platform + account):
        raise ValueError(f"「{text.strip()[:60]}」写得不对，要写成 平台:账号，比如 onebot:12345")
    return f"{platform.lower()}:{account}"


def _people(names: List[str], what: str) -> List[str]:
    try:
        names = list(dict.fromkeys(map(person, filter(str.strip, names))))
    except ValueError as exc:
        raise ValueError(f"{what}名单里的{exc}") from exc
    if len(names) > MAX_PEOPLE:
        raise ValueError(f"{what}名单最多 {MAX_PEOPLE} 个")
    return names


def validate(raw: dict) -> RemoteAssistConfig:
    if unknown := sorted(set(raw) - set(RemoteAssistConfig.model_fields)):
        raise ValueError(f"未知配置项: {', '.join(map(str, unknown))}")
    if raw.get("chat_start") is False:  # YAML 把不带引号的 off 读成 False
        raw = {**raw, "chat_start": "off"}
    try:
        cfg = RemoteAssistConfig(**raw)
    except ValidationError as exc:
        raise ValueError(f"{exc.errors()[0]['loc'][0]} 填得不对") from exc
    cfg.site_url, cfg.operator = cfg.site_url.strip().rstrip("/"), cfg.operator.strip()
    if cfg.site_url and (problem := _site_problem(cfg.site_url)):
        raise ValueError(f"对方打开的网址：{problem}")
    cfg.guard_game_server, cfg.hands_model = cfg.guard_game_server.strip(), cfg.hands_model.strip()
    if len(cfg.operator) > 30:
        raise ValueError("协助人名字最多 30 个字")
    if not MIN_MINUTES <= cfg.minutes <= MAX_MINUTES:
        raise ValueError(f"默认时长是 {MIN_MINUTES} 到 {MAX_MINUTES} 分钟")
    cfg.chat_kinds = [kind for kind in KINDS if kind in cfg.chat_kinds]
    if "control" in cfg.chat_kinds and "screenshot" not in cfg.chat_kinds:
        raise ValueError("要能操作键盘鼠标，得同时能看屏幕")
    cfg.chat_people = _people(cfg.chat_people, "能发起的")
    cfg.local_people = _people(cfg.local_people, "能用本机的")
    for key, (label, low, high) in LIMITS.items():
        if not low <= getattr(cfg, key) <= high:
            raise ValueError(f"「{label}」是 {low} 到 {high}")
    return cfg


def new_token() -> str:
    return secrets.token_urlsafe(32)


def ensure_token() -> None:
    """直接改文件打开本机画面接口的，补上令牌。"""
    cfg = load_config()
    if cfg.feed_enabled and not cfg.feed_token:
        try:
            save_config(cfg)
        except OSError as exc:  # 没有令牌就谁也进不来，不耽误插件启用
            logger.warning("本机画面接口的令牌没存上：%s", exc)


def save_config(cfg: RemoteAssistConfig) -> None:
    from app.utils.yaml_utils import dump_yaml_preserving_comments

    if cfg.feed_enabled and not cfg.feed_token:
        cfg.feed_token = new_token()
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
