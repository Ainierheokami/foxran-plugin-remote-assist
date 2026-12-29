"""和客户端之间的加密：钥匙从配对码来，中间的代理、中继看不到也改不了。约定在客户端仓库 docs/protocol.md「零」。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
from typing import Any, Dict, Optional, Set, Tuple

from cryptography.hazmat.primitives import padding, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import limits

VERSION = 3
_SALT, _ROUNDS = b"foxran-assist/3", 200_000
WINDOW = 64


def even(value: Any) -> bytes:
    """JSON 后面补空格，凑成 256 字节的整数倍，不让人从长短猜内容。"""
    data = json.dumps(value, ensure_ascii=False).encode("utf-8", "replace")
    return data + b" " * (-len(data) % 256)


class Forged(ValueError):
    """解不开：钥匙不对，或者路上被改过。"""


def stretch(code: str) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", code.encode(), _SALT, _ROUNDS, 32)


def sub(key: bytes, label: str) -> bytes:
    return hmac.new(key, label.encode(), hashlib.sha256).digest()


def tag(key: bytes) -> str:
    """发给服务器找是哪一次协助用的编号，倒推不出钥匙。"""
    return sub(key, "tag")[:16].hex()


class Box:
    """一把钥匙的加解密。"""

    def __init__(self, key: bytes) -> None:
        self._enc, self._mac = sub(key, "enc"), sub(key, "mac")

    def _sum(self, aad: bytes, body: Any) -> bytes:
        mac = hmac.new(self._mac, len(aad).to_bytes(4, "big") + aad, hashlib.sha256)
        mac.update(body)
        return mac.digest()

    def close(self, aad: bytes, plain: bytes) -> bytes:
        iv, pad = os.urandom(16), padding.PKCS7(128).padder()
        lock = Cipher(algorithms.AES(self._enc), modes.CBC(iv)).encryptor()
        body = iv + lock.update(pad.update(plain) + pad.finalize()) + lock.finalize()
        return body + self._sum(aad, body)

    def open(self, aad: bytes, data: bytes) -> bytes:
        if len(data) < 64 or len(data) % 16:
            raise Forged("长度不对")
        body = memoryview(data)[:-32]
        if not hmac.compare_digest(self._sum(aad, body), data[-32:]):  # 先核对再解密
            raise Forged("对不上")
        key, unpad = Cipher(algorithms.AES(self._enc), modes.CBC(bytes(body[:16]))).decryptor(), padding.PKCS7(128).unpadder()
        return unpad.update(key.update(body[16:]) + key.finalize()) + unpad.finalize()

    def close_json(self, aad: str, value: Any) -> str:
        return base64.b64encode(self.close(aad.encode(), even(value))).decode()

    def open_json(self, aad: str, text: str) -> Dict[str, Any]:
        try:
            found = limits.read_json(self.open(aad.encode(), base64.b64decode(text, validate=True)))
        except (binascii.Error, ValueError) as exc:
            raise Forged("解不开") from exc
        if not isinstance(found, dict):
            raise Forged("不是 JSON 对象")
        return found


def agree(key: bytes, theirs: str) -> Tuple[str, bytes]:
    """收到对方的临时公钥：给出我们的公钥，和这次连接的总钥匙。"""
    try:
        point = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), base64.b64decode(theirs, validate=True))
    except (binascii.Error, ValueError) as exc:
        raise Forged("公钥不对") from exc
    mine = ec.generate_private_key(ec.SECP256R1())
    ours = base64.b64encode(mine.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)).decode()
    shared = hashlib.sha256(mine.exchange(ec.ECDH(), point)).hexdigest()
    return ours, sub(key, f"session|{theirs}|{ours}|{shared}")


class Once:
    """每个编号只认一次。floor 是上次存盘的最大编号，重启前收过的都在它下面。"""

    def __init__(self, floor: int) -> None:
        self.floor = self.high = floor
        self._seen: Set[int] = set()

    def take(self, number: int) -> bool:
        if number <= max(self.floor, self.high - WINDOW) or number in self._seen:
            return False
        self._seen.add(number)
        if number > self.high:
            self.high = number
            self._seen = {one for one in self._seen if one > number - WINDOW}
        return True


class Channel:
    """一条实时连接。两个方向各数各的，少一条、多一条、换了顺序都解不开。"""

    def __init__(self, link: bytes, sid: str, live_id: str, a: str, b: str) -> None:
        key, both = sub(link, "live"), f"{sid}|{live_id}|{a}|{b}"
        self._up, self._down = Box(sub(key, "up|" + both)), Box(sub(key, "down|" + both))
        self._got = self._sent = 0

    def open(self, data: Optional[bytes]) -> bytes:
        plain = self._up.open(self._got.to_bytes(8, "big"), data or b"")
        self._got += 1
        return plain

    def close(self, plain: bytes) -> bytes:
        done = self._down.close(self._sent.to_bytes(8, "big"), plain)
        self._sent += 1
        return done
