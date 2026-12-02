# -*- coding: utf-8 -*-
"""
短信验证码（V11.0）
==========================================================================
为什么单独一个文件：
  · 验证码的生成、哈希、有效期、频率限制都是纯逻辑，可以单测；
  · 真正"发短信"这一步要接运营商网关，必须可插拔（dev / webhook / 以后阿里云）。
调用方只需要：`sms.send_code(phone, scene)` 返回 (ok, dev_code, error)。

provider（环境变量 SMS_PROVIDER）：
  · 不设置 / "none" → 不发送，接口返回 503，提示去配短信服务（默认最安全）；
  · "dev"          → 不发短信，把验证码写日志；只在 SMS_DEV_CODE=1 时随响应返回；
                     **只能用于测试环境**，上线前务必换成真实网关；
  · "webhook"      → POST {phone, code, scene} 到 SMS_WEBHOOK_URL（自带 Bearer 可选），
                     任何短信服务商都可以用一个中转服务接进来。

隐私：验证码与手机号只用于登录校验，不进市场调研表，不写日志明文（dev 除外）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import urllib.request

PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
CODE_TTL_SECONDS = 300          # 5 分钟
CODE_MAX_ATTEMPTS = 5
CODE_LEN = 6
CODE_SECRET = os.getenv("SMS_CODE_SECRET", "").strip() or "jingwei-sms-dev-secret"


def valid_phone(phone: str) -> bool:
    return bool(PHONE_RE.match(str(phone or "").strip()))


def mask_phone(phone: str) -> str:
    p = str(phone or "")
    if len(p) != 11:
        return p[:3] + "****" if p else ""
    return p[:3] + "****" + p[-4:]


def new_code() -> str:
    return "".join(str(secrets.randbelow(10)) for _ in range(CODE_LEN))


def hash_code(phone: str, code: str) -> str:
    import hashlib
    raw = "%s:%s:%s" % (str(phone), str(code), CODE_SECRET)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def provider() -> str:
    return (os.getenv("SMS_PROVIDER") or "none").strip().lower()


def allow_dev_code() -> bool:
    """只有显式打开、且 provider=dev 时，才允许把验证码随响应返回。"""
    return provider() == "dev" and (os.getenv("SMS_DEV_CODE") or "") == "1"


def send_code(phone: str, code: str, scene: str = "login") -> tuple[bool, str | None, str | None]:
    """返回 (是否已发送, 可回显的验证码(仅 dev), 错误原因)。"""
    p = provider()
    if p in ("", "none"):
        return False, None, "短信服务未配置（设置 SMS_PROVIDER=dev 或 webhook）"
    if p == "dev":
        logging.info("[SMS:dev] %s scene=%s code=%s", mask_phone(phone), scene, code)
        return True, (code if allow_dev_code() else None), None
    if p == "webhook":
        url = (os.getenv("SMS_WEBHOOK_URL") or "").strip()
        if not url:
            return False, None, "SMS_WEBHOOK_URL 未配置"
        body = json.dumps({"phone": phone, "code": code, "scene": scene},
                          ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        token = (os.getenv("SMS_WEBHOOK_TOKEN") or "").strip()
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                if 200 <= getattr(r, "status", 200) < 300:
                    return True, None, None
        except Exception as e:  # noqa: BLE001
            logging.warning("短信 webhook 失败：%s", e)
            return False, None, "短信网关调用失败"
        return False, None, "短信网关返回异常"
    return False, None, "未知的 SMS_PROVIDER：" + p
