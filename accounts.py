# -*- coding: utf-8 -*-
"""
账号与消息的纯逻辑（V10.0）
==========================================================================
为什么单独一个文件：
  · 密码哈希、用户名校验、消息清洗都是纯函数，不需要数据库也不需要 fastapi，
    可以像 reno.py / listings_match.py 一样单独跑单测；
  · 安全相关的东西必须能被审计：这里刻意只用标准库（hashlib/hmac/secrets），
    不引入第三方加密库，避免"依赖一升级，密码算法就变了"。

隐私口径（写死在代码里，改之前先问队长）：
  · 只要求"用户名 + 密码"，不要求手机号、邮箱、真实姓名、身份证；
  · 用户名是化名，注册页明确提示"不要用真实姓名"；
  · 密码只存 PBKDF2-HMAC-SHA256 的哈希与随机盐，永远不存明文；
  · 消息只存文本、楼层与时间，不存 IP、设备号。
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets

PBKDF2_ITER = 200_000
PBKDF2_PREFIX = "pbkdf2_sha256"
USERNAME_RE = re.compile(r"^[a-zA-Z0-9_]{3,20}$")
MAX_MESSAGE_LEN = 500
DEFAULT_THREAD = "general"
PUBLIC_THREADS = {
    "general": "公共频道",
    "nanning": "南宁买房交流",
    "first-home": "人生第一套",
}


def hash_password(password: str) -> str:
    """PBKDF2-HMAC-SHA256 + 16 字节随机盐。格式：algo$iter$salt_hex$hash_hex"""
    if not isinstance(password, str) or not (6 <= len(password) <= 64):
        raise ValueError("密码长度需要 6~64 位")
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITER)
    return "%s$%d$%s$%s" % (PBKDF2_PREFIX, PBKDF2_ITER, salt.hex(), dk.hex())


def verify_password(password: str, stored: str) -> bool:
    """常量时间比较。格式不对、算法不对一律 False，不抛异常。"""
    try:
        algo, iters, salt_hex, hash_hex = str(stored or "").split("$", 3)
        if algo != PBKDF2_PREFIX:
            return False
        iters = int(iters)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
        dk = hashlib.pbkdf2_hmac("sha256", str(password or "").encode("utf-8"), salt, iters)
        return hmac.compare_digest(dk, expected)
    except Exception:  # noqa: BLE001
        return False


def new_token() -> str:
    """会话 token：32 字节 URL-safe 随机串。只存库，不写日志。"""
    return secrets.token_urlsafe(32)


def valid_username(username: str) -> bool:
    return bool(USERNAME_RE.match(str(username or "").strip()))


def clean_nickname(nickname: str, fallback: str = "") -> str:
    """昵称只做展示：去掉控制字符、限长 20，空就退回用户名。"""
    s = re.sub(r"[\x00-\x1f\x7f]", "", str(nickname or "")).strip()
    s = s[:20]
    return s or str(fallback or "")[:20]


def clean_message(text: str) -> str:
    """消息清洗：去控制字符、压空行、限长。不解析 HTML（前端一律 textContent 渲染）。"""
    s = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", s)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    if len(s) > MAX_MESSAGE_LEN:
        s = s[:MAX_MESSAGE_LEN]
    return s


def valid_thread(thread: str) -> bool:
    return str(thread or "") in PUBLIC_THREADS
