"""API 型模型共用的 HTTP 小件：基址校验与 Retry-After 解析（deepseek、openai 同一口径）。"""
import math
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx

from ..support import RuntimeFailure

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def base_url(variable, default, environ):
    """部署配置在发请求前验证，错误只点名变量，不回显配置值。"""
    base = environ.get(variable, default)
    try:
        url = urlsplit(base)
        if (not url.hostname or any(c.isspace() for c in base) or url.port == 0
                or (url.scheme != "https" and not (url.scheme == "http" and url.hostname in LOCAL_HOSTS))):
            raise ValueError
        httpx.URL(base)
    except (ValueError, httpx.InvalidURL):
        raise RuntimeFailure("provider_error", f"{variable} 无效：须为 HTTPS URL（本地假服务器可用 HTTP）") from None
    return base


def quota_details(response):
    """Retry-After（秒数或 HTTP 日期）能解析才给 retry_after_seconds/reset_at，否则不给。"""
    retry = response.headers.get("Retry-After")
    if retry is None:
        return {}
    now = datetime.now(timezone.utc)
    try:
        if retry.strip().isdigit():
            seconds = int(retry)
            reset = now + timedelta(seconds=seconds)
        else:
            reset = parsedate_to_datetime(retry)
            if reset.tzinfo is None:
                return {}
            seconds = max(0, math.ceil((reset - now).total_seconds()))
        return {"retry_after_seconds": seconds, "reset_at": reset.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    except (ValueError, TypeError, OverflowError):
        return {}
