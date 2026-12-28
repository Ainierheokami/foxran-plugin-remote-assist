"""远程协助的接口。网页管理要登录；``/remote-assist/client/*`` 给客户电脑上的程序用，只认配对码和换来的令牌。"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import time
import uuid
from collections import deque
from typing import Any, Deque, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, ValidationError

from app.api.endpoints.auth import get_current_user_id, require_auth
from app.api.endpoints.sessions import CreateSessionRequest, PrivacyRequest, create_session
from app.logger import setup_logger

from . import broker, config, notify, program, store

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
DOWNLOAD = "/api/remote-assist/download"
DEBUG = "/api/debug/assists"
PROTOCOL = 2

MAX_BODY = 9_000_000
# 猜配对码：按 IP 限次，再加一道全局的（换 IP 也没用）。码有八千多亿种、十分钟就作废，全局放到三千次也猜不中，
# 定小了反而让人故意输错几次就能挡住所有客户
TRIES_PER_IP, TRIES_TOTAL, TRY_SECONDS = 10, 3000, 600
_wrong: Deque[tuple[float, str]] = deque(maxlen=TRIES_TOTAL)


def _shown(assist: Dict[str, Any]) -> Dict[str, Any]:
    allow = broker.allow(assist["id"]) if broker.online(assist) else None  # 没连着时说不准对方给了什么
    return {**assist, "allow": allow, "online": broker.online(assist)}


def _found(assist_id: str) -> Dict[str, Any]:
    assist = store.get(assist_id)
    if assist is None:
        raise HTTPException(status_code=404, detail="没有这次协助")
    return assist


def show_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}"


def invite(site: str, code: str) -> str:
    """整段转给电脑主人的说明。"""
    return (f"请下载并打开这个小程序（Windows，不用安装）：\n{site}{DOWNLOAD}/windows\n"
            f"配对码：{show_code(code)}（{store.CODE_SECONDS // 60} 分钟内有效，只能用一次）\n"
            f"如果要填服务器地址，填 {site}\n"
            "连接前会先问你同不同意、给哪些权限，随时能改，关掉窗口就断开。")


# ---- 网页 ----

class AssistCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=40)
    operator: str = Field(..., min_length=1, max_length=30, description="给对方看的协助人名字")
    minutes: int = Field(120, ge=config.MIN_MINUTES, le=config.MAX_MINUTES)
    device_id: str = Field("", max_length=40, description="再次协助时填：预计是哪台电脑。最后以真正连上来的为准")
    origin: str = Field("", max_length=200, description="网页现在用的地址，设置里没填对外网址时用它写说明")


@router.get("/api/v1/remote-assist")
def list_assists(_: bool = Depends(require_auth)):
    return {"assists": [_shown(item) for item in store.list_assists()], "devices": store.list_devices(), "now": time.time()}


@router.post("/api/v1/remote-assist")
async def create_assist(body: AssistCreate, user_id: str = Depends(get_current_user_id), _: bool = Depends(require_auth)):
    """每次协助单独开一个隐私会话：别人电脑里的内容不进长期记忆，也串不到别的协助里。"""
    if body.device_id and not any(item["id"] == body.device_id for item in await asyncio.to_thread(store.list_devices)):
        raise HTTPException(status_code=404, detail="没有这台电脑")
    session_id = str(uuid.uuid4())
    await create_session(CreateSessionRequest(session_id=session_id, title=f"协助：{body.name.strip()}", privacy=PrivacyRequest(enabled=True)), user_id)
    assist, code = await asyncio.to_thread(store.create, body.name.strip(), body.operator.strip(), body.minutes, session_id, body.device_id)
    program.warm()
    site = config.load_config().site_url or body.origin.rstrip("/")
    return {**_shown(assist), "code": show_code(code), "invite": invite(site, code)}


@router.get("/api/v1/remote-assist/{assist_id}")
def show_assist(assist_id: str, _: bool = Depends(require_auth)):
    return {**_shown(_found(assist_id)), "ops": store.ops(assist_id)}


@router.post("/api/v1/remote-assist/{assist_id}/end")
async def end_assist(assist_id: str, _: bool = Depends(require_auth)):
    await asyncio.to_thread(_found, assist_id)
    await broker.end(assist_id, "协助人结束了")
    return await asyncio.to_thread(show_assist, assist_id, True)


@router.delete("/api/v1/remote-assist/{assist_id}")
async def delete_assist(assist_id: str, _: bool = Depends(require_auth)):
    await asyncio.to_thread(_found, assist_id)
    await broker.end(assist_id, "记录已删除")
    await asyncio.to_thread(store.delete, assist_id)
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
    return FileResponse(path, headers={"Cache-Control": "private, no-store"})


# ---- 设置 ----

class ConfigUpdate(BaseModel):
    config: Dict[str, Any]


def _config_payload(current: config.RemoteAssistConfig) -> Dict[str, Any]:
    site, problem = config.site()
    return {"config": current.model_dump(), "defaults": config.RemoteAssistConfig().model_dump(), "site": site, "site_problem": problem,
            "minutes_range": [config.MIN_MINUTES, config.MAX_MINUTES]}


@router.get("/api/v1/plugins/remote_assist/config")
def get_config(_: bool = Depends(require_auth)):
    return _config_payload(config.load_config())


@router.post("/api/v1/plugins/remote_assist/config")
def post_config(body: ConfigUpdate, _: bool = Depends(require_auth)):
    try:
        config.save_config(config.validate(body.config))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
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
    """把服务器地址写进文件名，对方打开就不用再填。只认这次访问用的地址，不收参数：不然别人能拿本站的链接发出连去别处的程序。"""
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host", "")).split(",")[0].strip()
    match = re.fullmatch(r"([A-Za-z0-9.-]{1,200})(?::(\d{1,5}))?", host)
    if match is None:
        return "Foxran-Assist.exe"
    name, port = match.groups()
    try:
        local = ipaddress.ip_address(name).is_private
    except ValueError:
        local = name == "localhost"
    secure = "https" in (request.headers.get("x-forwarded-proto", "").split(",")[0].strip(), request.url.scheme)
    return f"Foxran-Assist@{'http+' if local and not secure else ''}{name}{f'+{port}' if port else ''}.exe"


@router.get(f"{DOWNLOAD}/windows")
async def download_program(request: Request):
    try:
        path = await program.ready()
    except program.Unavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return FileResponse(path, filename=_program_name(request), media_type="application/vnd.microsoft.portable-executable", headers={"Cache-Control": "no-store"})


class Look(BaseModel):
    code: str = Field(..., max_length=20)


class Join(Look):
    info: Dict[str, str] = Field(default_factory=dict, max_length=12)
    device: str = Field("", max_length=100, description="客户端自己随机生成的编号，用来认出是同一台电脑；不是凭据")
    allow: Dict[str, str] = Field(default_factory=dict, max_length=12)
    protocol: int = 1


class Poll(BaseModel):
    have: List[str] = Field(default_factory=list, max_length=20)
    allow: Dict[str, str] = Field(default_factory=dict, max_length=12, description="对方现在给的权限，见 broker.ALLOW")


class Result(BaseModel):
    op_id: str = Field(..., max_length=40)
    state: Literal["done", "failed", "refused"]
    text: str = ""
    image: str = ""


async def _body(request: Request, model: Any) -> Any:
    """这些接口谁都能调，先限住大小再解析。"""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_BODY:
            raise HTTPException(status_code=413, detail="内容太大")
    try:
        return model.model_validate(json.loads(bytes(data) or b"{}"))
    except (ValueError, ValidationError) as exc:
        raise HTTPException(status_code=400, detail="请求格式不对") from exc


def _is_public(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def _slow_down(request: Request) -> str:
    ip, since = request.client.host if request.client else "", time.time() - TRY_SECONDS
    recent = [who for at, who in list(_wrong) if at > since]
    # 反向代理没把真实地址带过来时，所有人看着都是同一个内网地址，不能算在一个人头上
    if (_is_public(ip) and recent.count(ip) >= TRIES_PER_IP) or len(recent) >= TRIES_TOTAL:
        raise HTTPException(status_code=429, detail="试的次数太多，过十分钟再来")
    return ip


def _bad_code(ip: str) -> HTTPException:
    _wrong.append((time.time(), ip))
    return HTTPException(status_code=404, detail="配对码不对或已过期，请重新索取")


async def _client(request: Request) -> Dict[str, Any]:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    assist = await asyncio.to_thread(store.by_token, token.strip()) if scheme.lower() == "bearer" else None
    if assist is None:
        raise HTTPException(status_code=410, detail="协助已经结束")
    return assist


@client.post(f"{CLIENT}/look")
async def client_look(request: Request):
    """同意之前先给对方看：谁要连、多久。能做什么由对方自己选。"""
    ip = _slow_down(request)
    assist = await asyncio.to_thread(store.by_code, (await _body(request, Look)).code)
    if assist is None:
        raise _bad_code(ip)
    return {"operator": assist["operator"], "minutes": assist["minutes"], "protocol": PROTOCOL}


@client.post(f"{CLIENT}/join")
async def client_join(request: Request):
    ip, body = _slow_down(request), await _body(request, Join)
    if body.protocol != PROTOCOL:
        raise HTTPException(status_code=400, detail="程序和服务器的版本对不上，请用说明里的链接重新下载一次")
    joined = await asyncio.to_thread(store.join, body.code, {key[:30]: value[:200] for key, value in body.info.items()}, body.device)
    if joined is None:
        raise _bad_code(ip)
    assist, token = joined
    broker.set_allow(assist["id"], body.allow)
    broker.touch(assist["id"])
    logger.info("[远程协助] %s 连上了", assist["id"])
    notify.joined(assist["id"])
    return {"token": token, "seconds_left": max(0, int(assist["ends_at"] - time.time())), "consent_seconds": broker.CONSENT_SECONDS}


@client.post(f"{CLIENT}/poll")
async def client_poll(request: Request):
    assist = await _client(request)
    body = await _body(request, Poll)
    broker.set_allow(assist["id"], body.allow)
    found, live = await broker.poll(assist["id"], body.have)
    now = await asyncio.to_thread(store.get, assist["id"])
    if now is None or now["state"] != "connected":
        raise HTTPException(status_code=410, detail=(now or {}).get("end_reason") or "协助已经结束")
    op: Optional[Dict[str, Any]] = found and {key: found[key] for key in ("id", "kind", "title", "reason", "impact", "args")}
    return {"op": op, "live": live, "seconds_left": max(0, int(now["ends_at"] - time.time()))}


@client.post(f"{CLIENT}/result")
async def client_result(request: Request):
    assist = await _client(request)
    body = await _body(request, Result)
    try:
        return {"ok": await broker.finish(assist["id"], body.op_id, body.state, body.text, body.image)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@client.post(f"{CLIENT}/leave")
async def client_leave(request: Request):
    assist = await _client(request)
    await broker.end(assist["id"], "对方断开了")
    notify.left(assist["id"])
    return {"ok": True}


router.include_router(client)
