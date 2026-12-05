"""聊天媒体的对象存储（腾讯云 COS / S3 兼容）。

为什么：
    聊天图片/语音如果存在 Postgres 的 bytea 里，用户一多数据库会被撑爆，
    备份和查询都会变慢。现在改成"对象存储放文件，数据库只存 object_key"。

配置（Render 环境变量；本地调试也放环境变量）：
    S3_ENDPOINT=https://cos.ap-guangzhou.myqcloud.com
    S3_REGION=ap-guangzhou
    S3_BUCKET=jingwei-assets-1516735393
    S3_ACCESS_KEY=...
    S3_SECRET_KEY=...
    S3_ADDRESSING=virtual          # COS 必须 virtual
    S3_CHAT_PREFIX=chat            # 可选，默认 chat

没配置时 enabled() 返回 False，上传会退回数据库 bytea（本地开发不阻塞）。
"""

from __future__ import annotations

import logging
import os
import uuid

logger = logging.getLogger("media_store")

try:
    import boto3
    from botocore.config import Config
except Exception:  # noqa: BLE001
    boto3 = None
    Config = None

_client = None
_broken = False


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def enabled() -> bool:
    return bool(boto3 and _env("S3_ENDPOINT") and _env("S3_BUCKET")
                and _env("S3_ACCESS_KEY") and _env("S3_SECRET_KEY"))


def _get_client():
    global _client, _broken
    if _client is not None or _broken:
        return _client
    if not enabled():
        return None
    try:
        _client = boto3.client(
            "s3",
            endpoint_url=_env("S3_ENDPOINT"),
            region_name=_env("S3_REGION", "auto") or "auto",
            aws_access_key_id=_env("S3_ACCESS_KEY"),
            aws_secret_access_key=_env("S3_SECRET_KEY"),
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": _env("S3_ADDRESSING", "virtual") or "virtual"},
                retries={"max_attempts": 2, "mode": "standard"},
            ),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("对象存储初始化失败：%s", e)
        _broken = True
        return None
    return _client


def _ext_for(mime: str, kind: str) -> str:
    m = (mime or "").lower()
    if kind == "voice":
        if "mp4" in m or "aac" in m:
            return "m4a"
        if "ogg" in m:
            return "ogg"
        return "webm"
    if "png" in m:
        return "png"
    if "webp" in m:
        return "webp"
    return "jpg"


def new_key(conversation_id: int, mime: str, kind: str) -> str:
    prefix = _env("S3_CHAT_PREFIX", "chat") or "chat"
    return f"{prefix}/{int(conversation_id)}/{uuid.uuid4().hex}.{_ext_for(mime, kind)}"


def put(key: str, data: bytes, content_type: str) -> bool:
    client = _get_client()
    if not client:
        return False
    try:
        client.put_object(
            Bucket=_env("S3_BUCKET"),
            Key=key,
            Body=data,
            ContentType=content_type or "application/octet-stream",
            CacheControl="private, max-age=31536000",
        )
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("上传对象失败 %s：%s", key, e)
        return False


def get(key: str) -> bytes | None:
    client = _get_client()
    if not client or not key:
        return None
    try:
        obj = client.get_object(Bucket=_env("S3_BUCKET"), Key=key)
        return obj["Body"].read()
    except Exception as e:  # noqa: BLE001
        logger.warning("读取对象失败 %s：%s", key, e)
        return None


def delete(key: str) -> bool:
    client = _get_client()
    if not client or not key:
        return False
    try:
        client.delete_object(Bucket=_env("S3_BUCKET"), Key=key)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("删除对象失败 %s：%s", key, e)
        return False


def status() -> dict:
    return {
        "enabled": enabled(),
        "bucket": _env("S3_BUCKET"),
        "endpoint": _env("S3_ENDPOINT"),
        "prefix": _env("S3_CHAT_PREFIX", "chat"),
    }
