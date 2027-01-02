"""远程协助的接口。网页管理要登录；``/remote-assist/client/*`` 给客户电脑上的程序用，里面再加一层密：钥匙从配对码来，见 seal.py。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field
from starlette.requests import ClientDisconnect

from app.api.endpoints.auth import get_current_user_id, require_auth
from app.api.endpoints.sessions import CreateSessionRequest, PrivacyRequest, UpdateSessionRequest, create_session, update_session
from app.conversation.store import get_history_store
from app.logger import setup_logger

from . import broker, caller, config, feed, guard, limits, live, notify, program, rules, seal, shares, store

logger = setup_logger(__name__)


class _Says(APIRoute):
    """宿主对没登录的请求只回状态码；对方的程序要能显示原因（配对码过期、协助人结束了），这几个接口自己把话带回去。"""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def said(request: Request):
            try:
                return await handle(request)
            except HTTPException as exc:
                return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

        return said


router = APIRouter(tags=["远程协助"])
client = APIRouter(route_class=_Says)
CLIENT = "/remote-assist/client"
FEED = "/remote-assist/feed"
DOWNLOAD = "/api/remote-assist/download"
DEBUG = "/api/debug/assists"
# 请求体最大多少字节、最久收多少秒。没报身份的只收得下一个配对码和电脑信息；截图大、对方上传可能慢，给到客户端自己的超时
SMALL, BIG = (24_000, 15.0), (12_500_000, 90.0)
# 猜配对码按来源限次，不设全局的：码有 31^12种、十分钟作废，一秒猜一千次、连猜十分钟也没有机会；
# 设了全局的，一个人一秒乱试几次就能把所有客户挡在外面
TRY_SECONDS = 600
_wrong = limits.Tally(TRY_SECONDS)
_downloads = limits.Tally(TRY_SECONDS)
_downloading = limits.Slots()
DOWNLOADS_EACH, DOWNLOAD_SECONDS = 6, 300.0  # 一个来源同时几个（有的下载器会分几段下）；一次最久多少秒
# 一个令牌一分钟最多几个请求：平常一两个，忙的时候一秒也不到一个。同时在传的结果，每个令牌两个、一共八个，每个最多占三十来 MB 内存
CALLS_A_MINUTE, RESULTS_EACH, RESULTS_TOTAL = 240, 2, 8
_calls = limits.Tally(60)
_sending = limits.Slots()
TOO_MANY = "同时进行的协助太多了。先到网页「远程协助」结束几次不用的，或者在「设置 → 远程协助」调大「同时最多几次协助」"


def _shown(assist: Dict[str, Any]) -> Dict[str, Any]:
    allow = broker.allow(assist["id"]) if broker.online(assist) else None  # 没连着时说不准对方给了什么
    return {**assist, "allow": allow, "online": broker.online(assist), "live": live.showing(assist["id"]),
            "watch_error": feed.error(assist["id"]) if assist["state"] == "connected" else ""}


def _found(assist_id: str) -> Dict[str, Any]:
    assist = store.get(assist_id)
    if assist is None:
        raise HTTPException(status_code=404, detail="没有这次协助")
    return assist


def show_code(code: str) -> str:
    return "-".join(code[at:at + 4] for at in range(0, len(code), 4))


def link(site: str, code: str) -> str:
    """给电脑主人的地址：打开就下载，页面上有配对码。码在 # 后面，浏览器不会发给服务器，访问日志和中间的代理都看不到。"""
    return f"{site}{DOWNLOAD}/start#{show_code(code)}"


def invite(site: str, code: str) -> str:
    """整段转给电脑主人的说明。有的聊天软件会弄丢 # 后面的，所以配对码再写一遍。"""
    return (f"用要帮忙的那台 Windows 电脑打开这个地址，会自动下载一个小程序（不用安装）：\n{link(site, code)}\n"
            f"打开程序，填配对码：{show_code(code)}（{store.CODE_SECONDS // 60} 分钟内有效，只能用一次）\n"
            "连接前会先问你同不同意、给哪些权限，随时能改，关掉窗口就断开。")


# ---- 网页 ----

UNTITLED = "远程协助"  # 还不知道是谁的电脑时，会话先叫这个


async def _retitle(assist: Dict[str, Any]) -> None:
    """连上以后知道是哪台了，给网页上单独开的那个会话改名。起过别的名字的不动。"""
    try:
        session = await asyncio.to_thread(get_history_store().get_session, assist["session_id"])
        if session and session.get("title") == UNTITLED:
            await update_session(assist["session_id"], UpdateSessionRequest(title=f"协助：{assist['name']}"), session["user_id"])
    except Exception:
        logger.warning("[远程协助] 会话没改成名字", exc_info=True)


def _pairing(assist: Dict[str, Any], origin: str) -> Dict[str, str]:
    """还没连上时给网页看的配对码和地址。调试令牌的接口不带。"""
    code = store.waiting_code(assist)
    site = config.load_config().site_url or origin.rstrip("/")
    return {"code": show_code(code), "link": link(site, code), "invite": invite(site, code)} if code else {}


class AssistCreate(BaseModel):
    name: str = Field("", max_length=40, description="不填就在连上以后用对方的电脑名")
    operator: str = Field("", max_length=30, description="给对方看的协助人名字，不填就用设置里的")
    minutes: int = Field(120, ge=config.MIN_MINUTES, le=config.MAX_MINUTES)
    device_id: str = Field("", max_length=40, description="再次协助时填：预计是哪台电脑。最后以真正连上来的为准")
    origin: str = Field("", max_length=200, description="网页现在用的地址，设置里没填对外网址时用它写说明")


@router.get("/api/v1/remote-assist")
def list_assists(_: bool = Depends(require_auth)):
    return {"assists": [_shown(item) for item in store.list_assists()], "devices": store.list_devices(), "guards": guard.listing(), "now": time.time()}


def _overview_row(row: Dict[str, Any]) -> Dict[str, Any]:
    assist, owner = row["assist"], shares.owner(row["assist"], row["starter"])
    using = [*feed.using(assist["id"]), *({"who": item["who"] or owner["name"], "doing": f"正在做：{item['title']}"} for item in row["doing"])]
    return {**{key: assist[key] for key in ("id", "name", "state")}, "online": broker.online(assist), "owner": owner, "shares": row["shares"], "using": using}


@router.get("/api/v1/remote-assist/overview")
def show_overview(_: bool = Depends(require_auth)):
    """谁能用哪台设备：没结束的每一台、服务器自己的 GameSight、谁能在聊天里发起。"""
    settings = config.load_config()
    return {"devices": [_overview_row(row) for row in store.overview()],
            "local": {"on": settings.feed_enabled, "use": settings.local_use, "people": settings.local_people},
            "chat": {"start": settings.chat_start, "people": settings.chat_people}}


@router.post("/api/v1/remote-assist")
async def create_assist(body: AssistCreate, user_id: str = Depends(get_current_user_id), _: bool = Depends(require_auth)):
    """每次协助单独开一个隐私会话：别人电脑里的内容不进长期记忆，也串不到别的协助里。"""
    if body.device_id and not any(item["id"] == body.device_id for item in await asyncio.to_thread(store.list_devices)):
        raise HTTPException(status_code=404, detail="没有这台电脑")
    if await asyncio.to_thread(store.open_count) >= config.load_config().max_open:
        raise HTTPException(status_code=409, detail=TOO_MANY)
    settings, name = config.load_config(), body.name.strip()
    session_id = str(uuid.uuid4())
    await create_session(CreateSessionRequest(session_id=session_id, title=f"协助：{name}" if name else UNTITLED, privacy=PrivacyRequest(enabled=True)), user_id)
    assist, _code = await asyncio.to_thread(store.create, name, body.operator.strip() or settings.shown_operator(), body.minutes, session_id, body.device_id)
    program.warm()
    return {**_shown(assist), **_pairing(assist, body.origin)}


@router.get("/api/v1/remote-assist/{assist_id}")
def show_assist(assist_id: str, origin: str = "", _: bool = Depends(require_auth)):
    assist = _found(assist_id)
    return {**_shown(assist), **_pairing(assist, origin), "ops": store.ops(assist_id), "owner": shares.owner_name(assist), "shares": store.shares(assist_id)}


class Share(BaseModel):
    kind: Literal["person", "group"]
    platform: str = Field(..., min_length=1, max_length=40)
    target: str = Field(..., min_length=1, max_length=120, description="人是账号，群是群号")
    name: str = Field("", max_length=40)
    level: Literal["watch", "operate"] = "operate"


@router.post("/api/v1/remote-assist/{assist_id}/shares")
async def add_share(assist_id: str, body: Share, _: bool = Depends(require_auth)):
    """分享给一个人或一个群；分享过的就改成新的 level。"""
    assist = await asyncio.to_thread(_found, assist_id)
    try:
        await shares.add(assist, body.kind, body.platform, body.target, body.name, body.level, "网页")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (shares.CannotUse, store.Taken) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return await asyncio.to_thread(show_assist, assist_id, "", True)


@router.delete("/api/v1/remote-assist/{assist_id}/shares/{share_id}")
async def remove_share(assist_id: str, share_id: int, _: bool = Depends(require_auth)):
    """收回，正在做的马上停。"""
    if await shares.remove(assist_id, share_id, "网页") is None:
        raise HTTPException(status_code=404, detail="已经收回了")
    return await asyncio.to_thread(show_assist, assist_id, "", True)


@router.post("/api/v1/remote-assist/{assist_id}/end")
async def end_assist(assist_id: str, _: bool = Depends(require_auth)):
    await asyncio.to_thread(_found, assist_id)
    await broker.end(assist_id, "协助人结束了")
    return await asyncio.to_thread(show_assist, assist_id, "", True)


@router.delete("/api/v1/remote-assist/{assist_id}")
async def delete_assist(assist_id: str, _: bool = Depends(require_auth)):
    await asyncio.to_thread(_found, assist_id)
    await broker.end(assist_id, "记录已删除")
    await asyncio.to_thread(store.delete, assist_id)
    return {"ok": True}


class Release(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=200)


@router.post("/api/v1/remote-assist/guards/release")
def release_guard(body: Release, _: bool = Depends(require_auth)):
    """解除一个对话的防护。"""
    try:
        if not guard.release(body.session_id):
            raise HTTPException(status_code=404, detail="这个对话没有在防护")
    except guard.StillConnected:
        raise HTTPException(status_code=409, detail="对方的电脑还连着，先结束协助") from None
    return {"ok": True}


class DeviceName(BaseModel):
    name: str = Field(..., min_length=1, max_length=40)


@router.patch("/api/v1/remote-assist/devices/{device_id}")
def rename_device(device_id: str, body: DeviceName, _: bool = Depends(require_auth)):
    if not body.name.strip() or not store.rename_device(device_id, body.name.strip()):
        raise HTTPException(status_code=404, detail="没有这台电脑，或者名字是空的")
    return {"ok": True}


@router.delete("/api/v1/remote-assist/devices/{device_id}")
async def delete_device(device_id: str, _: bool = Depends(require_auth)):
    """连同它的所有协助记录。正连着的先断开。"""
    for assist_id in await asyncio.to_thread(store.device_assists, device_id):
        await delete_assist(assist_id, True)
    await asyncio.to_thread(store.forget_device, device_id)
    return {"ok": True}


@router.get("/api/v1/remote-assist/{assist_id}/images/{op_id}")
def assist_image(assist_id: str, op_id: str, _: bool = Depends(require_auth)):
    found = store.op(op_id)
    path = store.folder(assist_id) / found["image"] if found and found["assist_id"] == assist_id and found["image"] else None
    if path is None or not path.is_file():
        raise HTTPException(status_code=404, detail="没有这张图")
    return FileResponse(path, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


# ---- 旁观 ----

WATCH_SECONDS = 8.0
_PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


@router.get("/api/v1/remote-assist/{assist_id}/live/frame")
async def watch_live(assist_id: str, after: int = 0, _: bool = Depends(require_auth)):
    """对方屏幕现在的样子：内容和第 after 帧不同了就给，等不到回 204。只看，不存。"""
    now = live.current(assist_id)
    if now is None:
        raise HTTPException(status_code=404, detail="现在没有在实时操控")
    feed.seen(assist_id, feed.PAGE)
    try:
        frame = await now.watch(after, WATCH_SECONDS)
    except live.LiveError as exc:
        if live.current(assist_id) is None:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        frame = None  # 换成了新的一场，下次来就是它的
    headers = dict(_PRIVATE)
    if frame is None:
        return Response(status_code=204, headers=headers)
    headers["X-Frame"] = str(now.picture(frame))
    if frame.cursor:
        headers["X-Cursor"] = f"{frame.cursor[0] / frame.w:.4f},{frame.cursor[1] / frame.h:.4f}"
    return Response(frame.jpeg, media_type="image/jpeg", headers=headers)


@router.post("/api/v1/remote-assist/{assist_id}/live/watch")
async def want_live(assist_id: str, _: bool = Depends(require_auth)):
    """网页要看画面。没有场次就在后台开一场只看的，不等对方同意；没开起来的原因在 watch_error 里。"""
    assist = await asyncio.to_thread(_found, assist_id)
    try:
        await feed.want(assist, feed.PAGE)
    except live.LiveError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"live": live.showing(assist_id)}


@router.delete("/api/v1/remote-assist/{assist_id}/live/watch")
async def leave_live(assist_id: str, _: bool = Depends(require_auth)):
    feed.leave(assist_id, feed.PAGE)
    return {"ok": True}


@router.post("/api/v1/remote-assist/{assist_id}/live/stop")
async def stop_live(assist_id: str, _: bool = Depends(require_auth)):
    """只停实时操控，协助还连着。"""
    now = live.current(assist_id)
    if now is None:
        raise HTTPException(status_code=404, detail="现在没有在实时操控")
    if now.purpose != "control":
        feed.stop(assist_id, "协助人在网页上停了")
    else:
        now.stop("协助人在网页上叫停了，先问清楚再决定要不要接着做")
    return {"ok": True}


# ---- 设置 ----

class ConfigUpdate(BaseModel):
    config: Dict[str, Any]


def _seeing_models() -> List[str]:
    """小循环能选的：能聊天、能看图的模型名。"""
    from app.config import load_model_configs

    try:
        return list(dict.fromkeys(model.name for model in load_model_configs() if {"chat", "vision"} <= set(model.tags)))
    except Exception:
        logger.warning("读不到模型设置", exc_info=True)
        return []


def _config_payload(current: config.RemoteAssistConfig) -> Dict[str, Any]:
    site, problem = config.site()
    return {"config": current.model_dump(), "defaults": config.RemoteAssistConfig().model_dump(), "site": site, "site_problem": problem,
            "hands_models": _seeing_models(), "minutes_range": [config.MIN_MINUTES, config.MAX_MINUTES],
            "limits": [{"key": key, "label": label, "min": low, "max": high} for key, (label, low, high) in config.LIMITS.items()]}


@router.get("/api/v1/plugins/remote_assist/config")
def get_config(_: bool = Depends(require_auth)):
    return _config_payload(config.load_config())


@router.post("/api/v1/plugins/remote_assist/config")
async def post_config(body: ConfigUpdate, _: bool = Depends(require_auth)):
    """令牌只能在下面那个接口里换，这里传什么都不算：不然开着的旧页面一保存，刚换掉的旧令牌又能用了。"""
    try:
        await asyncio.to_thread(config.save_config, config.validate({**body.config, "feed_token": config.load_config().feed_token}))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await live.follow_rules()
    return _config_payload(config.load_config())


@router.post("/api/v1/plugins/remote_assist/feed-token")
def renew_feed_token(_: bool = Depends(require_auth)):
    """换一个新的本机画面令牌，旧的马上不能用。"""
    config.save_config(config.load_config().model_copy(update={"feed_token": config.new_token()}))
    return _config_payload(config.load_config())


# ---- 调试令牌 ----

class AssistOp(BaseModel):
    kind: str
    args: Dict[str, Any] = Field(default_factory=dict)
    title: str = ""
    reason: str = ""
    impact: str = ""


@router.get(DEBUG)
def debug_assists(_: bool = Depends(require_auth)):
    return {"assists": [_shown(item) for item in store.list_assists()], "queries": broker.QUERIES, "kinds": {
        kind: {"args": {key: value.__name__ for key, value in args.items()}, "permission": permission} for kind, (args, permission) in broker.KINDS.items()}}


@router.post(f"{DEBUG}/{{assist_id}}/ops")
async def debug_assist_op(assist_id: str, body: AssistOp, _: bool = Depends(require_auth)):
    """对方同意前一直等着；网关一百秒左右会断，断了结果照样记在协助里。令牌要有 exec 权限，由宿主在登录检查时把关。"""
    assist = await asyncio.to_thread(_found, assist_id)
    try:
        return await broker.ask(assist, body.kind, body.args, title=body.title, reason=body.reason, impact=body.impact)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---- 客户电脑上的程序 ----

def _program_name(request: Request) -> str:
    """把服务器地址写进文件名，对方打开就不用再填。设置里填了网址就用它；没填才看这次访问用的地址，那是请求头里来的。
    不收参数：不然别人能拿本站的链接发出连去别处的程序。"""
    if site := config.load_config().site_url:
        parts = urlsplit(site)
        host, secure = parts.netloc, parts.scheme == "https"
    else:
        host = (request.headers.get("x-forwarded-host") or request.headers.get("host", "")).split(",")[0].strip()
        secure = "https" in (request.headers.get("x-forwarded-proto", "").split(",")[0].strip(), request.url.scheme)
    match = re.fullmatch(r"([A-Za-z0-9.-]{1,200})(?::(\d{1,5}))?", host)
    if match is None:
        return "Foxran-Assist.exe"
    name, port = match.groups()
    try:
        local = ipaddress.ip_address(name).is_private
    except ValueError:
        local = name == "localhost"
    return f"Foxran-Assist@{'http+' if local and not secure else ''}{name}{f'+{port}' if port else ''}.exe"


class _Program(FileResponse):
    """真的开始发时才占位，发完、断开或太久就放开。"""

    who, total = "", 0

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            with _downloading.hold(self.who, DOWNLOADS_EACH, self.total):
                await asyncio.wait_for(super().__call__(scope, receive, send), DOWNLOAD_SECONDS)
        except limits.Busy:
            await JSONResponse({"detail": "现在下载的人太多，过一会儿再试"}, status_code=503, headers={"Retry-After": "30"})(scope, receive, send)
        except asyncio.TimeoutError:
            logger.info("[远程协助] 有人下载程序太慢，断开了")


@client.get(f"{DOWNLOAD}/windows")
async def download_program(request: Request):
    who, settings = limits.source(request), config.load_config()
    if who:
        if _downloads.count(who) >= settings.downloads_per_source:
            raise HTTPException(status_code=429, detail="下载的次数太多，过十分钟再来")
        _downloads.add(who)
    try:
        path = await program.ready()
    except program.Unavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    reply = _Program(path, filename=_program_name(request), media_type="application/vnd.microsoft.portable-executable", headers={"Cache-Control": "no-store"})
    reply.who, reply.total = who, settings.downloads_at_once
    return reply


# Windows 上 git 会换成 CRLF，浏览器却按 LF 算脚本的校验值，不统一就会被自己的 CSP 拦住
_PAGE = Path(__file__).with_name("start.html").read_bytes().replace(b"\r\n", b"\n")
_SCRIPT = base64.b64encode(hashlib.sha256(_PAGE.split(b"<script>")[1].split(b"</script>")[0]).digest()).decode()


@client.get(f"{DOWNLOAD}/start")
async def start_page():
    """发给电脑主人的页面：自动下载，写着怎么打开。每次都一样，配对码在地址的 # 后面，只有对方的浏览器看得到。"""
    return Response(_PAGE, media_type="text/html; charset=utf-8", headers={
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": f"default-src 'none'; script-src 'sha256-{_SCRIPT}'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"})


class Look(BaseModel):
    v: int = 1
    tag: str = Field("", max_length=32)
    n: str = Field("", max_length=32)


class Join(BaseModel):
    v: int = 1
    tag: str = Field("", max_length=32)
    pub: str = Field("", max_length=100)
    box: str = ""


class Sealed(BaseModel):
    sid: str = Field(..., max_length=100)
    n: int = Field(..., ge=1, le=2 ** 53, strict=True)
    box: str


class Joining(BaseModel):
    info: Dict[str, str] = Field(default_factory=dict, max_length=12)
    device: str = Field("", max_length=100, description="客户端自己随机生成的编号，用来认出是同一台电脑；不是凭据")
    allow: Dict[str, str] = Field(default_factory=dict, max_length=12)


class Back(BaseModel):
    info: Dict[str, str] = Field(default_factory=dict, max_length=12)
    allow: Dict[str, str] = Field(default_factory=dict, max_length=12)


class Poll(BaseModel):
    have: List[str] = Field(default_factory=list, max_length=20)
    allow: Dict[str, str] = Field(default_factory=dict, max_length=12, description="对方现在给的权限，见 broker.ALLOW")


class Result(BaseModel):
    op_id: str = Field(..., max_length=40)
    state: Literal["done", "failed", "refused"]
    text: str = ""
    image: str = ""


async def _body(request: Request, model: Any, limit: Optional[tuple[int, float]] = None) -> Any:
    """这些接口谁都能调，先限住大小和时间再解析。"""
    most, seconds = limit or SMALL

    async def read() -> bytearray:
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > most:
                raise HTTPException(status_code=413, detail="内容太大")
        return data

    try:
        return model.model_validate(limits.read_json(await asyncio.wait_for(read(), seconds) or b"{}"))
    except asyncio.TimeoutError as exc:
        raise HTTPException(status_code=408, detail="传得太慢，再试一次") from exc
    except (ValueError, ClientDisconnect) as exc:  # pydantic 的 ValidationError 也是 ValueError
        raise HTTPException(status_code=400, detail="请求格式不对") from exc


def _may_guess(who: str) -> None:
    if who and _wrong.count(who) >= config.load_config().tries_per_source:
        raise HTTPException(status_code=429, detail="试的次数太多，过十分钟再来")


async def _try_tag(who: str, tag: str, look: Any) -> Any:
    """拿配对码的编号去查，猜错的记一次。先记上再查、猜对了退回：查完才记的话，同时来一大批就都漏过去了。"""
    _may_guess(who)
    if who:
        _wrong.add(who)
    try:
        found = await asyncio.to_thread(look) if store.could_be(tag) else None
    except store.Full:  # 码是对的，不算猜错
        if who:
            _wrong.give_back(who)
        logger.warning("[远程协助] 连着的电脑到上限了，有一台没连上")
        # 客户端不显示这里写的话，只认状态码：503 它会说“服务器正忙，过一会儿再试”，409 只会说“没有正常回应”
        raise HTTPException(status_code=503, detail="现在连着的电脑已经到上限，过一会儿再试") from None
    if found is None:
        raise HTTPException(status_code=404, detail="配对码不对或已过期，请重新索取")
    if who:
        _wrong.give_back(who)
    return found


def _same_version(version: int) -> None:
    if version != seal.VERSION:
        raise HTTPException(status_code=400, detail="程序和服务器的版本对不上，请用说明里的链接重新下载一次")


_once: Dict[str, seal.Once] = {}  # 每次协助收过哪些请求编号


class _Call:
    """对方的一个请求：解开了，知道是谁，回答时用同一个编号封好。"""

    def __init__(self, name: str, body: Sealed, assist: Dict[str, Any], link: bytes) -> None:
        self.newest = False  # 是编号最大的那个；晚到的旧请求不能盖掉新权限
        self.assist, self._link, self._aad = assist, link, f"{name}|{body.sid}|{body.n}"
        self.said = seal.Box(seal.sub(link, "c2s")).open_json(self._aad, body.box)

    def answer(self, **value: Any) -> Dict[str, str]:
        return {"box": seal.Box(seal.sub(self._link, "s2c")).close_json(self._aad, value)}

    def read(self, model: Any) -> Any:
        try:
            return model.model_validate(self.said)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="请求格式不对") from exc


async def _call(name: str, request: Request, limit: Optional[tuple[int, float]] = None) -> _Call:
    """先按编号找到是哪次协助，再解开。收过的编号不认：录下来重放没有用。"""
    body = await _body(request, Sealed, limit)
    found = await asyncio.to_thread(store.by_sid, body.sid) if store.could_be(body.sid) else None
    if found is None:
        raise HTTPException(status_code=410, detail="协助已经结束")
    assist, link, floor = found
    try:
        call = await asyncio.to_thread(_Call, name, body, assist, link)
    except seal.Forged as exc:
        logger.warning("[远程协助] %s 收到解不开的 %s，没有理会", assist["id"], name)
        raise HTTPException(status_code=403, detail="验证没有通过") from exc
    # 解开了才算数，别人乱发的不会占掉次数和编号
    if _calls.count(body.sid) >= CALLS_A_MINUTE:
        raise HTTPException(status_code=503, detail="请求太密，过一会儿再试")
    _calls.add(body.sid)
    if len(_once) > 500:
        _once.clear()  # 编号存过盘，清掉也只是不认更早的
    once = _once.setdefault(body.sid, seal.Once(floor))
    if not once.take(body.n):
        raise HTTPException(status_code=503, detail="这个请求已经收过了")
    call.newest = once.high == body.n
    if call.newest:
        await asyncio.to_thread(store.heard, assist["id"], body.n)
    return call


def _over(assist: Optional[Dict[str, Any]]) -> Dict[str, str]:
    return {"over": (assist or {}).get("end_reason") or "协助已经结束"}


def _told_info(said: Dict[str, str]) -> Dict[str, str]:
    """对方报来的电脑信息。notice 是服务器自己写的提醒，不收。"""
    return {key[:30]: value[:200] for key, value in said.items() if key != "notice"}


@client.post(f"{CLIENT}/look")
async def client_look(request: Request):
    """同意之前先给对方看：谁要连、多久。能做什么由对方自己选。"""
    who = limits.source(request)
    _may_guess(who)
    body = await _body(request, Look)
    _same_version(body.v)
    assist, key, _n = await _try_tag(who, body.tag, lambda: store.by_tag(body.tag))
    return {"box": seal.Box(seal.sub(key, "look")).close_json(f"look|{body.n}", {"operator": assist["operator"], "minutes": assist["minutes"]})}


@client.post(f"{CLIENT}/join")
async def client_join(request: Request):
    who = limits.source(request)
    _may_guess(who)
    body = await _body(request, Join)
    _same_version(body.v)

    def accept() -> Any:
        found = store.by_tag(body.tag)
        if found is None:
            return None
        said = Joining.model_validate(seal.Box(seal.sub(found[1], "join")).open_json(f"join|{body.pub}", body.box))
        ours, link = seal.agree(found[1], body.pub)
        info = _told_info(said.info)
        joined = store.join(body.tag, link, info, said.device, most=config.load_config().max_connected)
        return joined and (*joined, said, ours, link)

    try:
        assist, sid, said, ours, link = await _try_tag(who, body.tag, accept)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="验证没有通过") from exc
    await asyncio.to_thread(guard.joined, assist)  # 要在她看到对方的任何东西之前
    broker.set_allow(assist["id"], said.allow)
    broker.touch(assist["id"])
    logger.info("[远程协助] %s 连上了", assist["id"])
    await _retitle(assist)
    notify.joined(assist["id"])
    return {"pub": ours, "box": seal.Box(seal.sub(link, "joined")).close_json("joined", {
        "sid": sid, "seconds_left": max(0, int(assist["ends_at"] - time.time())), "consent_seconds": broker.CONSENT_SECONDS})}


@client.post(f"{CLIENT}/poll")
async def client_poll(request: Request):
    call = await _call("poll", request)
    if call.assist["state"] != "connected":
        return call.answer(**_over(call.assist))
    body, assist = call.read(Poll), call.assist
    if call.newest:
        broker.set_allow(assist["id"], body.allow)
    found, live = await broker.poll(assist["id"], body.have)
    now = await asyncio.to_thread(store.get, assist["id"])
    if now is None or now["state"] != "connected":
        return call.answer(**_over(now))
    op: Optional[Dict[str, Any]] = found and {key: found[key] for key in ("id", "kind", "title", "reason", "impact", "args")}
    return call.answer(op=op, live=live, seconds_left=max(0, int(now["ends_at"] - time.time())))


@client.post(f"{CLIENT}/result")
async def client_result(request: Request):
    # 占位在解开之前，按来源算：不然一堆大的假请求能把内存占满
    who = limits.source(request)
    try:
        with _sending.hold(who, RESULTS_EACH, RESULTS_TOTAL):
            call = await _call("result", request, BIG)
            if call.assist["state"] != "connected":
                return call.answer(**_over(call.assist))
            body = call.read(Result)
            return call.answer(ok=await broker.finish(call.assist["id"], body.op_id, body.state, body.text, body.image))
    except limits.Busy as exc:
        raise HTTPException(status_code=503, detail="前面的结果还没传完，过一会儿再试") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@client.post(f"{CLIENT}/leave")
async def client_leave(request: Request):
    call = await _call("leave", request)
    if call.assist["state"] == "connected":
        await broker.end(call.assist["id"], store.LEFT)
        notify.left(call.assist["id"])
    return call.answer(ok=True)


@client.post(f"{CLIENT}/back")
async def client_back(request: Request):
    """对方自己断开以后点了「重新连接」，或者换成管理员身份重新打开后接着连。用的还是原来那把钥匙。"""
    call = await _call("back", request)
    body = call.read(Back)
    if not call.newest:
        return call.answer(**_over(call.assist))
    was = call.assist["state"]
    try:
        assist = await asyncio.to_thread(store.back, call.assist["id"], _told_info(body.info), most=config.load_config().max_connected)
    except store.Full as exc:
        raise HTTPException(status_code=503, detail="现在连着的电脑已经到上限，过一会儿再试") from exc
    if assist is None:
        return call.answer(**_over(call.assist))
    if was == "connected":
        broker.end_live(assist["id"], "对方的程序重新打开了")  # 旧的那个还挂着的画面不算数
    await asyncio.to_thread(guard.joined, assist)
    broker.set_allow(assist["id"], body.allow)
    broker.touch(assist["id"])
    logger.info("[远程协助] %s 又连回来了", assist["id"])
    notify.back(assist["id"])
    return call.answer(seconds_left=max(0, int(assist["ends_at"] - time.time())))


# ---- 本机接口：给同一台机器上的程序看画面、操作一个窗口 ----

class FeedNone(BaseModel):
    pass


class FeedAssist(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)


class FeedCaller(BaseModel):
    ticket: str = Field(..., max_length=200)


class FeedStart(FeedAssist):
    view: Optional[Dict[str, Any]] = None
    ticket: Optional[str] = Field(None, max_length=200, description="她调用 MCP 时带的，按那个人的权限判；人自己在网页上点的不带")


class FeedFrame(FeedAssist):
    after: int = 0
    wait: float = Field(2, ge=0, le=8, allow_inf_nan=False)


class FeedControl(FeedAssist):
    window: str = Field(..., min_length=1, max_length=40)
    title: str = Field("", max_length=80)
    ticket: Optional[str] = Field(None, max_length=200)


class FeedAct(FeedAssist):
    on: int = Field(0, ge=0, le=2 ** 53, strict=True)
    steps: List[Dict[str, Any]] = Field(..., min_length=1, max_length=live.MAX_STEPS)
    wait: bool = True


async def _feed_body(request: Request, model: Any, control: bool = False) -> Any:
    """每个入口都先过这里：宿主对这几个地址不查登录，验过了才读内容。"""
    if refused := await asyncio.to_thread(feed.closed, request, control):
        raise HTTPException(status_code=refused[0], detail=refused[1])
    return await _body(request, model)


async def _by(ticket: Optional[str], assist_id: str, operate: bool) -> Optional[shares.Grant]:
    if ticket is None:
        return None
    try:
        return await asyncio.to_thread(caller.allowed, ticket, assist_id, operate)
    except shares.CannotUse as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@client.post(f"{FEED}/caller")
async def feed_caller(request: Request):
    """这张票是替谁调用的，他现在能用什么。"""
    body = await _feed_body(request, FeedCaller)
    found = await asyncio.to_thread(caller.look_up, body.ticket)
    if found is None:
        raise HTTPException(status_code=404, detail=caller.UNKNOWN)
    return found


def _not_ready(now: live.Live) -> JSONResponse:
    said = {"calling": "正在等对方的程序来连", "asking": "正在等对方点同意", "lost": "对方断线了，正在等它连回来"}.get(now.state, "第一张画面还没到")
    return JSONResponse({"detail": said, "state": now.state}, status_code=409)


@client.post(f"{FEED}/list")
async def feed_list(request: Request):
    await _feed_body(request, FeedNone)

    def source(item: Dict[str, Any]) -> Dict[str, Any]:
        now = live.current(item["id"])
        return {"id": item["id"], "name": item["name"], "online": broker.online(item), "screen": "never" if rules.refused(item, "screenshot") else broker.allow(item["id"])["screenshot"],
                "live": {"state": now.state, "purpose": now.purpose} if now is not None else None, "error": feed.error(item["id"])}

    return {"sources": [source(item) for item in await asyncio.to_thread(store.list_assists) if item["state"] == "connected"]}


@client.post(f"{FEED}/start", status_code=202)
async def feed_start(request: Request):
    body = await _feed_body(request, FeedStart)
    assist = await asyncio.to_thread(_found, body.id)
    by = await _by(body.ticket, body.id, False)
    try:
        await feed.want(assist, feed.LOCAL, body.view, by)
    except live.LiveError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    now = live.current(body.id)
    if now is None:  # 刚查完到去开之间断了
        raise HTTPException(status_code=409, detail=feed.error(body.id) or "没有开起来，再试一次")
    return {"state": now.state}


@client.post(f"{FEED}/windows")
async def feed_windows(request: Request):
    body = await _feed_body(request, FeedAssist)
    now = live.current(body.id)
    if now is None or feed.barred(body.id):
        raise HTTPException(status_code=409, detail=feed.barred(body.id) or "还没有画面，先 start")
    feed.seen(body.id, feed.LOCAL)
    try:
        screens, windows = await now.list_windows(using=False)
    except live.LiveError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"screens": screens, "windows": windows}


@client.post(f"{FEED}/frame")
async def feed_frame(request: Request):
    body = await _feed_body(request, FeedFrame)
    now = live.current(body.id)
    if now is None or feed.barred(body.id):
        raise HTTPException(status_code=404, detail=feed.barred(body.id) or feed.error(body.id) or "现在没有画面，先 start")
    feed.seen(body.id, feed.LOCAL)
    if now.state != "ready" or now.frame is None:
        return _not_ready(now)
    try:
        frame = await now.watch(body.after, body.wait)
    except live.LiveError as exc:
        if (newer := live.current(body.id)) is not None:
            return _not_ready(newer)
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if why := feed.barred(body.id):  # 等画面的时候收回了
        raise HTTPException(status_code=404, detail=why)
    paused = {"X-Paused": now.paused} if now.paused else {}
    if frame is None:
        return Response(status_code=204, headers={**_PRIVATE, **paused})
    headers = {**_PRIVATE, **paused, "X-Frame": str(now.picture(frame)), "X-Size": f"{frame.w},{frame.h}", "X-Rect": ",".join(str(round(value)) for value in frame.rect),
               "X-Age-Ms": str(max(0, round((time.monotonic() - frame.got) * 1000)))}
    if frame.cursor:
        headers["X-Cursor"] = ",".join(str(round(value)) for value in frame.cursor)
    return Response(frame.jpeg, media_type="image/jpeg", headers=headers)


@client.post(f"{FEED}/stop")
async def feed_stop(request: Request):
    body = await _feed_body(request, FeedAssist)
    feed.leave(body.id, feed.LOCAL)
    return {"ok": True}


@client.post(f"{FEED}/control", status_code=202)
async def feed_control(request: Request):
    body = await _feed_body(request, FeedControl, control=True)
    assist = await asyncio.to_thread(_found, body.id)
    by = await _by(body.ticket, body.id, True)
    try:
        await feed.control(assist, body.window, body.title.strip() or "操作这个窗口", by)
    except live.LiveError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    now = live.current(body.id)
    if now is None:  # 刚查完到去开之间断了
        raise HTTPException(status_code=409, detail=feed.error(body.id) or "没有开起来，再试一次")
    return {"state": now.state}


ACT_BODY = (64_000, 5.0)
_arriving = asyncio.Lock()  # 先来的先读完、先发出去。读内容要等，不排队的话后来的可能抢到前面


def _act_failed(exc: live.LiveError, lost: bool = False) -> JSONResponse:
    """lost：现在断着线，正等对方连回来。"""
    more = {"step": exc.step, "paused": exc.paused, "sent": exc.sent} if isinstance(exc, feed.ActFailed) else {"step": None, "paused": "", "sent": False}
    return JSONResponse({"detail": str(exc), **more, **({"state": "lost"} if lost else {})}, status_code=409)


@client.post(f"{FEED}/act")
async def feed_act(request: Request):
    """验令牌不进线程，不然同时来的两个会乱了先后。"""
    if refused := feed.closed(request, control=True):
        raise HTTPException(status_code=refused[0], detail=refused[1])
    body = None
    try:
        async with _arriving:
            body = await _body(request, FeedAct, ACT_BODY)
            future = feed.act(body.id, body.on, body.steps, body.wait)
        if future is not None:
            done = await asyncio.shield(future)
            if not done.ok:
                raise feed.failed(body.id, done)
    except live.LiveError as exc:
        now = live.current(body.id) if body is not None else None
        return _act_failed(exc, now is not None and now.state == "lost")
    return {"ok": True}


@client.post(f"{FEED}/hold")
async def feed_hold(request: Request):
    body = await _feed_body(request, FeedAssist, control=True)
    try:
        feed.hold(body.id)
    except live.LiveError as exc:
        return _act_failed(exc)
    return {"ok": True}


router.include_router(client)
