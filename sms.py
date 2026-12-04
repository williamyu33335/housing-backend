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
                     任何短信服务商都可以用一个中转服务接进来；
  · "aliyun_pnvs"  → 阿里云「短信认证」（dypnsapi SendSmsVerifyCode）。这是个人开发者
                     唯一能当天开通的路：预置签名 + 预置模板，不用企业资质、不用报备；
  · "smsbao"       → 短信宝（公共签名，个人实名即可）。短信里显示的是短信宝的签名，
                     不是「经纬置业」——想显示自家签名只能走企业资质报备。

隐私：验证码与手机号只用于登录校验，不进市场调研表，不写日志明文（dev 除外）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone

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
        return False, None, "短信服务未配置（设置 SMS_PROVIDER=dev / webhook / aliyun_pnvs / smsbao）"
    if p == "dev":
        logging.info("[SMS:dev] %s scene=%s code=%s", mask_phone(phone), scene, code)
        return True, (code if allow_dev_code() else None), None
    if p == "webhook":
        return _send_webhook(phone, code, scene)
    if p == "aliyun_pnvs":
        return _send_aliyun_pnvs(phone, code)
    if p == "smsbao":
        return _send_smsbao(phone, code)
    return False, None, "未知的 SMS_PROVIDER：" + p


def configured() -> bool:
    """通道是否真的可用（不是"设置了名字"就算）。接口/前端用它区分"没配"和"发失败"。"""
    p = provider()
    if p == "dev":
        return True
    if p == "webhook":
        return bool((os.getenv("SMS_WEBHOOK_URL") or "").strip())
    if p == "aliyun_pnvs":
        return all((os.getenv(k) or "").strip() for k in
                   ("ALIYUN_PNVS_KEY_ID", "ALIYUN_PNVS_KEY_SECRET",
                    "ALIYUN_PNVS_SIGN_NAME", "ALIYUN_PNVS_TEMPLATE_CODE"))
    if p == "smsbao":
        return bool((os.getenv("SMSBAO_USER") or "").strip()
                    and (os.getenv("SMSBAO_KEY") or "").strip())
    return False


def _send_webhook(phone: str, code: str, scene: str) -> tuple[bool, str | None, str | None]:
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


# ---------------------------------------------------------------------
# 阿里云「短信认证」（个人实名可用）
# ---------------------------------------------------------------------
# 为什么是这个而不是"阿里云短信服务"：
#   短信服务要求签名/模板完成运营商实名报备，个人主体过不了；
#   短信认证（PNVS）用平台预置的签名和模板，只能发验证码——正好是登录要的。
# 文档：https://help.aliyun.com/zh/pnvs/use-cases/sms-verify-for-individual-developers
# 需要的环境变量：ALIYUN_PNVS_KEY_ID / ALIYUN_PNVS_KEY_SECRET /
#                ALIYUN_PNVS_SIGN_NAME / ALIYUN_PNVS_TEMPLATE_CODE
# ---------------------------------------------------------------------
def _percent(s) -> str:
    return urllib.parse.quote(str(s), safe="~")


def _aliyun_signed_url(params: dict, key_secret: str) -> str:
    """阿里云 RPC 风格 V1 签名（HMAC-SHA1）。返回带 Signature 的完整 URL。"""
    q = dict(params)
    q["SignatureMethod"] = "HMAC-SHA1"
    q["SignatureVersion"] = "1.0"
    q["SignatureNonce"] = uuid.uuid4().hex
    q["Timestamp"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    q["Format"] = "JSON"
    canonical = "&".join(f"{_percent(k)}={_percent(q[k])}" for k in sorted(q))
    string_to_sign = "GET&%2F&" + _percent(canonical)
    digest = hmac.new((key_secret + "&").encode("utf-8"),
                      string_to_sign.encode("utf-8"), hashlib.sha1).digest()
    q["Signature"] = base64.b64encode(digest).decode("utf-8")
    return "https://dypnsapi.aliyuncs.com/?" + "&".join(
        f"{_percent(k)}={_percent(v)}" for k, v in q.items())


def _send_aliyun_pnvs(phone: str, code: str) -> tuple[bool, str | None, str | None]:
    kid = (os.getenv("ALIYUN_PNVS_KEY_ID") or "").strip()
    secret = (os.getenv("ALIYUN_PNVS_KEY_SECRET") or "").strip()
    sign = (os.getenv("ALIYUN_PNVS_SIGN_NAME") or "").strip()
    tpl = (os.getenv("ALIYUN_PNVS_TEMPLATE_CODE") or "").strip()
    if not all([kid, secret, sign, tpl]):
        return False, None, "阿里云短信认证参数不全（KEY_ID / KEY_SECRET / SIGN_NAME / TEMPLATE_CODE）"
    params = {
        "AccessKeyId": kid,
        "Action": "SendSmsVerifyCode",
        "Version": "2017-05-25",
        "RegionId": "cn-hangzhou",
        "PhoneNumber": phone,
        "SignName": sign,
        "TemplateCode": tpl,
        "TemplateParam": json.dumps({"code": code}, ensure_ascii=False),
        "ValidTime": "5",
    }
    url = _aliyun_signed_url(params, secret)
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            payload = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        logging.warning("阿里云短信认证请求失败：%s", e)
        return False, None, "短信通道网络失败（稍后再试）"
    if str(payload.get("Code")) in ("OK", "200"):
        return True, None, None
    logging.warning("阿里云短信认证返回：%s %s", payload.get("Code"), payload.get("Message"))
    return False, None, "短信没发出去：" + str(payload.get("Message") or payload.get("Code") or "")


# ---------------------------------------------------------------------
# 短信宝（公共签名，个人实名即可）
# ---------------------------------------------------------------------
def _send_smsbao(phone: str, code: str) -> tuple[bool, str | None, str | None]:
    user = (os.getenv("SMSBAO_USER") or "").strip()
    key = (os.getenv("SMSBAO_KEY") or "").strip()
    if not user or not key:
        return False, None, "短信宝账号未配置（SMSBAO_USER / SMSBAO_KEY）"
    content = (os.getenv("SMSBAO_CONTENT_TEMPLATE") or "您的验证码是{code}，5分钟内有效。") \
        .replace("{code}", code)
    qs = urllib.parse.urlencode({"u": user, "p": key, "m": phone, "c": content, "f": "json"})
    try:
        with urllib.request.urlopen("https://api.smsbao.com/sms?" + qs, timeout=10) as r:
            text = r.read().decode("utf-8", "replace").strip()
    except Exception as e:  # noqa: BLE001
        logging.warning("短信宝请求失败：%s", e)
        return False, None, "短信通道网络失败（稍后再试）"
    # 返回 json：{"code":0,"msg":"..."}；有的版本返回 "0"
    ok = text.startswith("{") and '"code":0' in text.replace(" ", "") or text == "0"
    if ok:
        return True, None, None
    return False, None, "短信没发出去：" + text[:80]
