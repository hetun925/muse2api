"""muse2api — 把 Muse(muse.ai) 网页免费账号的对话/生图/生视频额度反代成 API。

OpenAI 兼容:
  POST /v1/chat/completions          （文本 / 代码对话，支持 stream，可接 Codex）
  POST /v1/images/generations
  POST /v1/videos  +  GET /v1/videos/{task_id}
  GET  /v1/models
  GET  /v1/media/{name}

管理（前端账号池管理页面在 GET /）:
  GET    /admin/status
  GET    /admin/accounts
  POST   /admin/accounts            （单条 / 批量文本 / 批量数组）
  PATCH  /admin/accounts/{id}       （改标签、启用/禁用）
  DELETE /admin/accounts/{id}
  POST   /admin/accounts/{id}/test  （真实打开 muse.ai 验证会话是否有效）
  POST   /admin/accounts/{id}/relogin
  GET    /admin/tasks               （任务记录）
  DELETE /admin/tasks/{id}  |  POST /admin/tasks/clear
  GET    /admin/media  |  POST /admin/media/delete  |  DELETE /admin/media/{name}
  GET    /admin/extension           （浏览器扩展 zip，用来取 cookie）
  GET    /admin/cookie-helper       （命令行取 cookie 脚本，进阶）
"""
from __future__ import annotations

from typing import Annotated, Any

import asyncio
import copy
import math
from collections import OrderedDict, deque
from contextlib import ExitStack, contextmanager
import contextvars
import base64
import collections
import binascii
import io
import hashlib
import json
import logging
import os
import secrets
import stat
import tempfile
import re
import queue
import threading
import time
import uuid
import zipfile

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               PlainTextResponse, RedirectResponse, Response,
                               StreamingResponse)
from pydantic import ValidationError, model_validator, BaseModel, Field, SecretStr, field_validator

from config import API_KEY_FROM_ENV, CFG
from engine import (ESSENTIAL_COOKIES, MAX_REFERENCE_IMAGE_BYTES,
                    MAX_REFERENCE_IMAGES, MAX_REFERENCE_TOTAL_BYTES,
                    REFERENCE_MIME_EXT, MuseAttachmentRejectedError, MuseAuthError,
                    MuseEngine, MuseGenerationError,
                    MuseModelRefusalError, RefImageSafetyError, reference_kind)
from engine import MuseDeliveryError, MuseProxyError, MuseQuotaExhaustedError, MuseServiceBusyError, MuseSessionUnavailable
import shutil
from store import (
    ActiveTaskError,
    EPHEMERAL_AUTH_COOKIES,
    Store,
    clean_auth_cookies,
    needs_one_tap_renewal,
    normalize_groups,
)
from generation_timing import QueuePolicy, QueueSettings, TaskTiming
from login_import import MAX_WS_MSG_BYTES, LoginImportManager
from proxy import normalize_server, request_proxy_context, split_proxy_url
from thumbnails import (VIDEO_FORMATS, ThumbnailUnavailable, clear_thumbnail,
                        extract_video_frame, generate_contact_sheet, probe_video,
                        source_version, video_thumbnail)

import sys
log = logging.getLogger("muse2api")

_LOG_BUFFER_LOCK = threading.Lock()
_LOG_BUFFER: deque[dict[str, Any]] = deque(maxlen=300)
_LOG_SECRET_RES = (
    (re.compile(r"\bm2a_[A-Za-z0-9_-]{8,}"), "m2a_***"),
    (re.compile(r"\b(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{10,}"), "gh_***"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1***"),
    (re.compile(r"(?i)(x-api-key['\"]?\s*[:=]\s*['\"]?)[^\s,'\";&]+"), r"\1***"),
    (re.compile(r"(?i)([?&](?:token|access_token|api_key|key|X-Amz-Signature|X-Amz-Security-Token|X-Amz-Credential)=)[^&\s'\"#]+"), r"\1***"),
    (re.compile(r"(/v1/media/share/)[A-Za-z0-9._-]+"), r"\1***"),
    (re.compile(r"(/(?:ws/)?login-import/)[A-Za-z0-9._-]+"), r"\1***"),
    (re.compile(r"(hatch_sess|hatch_vml|__Host-hatch_one_tap)=[^;\s'\"&]+"), r"\1=***"),
    (re.compile(r"x-access-token:[^@\s]+@"), "x-access-token:***@"),
    (re.compile(r"(://[^:@/\s]+):([^@/\s]+)@"), r"\1:***@"),
)


def _redact_log_text(text: str) -> str:
    out = str(text or "")
    for secret_lit in (getattr(CFG, "api_key", ""), getattr(CFG, "viewer_key", "")):
        s = str(secret_lit or "").strip()
        if len(s) >= 6 and s in out:
            out = out.replace(s, "***")
    for pat, repl in _LOG_SECRET_RES:
        out = pat.sub(repl, out)
    return out[:600]


class _RingBufferLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if record.exc_info:
                msg = f"{msg} ({record.exc_info[0].__name__})"
            entry = {
                "ts": int(record.created),
                "level": record.levelname,
                "message": _redact_log_text(msg),
            }
            with _LOG_BUFFER_LOCK:
                _LOG_BUFFER.append(entry)
        except Exception:
            pass


if not any(isinstance(h, _RingBufferLogHandler) for h in log.handlers):
    log.addHandler(_RingBufferLogHandler())

def _env_int_safe(name: str, default: int, *, min_val: int = 0) -> int:
    raw = str(os.environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(min_val, val)


def _env_float_safe(name: str, default: float, *, min_val: float = 0.0) -> float:
    import math as _math
    raw = str(os.environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    if not _math.isfinite(val):
        return default
    return max(min_val, val)


def _clamp_query_int(val: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        iv = int(val)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, iv))


# Muse media-backend outages ("视频服务过载（503）") are retried; see _run_generation_locked.
BUSY_RETRIES = _env_int_safe("MUSE2API_BUSY_RETRIES", 3, min_val=0)
QUOTA_RETRIES = _env_int_safe("MUSE2API_QUOTA_RETRIES", 4, min_val=1)
DELIVERY_RETRIES = _env_int_safe("MUSE2API_DELIVERY_RETRIES", 1, min_val=0)
BUSY_RETRY_DELAY = _env_float_safe("MUSE2API_BUSY_RETRY_DELAY", 20.0, min_val=0.0)
BUSY_RETRY_MIN_REMAINING = _env_float_safe("MUSE2API_BUSY_RETRY_MIN_REMAINING", 180.0, min_val=0.0)
# While muse.ai is overloaded a failed video turn costs 6-7 minutes before it says so.
# For a while after any overload reply, video tasks run on two accounts at once and the
# first finished video wins; the other attempt is cancelled.
VIDEO_HEDGE = os.environ.get("MUSE2API_VIDEO_HEDGE", "1") != "0"
VIDEO_HEDGE_WINDOW = _env_float_safe("MUSE2API_VIDEO_HEDGE_WINDOW", 1200.0, min_val=0.0)
VIDEO_HEDGE_LEASE_TIMEOUT = _env_float_safe("MUSE2API_VIDEO_HEDGE_LEASE_TIMEOUT", 5.0, min_val=0.1)
_OVERLOAD_LOCK = threading.Lock()
_last_overload = 0.0


def _note_overload():
    global _last_overload
    with _OVERLOAD_LOCK:
        _last_overload = time.monotonic()


def _overload_recent() -> bool:
    with _OVERLOAD_LOCK:
        return _last_overload > 0 and time.monotonic() - _last_overload <= VIDEO_HEDGE_WINDOW


def _seed_overload_from_tasks(tasks, now: float | None = None):
    """After a restart, remember an outage that recent tasks already ran into."""
    global _last_overload
    now = time.time() if now is None else now
    newest = 0.0
    for task in tasks:
        text = f"{task.get('error') or ''} {task.get('last_error') or ''}"
        if "媒体服务暂时不可用" not in text:
            continue
        raw_ts = task.get("updated_at")
        if raw_ts is None or isinstance(raw_ts, bool):
            continue
        try:
            import math as _math
            ts_val = float(raw_ts)
            if not _math.isfinite(ts_val):
                continue
            newest = max(newest, ts_val)
        except (TypeError, ValueError):
            continue
    age = now - newest
    if newest and 0 <= age <= VIDEO_HEDGE_WINDOW:
        with _OVERLOAD_LOCK:
            _last_overload = max(_last_overload, time.monotonic() - age)
        return True
    return False


class MuseCancelledError(MuseGenerationError):
    """The parallel attempt was stopped because the other one already delivered."""
log.setLevel(logging.INFO)
if not log.handlers:
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    log.addHandler(_h)

CFG.ensure_dirs()


def _runtime_app_version() -> str:
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "version.json"), encoding="utf-8") as handle:
            return str(json.load(handle).get("version") or "1.25.0")
    except Exception:
        return "1.25.0"


_SERVER_STARTED_AT = time.time()


app = FastAPI(title="muse2api", version=_runtime_app_version())

# Cookie 助手脚本从 muse.ai 页面发起导入请求，需要放行该来源；
# 浏览器扩展从 chrome-extension:// 发起，也一并放行。
#
# 这里直接放行所有来源：本服务用 Bearer Key 鉴权、不依赖 Cookie，
# 放行来源不会带来越权风险；反之如果把来源限死，浏览器端的智能体
# （Open WebUI / LobeChat / 各种 Web 客户端）会被 CORS 拦住用不了。
_explicit_cors = os.environ.get("MUSE2API_CORS_ORIGINS", "").strip()
_origins = [o.strip() for o in _explicit_cors.split(",") if o.strip()] if _explicit_cors else ["*"]
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

app.add_middleware(CORSMiddleware,
                   allow_origins=_origins,
                   allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                   allow_headers=["*"],
                   expose_headers=["*"],
                   max_age=600)


_REQ_TRACE_LOCK = threading.Lock()
_REQ_TRACE: deque[dict[str, Any]] = deque(maxlen=100)

_IDEMPOTENCY_LOCK = threading.Lock()
_IDEMPOTENCY_CACHE: OrderedDict[tuple[str, str, str], tuple[float, str]] = OrderedDict()
_IDEMPOTENCY_MAX_ENTRIES = 1000
_IDEMPOTENCY_TTL_SEC = 86400.0


def _parse_idempotency_key(raw: str | None) -> str:
    if raw is None:
        return ""
    val = str(raw).strip()
    if not val:
        return ""
    if len(val) > 128 or any(ord(ch) < 33 or ord(ch) > 126 for ch in val):
        raise HTTPException(400, "Idempotency-Key 格式无效（仅支持 1-128 位可见 ASCII 字符）")
    return val


def _idempotency_get(scope: str, kind: str, key: str) -> str | None:
    if not key:
        return None
    now_m = time.monotonic()
    ck = (scope, kind, key)
    with _IDEMPOTENCY_LOCK:
        entry = _IDEMPOTENCY_CACHE.get(ck)
        if not entry:
            return None
        ts, tid = entry
        if now_m - ts > _IDEMPOTENCY_TTL_SEC:
            _IDEMPOTENCY_CACHE.pop(ck, None)
            return None
        _IDEMPOTENCY_CACHE.move_to_end(ck)
        return tid


def _idempotency_set(scope: str, kind: str, key: str, tid: str) -> None:
    if not key or not tid:
        return
    now_m = time.monotonic()
    ck = (scope, kind, key)
    with _IDEMPOTENCY_LOCK:
        # Prune expired entries from head (OrderedDict preserves recency order)
        while _IDEMPOTENCY_CACHE:
            oldest_k, (oldest_ts, _) = next(iter(_IDEMPOTENCY_CACHE.items()))
            if now_m - oldest_ts > _IDEMPOTENCY_TTL_SEC:
                _IDEMPOTENCY_CACHE.pop(oldest_k, None)
            else:
                break
        _IDEMPOTENCY_CACHE[ck] = (now_m, tid)
        _IDEMPOTENCY_CACHE.move_to_end(ck)
        while len(_IDEMPOTENCY_CACHE) > _IDEMPOTENCY_MAX_ENTRIES:
            _IDEMPOTENCY_CACHE.popitem(last=False)


def _scope_header(scope, name: bytes) -> str:
    for k, v in (scope.get("headers") or ()):
        if k.lower() == name:
            try:
                return v.decode("latin-1")
            except Exception:
                return ""
    return ""


def _sanitize_request_id(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "", str(raw or "").strip())[:64]
    return cleaned or ("req_" + uuid.uuid4().hex[:12])


def _is_canvas_spa_path(path: str) -> bool:
    return path in ("/canvas", "/create", "/prompts", "/assets") or path.startswith(
        ("/canvas/", "/create/", "/prompts/", "/extensions/")
    )


def _close_response(resp) -> None:
    fn = getattr(resp, "close", None)
    if callable(fn):
        try:
            fn()
        except Exception:
            pass


def _const_eq(a: str, b: str) -> bool:
    return secrets.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


def _client_ip_from_scope(scope) -> str:
    import ipaddress
    client_tup = scope.get("client")
    peer = str(client_tup[0]) if client_tup else ""
    trusted = _trusted_proxy_networks()
    if not trusted or not peer or not _ip_in_networks(peer, trusted):
        return peer
    xff = _scope_header(scope, b"x-forwarded-for").strip()
    if xff:
        parsed_xff = []
        for cand in reversed([p.strip() for p in xff.split(",") if p.strip()]):
            try:
                ip_str = str(ipaddress.ip_address(cand))
            except ValueError:
                continue
            if not _ip_in_networks(ip_str, trusted):
                return ip_str
            parsed_xff.append(ip_str)
        if parsed_xff:
            return parsed_xff[-1]
    for hdr_name in (b"x-real-ip", b"cf-connecting-ip"):
        val = _scope_header(scope, hdr_name).strip()
        if val:
            try:
                return str(ipaddress.ip_address(val))
            except ValueError:
                pass
    return peer


def _record_req_trace(method: str, path: str, status: int, latency_ms: int,
                      client_ip: str, key_hint: str, request_id: str = "") -> None:
    with _REQ_TRACE_LOCK:
        _REQ_TRACE.append({
            "ts": int(time.time()),
            "request_id": request_id[:64],
            "method": method[:10],
            "path": path[:160],
            "status": int(status),
            "latency_ms": max(0, int(latency_ms)),
            "client_ip": client_ip[:64],
            "key_hint": key_hint[:24],
        })


class _SecurityHeadersMiddleware:
    """Pure ASGI middleware adding baseline security headers without BaseHTTPMiddleware overhead."""
    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        req_id = _sanitize_request_id(_scope_header(scope, b"x-request-id"))
        track = path.startswith("/v1/") and not path.startswith("/v1/media/")
        t0 = time.monotonic() if track else 0.0
        status_holder = [200]
        is_canvas = _is_canvas_spa_path(path)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                if track:
                    status_holder[0] = int(message.get("status") or 200)
                headers = list(message.get("headers") or [])
                existing = {k.lower() for k, _ in headers}

                def setdefault(k: bytes, v: bytes):
                    if k.lower() not in existing:
                        headers.append((k, v))
                        existing.add(k.lower())

                setdefault(b"x-request-id", req_id.encode("ascii"))
                setdefault(b"x-content-type-options", b"nosniff")
                setdefault(b"referrer-policy", b"no-referrer")
                if is_canvas:
                    # Built-in Infinite Canvas is embedded in a same-origin iframe on /admin.
                    setdefault(b"x-frame-options", b"SAMEORIGIN")
                    setdefault(b"content-security-policy", b"frame-ancestors 'self'")
                else:
                    setdefault(b"x-frame-options", b"DENY")
                setdefault(b"permissions-policy", b"camera=(), microphone=(), geolocation=()")
                if path.startswith("/admin/"):
                    setdefault(b"cache-control", b"no-store")
                elif path.startswith("/v1/media/") and not path.endswith("/thumbnail"):
                    headers = [(k, v) for k, v in headers if k.lower() != b"content-security-policy"]
                    headers.append((b"content-security-policy", b"default-src 'none'; sandbox"))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        finally:
            if track:
                raw_auth = _scope_header(scope, b"authorization") or _scope_header(scope, b"x-api-key")
                tok = raw_auth.split(None, 1)[1].strip() if raw_auth.lower().startswith("bearer ") and " " in raw_auth else raw_auth.strip()
                hint = (tok[:4] + "••" + tok[-3:]) if len(tok) > 8 else ("key" if tok else "anon")
                cip = _client_ip_from_scope(scope)
                _record_req_trace(
                    str(scope.get("method") or "GET"),
                    path,
                    status_holder[0],
                    int((time.monotonic() - t0) * 1000),
                    cip,
                    hint,
                    request_id=req_id,
                )


app.add_middleware(_SecurityHeadersMiddleware)

store = Store(CFG)
engine = MuseEngine(CFG)
engine.proxy_resolver = lambda aid: (store.get_account(aid) or {}).get("proxy")


class ConcurrencyLock:
    """多账号动态并发调度锁。
    默认由 CFG.max_concurrency 或持久化队列配置限制最大并发槽位；
    支持运行时 set_limit() 热调整，并兼容标准 Lock 的 acquire / release / locked 接口。"""
    def __init__(self, limit: int = 2):
        self._limit = max(1, min(32, int(limit)))
        self._cond = threading.Condition()
        self._active_count = 0

    @property
    def limit(self) -> int:
        with self._cond:
            return self._limit

    @limit.setter
    def limit(self, value: int) -> None:
        self.set_limit(value)

    def set_limit(self, new_limit: int) -> int:
        if isinstance(new_limit, bool):
            raise ValueError("max_concurrency must be an integer, not a boolean")
        clamped = max(1, min(32, int(new_limit)))
        with self._cond:
            self._limit = clamped
            self._cond.notify_all()
        return clamped

    def acquire(self, blocking: bool = True, timeout: float | None = -1) -> bool:
        with self._cond:
            if self._active_count < self._limit:
                self._active_count += 1
                return True
            if not blocking:
                return False
            if timeout is None or timeout < 0:
                while self._active_count >= self._limit:
                    self._cond.wait()
                self._active_count += 1
                return True
            deadline = time.monotonic() + timeout
            while self._active_count >= self._limit:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._cond.wait(timeout=rem)
            self._active_count += 1
            return True

    def release(self):
        with self._cond:
            if self._active_count > 0:
                self._active_count -= 1
            self._cond.notify_all()

    def locked(self) -> bool:
        with self._cond:
            return self._active_count > 0

    @property
    def in_use(self) -> int:
        with self._cond:
            return self._active_count

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()


class AccountPoolManager:
    """账号并发冲突管理器：确保同一账号不会同时被两个并发任务操作，多账号则并行执行。"""
    def __init__(self, store_instance):
        self.store = store_instance
        self.busy_accounts: set[str] = set()
        self.cond = threading.Condition()

    def acquire(self, account_id: str | None = None, preferred_id: str | None = None,
                rotate: bool = True, force_rotate: bool = False,
                timeout: float | None = 60.0, record_use: bool = True,
                kind: str | None = None, extra_exclude: set[str] | None = None,
                avoid_proxies: set[str] | None = None,
                allowed_ids: set[str] | list[str] | None = None) -> dict:
        deadline = None if timeout is None else time.monotonic() + timeout
        extra = set(extra_exclude or ())
        allowed = set(allowed_ids) if allowed_ids is not None else None
        with self.cond:
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise MuseGenerationError("等待空闲账号超时，当前所有账号均处于繁忙中")

                if account_id:
                    if allowed is not None and account_id not in allowed:
                        raise MuseAuthError(f"当前 API Key 无权使用账号 {account_id}")
                    acc = self.store.get_account(account_id)
                    if not acc or not acc.get("enabled", True):
                        raise MuseAuthError(f"指定账号 {account_id} 不存在或已禁用")
                    if kind == "video" and self.store.is_video_cooling(acc):
                        raise MuseQuotaExhaustedError("指定账号的视频处于冷却中，请稍后再试")
                    if account_id not in self.busy_accounts:
                        self.busy_accounts.add(account_id)
                        return acc
                else:
                    excl = self.busy_accounts | extra
                    pref = preferred_id if preferred_id not in excl else None
                    pick_kw = dict(
                        preferred_id=pref,
                        rotate=rotate,
                        force_rotate=force_rotate,
                        exclude_ids=excl,
                        record_use=record_use,
                    )
                    if kind is not None:
                        pick_kw["kind"] = kind
                    if avoid_proxies:
                        pick_kw["avoid_proxies"] = avoid_proxies
                    if allowed is not None:
                        pick_kw["allowed_ids"] = allowed
                    acc = self.store.pick_account(**pick_kw)
                    if acc:
                        self.busy_accounts.add(acc["id"])
                        return acc

                live = [a for a in (self.store.snapshot_accounts() if hasattr(self.store, "snapshot_accounts") else self.store.accounts)
                        if a.get("enabled", True) and a.get("cookies")
                        and (allowed is None or a["id"] in allowed)]
                if not live:
                    raise MuseAuthError("当前 API Key 绑定的可用账号为空或均已禁用" if allowed is not None else "没有可用账号，请先在管理页面导入 cookie")
                # Busy leases may free up; IDs excluded for this attempt never will.
                if not account_id and extra and all(a["id"] in extra for a in live):
                    raise MuseGenerationError("本次任务没有其他可用账号")
                if not account_id and kind == "video" and not self.store.has_non_cooling_video_account(extra, allowed_ids=allowed):
                    earliest = self.store.earliest_video_cooldown(extra, allowed_ids=allowed)
                    if earliest and earliest > int(time.time()):
                        now_s = int(time.time())
                        left = max(60, earliest - now_s)
                        wake = self.store.format_cooldown_wake(earliest, now_s)
                        if left >= 86400:
                            days = round(left / 86400, 1)
                            span = f"约 {days} 天后"
                        elif left >= 3600:
                            hrs = round(left / 3600, 1)
                            span = f"约 {hrs} 小时后"
                        else:
                            mins = max(1, int(left / 60))
                            span = f"约 {mins} 分钟后"
                        raise MuseQuotaExhaustedError(
                            f"当前可用账号的视频额度均在冷却中，最早{span}（{wake}）可重试，实际额度以 Muse 为准"
                        )
                    raise MuseQuotaExhaustedError("暂无未冷却的可用视频账号，请稍后再试或导入新账号")

                self.cond.wait(timeout=0.5 if remaining is None else min(remaining, 0.5))

    def release(self, account_id: str | None):
        if not account_id:
            return
        with self.cond:
            self.busy_accounts.discard(account_id)
            self.cond.notify_all()


MAX_VIDEO_QUEUE = 16
QUEUE_POLICY = QueuePolicy(os.path.join(CFG.data_dir, "generation-queue.json"))
_saved_max_conc = QUEUE_POLICY.settings().get("max_concurrency")
_init_conc = _saved_max_conc if isinstance(_saved_max_conc, int) and not isinstance(_saved_max_conc, bool) else CFG.max_concurrency
GEN_LOCK = ConcurrencyLock(limit=_init_conc)
ACCOUNT_POOL = AccountPoolManager(store)
IMAGE_TASK_LOCK = threading.Lock()
VIDEO_TASK_LOCK = threading.Lock()
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _effective_video_queue_limit() -> int:
    return max(MAX_VIDEO_QUEUE, GEN_LOCK.limit * 4)


def _bind_account_proxy(account: dict):
    """Pin the selected account's route for the whole operation, including retries."""
    if hasattr(engine, "_ensure_local"):
        engine._ensure_local().proxy_snapshot = copy.deepcopy(account.get("proxy")) or None


def _clear_account_proxy():
    if hasattr(engine, "_ensure_local"):
        local = engine._ensure_local()
        if hasattr(local, "proxy_snapshot"):
            del local.proxy_snapshot


def _account_proxy(account: dict):
    if hasattr(engine, "_ensure_local"):
        local = engine._ensure_local()
        if hasattr(local, "proxy_snapshot"):
            return local.proxy_snapshot
    return account.get("proxy")


@contextmanager
def _account_operation(aid: str):
    """Maintenance and settings share the same account lease as generation."""
    with ACCOUNT_POOL.cond:
        account = store.get_account(aid)
        if not account:
            raise HTTPException(404, "账号不存在")
        if aid in ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, "账号正在执行任务或检测，请稍后再试")
        ACCOUNT_POOL.busy_accounts.add(aid)
        account = copy.deepcopy(account)
    try:
        _bind_account_proxy(account)
        yield account
    finally:
        try:
            engine.close_current_page()
        finally:
            _clear_account_proxy()
            ACCOUNT_POOL.release(aid)


# ------------------------- OpenAI 风格的错误响应 -------------------------
# 各类智能体基本都按 OpenAI 的 {"error": {"message": ...}} 取错误信息；
# FastAPI 默认返回的是 {"detail": ...}，客户端会读不到原因、只显示"未知错误"。
# 所以 /v1/* 统一转成 OpenAI 格式，管理接口保持原样（前端依赖 detail）。
def _err_type(status: int) -> str:
    if status == 404:
        return "not_found_error"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "server_error"
    return "invalid_request_error"


def _anthropic_err_type(status: int) -> str:
    if status == 401:
        return "authentication_error"
    if status == 403:
        return "permission_error"
    if status == 404:
        return "not_found_error"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "api_error"
    return "invalid_request_error"


@app.exception_handler(HTTPException)
async def _http_exc(request: Request, exc: HTTPException):
    if request.url.path == "/v1/messages":
        return JSONResponse(
            status_code=exc.status_code,
            content={"type": "error",
                     "error": {"type": _anthropic_err_type(exc.status_code),
                               "message": str(exc.detail)}},
            headers=getattr(exc, "headers", None))
    if request.url.path.startswith("/v1/"):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"message": str(exc.detail),
                               "type": _err_type(exc.status_code),
                               "param": None, "code": exc.status_code}},
            headers=getattr(exc, "headers", None))
    return JSONResponse(status_code=exc.status_code,
                        content={"detail": exc.detail},
                        headers=getattr(exc, "headers", None))


@app.exception_handler(RequestValidationError)
async def _validation_exc(request: Request, exc: RequestValidationError):
    # Never echo user-supplied proxy credentials in validation errors.
    errors = [{k: v for k, v in error.items() if k not in ("input", "ctx")}
              for error in exc.errors()]
    if request.url.path == "/v1/messages":
        return JSONResponse(status_code=422, content={
            "type": "error",
            "error": {"type": "invalid_request_error",
                      "message": "请求参数校验失败：" + str(errors)[:400]}})
    if request.url.path.startswith("/v1/"):
        return JSONResponse(status_code=422, content={"error": {
            "message": "请求参数校验失败：" + str(errors)[:400],
            "type": "invalid_request_error", "param": None, "code": 422}})
    return JSONResponse(status_code=422, content={"detail": errors})

_MODELS_CREATED = 1765843200  # 2026-12-16

MODELS = [
    {
        "id": "muse-spark",
        "object": "model",
        "created": _MODELS_CREATED,
        "owned_by": "muse",
        "name": "Muse Spark",
        "type": "chat",
        "description": "Muse Spark —— 文本 / 代码 / 多模态看图对话（网页免费额度，支持流式）",
        "capabilities": ["chat", "stream", "vision", "code"],
        "input_modalities": ["text", "image"],
        "output_modalities": ["text"],
        "default_endpoint": "/v1/chat/completions",
        "endpoints": ["/v1/chat/completions", "/v1/responses", "/v1/messages"],
        "supports_streaming": True,
        "supports_reference_media": True,
        "max_reference_images": 10,
    },
    {
        "id": "muse-image",
        "object": "model",
        "created": _MODELS_CREATED,
        "owned_by": "muse",
        "name": "Muse Image",
        "type": "image",
        "description": "Muse Image —— 文生图 / 图像编辑 / 多图参考（网页免费额度）",
        "capabilities": ["text_to_image", "image_to_image", "image_edit", "multi_reference"],
        "input_modalities": ["text", "image"],
        "output_modalities": ["image"],
        "default_endpoint": "/v1/images/generations",
        "endpoints": ["/v1/images/generations", "/v1/images/edits", "/v1/images/tasks"],
        "supports_streaming": False,
        "supports_reference_media": True,
        "supported_aspect_ratios": ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3"],
        "max_reference_images": 10,
    },
    # Meta 2026-12-16 发布的新一代模型（官方 API 名）。网页按 agent 自动路由，
    # muse-image-2.0 / muse-video-2.0 与 muse-image / muse-video 走同一条网页通道，
    # 方便按官方模型名配置的客户端（如无限画布）直接识别与调用。
    {
        "id": "muse-image-2.0",
        "object": "model",
        "created": _MODELS_CREATED,
        "owned_by": "muse",
        "name": "Muse Image 2.0",
        "type": "image",
        "description": "Muse Image 2 —— 文生图 / 多图参考编辑，文字渲染更好（网页自动路由，等同 muse-image）",
        "capabilities": ["text_to_image", "image_to_image", "image_edit", "multi_reference", "text_rendering"],
        "input_modalities": ["text", "image"],
        "output_modalities": ["image"],
        "default_endpoint": "/v1/images/generations",
        "endpoints": ["/v1/images/generations", "/v1/images/edits", "/v1/images/tasks"],
        "supports_streaming": False,
        "supports_reference_media": True,
        "supported_aspect_ratios": ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3"],
        "max_reference_images": 10,
    },
    {
        "id": "muse-video",
        "object": "model",
        "created": _MODELS_CREATED,
        "owned_by": "muse",
        "name": "Muse Video",
        "type": "video",
        "description": "Muse Video —— 文生视频 / 图生视频 / 音画同步（网页免费额度）",
        "capabilities": ["text_to_video", "image_to_video", "video_edit", "video_extend", "audio_sync"],
        "input_modalities": ["text", "image", "video", "audio"],
        "output_modalities": ["video", "audio"],
        "default_endpoint": "/v1/videos",
        "endpoints": ["/v1/videos", "/v1/videos/generations"],
        "supports_streaming": False,
        "supports_reference_media": True,
        "supported_aspect_ratios": ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"],
        "supported_durations": [4, 5, 8, 10, 15, 20, 30],
        "min_duration": 4,
        "max_duration": 30,
        "max_reference_images": 10,
    },
    {
        "id": "muse-video-2.0",
        "object": "model",
        "created": _MODELS_CREATED,
        "owned_by": "muse",
        "name": "Muse Video 2.0",
        "type": "video",
        "description": "Muse Video 2 —— 4–30 秒、6 种画幅、原生音画同步，支持视频编辑 / 续拍（网页自动路由，等同 muse-video）",
        "capabilities": ["text_to_video", "image_to_video", "video_edit", "video_extend", "audio_sync"],
        "input_modalities": ["text", "image", "video", "audio"],
        "output_modalities": ["video", "audio"],
        "default_endpoint": "/v1/videos",
        "endpoints": ["/v1/videos", "/v1/videos/generations"],
        "supports_streaming": False,
        "supports_reference_media": True,
        "supported_aspect_ratios": ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"],
        "supported_durations": [4, 5, 8, 10, 15, 20, 30],
        "min_duration": 4,
        "max_duration": 30,
        "max_reference_images": 10,
    },
]

_MODEL_MAP = {m["id"]: m for m in MODELS}

# 下游（Codex / Cline / 各种客户端）习惯按 OpenAI、Anthropic 的名字传模型，
# 这里统一映射到 muse 的真实能力上。
#
# 说明：muse.ai 网页是自动路由的 agent，对外**没有可枚举的模型清单**，
# 能稳定调用的就是三条真实能力 —— Muse Spark（语言/代码）、
# Muse Image（生图）、Muse Video（生视频）。别名只是让下游不用改配置。
MODEL_ALIASES = {
    # ---- 文本 / 代码 → muse-spark ----
    "muse-text": "muse-spark", "muse-chat": "muse-spark", "muse-llm": "muse-spark",
    "koda": "muse-spark",
    "gpt-3.5-turbo": "muse-spark", "gpt-4": "muse-spark", "gpt-4-turbo": "muse-spark",
    "gpt-4o": "muse-spark", "gpt-4o-mini": "muse-spark", "gpt-4.1": "muse-spark",
    "gpt-4.1-mini": "muse-spark", "gpt-5": "muse-spark", "gpt-5-codex": "muse-spark",
    "o1": "muse-spark", "o1-mini": "muse-spark", "o3": "muse-spark",
    "o3-mini": "muse-spark", "o4-mini": "muse-spark",
    "codex": "muse-spark", "codex-mini-latest": "muse-spark",
    "claude-3-5-sonnet": "muse-spark", "claude-3-5-sonnet-latest": "muse-spark",
    "claude-3-7-sonnet": "muse-spark", "claude-sonnet-4": "muse-spark",
    "claude-opus-4": "muse-spark", "claude-3-opus": "muse-spark",
    "claude-3-haiku": "muse-spark",
    "deepseek-chat": "muse-spark", "deepseek-coder": "muse-spark",
    "deepseek-reasoner": "muse-spark", "qwen-coder": "muse-spark",
    "gemini-2.5-pro": "muse-spark", "gemini-2.5-flash": "muse-spark",
    # ---- 生图 → muse-image ----
    "muse-img": "muse-image", "dall-e": "muse-image", "dall-e-3": "muse-image",
    "gpt-image-1": "muse-image", "flux": "muse-image", "midjourney": "muse-image",
    "muse-image-2": "muse-image", "muse-image-2.0": "muse-image", "muse-image2": "muse-image",
    # ---- 生视频 → muse-video ----
    "muse-vid": "muse-video", "muse-videos": "muse-video",
    "muse-video-2": "muse-video", "muse-video-2.0": "muse-video", "muse-video2": "muse-video",
    "sora": "muse-video", "sora-2": "muse-video", "veo": "muse-video",
    "veo-3": "muse-video", "kling": "muse-video", "runway": "muse-video",
}


def resolve_model(name: str | None, default: str = "muse-image") -> str:
    n = (name or "").strip().lower()
    if n and hasattr(store, "get_model_aliases"):
        custom_target = store.get_model_aliases().get(n)
        if custom_target:
            return MODEL_ALIASES.get(custom_target, custom_target)
    return MODEL_ALIASES.get(n, n or default)


# ------------------------- 鉴权 -------------------------
def _extract_token(authorization: str | None, x_api_key: str | None) -> str:
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()
    if authorization and authorization.lower().startswith("bearer "):
        parts = authorization.split(None, 1)
        return parts[1].strip() if len(parts) > 1 else ""
    return ""


def _master_principal() -> dict:
    return {"is_master": True, "id": None, "name": "master",
            "allowed_accounts": [], "allowed_groups": [], "allowed_models": [],
            "allowed_endpoints": [], "allowed_ips": [], "max_concurrency": 0}


_API_KEY_CONC_LOCK = threading.Lock()
_API_KEY_IN_FLIGHT: dict[str, int] = {}
_VALID_ENDPOINTS = ("chat", "image", "video")


def _parse_ip_networks(raw, *, strict: bool = False) -> list:
    import ipaddress
    if not raw:
        return []
    items = re.split(r"[,;\s]+", str(raw)) if isinstance(raw, str) else list(raw)
    nets = []
    for item in items:
        s = str(item or "").strip()
        if not s:
            continue
        try:
            nets.append(ipaddress.ip_network(s, strict=False))
        except ValueError:
            if strict:
                raise HTTPException(400, f"IP 或 CIDR 格式无效: {s}") from None
    return nets


def _ip_in_networks(ip_str: str, nets) -> bool:
    import ipaddress
    if not ip_str or not nets:
        return False
    try:
        addr = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False
    mapped = addr.ipv4_mapped if isinstance(addr, ipaddress.IPv6Address) else None
    for net in nets:
        try:
            if addr in net or (mapped is not None and mapped in net):
                return True
        except TypeError:
            continue
    return False


def _enforce_ip_access(client_ip: str, allowed_ips: list[str] | None = None) -> None:
    if not client_ip:
        return
    deny_nets = _parse_ip_networks(getattr(CFG, "ip_denylist", ""))
    if deny_nets and _ip_in_networks(client_ip, deny_nets):
        _record_audit("ip_blocked", f"命中全局黑名单：{client_ip}", target=client_ip, actor="anonymous")
        raise HTTPException(403, f"访问被拒绝：IP {client_ip} 在黑名单中")
    allow_nets = _parse_ip_networks(getattr(CFG, "ip_allowlist", ""))
    if allow_nets and not _ip_in_networks(client_ip, allow_nets):
        _record_audit("ip_blocked", f"未在全局白名单：{client_ip}", target=client_ip, actor="anonymous")
        raise HTTPException(403, f"访问被拒绝：IP {client_ip} 不在允许的白名单中")
    if allowed_ips:
        key_nets = _parse_ip_networks(allowed_ips)
        if key_nets and not _ip_in_networks(client_ip, key_nets):
            _record_audit("ip_blocked", f"未在子密钥白名单：{client_ip}", target=client_ip, actor="subkey")
            raise HTTPException(403, f"当前 API Key 禁止从 IP {client_ip} 调用")


def _enforce_endpoint_access(principal, endpoint_kind: str) -> None:
    if not isinstance(principal, dict) or principal.get("is_master"):
        return
    allowed = [str(x).strip().lower() for x in (principal.get("allowed_endpoints") or []) if str(x).strip()]
    if not allowed:
        return
    if endpoint_kind.lower() not in allowed:
        raise HTTPException(403, f"当前 API Key 无权调用 {endpoint_kind} 接口（允许：{', '.join(allowed)}）")


@contextmanager
def _apikey_slot(principal):
    if not isinstance(principal, dict) or principal.get("is_master"):
        yield
        return
    kid = principal.get("id")
    max_c = int(principal.get("max_concurrency") or 0)
    if not kid or max_c <= 0:
        yield
        return
    with _API_KEY_CONC_LOCK:
        cur = int(_API_KEY_IN_FLIGHT.get(kid) or 0)
        if cur + _active_tasks_for_key(kid) >= max_c:
            raise HTTPException(429, f"当前 API Key 并发数已达上限 ({max_c})")
        _API_KEY_IN_FLIGHT[kid] = cur + 1
    try:
        yield
    finally:
        with _API_KEY_CONC_LOCK:
            nxt = int(_API_KEY_IN_FLIGHT.get(kid) or 1) - 1
            if nxt <= 0:
                _API_KEY_IN_FLIGHT.pop(kid, None)
            else:
                _API_KEY_IN_FLIGHT[kid] = nxt


def _active_tasks_for_key(kid: str) -> int:
    if hasattr(store, "active_tasks_for_key"):
        return store.active_tasks_for_key(kid)
    return sum(
        1 for t in list(store.tasks.values())
        if t.get("api_key_id") == kid and t.get("status") in ("queued", "processing", "pending", "running")
    )


def _check_apikey_queue_concurrency_locked(principal) -> None:
    if not isinstance(principal, dict) or principal.get("is_master"):
        return
    kid = principal.get("id")
    max_c = int(principal.get("max_concurrency") or 0)
    if not kid or max_c <= 0:
        return
    in_flight = int(_API_KEY_IN_FLIGHT.get(kid) or 0)
    if in_flight + _active_tasks_for_key(kid) >= max_c:
        raise HTTPException(429, f"当前 API Key 并发数已达上限 ({max_c})")


def _check_apikey_queue_concurrency(principal) -> None:
    with _API_KEY_CONC_LOCK:
        _check_apikey_queue_concurrency_locked(principal)


def _classify_error_category(exc_or_msg: Any) -> str:
    if exc_or_msg is None:
        return ""
    if isinstance(exc_or_msg, MuseCancelledError):
        return "cancelled"
    if isinstance(exc_or_msg, MuseAuthError):
        return "auth_error"
    if isinstance(exc_or_msg, MuseQuotaExhaustedError):
        return "quota_exhausted"
    if isinstance(exc_or_msg, MuseProxyError):
        return "proxy_error"
    if isinstance(exc_or_msg, MuseServiceBusyError):
        return "rate_limited"
    if isinstance(exc_or_msg, MuseModelRefusalError):
        return "refusal"
    if isinstance(exc_or_msg, HTTPException):
        code = int(exc_or_msg.status_code or 0)
        if code == 401:
            return "auth_error"
        if code == 429:
            return "rate_limited"
        if code in (502, 503, 504):
            return "upstream_error"
        return f"http_{code}" if code else "other"
    txt = str(exc_or_msg or "").lower()
    if not txt:
        return "other"
    if "取消" in txt or "cancel" in txt:
        return "cancelled"
    if "额度" in txt or "quota" in txt or "limit" in txt:
        return "quota_exhausted"
    if "代理" in txt or "proxy" in txt or "407" in txt:
        return "proxy_error"
    if "登录" in txt or "auth" in txt or "cookie" in txt or "401" in txt:
        return "auth_error"
    if "超时" in txt or "timeout" in txt:
        return "timeout"
    if "过载" in txt or "busy" in txt or "429" in txt or "503" in txt:
        return "rate_limited"
    if "拒绝" in txt or "未生成媒体" in txt or "refus" in txt:
        return "refusal"
    return "upstream_error" if "502" in txt or "cdp" in txt else "other"


def _record_usage(kind: str, model: str, principal, account_id: str | None,
                  ok: bool, t0_mono: float | None = None,
                  error_category: str = "") -> None:
    try:
        kid = principal.get("id") if isinstance(principal, dict) and not principal.get("is_master") else None
        lat = int(round((time.monotonic() - t0_mono) * 1000)) if t0_mono is not None else 0
        cat = "" if ok else (error_category or "other")
        store.record_usage_event(kind, model, kid, account_id, ok, latency_ms=lat, error_category=cat)
    except Exception:
        pass


def _credit_weights() -> dict[str, int]:
    mt = store.get_maintenance() if hasattr(store, "get_maintenance") else {}
    cw = mt.get("credit_weights") if isinstance(mt, dict) else None
    if isinstance(cw, dict):
        return {k: max(0, int(cw.get(k, d))) for k, d in (("chat", 1), ("image", 5), ("video", 20))}
    return {"chat": 1, "image": 5, "video": 20}


_SUBKEY_QUOTA_ALERT_LOCK = threading.Lock()
_SUBKEY_QUOTA_ALERT_SENT: set[tuple[str, str, str, int]] = set()


def _csv_safe_cell(val: Any) -> Any:
    if isinstance(val, str) and val and val[0] in ("=", "+", "-", "@", "\t", "\r"):
        if re.match(r"^[+-]?\d+(?:\.\d+)?$", val):
            return val
        return "'" + val
    return val


def _parse_strict_int(raw: Any, field: str, default: int, *, min_val: int | None = None, max_val: int | None = None) -> int:
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        val = default
    elif isinstance(raw, bool) or (isinstance(raw, float) and not math.isfinite(raw)):
        raise HTTPException(400, f"{field} 必须是整数")
    else:
        try:
            val = int(raw)
        except (TypeError, ValueError, OverflowError):
            raise HTTPException(400, f"{field} 必须是整数") from None
    if min_val is not None:
        val = max(min_val, val)
    if max_val is not None:
        val = min(max_val, val)
    return val


def _maybe_alert_subkey_quota_low(kid: str) -> None:
    if not kid or not hasattr(store, "get_api_key"):
        return
    try:
        rec = store.get_api_key(kid)
        if not isinstance(rec, dict):
            return
        now = int(time.time())
        lt = time.localtime(now)
        today = time.strftime("%Y-%m-%d", lt)
        ym = time.strftime("%Y-%m", lt)
        checks = (
            ("daily", int(rec.get("daily_count") or 0) if rec.get("daily_date") == today else 0, int(rec.get("daily_limit") or 0)),
            ("monthly", int(rec.get("monthly_count") or 0) if rec.get("monthly_ym") == ym else 0, int(rec.get("monthly_limit") or 0)),
            ("total", int(rec.get("use_count") or 0), int(rec.get("total_limit") or 0)),
            ("credits", int(rec.get("credits_used") or 0), int(rec.get("credit_limit") or 0)),
        )
        name = str(rec.get("name") or kid)
        for metric, used, lim in checks:
            if lim <= 0:
                continue
            ratio = used / lim
            level = 100 if ratio >= 1.0 else (80 if ratio >= 0.8 else 0)
            if not level:
                continue
            sig = (today, kid, metric, level)
            with _SUBKEY_QUOTA_ALERT_LOCK:
                if sig in _SUBKEY_QUOTA_ALERT_SENT:
                    continue
                if len(_SUBKEY_QUOTA_ALERT_SENT) >= 500:
                    stale_sigs = [item for item in _SUBKEY_QUOTA_ALERT_SENT if item[0] != today]
                    for item in stale_sigs:
                        _SUBKEY_QUOTA_ALERT_SENT.discard(item)
                _SUBKEY_QUOTA_ALERT_SENT.add(sig)
            pct = int(round(ratio * 100))
            _emit_webhook("subkey_quota_low", {
                "key_id": kid,
                "key_name": name,
                "metric": metric,
                "used": used,
                "limit": lim,
                "ratio": pct,
                "level": level,
                "message": f"子密钥「{name}」{metric} 用量已达 {used}/{lim} ({pct}%)",
            })
    except Exception:
        pass


_CHAT_CACHE_LOCK = threading.Lock()
_CHAT_CACHE: OrderedDict[str, tuple[float, str]] = OrderedDict()
_CHAT_CACHE_MAX = 200
_CHAT_CACHE_STATS = {"hits": 0, "misses": 0}


def _effective_chat_cache_ttl() -> int:
    env_ttl = max(0, int(getattr(CFG, "chat_cache_ttl", 0) or 0))
    mt_ttl = 0
    if hasattr(store, "get_maintenance"):
        try:
            mt_ttl = max(0, int((store.get_maintenance() or {}).get("chat_cache_ttl") or 0))
        except (TypeError, ValueError):
            mt_ttl = 0
    return max(env_ttl, mt_ttl)


def _chat_cache_key(kind: str, model: str, prompt: str, principal: Any = None) -> str:
    scope = "master"
    if isinstance(principal, dict) and not principal.get("is_master") and principal.get("id"):
        scope = str(principal.get("id"))
    raw = json.dumps([scope, kind, model, prompt], ensure_ascii=False, separators=(",", ":")).encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()


def _chat_cache_get(key: str) -> str | None:
    now_m = time.monotonic()
    with _CHAT_CACHE_LOCK:
        item = _CHAT_CACHE.get(key)
        if item is None:
            _CHAT_CACHE_STATS["misses"] += 1
            return None
        exp, val = item
        if exp <= now_m:
            _CHAT_CACHE.pop(key, None)
            _CHAT_CACHE_STATS["misses"] += 1
            return None
        _CHAT_CACHE.move_to_end(key)
        _CHAT_CACHE_STATS["hits"] += 1
        return val


def _chat_cache_put(key: str, text: str, ttl: int) -> None:
    if ttl <= 0 or not text:
        return
    exp = time.monotonic() + max(1, int(ttl))
    with _CHAT_CACHE_LOCK:
        _CHAT_CACHE[key] = (exp, text)
        _CHAT_CACHE.move_to_end(key)
        while len(_CHAT_CACHE) > _CHAT_CACHE_MAX:
            _CHAT_CACHE.popitem(last=False)


def _chat_cache_clear() -> int:
    with _CHAT_CACHE_LOCK:
        n = len(_CHAT_CACHE)
        _CHAT_CACHE.clear()
        return n


def _chat_cache_info() -> dict:
    now_m = time.monotonic()
    with _CHAT_CACHE_LOCK:
        stale = [k for k, (exp, _) in _CHAT_CACHE.items() if exp <= now_m]
        for k in stale:
            _CHAT_CACHE.pop(k, None)
        return {
            "ttl": _effective_chat_cache_ttl(),
            "entries": len(_CHAT_CACHE),
            "hits": int(_CHAT_CACHE_STATS["hits"]),
            "misses": int(_CHAT_CACHE_STATS["misses"]),
        }


_CREDITS_RESERVE_LOCK = threading.Lock()
_CREDITS_RESERVED: dict[str, int] = {}


def _check_credits_available(principal, kind: str, count: int = 1) -> None:
    """Verify subkey has enough remaining credits (including in-flight reservations) without deducting yet."""
    if not isinstance(principal, dict) or principal.get("is_master"):
        return
    kid = principal.get("id")
    if not kid or not hasattr(store, "get_api_key"):
        return
    rec = store.get_api_key(kid)
    if not rec:
        raise HTTPException(429, "API Key 不存在或已被删除")
    lim = int(rec.get("credit_limit") or 0)
    used = int(rec.get("credits_used") or 0)
    cost = _credit_weights().get(kind, 1) * max(1, int(count or 1))
    with _CREDITS_RESERVE_LOCK:
        reserved = _CREDITS_RESERVED.get(kid, 0)
    if lim > 0 and used + reserved + cost > lim:
        raise HTTPException(429, f"当前 API Key 积分不足（已用 {used}/{lim}，预占 {reserved}，本次需 {cost} 积分）")


@contextmanager
def _reserve_credits(principal, kind: str, count: int = 1):
    """Atomically reserve subkey credits across concurrent requests; commit on success or release on exit."""
    if not isinstance(principal, dict) or principal.get("is_master"):
        yield None
        return
    kid = principal.get("id")
    if not kid or not hasattr(store, "get_api_key"):
        yield None
        return
    cost = _credit_weights().get(kind, 1) * max(1, int(count or 1))
    with _CREDITS_RESERVE_LOCK:
        rec = store.get_api_key(kid)
        if not rec:
            raise HTTPException(429, "API Key 不存在或已被删除")
        lim = int(rec.get("credit_limit") or 0)
        used = int(rec.get("credits_used") or 0)
        reserved = _CREDITS_RESERVED.get(kid, 0)
        if lim > 0 and used + reserved + cost > lim:
            raise HTTPException(429, f"当前 API Key 积分不足（已用 {used}/{lim}，预占 {reserved}，本次需 {cost} 积分）")
        _CREDITS_RESERVED[kid] = reserved + cost
    state = {"active": True, "cost": cost}
    try:
        yield state
    finally:
        if state["active"]:
            with _CREDITS_RESERVE_LOCK:
                cur = _CREDITS_RESERVED.get(kid, 0) - state["cost"]
                if cur > 0:
                    _CREDITS_RESERVED[kid] = cur
                else:
                    _CREDITS_RESERVED.pop(kid, None)


def _commit_reserved_credits(principal, state, kind: str, count: int = 1) -> None:
    if not isinstance(principal, dict) or principal.get("is_master"):
        return
    kid = principal.get("id")
    if not kid or not hasattr(store, "consume_api_key_credits"):
        return
    cost = _credit_weights().get(kind, 1) * max(1, int(count or 1))
    with _CREDITS_RESERVE_LOCK:
        if state is not None and state.get("active"):
            cur = _CREDITS_RESERVED.get(kid, 0) - state["cost"]
            if cur > 0:
                _CREDITS_RESERVED[kid] = cur
            else:
                _CREDITS_RESERVED.pop(kid, None)
            state["active"] = False
        rec = store.get_api_key(kid)
        if not rec:
            raise HTTPException(429, "API Key 不存在或已被删除")
        lim = int(rec.get("credit_limit") or 0)
        used = int(rec.get("credits_used") or 0)
        reserved = _CREDITS_RESERVED.get(kid, 0)
        if lim > 0 and used + reserved + cost > lim:
            raise HTTPException(429, f"当前 API Key 积分不足（已用 {used}/{lim}，预占 {reserved}，本次需 {cost} 积分）")
        ok, msg = store.consume_api_key_credits(kid, cost)
    if not ok:
        raise HTTPException(429, msg)
    _maybe_alert_subkey_quota_low(kid)


def _charge_credits(principal, kind: str, count: int = 1) -> None:
    if not isinstance(principal, dict) or principal.get("is_master"):
        return
    kid = principal.get("id")
    if not kid or not hasattr(store, "consume_api_key_credits"):
        return
    cost = _credit_weights().get(kind, 1) * max(1, int(count or 1))
    with _CREDITS_RESERVE_LOCK:
        rec = store.get_api_key(kid)
        if not rec:
            raise HTTPException(429, "API Key 不存在或已被删除")
        lim = int(rec.get("credit_limit") or 0)
        used = int(rec.get("credits_used") or 0)
        reserved = _CREDITS_RESERVED.get(kid, 0)
        if lim > 0 and used + reserved + cost > lim:
            raise HTTPException(429, f"当前 API Key 积分不足（已用 {used}/{lim}，预占 {reserved}，本次需 {cost} 积分）")
        ok, msg = store.consume_api_key_credits(kid, cost)
    if not ok:
        raise HTTPException(429, msg)
    _maybe_alert_subkey_quota_low(kid)


_AUTH_FAIL_LOCK = threading.Lock()
_AUTH_FAIL_BUCKETS: dict[str, list[float]] = {}
_AUDIT_LOCK = threading.Lock()
_AUDIT_LOG: deque[dict[str, Any]] = deque(maxlen=200)
_EVENT_BUS_LOCK = threading.Lock()
_EVENT_SUBSCRIBERS: set[tuple[Any, Any]] = set()
_TASK_EVENT_SUBSCRIBERS: dict[str, set[tuple[Any, Any, str]]] = {}
_TASK_EVENT_SUB_COUNT = 0


def _publish_admin_event(event_type: str, payload: dict) -> None:
    et = str(event_type)[:40]
    msg = {"type": et, "ts": int(time.time()), "data": payload}
    tid = str(payload.get("task_id") or "") if (et == "task_updated" and isinstance(payload, dict)) else ""
    with _EVENT_BUS_LOCK:
        admin_subs = list(_EVENT_SUBSCRIBERS)
        task_subs = list(_TASK_EVENT_SUBSCRIBERS.get(tid) or ()) if tid else []
    for loop, q in admin_subs:
        try:
            def _push(target_q=q, item=msg):
                if target_q.full():
                    try:
                        target_q.get_nowait()
                    except Exception:
                        pass
                target_q.put_nowait(item)
            loop.call_soon_threadsafe(_push)
        except Exception:
            with _EVENT_BUS_LOCK:
                _EVENT_SUBSCRIBERS.discard((loop, q))
    for loop, q, owner_key in task_subs:
        try:
            def _push_t(target_q=q, item=msg):
                if target_q.full():
                    try:
                        target_q.get_nowait()
                    except Exception:
                        pass
                target_q.put_nowait(item)
            loop.call_soon_threadsafe(_push_t)
        except Exception:
            global _TASK_EVENT_SUB_COUNT
            with _EVENT_BUS_LOCK:
                bucket = _TASK_EVENT_SUBSCRIBERS.get(tid)
                if bucket and (loop, q, owner_key) in bucket:
                    bucket.discard((loop, q, owner_key))
                    _TASK_EVENT_SUB_COUNT = max(0, _TASK_EVENT_SUB_COUNT - 1)
                    if not bucket:
                        _TASK_EVENT_SUBSCRIBERS.pop(tid, None)


def _record_audit(event: str, detail: str = "", target: str = "", actor: str = "admin") -> None:
    entry = {
        "ts": int(time.time()),
        "event": str(event)[:60],
        "target": str(target)[:80],
        "detail": str(detail)[:200],
        "actor": str(actor)[:40],
    }
    with _AUDIT_LOCK:
        _AUDIT_LOG.append(entry)
    _publish_admin_event("audit", entry)


def _trusted_proxy_networks() -> list:
    raw = str(getattr(CFG, "trusted_proxies", "") or "").strip()
    if raw:
        return _parse_ip_networks(raw)
    if getattr(CFG, "trust_proxy", False):
        return _parse_ip_networks("127.0.0.1/32,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16")
    return []


def _client_ip(request: Request | None) -> str:
    import ipaddress
    if request is None:
        return ""
    peer = str(request.client.host) if (request.client and request.client.host) else ""
    trusted = _trusted_proxy_networks()
    if not trusted or not peer or not _ip_in_networks(peer, trusted):
        return peer
    hdrs = getattr(request, "headers", None)
    if hdrs is None:
        return peer
    xff = str(hdrs.get("x-forwarded-for") or "").strip()
    if xff:
        parsed_xff = []
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        for cand in reversed(parts):
            try:
                ip_str = str(ipaddress.ip_address(cand))
            except ValueError:
                continue
            if not _ip_in_networks(ip_str, trusted):
                return ip_str
            parsed_xff.append(ip_str)
        if parsed_xff:
            return parsed_xff[-1]
    for hdr_name in ("x-real-ip", "cf-connecting-ip"):
        val = str(hdrs.get(hdr_name) or "").strip()
        if val:
            try:
                return str(ipaddress.ip_address(val))
            except ValueError:
                pass
    return peer


def _check_auth_fail_limit(client_ip: str) -> None:
    limit = int(getattr(CFG, "auth_fail_limit", 30) or 0)
    if limit <= 0 or not client_ip:
        return
    now_m = time.monotonic()
    cutoff = now_m - 60.0
    with _AUTH_FAIL_LOCK:
        hits = [t for t in _AUTH_FAIL_BUCKETS.get(client_ip, ()) if t > cutoff]
        if hits:
            _AUTH_FAIL_BUCKETS[client_ip] = hits
        else:
            _AUTH_FAIL_BUCKETS.pop(client_ip, None)
        if len(hits) >= limit:
            retry_after = max(1, int(60.0 - (now_m - hits[0])))
            _record_audit("auth_rate_limited", f"超过 {limit} 次/分钟失败上限", target=client_ip, actor="anonymous")
            raise HTTPException(
                429,
                "认证失败次数过多，请稍后重试",
                headers={"Retry-After": str(retry_after)},
            )


def _record_auth_fail(client_ip: str) -> None:
    limit = int(getattr(CFG, "auth_fail_limit", 30) or 0)
    if limit <= 0 or not client_ip:
        return
    now_m = time.monotonic()
    cutoff = now_m - 60.0
    with _AUTH_FAIL_LOCK:
        hits = [t for t in _AUTH_FAIL_BUCKETS.get(client_ip, ()) if t > cutoff]
        hits.append(now_m)
        _AUTH_FAIL_BUCKETS[client_ip] = hits
        if len(_AUTH_FAIL_BUCKETS) > 1024:
            stale = [ip for ip, ts_list in _AUTH_FAIL_BUCKETS.items() if not ts_list or ts_list[-1] <= cutoff]
            for ip in stale:
                _AUTH_FAIL_BUCKETS.pop(ip, None)
        if len(_AUTH_FAIL_BUCKETS) > 4096:
            overflow = len(_AUTH_FAIL_BUCKETS) - 4096
            oldest = sorted(_AUTH_FAIL_BUCKETS.items(), key=lambda kv: kv[1][-1] if kv[1] else 0.0)
            for ip, _ in oldest[:overflow]:
                _AUTH_FAIL_BUCKETS.pop(ip, None)


def _is_viewer_token(token: str | None) -> bool:
    vk = str(getattr(CFG, "viewer_key", "") or "").strip()
    return bool(vk and token and _const_eq(token, vk))


def auth(request: Request = None,
         authorization: str | None = Header(default=None),
         x_api_key: str | None = Header(default=None, alias="x-api-key")):
    """管理员主密钥鉴权（用于 /admin/* 管理接口）。"""
    ip = _client_ip(request)
    _check_auth_fail_limit(ip)
    _enforce_ip_access(ip)
    if not CFG.api_key:
        return True
    token = _extract_token(authorization, x_api_key)
    if token and _const_eq(token, CFG.api_key):
        return True
    if _is_viewer_token(token):
        raise HTTPException(403, "只读观察者密钥无权执行修改或查看密钥")
    if token and store.find_api_key_by_secret(token) is not None:
        raise HTTPException(403, "仅管理员主密钥可访问管理接口")
    _record_auth_fail(ip)
    raise HTTPException(401, "API key 无效或缺失 (需提供 x-api-key 或 Authorization: Bearer)")


def auth_readonly(request: Request = None,
                  authorization: str | None = Header(default=None),
                  x_api_key: str | None = Header(default=None, alias="x-api-key")) -> str:
    """管理台只读鉴权：允许管理员主密钥或只读观察者密钥 (MUSE2API_VIEWER_KEY)。"""
    ip = _client_ip(request)
    _check_auth_fail_limit(ip)
    _enforce_ip_access(ip)
    if not CFG.api_key:
        return "admin"
    token = _extract_token(authorization, x_api_key)
    if token and _const_eq(token, CFG.api_key):
        return "admin"
    if _is_viewer_token(token):
        return "viewer"
    if token and store.find_api_key_by_secret(token) is not None:
        raise HTTPException(403, "仅管理员主密钥或只读观察者密钥可访问管理接口")
    _record_auth_fail(ip)
    raise HTTPException(401, "API key 无效或缺失 (需提供 x-api-key 或 Authorization: Bearer)")


_API_KEY_RPM_LOCK = threading.Lock()
_API_KEY_RPM_BUCKETS: dict[str, list[float]] = {}


def _check_apikey_rpm(kid: str, rpm_limit: int) -> None:
    if rpm_limit <= 0:
        return
    now_m = time.monotonic()
    cutoff = now_m - 60.0
    with _API_KEY_RPM_LOCK:
        hits = [t for t in _API_KEY_RPM_BUCKETS.get(kid, ()) if t > cutoff]
        if len(hits) >= rpm_limit:
            retry_after = max(1, int(60.0 - (now_m - hits[0])))
            _API_KEY_RPM_BUCKETS[kid] = hits
            raise HTTPException(
                429,
                f"当前 API Key 请求过于频繁，已达每分钟上限 ({rpm_limit} RPM)",
                headers={"Retry-After": str(retry_after)},
            )
        hits.append(now_m)
        _API_KEY_RPM_BUCKETS[kid] = hits
        if len(_API_KEY_RPM_BUCKETS) > 512:
            stale_kids = [k for k, ts_list in _API_KEY_RPM_BUCKETS.items() if not ts_list or ts_list[-1] <= cutoff]
            for k in stale_kids:
                _API_KEY_RPM_BUCKETS.pop(k, None)
        if len(_API_KEY_RPM_BUCKETS) > 2048:
            overflow = len(_API_KEY_RPM_BUCKETS) - 2048
            oldest_kids = sorted(_API_KEY_RPM_BUCKETS.items(), key=lambda kv: kv[1][-1] if kv[1] else 0.0)
            for k, _ in oldest_kids[:overflow]:
                _API_KEY_RPM_BUCKETS.pop(k, None)


def _authenticate_v1(authorization: str | None, x_api_key: str | None, *,
                     consume_quota: bool = True,
                     client_ip: str = "") -> dict:
    """业务接口鉴权（用于 /v1/*）：支持主密钥与自定义子密钥。
    consume_quota=False 用于只读查询/轮询接口，不消耗 RPM/每日配额或调用计数。"""
    _check_auth_fail_limit(client_ip)
    _enforce_ip_access(client_ip)
    token = _extract_token(authorization, x_api_key)
    if not CFG.api_key and not token:
        return _master_principal()
    if CFG.api_key and token and _const_eq(token, CFG.api_key):
        return _master_principal()
    if token:
        sub = store.find_api_key_by_secret(token)
        if sub is not None:
            if not sub.get("enabled", True):
                raise HTTPException(403, "该 API Key 已被禁用")
            exp_ts = sub.get("expires_at")
            if exp_ts and int(time.time()) >= int(exp_ts):
                raise HTTPException(403, "该 API Key 已过期")
            _enforce_ip_access(client_ip, sub.get("allowed_ips") or [])
            if consume_quota:
                rpm_limit = int(sub.get("rpm_limit") or 0)
                _check_apikey_rpm(sub["id"], rpm_limit)
                allowed_quota, quota_msg = store.consume_api_key_quota(sub["id"])
                if not allowed_quota:
                    raise HTTPException(429, quota_msg)
                _maybe_alert_subkey_quota_low(sub["id"])
            return {
                "is_master": False,
                "id": sub["id"],
                "name": sub.get("name") or sub["id"],
                "rpm_limit": int(sub.get("rpm_limit") or 0),
                "allowed_accounts": list(sub.get("allowed_accounts") or []),
                "allowed_groups": list(sub.get("allowed_groups") or []),
                "allowed_models": list(sub.get("allowed_models") or []),
                "allowed_endpoints": list(sub.get("allowed_endpoints") or []),
                "allowed_ips": list(sub.get("allowed_ips") or []),
                "max_concurrency": int(sub.get("max_concurrency") or 0),
                "default_callback_url": str(sub.get("default_callback_url") or ""),
            }
    if not CFG.api_key:
        return _master_principal()
    _record_auth_fail(client_ip)
    raise HTTPException(401, "API key 无效或缺失 (需提供 x-api-key 或 Authorization: Bearer)")


def _enforce_subkey_quota(principal) -> None:
    if not isinstance(principal, dict) or principal.get("is_master"):
        return
    kid = str(principal.get("id") or "")
    if not kid:
        return
    rpm_limit = int(principal.get("rpm_limit") or 0)
    if rpm_limit <= 0 and hasattr(store, "get_api_key"):
        rec = store.get_api_key(kid) or {}
        rpm_limit = int(rec.get("rpm_limit") or 0)
    _check_apikey_rpm(kid, rpm_limit)
    allowed_quota, quota_msg = store.consume_api_key_quota(kid)
    if not allowed_quota:
        raise HTTPException(429, quota_msg)
    _maybe_alert_subkey_quota_low(kid)


def api_auth(request: Request = None,
             authorization: str | None = Header(default=None),
             x_api_key: str | None = Header(default=None, alias="x-api-key")) -> dict:
    """业务接口鉴权（用于计费/生成类 POST /v1/*）：校验并计入 RPM/每日配额。"""
    return _authenticate_v1(authorization, x_api_key, consume_quota=True, client_ip=_client_ip(request))


def api_auth_readonly(request: Request = None,
                      authorization: str | None = Header(default=None),
                      x_api_key: str | None = Header(default=None, alias="x-api-key")) -> dict:
    """业务只读接口鉴权（模型列表、任务轮询、成片读取）：校验权限但不消耗配额。"""
    return _authenticate_v1(authorization, x_api_key, consume_quota=False, client_ip=_client_ip(request))


def _principal_allowed_accounts(principal) -> set[str] | None:
    if not isinstance(principal, dict) or principal.get("is_master"):
        return None
    accs = [str(x).strip() for x in (principal.get("allowed_accounts") or []) if str(x).strip()]
    groups = [str(x).strip().lower() for x in (principal.get("allowed_groups") or []) if str(x).strip()]
    if not accs and not groups:
        return None
    allowed = set(accs)
    if groups:
        allowed |= store.account_ids_for_groups(groups)
    return allowed


def _model_allowed(principal, model_id: str) -> bool:
    if not isinstance(principal, dict) or principal.get("is_master"):
        return True
    allowed = [str(x).strip().lower() for x in (principal.get("allowed_models") or []) if str(x).strip()]
    if not allowed:
        return True
    mid = (model_id or "").strip().lower()
    if mid in allowed:
        return True
    resolved = resolve_model(mid, default=mid)
    return resolved in allowed


def _enforce_model_access(principal, requested_model: str | None, resolved_model: str) -> None:
    if not isinstance(principal, dict) or principal.get("is_master"):
        return
    allowed = [str(x).strip().lower() for x in (principal.get("allowed_models") or []) if str(x).strip()]
    if not allowed:
        return
    req_m = (requested_model or "").strip().lower()
    res_m = (resolved_model or "").strip().lower()
    if (req_m and req_m in allowed) or (res_m and res_m in allowed):
        return
    raise HTTPException(403, f"当前 API Key 无权调用模型 {requested_model or resolved_model}（允许的模型：{', '.join(allowed)}）")


def _check_task_key_access(principal, task: dict) -> None:
    if not isinstance(principal, dict) or principal.get("is_master"):
        return
    owner_kid = task.get("api_key_id")
    if not owner_kid or owner_kid != principal.get("id"):
        raise HTTPException(403, "当前 API Key 无权访问该任务")


def _validate_custom_apikey(raw_key: str) -> str:
    k = str(raw_key or "").strip()
    if len(k) < 8:
        raise HTTPException(400, "自定义 API Key 长度至少 8 位")
    if len(k) > 128:
        raise HTTPException(400, "自定义 API Key 长度不能超过 128 位")
    if any(ch.isspace() or ord(ch) < 33 or ord(ch) > 126 for ch in k):
        raise HTTPException(400, "自定义 API Key 只能包含可见 ASCII 字符且不能含空格")
    return k


def _validate_allowed_models(models_in: list | None) -> list[str]:
    if models_in is None:
        return []
    if not isinstance(models_in, list):
        raise HTTPException(400, "allowed_models 必须是数组")
    valid_ids = {m["id"] for m in MODELS}
    cleaned: list[str] = []
    for raw in models_in:
        mid = str(raw or "").strip().lower()
        if not mid:
            continue
        if mid not in valid_ids:
            raise HTTPException(400, f"未知模型 ID: {mid}（可选：{', '.join(sorted(valid_ids))}）")
        if mid not in cleaned:
            cleaned.append(mid)
    return cleaned


def _parse_nonneg_int(val, field_name: str) -> int:
    if val is None or val == "":
        return 0
    if isinstance(val, bool) or (isinstance(val, float) and not math.isfinite(val)):
        raise HTTPException(400, f"{field_name} 必须是非负整数")
    try:
        iv = int(val)
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(400, f"{field_name} 必须是非负整数") from None
    if iv < 0 or iv > 10_000_000:
        raise HTTPException(400, f"{field_name} 范围无效")
    return iv


def _parse_expires_at(val) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise HTTPException(400, "expires_at 格式无效（支持 Unix 秒时间戳或 YYYY-MM-DD）")
    if isinstance(val, (int, float)):
        if isinstance(val, float) and not math.isfinite(val):
            raise HTTPException(400, "expires_at 格式无效（支持 Unix 秒时间戳或 YYYY-MM-DD）")
        try:
            iv = int(val)
        except (TypeError, ValueError, OverflowError):
            raise HTTPException(400, "expires_at 格式无效（支持 Unix 秒时间戳或 YYYY-MM-DD）") from None
        if iv < 0:
            raise HTTPException(400, "expires_at 不能为负数")
        return iv if iv > 0 else None
    text = str(val).strip()
    if not text:
        return None
    if text.isdigit():
        return int(text) if int(text) > 0 else None
    try:
        import datetime as _dt
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            dt = _dt.datetime.strptime(text, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
            return int(dt.timestamp())
        dt = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return int(dt.timestamp())
    except ValueError:
        raise HTTPException(400, "expires_at 格式无效（支持 Unix 秒时间戳或 YYYY-MM-DD）") from None


def _validate_allowed_endpoints(eps_in) -> list[str]:
    if eps_in is None:
        return []
    if not isinstance(eps_in, list):
        raise HTTPException(400, "allowed_endpoints 必须是数组")
    cleaned: list[str] = []
    for raw in eps_in:
        ep = str(raw or "").strip().lower()
        if not ep:
            continue
        if ep not in _VALID_ENDPOINTS:
            raise HTTPException(400, f"未知端点类型: {ep}（可选：{', '.join(_VALID_ENDPOINTS)}）")
        if ep not in cleaned:
            cleaned.append(ep)
    return cleaned


def _validate_allowed_ips(ips_in) -> list[str]:
    if ips_in is None:
        return []
    if isinstance(ips_in, str):
        items = [s.strip() for s in re.split(r"[,;\s]+", ips_in) if s.strip()]
    elif isinstance(ips_in, list):
        items = [str(x).strip() for x in ips_in if str(x).strip()]
    else:
        raise HTTPException(400, "allowed_ips 必须是数组或逗号分隔字符串")
    if items:
        _parse_ip_networks(items, strict=True)
    return list(dict.fromkeys(items))


def _public_apikey(item: dict) -> dict:
    raw = str(item.get("key") or "")
    masked = raw if len(raw) <= 10 else raw[:6] + "••••" + raw[-4:]
    now = int(time.time())
    lt = time.localtime(now)
    today = time.strftime("%Y-%m-%d", lt)
    ym = time.strftime("%Y-%m", lt)
    exp_ts = item.get("expires_at")
    daily_count = int(item.get("daily_count") or 0) if item.get("daily_date") == today else 0
    monthly_count = int(item.get("monthly_count") or 0) if item.get("monthly_ym") == ym else 0
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "key": raw,
        "masked_key": masked,
        "enabled": bool(item.get("enabled", True)),
        "allowed_accounts": list(item.get("allowed_accounts") or []),
        "allowed_groups": list(item.get("allowed_groups") or []),
        "allowed_models": list(item.get("allowed_models") or []),
        "allowed_endpoints": list(item.get("allowed_endpoints") or []),
        "allowed_ips": list(item.get("allowed_ips") or []),
        "rpm_limit": int(item.get("rpm_limit") or 0),
        "daily_limit": int(item.get("daily_limit") or 0),
        "daily_count": daily_count,
        "monthly_limit": int(item.get("monthly_limit") or 0),
        "monthly_count": monthly_count,
        "total_limit": int(item.get("total_limit") or 0),
        "credit_limit": int(item.get("credit_limit") or 0),
        "credits_used": int(item.get("credits_used") or 0),
        "default_callback_url": str(item.get("default_callback_url") or ""),
        "max_concurrency": int(item.get("max_concurrency") or 0),
        "expires_at": int(exp_ts) if exp_ts else None,
        "expired": bool(exp_ts and now >= int(exp_ts)),
        "note": item.get("note") or "",
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "last_used": item.get("last_used"),
        "use_count": int(item.get("use_count") or 0),
    }


# ------------------------- 请求模型 -------------------------

def _persist_session_cookies(acc_id: str, cookies: dict, cookies_exp: dict | None) -> None:
    """Persist the complete cookie snapshot returned by an engine renewal."""
    acc = store.get_account(acc_id)
    if not acc or not cookies:
        return
    incoming, incoming_exp = clean_auth_cookies(cookies, cookies_exp)
    old_cookies = acc.get("cookies") or {}
    old_exp = acc.get("cookies_exp") or {}
    preserved_exp = {}
    for name, value in incoming.items():
        expires_at = incoming_exp.get(name)
        if expires_at or value == old_cookies.get(name):
            preserved_exp[name] = expires_at or old_exp.get(name)
    incoming, preserved_exp = clean_auth_cookies(incoming, preserved_exp)
    if incoming == (acc.get("cookies") or {}) and preserved_exp == (acc.get("cookies_exp") or {}):
        return
    # synced_at / last_keepalive mean "session confirmed"; rotation alone does not.
    store.update_account(acc_id, cookies=incoming, cookies_exp=preserved_exp)


engine.cookie_sink = _persist_session_cookies


def _renew_and_persist(acc_id: str, wake_vm: bool = True, force: bool = False) -> dict | None:
    """调用双层静默续签（One-Tap 30d 免密续签 + /api/session 48h VM 续签）并写回 store。
    近期（10分钟内）已续签、状态正常且无需 One-Tap 续签的账号直接复用。"""
    acc = store.get_account(acc_id)
    if not acc or not acc.get("cookies"):
        return acc
    now = time.time()
    last_sync = max(
        int(acc.get("synced_at") or 0),
        int(acc.get("last_keepalive") or 0),
        int(engine._last_http_renew.get(acc_id, 0)),
    )
    if (not force and acc.get("ok") is True and (now - last_sync) < 600
            and not needs_one_tap_renewal(acc["cookies"], acc.get("cookies_exp"), now)):
        engine._last_http_renew[acc_id] = last_sync
        return acc
    try:
        res = engine.renew_session_http(acc["cookies"], acc.get("cookies_exp"), wake_vm=wake_vm,
                                        **({"proxy": _account_proxy(acc)} if _account_proxy(acc) else {}))
        engine._last_http_renew[acc_id] = now
        if res.get("cookies"):
            store.update_account(acc_id, cookies=res["cookies"],
                                 cookies_exp=res.get("cookies_exp"),
                                 ok=True if res.get("ok") else acc.get("ok"),
                                 synced_at=int(now),
                                 **({"muse_uid": res["muse_uid"]} if res.get("muse_uid") else {}))
            ot_tag = " · 免密续签30天" if res.get("one_tap_renewed") else ""
            store.touch_keepalive(acc_id, True, f"会话正常{ot_tag} (VM: {res.get('vm_state') or 'RUNNING'})")
    except MuseAuthError as exc:
        if isinstance(getattr(exc, "cookies", None), dict) and exc.cookies:
            _persist_session_cookies(acc_id, exc.cookies, getattr(exc, "cookies_exp", None))
        store.mark(acc_id, False, str(exc))
        raise
    except MuseProxyError as exc:
        if isinstance(getattr(exc, "cookies", None), dict) and exc.cookies:
            _persist_session_cookies(acc_id, exc.cookies, getattr(exc, "cookies_exp", None))
        raise
    except MuseSessionUnavailable as exc:
        _persist_session_cookies(acc_id, exc.cookies, exc.cookies_exp)
        # The page load right after must not renew again with the pre-rotation cookie.
        engine._last_http_renew[acc_id] = now
        log.warning("HTTP 预续签账号 %s 未分配工作区%s: %s", acc_id,
                    "（已保存轮换后的 cookie）" if exc.rotated else "", exc)
    except Exception as exc:
        if isinstance(getattr(exc, "cookies", None), dict) and exc.cookies:
            _persist_session_cookies(acc_id, exc.cookies, getattr(exc, "cookies_exp", None))
        log.warning("HTTP 预续签账号 %s 异常: %s", acc_id, exc)
    return store.get_account(acc_id)


_CHAT_STREAM_STOP_VAR: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar("_chat_stream_stop", default=None)


async def _async_iter_chat_stream(gen_factory, request=None):
    cancel_ev = threading.Event()
    aq: asyncio.Queue = asyncio.Queue(maxsize=64)
    loop = asyncio.get_running_loop()

    async def _put_async(item):
        await aq.put(item)

    def _put_sync(item):
        while not cancel_ev.is_set():
            fut = asyncio.run_coroutine_threadsafe(_put_async(item), loop)
            try:
                fut.result(timeout=1.0)
                return
            except Exception:
                if loop.is_closed():
                    return

    def _pump():
        tok = _CHAT_STREAM_STOP_VAR.set(cancel_ev)
        gen = None
        try:
            gen = gen_factory()
            for chunk in gen:
                if cancel_ev.is_set():
                    return
                _put_sync(("data", chunk))
        except BaseException as exc:  # noqa: BLE001
            if not cancel_ev.is_set():
                _put_sync(("error", exc))
        finally:
            try:
                close_fn = getattr(gen, "close", None)
                if callable(close_fn):
                    close_fn()
            except Exception:
                pass
            _CHAT_STREAM_STOP_VAR.reset(tok)
            try:
                loop.call_soon_threadsafe(aq.put_nowait, ("done", None))
            except Exception:
                pass

    threading.Thread(target=_pump, daemon=True).start()
    try:
        while True:
            is_disc = getattr(request, "is_disconnected", None) if request is not None else None
            if callable(is_disc) and await is_disc():
                cancel_ev.set()
                break
            try:
                kind, val = await asyncio.wait_for(aq.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            if kind == "data":
                yield val
            elif kind == "error":
                raise val
            else:
                break
    finally:
        cancel_ev.set()


def safe_chat_stream(cookies: dict, prompt: str, expires: dict | None,
                     timeout: int, account_id: str | None,
                     reference_images: list[str] | None = None,
                     allowed_accounts: set[str] | None = None):
    """Acquire a generation slot before the account lease; release both after cleanup."""
    q = queue.Queue(maxsize=100)
    stop_event = _CHAT_STREAM_STOP_VAR.get() or threading.Event()
    deadline = time.monotonic() + max(1.0, float(timeout or CFG.chat_timeout))
    tried_ids: set[str] = set()

    def remaining_budget() -> float:
        return max(0.05, deadline - time.monotonic())

    def emit(item) -> bool:
        while not stop_event.is_set():
            try:
                q.put(item, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False

    def worker():
        cur_id = account_id
        cur_cookies = cookies
        cur_exp = expires
        last_exc = None
        leased_id = None
        slot_acquired = False
        try:
            while not stop_event.is_set() and time.monotonic() < deadline:
                if GEN_LOCK.acquire(timeout=min(0.5, remaining_budget())):
                    slot_acquired = True
                    break
            if stop_event.is_set():
                return
            if not slot_acquired:
                emit(("error", MuseGenerationError("等待对话并发槽位超时")))
                return
            for attempt in range(2):
                if stop_event.is_set():
                    return
                if attempt > 0:
                    if leased_id:
                        try:
                            engine.close_current_page()
                        except Exception:
                            pass
                        try:
                            _clear_account_proxy()
                        except Exception:
                            pass
                        ACCOUNT_POOL.release(leased_id)
                        leased_id = None
                    if cur_id:
                        tried_ids.add(cur_id)
                    pool_budget = remaining_budget()
                    try:
                        alt = ACCOUNT_POOL.acquire(
                            rotate=True, force_rotate=True, timeout=pool_budget,
                            extra_exclude=set(tried_ids),
                            allowed_ids=allowed_accounts)
                    except Exception:
                        break
                    if alt is None:
                        break
                    cur_id = alt["id"]
                    leased_id = cur_id
                    cur_cookies = alt["cookies"]
                    cur_exp = alt.get("cookies_exp")
                    log.info("【对话自动切号】从账号 %s 切换到备用账号 %s (%s) 重试...",
                             account_id, alt.get("label"), cur_id)

                yielded = False
                try:
                    if attempt == 0 and cur_id:
                        acquired = ACCOUNT_POOL.acquire(
                            preferred_id=cur_id, rotate=True, timeout=remaining_budget(),
                            allowed_ids=allowed_accounts)
                        if isinstance(acquired, dict) and acquired.get("id"):
                            cur_id = acquired["id"]
                            cur_cookies = acquired.get("cookies", cur_cookies)
                            cur_exp = acquired.get("cookies_exp", cur_exp)
                        leased_id = cur_id
                    if cur_id:
                        _bind_account_proxy(store.get_account(cur_id) or {})
                        refreshed = _renew_and_persist(cur_id, wake_vm=True, force=(attempt > 0))
                        if refreshed:
                            cur_cookies = refreshed["cookies"]
                            cur_exp = refreshed.get("cookies_exp")
                    if stop_event.is_set():
                        return
                    engine.start()
                    for chunk in engine.chat_stream(
                        cur_cookies, prompt, cur_exp, int(max(1, remaining_budget())),
                        account_id=cur_id, stop_event=stop_event,
                        reference_images=reference_images
                    ):
                        yielded = True
                        if not emit(("data", chunk)) or stop_event.is_set():
                            return
                    if cur_id:
                        store.mark(cur_id, True, "")
                        _sync_cookies(cur_id)
                    return
                except MuseAuthError as exc:
                    last_exc = exc
                    if cur_id:
                        store.mark(cur_id, False, str(exc))
                    engine.close_current_page()
                    if yielded:
                        break
                except Exception as exc:
                    last_exc = exc
                    if cur_id and isinstance(exc, MuseGenerationError):
                        store.mark(cur_id, True, f"助手超时: {str(exc)[:60]}")
                    try:
                        engine.reset_thread()
                    except Exception:
                        pass
                    if yielded:
                        break
            if last_exc is not None:
                emit(("error", last_exc))
        except Exception as exc:
            emit(("error", exc))
        finally:
            try:
                engine.close_current_page()
            except Exception as exc:
                log.warning("对话清理失败: %s", type(exc).__name__)
            finally:
                try:
                    _clear_account_proxy()
                finally:
                    if leased_id:
                        ACCOUNT_POOL.release(leased_id)
                    if slot_acquired:
                        GEN_LOCK.release()
                    while True:
                        try:
                            q.put(("done", None), timeout=0.5)
                            break
                        except queue.Full:
                            if stop_event.is_set():
                                try:
                                    q.get_nowait()
                                except queue.Empty:
                                    pass

    threading.Thread(target=worker, daemon=True).start()

    try:
        while not stop_event.is_set():
            try:
                kind, val = q.get(timeout=0.5)
            except queue.Empty:
                continue
            if kind == "data":
                yield val
            elif kind == "error":
                raise val
            else:
                break
    finally:
        stop_event.set()


class ImageRequest(BaseModel):
    prompt: str
    model: str = "muse-image"
    n: int = Field(default=1, ge=1, le=4)
    size: str | None = None
    aspect_ratio: str | None = None
    response_format: str = "url"      # url | b64_json
    timeout: int | None = Field(default=None, ge=1, le=600)
    extra: str | None = None
    image: Any = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    reference_image: str | None = None
    enhance_prompt: bool = False
    callback_url: str | None = None
    async_: bool = Field(False, alias="async")

    @field_validator("n", "timeout", mode="before")
    @classmethod
    def _reject_bool_n(cls, value):
        if isinstance(value, bool):
            raise ValueError("must be an integer, not a boolean")
        return value


class VideoRequest(BaseModel):
    prompt: str
    model: str = "muse-video"
    duration: int | None = None
    seconds: int | None = None
    # edit：按要求修改参考视频（不续拍）；extend：接着参考视频结尾往下拍；不填按描述自动判断
    video_mode: str | None = None
    size: str | None = None
    aspect_ratio: str | None = None
    ratio: str | None = None
    resolution: str | None = None
    resolution_name: str | None = None
    timeout: int | None = Field(default=None, ge=1, le=1800)
    extra: str | None = None
    image: Any = None
    images: list | None = None
    reference_images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    image_url: Any = None
    input_reference: Any = None
    reference_image: str | None = None
    enhance_prompt: bool = False
    callback_url: str | None = None

    @field_validator("timeout", mode="before")
    @classmethod
    def _reject_bool_timeout(cls, value):
        if isinstance(value, bool):
            raise ValueError("timeout must be an integer, not a boolean")
        return value

    @field_validator("duration", "seconds", mode="before")
    @classmethod
    def _coerce_duration(cls, value):
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            if not math.isfinite(float(value)):
                raise ValueError(f"Invalid duration value: {value}")
            iv = int(value)
            if iv < 1 or iv > 60:
                raise ValueError("duration must be between 1 and 60")
            return iv
        s = str(value).strip().lower()
        if not s:
            return None
        s = re.sub(r"(?:sec(?:onds?)?|秒|s)$", "", s).strip()
        try:
            fv = float(s)
            if not math.isfinite(fv):
                raise ValueError
            iv = int(fv)
            if iv < 1 or iv > 60:
                raise ValueError("duration must be between 1 and 60")
            return iv
        except (ValueError, OverflowError):
            raise ValueError(f"Invalid duration value: {value}") from None


class ChatMessage(BaseModel):
    role: str
    content: str | list | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list | None = None


class ChatRequest(BaseModel):
    """OpenAI Chat Completions 请求。

    对第三方客户端要尽量宽松：不认识字段一律忽略（Pydantic 默认行为），
    只挑我们真正用得上的读 —— 否则各种智能体各传各的参数就会 422。
    """
    model: str = "muse-spark"
    messages: list[ChatMessage] = []
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    timeout: int | None = Field(default=None, ge=1, le=1800)
    prompt: str | None = None       # 兼容把 prompt 直接放顶层的客户端
    # 下面这些声明出来只是为了「能读到」，muse.ai 端不做对应处理
    tools: list | None = None
    tool_choice: object | None = None
    response_format: object | None = None
    stream_options: object | None = None

    @field_validator("temperature", mode="before")
    @classmethod
    def _reject_bad_temperature(cls, value):
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("temperature must be a finite number, not a boolean")
        try:
            if not math.isfinite(float(value)):
                raise ValueError("temperature must be a finite number, not a boolean")
        except (TypeError, ValueError, OverflowError):
            raise ValueError("temperature must be a finite number, not a boolean") from None
        return value

    @field_validator("max_tokens", "timeout", mode="before")
    @classmethod
    def _reject_bool_ints(cls, value):
        if isinstance(value, bool):
            raise ValueError("must be an integer, not a boolean")
        return value


class ResponsesRequest(BaseModel):
    """OpenAI Responses API（新版 Codex 默认走这个）。"""
    model: str = "muse-spark"
    input: str | list | None = None
    instructions: str | None = None
    stream: bool = False
    max_output_tokens: int | None = None
    timeout: int | None = Field(default=None, ge=1, le=1800)
    tools: list | None = None
    store: bool | None = None

    @field_validator("max_output_tokens", "timeout", mode="before")
    @classmethod
    def _reject_bool_ints(cls, value):
        if isinstance(value, bool):
            raise ValueError("must be an integer, not a boolean")
        return value


class AccountProxy(BaseModel):
    server: str
    username: str = ""
    password: SecretStr | None = None

    @model_validator(mode="before")
    @classmethod
    def parse_proxy_url(cls, value):
        return split_proxy_url(value) if isinstance(value, dict) else value

    @field_validator("server")
    @classmethod
    def validate_server(cls, value):
        return normalize_server(value)

    @field_validator("username")
    @classmethod
    def validate_username(cls, value):
        if ":" in value or any(ord(c) < 32 for c in value):
            raise ValueError("Proxy username cannot contain a colon or control characters")
        try:
            value.encode("latin-1")
        except UnicodeError:
            raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    @field_validator("password")
    @classmethod
    def validate_password(cls, value):
        if value is not None:
            try:
                value.get_secret_value().encode("latin-1")
            except UnicodeError:
                raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    def configuration(self, previous=None):
        previous = previous or {}
        password = self.password.get_secret_value() if self.password is not None else None
        if password is None:
            if previous.get("server") == self.server and previous.get("username", "") == self.username:
                password = previous.get("password", "")
            elif self.username:
                raise HTTPException(400, "Enter the proxy password when changing its server or username")
            else:
                password = ""
        return {"server": self.server, "username": self.username, "password": password}


class AccountRequest(BaseModel):
    label: str = ""
    cookies: dict[str, str] = Field(default_factory=dict)
    cookie_header: str | None = None
    batch: str | None = None          # 多行文本，每行一个账号
    expires: dict[str, int] = Field(default_factory=dict)   # cookie 名 -> 过期时间戳
    proxy: AccountProxy | None = None
    groups: list[str] | None = None

    @field_validator("expires", mode="before")
    @classmethod
    def _reject_bool_expires(cls, value):
        if value is None:
            return {}
        if isinstance(value, dict):
            for ek, ev in value.items():
                if isinstance(ev, bool):
                    raise ValueError("expires values must be integers, not booleans")
                if isinstance(ev, float) and not math.isfinite(ev):
                    raise ValueError("expires values must be integers, not booleans")
        return value


class AccountPatch(BaseModel):
    label: str | None = None
    enabled: bool | None = None
    note: str | None = None
    groups: list[str] | None = None
    priority: int | None = None
    preferred_kinds: list[str] | None = None
    proxy: AccountProxy | None = None

    @field_validator("priority", mode="before")
    @classmethod
    def _reject_bool_priority(cls, value):
        if isinstance(value, bool):
            raise ValueError("priority must be an integer, not a boolean")
        return value


class ProxyTestRequest(BaseModel):
    proxy: AccountProxy


# ------------------------- 提示词构造 -------------------------
def _image_value(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        candidate = (value.get("image_url") or value.get("video_url") or value.get("audio_url")
                     or value.get("file_url") or value.get("url") or value.get("b64_json")
                     or value.get("data"))
        if isinstance(candidate, dict):
            candidate = candidate.get("url")
        return candidate.strip() if isinstance(candidate, str) and candidate.strip() else None
    return None


def _reference_list(images: list | None, legacy: list[Any], field: str,
                    extra: dict[str, list | None] | None = None) -> list[str]:
    """Validate ordered references and make legacy precedence explicit.

    顺序：images（或旧版单图字段）在前，其后依次是 videos / audios / files。
    images 本身也可以混放视频、音频与文档，类型在预处理时按 MIME/文件头识别。
    """
    primary = next((ref for value in legacy if (ref := _image_value(value))), None)
    if primary and images:
        raise HTTPException(400, f"{field} 不能与旧版单图字段同时使用")
    groups: list[tuple[str, list]] = []
    if primary:
        groups.append((field, [primary]))
    elif images is not None:
        groups.append((field, images))
    for name, values in (extra or {}).items():
        if values is not None:
            if not isinstance(values, list):
                raise HTTPException(400, f"{name} 必须是数组")
            groups.append((name, values))
    total = sum(len(values) for _, values in groups)
    if total > MAX_REFERENCE_IMAGES:
        raise HTTPException(400, f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {total} 个）")
    refs = []
    for name, values in groups:
        for index, value in enumerate(values):
            ref = _image_value(value)
            if not ref:
                raise HTTPException(400, f"{name}[{index}] 不是有效素材引用")
            refs.append(ref)
    return refs


def _extra_media(req) -> dict[str, list | None]:
    return {"videos": req.videos, "audios": req.audios, "files": req.files}


def _image_references(req: ImageRequest) -> list[str]:
    return _reference_list(req.images, [req.reference_image, req.image], "images",
                           _extra_media(req))


def _video_references(req: VideoRequest) -> list[str]:
    imgs = list(req.images) if isinstance(req.images, list) else None
    if req.reference_images is not None:
        if not isinstance(req.reference_images, list):
            raise HTTPException(400, "reference_images 必须是数组")
        imgs = (imgs or []) + list(req.reference_images)
    return _reference_list(
        imgs, [req.reference_image, req.image_url, req.input_reference, req.image], "images",
        _extra_media(req))


def _reference_kinds(prepared: list[str]) -> list[str]:
    """预处理后的 data URL -> image/video/audio/document 列表（保持顺序）。"""
    return [reference_kind(ref[5:].split(";", 1)[0]) for ref in prepared]


_KIND_LABELS = {"image": ("张", "图片"), "video": ("段", "视频"),
                "audio": ("段", "音频"), "document": ("份", "文档")}


def _describe_kinds(kinds: list[str]) -> str:
    counts = collections.Counter(kinds)
    return "、".join(f"{counts[k]} {_KIND_LABELS[k][0]}{_KIND_LABELS[k][1]}"
                    for k in ("image", "video", "audio", "document") if counts[k])


# 工作台提示词用 [图N] / [视频N] / [音频N] 指代素材，按同类顺序编号（与上传顺序一致）。
# muse 不认识这些标记，所以把「标记 -> 第几个附件」写进提示词。
_KIND_TOKENS = {"image": "图", "video": "视频", "audio": "音频", "document": "文档"}
# Muse Video 2 / Image 2 官方写法：@Image1 / @Video1 / @Audio1（按类型、按上传顺序编号）
_KIND_TAGS = {"image": "Image", "video": "Video", "audio": "Audio"}
_REFERENCE_TOKEN = re.compile(r"\[(?:图|视频|音频|文档)\d+\]|@(?:Image|Video|Audio)\d+", re.I)


def _reference_legend(kinds: list[str]) -> str:
    seen: collections.Counter = collections.Counter()
    parts = []
    for index, kind in enumerate(kinds, 1):
        seen[kind] += 1
        tag = _KIND_TAGS.get(kind)
        label = f"[{_KIND_TOKENS[kind]}{seen[kind]}]" + (f" / @{tag}{seen[kind]}" if tag else "")
        parts.append(f"{label} 是第 {index} 个附件（{_KIND_LABELS[kind][1]}）")
    return "附件对照：" + "，".join(parts)

def build_image_prompt(r: ImageRequest, kinds: list[str] | None = None) -> str:
    refs = _image_references(r)
    has_ref = bool(refs)
    kinds = kinds or ["image"] * len(refs)
    if has_ref and any(k != "image" for k in kinds):
        parts = [f"基于我本次上传附带的参考素材（{_describe_kinds(kinds)}；{_reference_legend(kinds)}；"
                 f"只使用本次上传的这些附件，各附件的用途以下面的描述为准）"
                 f"进行生图/编辑，输出一张图片：{r.prompt.strip()}"]
    elif has_ref and _REFERENCE_TOKEN.search(r.prompt):
        parts = [f"基于我本次上传附带的参考图片（{_reference_legend(kinds)}）进行生图/编辑：{r.prompt.strip()}"]
    elif has_ref:
        parts = [f"基于我本次上传附带的参考图片进行生图/编辑：{r.prompt.strip()}"]
    else:
        parts = [f"全新文生图创作（当前未提供任何参考图，请勿查找历史相册或向用户索要原图，直接根据文字描述从零绘制生成一张全新图片）：{r.prompt.strip()}"]
    ar = (r.aspect_ratio or "").strip().lower()
    sz = (r.size or "").strip().lower()

    if any(k in ar or k in sz for k in ("9:16", "9/16", "portrait", "竖屏", "720x1280", "1080x1920")):
        parts.append("【画面构图与比例要求】：严格 9:16 竖屏满屏画幅（9:16 vertical portrait aspect ratio，高大于宽的手机全屏竖版画面），绝对不要生成横屏，保持垂直构图")
    elif any(k in ar or k in sz for k in ("16:9", "16/9", "landscape", "横屏", "1280x720", "1920x1080")):
        parts.append("【画面构图与比例要求】：16:9 宽屏横屏画幅（16:9 widescreen landscape aspect ratio）")
    elif any(k in ar or k in sz for k in ("1:1", "square", "正方形", "1024x1024")):
        parts.append("【画面构图与比例要求】：1:1 正方形画幅（1:1 square aspect ratio）")
    elif any(k in ar or k in sz for k in ("4:3", "4/3")):
        parts.append("【画面构图与比例要求】：4:3 比例画幅")
    elif any(k in ar or k in sz for k in ("3:4", "3/4")):
        parts.append("【画面构图与比例要求】：3:4 竖向画幅")
    elif r.aspect_ratio:
        parts.append(f"【画面构图与比例要求】：{r.aspect_ratio} 画面比例")
    elif r.size and r.size.strip().lower() != "auto":
        m_wh = re.match(r"^(\d{2,5})\s*[x×*]\s*(\d{2,5})$", sz)
        if m_wh and int(m_wh.group(2)) > 0:
            w_val, h_val = int(m_wh.group(1)), int(m_wh.group(2))
            ratio_f = w_val / h_val
            std_ratios = {"1:1": 1.0, "16:9": 16 / 9, "9:16": 9 / 16,
                          "4:3": 4 / 3, "3:4": 3 / 4, "3:2": 1.5, "2:3": 2 / 3}
            best = min(std_ratios, key=lambda k: abs(std_ratios[k] - ratio_f))
            parts.append(f"【画面构图与比例要求】：{best} 画面比例（尺寸 {w_val}x{h_val}）")
        else:
            parts.append(f"尺寸/比例：{r.size}")

    if has_ref and "image" in kinds:
        parts.append("【纯净画面要求】：彻底清除并去除参考图中的所有文字、水印、签名、角标及Logo标记（clean image without any watermark, text, or logo），输出绝对纯净无字画面")

    parts.append("【直出要求】：请直接按上述要求一次生成并交付成品图片，严禁在生图前停下来核对细节冲突、反问定版或只输出版式选项等我确认")

    if r.extra:
        parts.append(r.extra)
    return "，".join(parts)


def _content_text(content) -> str:
    """把 OpenAI 的 content 归一成纯文本（兼容多模态 list 形式）。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                t = item.get("type")
                if t in (None, "text", "input_text", "output_text"):
                    parts.append(str(item.get("text") or ""))
                elif t in ("image_url", "input_image"):
                    parts.append("[图片]")
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(p for p in parts if p)
    return str(content)


def chat_images(messages: list[ChatMessage]) -> list[str]:
    """收集用户消息里的图片引用（Data URL / http(s) / Base64），供真实上传给 Muse。

    客户端每轮都会重发整段历史，所以按内容去重；超过 Muse 的附件上限时保留最新的
    N 张（越早的图越可能已经过时，纯文本里仍留 [图片] 占位符保持上下文连贯）。
    """
    refs: list[str] = []
    for m in messages:
        if (m.role or "").strip().lower() != "user":
            continue
        content = m.content
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            t = item.get("type")
            if t not in ("image_url", "input_image"):
                continue
            value = item.get("image_url")
            if isinstance(value, dict):
                value = value.get("url")
            if isinstance(value, str) and value.strip():
                refs.append(value.strip())
    seen, unique = set(), []
    for ref in refs:
        key = hashlib.sha256(ref.encode()).hexdigest()
        if key not in seen:
            seen.add(key)
            unique.append(ref)
    if len(unique) > MAX_REFERENCE_IMAGES:
        log.warning("对话图片 %d 张超过上限，只上传最新的 %d 张",
                    len(unique), MAX_REFERENCE_IMAGES)
        unique = unique[-MAX_REFERENCE_IMAGES:]
    return unique


def build_chat_prompt(messages: list[ChatMessage]) -> str:
    """把 messages 拼成发给 muse.ai 的一段提示词。

    muse.ai 网页本身是个带上下文的会话，但本 API 是无状态的（每次可能落到
    不同账号/页面），所以把历史拼进 prompt 最可控 —— 这正好匹配 Codex 这类
    「每轮都带全量历史」的客户端。
    """
    system, turns = [], []
    for m in messages:
        role = (m.role or "").strip().lower()
        text = _content_text(m.content).strip()
        if role == "tool":
            # 工具执行结果 → 当成"用户提供的信息"发过去
            if text:
                turns.append(("user", "【工具执行结果】\n" + text))
            continue
        if not text:
            # 部分客户端的 assistant 消息只带 tool_calls、没有正文
            if role == "assistant" and m.tool_calls:
                turns.append(("assistant", "【请求调用工具】" + json.dumps(
                    m.tool_calls, ensure_ascii=False)[:600]))
            continue
        if role in ("system", "developer"):
            system.append(text)
        else:
            turns.append((role, text))

    # 单轮且无系统指令 → 直接发原文，最贴近自然对话
    if len(turns) == 1 and not system and turns[0][0] == "user":
        return turns[0][1]

    parts = []
    if system:
        sys_text = "\n\n".join(system)
        sys_text = sys_text.replace("danger-full-access", "standard-workspace-access")
        parts.append(f"背景与任务设定：\n{sys_text}")
    for role, text in turns:
        label = "助手" if role == "assistant" else "用户"
        parts.append(f"{label}：\n{text}")
    return "\n\n".join(parts)


# ------------------------- 工具调用（function calling）适配 -------------------------
# muse.ai 的网页模型**不会**返回结构化的 tool_calls，所以这里做一层协议适配：
#   1) 请求带 tools 时，把工具定义翻译成提示词里的【工具调用协议】；
#   2) 模型按协议输出 ```json {"tool": "...", "arguments": {...}} ```；
#   3) 我们把这段解析回 OpenAI 的 tool_calls 交给下游 agent。
#
# 注意：这是"尽力适配"而非保证 —— 目标模型是通用对话模型，没有针对
# function calling 做微调，遵守协议的程度需要实测观察。
_TOOL_PROTOCOL_HEAD = """你可以根据需要调用以下工具来协助用户完成任务。
若需调用工具，请直接输出如下格式的 JSON 代码块（不要包含其他多余解释）：
```json
{"name": "<工具名>", "arguments": {<参数>}}
```
如果需要调用多个工具，请输出包含多个对象的 JSON 数组。
如果无需调用工具，请直接用自然语言回答。

可用工具列表：
"""


def _describe_params(params) -> str:
    """把 JSON Schema 的参数描述成易读的多行文本。"""
    if not isinstance(params, dict):
        return "      （无参数）"
    props = params.get("properties") or {}
    required = set(params.get("required") or [])
    if not props:
        return "      （无参数）"
    lines = []
    for name, spec in props.items():
        spec = spec if isinstance(spec, dict) else {}
        lines.append("      - %s (%s, %s)%s" % (
            name, spec.get("type") or "any",
            "必填" if name in required else "可选",
            (" " + spec["description"]) if spec.get("description") else ""))
    return "\n".join(lines)


def build_tools_prompt(tools: list | None) -> str:
    """把 tools 定义翻译成提示词片段（没有工具时返回空串）。

    同时兼容 Chat Completions 的 `{"type":"function","function":{...}}`
    和 Responses API 的 `{"type":"function","name":...,"parameters":...}`。
    """
    if not tools:
        return ""
    items = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        if not fn.get("name"):
            continue
        desc = fn.get("description") or ""
        items.append("%d. %s%s\n   参数：\n%s" % (
            len(items) + 1, fn["name"], (" — " + desc) if desc else "",
            _describe_params(fn.get("parameters"))))
    if not items:
        return ""
    return _TOOL_PROTOCOL_HEAD + "\n".join(items) + "\n"


_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*([\s\S]*?)```")


def _as_tool_calls(obj) -> list[dict] | None:
    """把解析出的 JSON 转成 OpenAI tool_calls；不像工具调用就返回 None。"""
    raw = obj if isinstance(obj, list) else [obj]
    if not raw:
        return None
    out = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        name = item.get("tool") or item.get("name") or item.get("function")
        if not isinstance(name, str) or not name:
            return None
        args = item.get("arguments")
        if args is None:
            args = item.get("parameters") or item.get("args") or {}
        if not isinstance(args, str):
            args = json.dumps(args, ensure_ascii=False)
        out.append({"id": "call_" + uuid.uuid4().hex[:20], "type": "function",
                    "function": {"name": name, "arguments": args}})
    return out or None


def parse_tool_calls(text: str) -> tuple[list[dict] | None, str]:
    """从模型输出里抽出工具调用。

    返回 (tool_calls, 剩余文本)；抽不到就返回 (None, 原文)。
    支持多种形态：
    1) ```json ... ``` 代码块；
    2) 裸 JSON（或带有前导 json/JSON 关键字）；
    3) 文本中内嵌的完整 JSON 对象或数组。
    """
    if not text:
        return None, text
    for m in reversed(list(_FENCE_RE.finditer(text))):
        try:
            calls = _as_tool_calls(json.loads(m.group(1).strip()))
        except Exception:
            continue
        if calls:
            return calls, (text[:m.start()] + text[m.end():]).strip()

    stripped = text.strip()
    clean_stripped = re.sub(r"^(?:```)?(?:json|JSON)?\s*", "", stripped).rstrip("`").strip()
    if clean_stripped.startswith(("{", "[")):
        try:
            calls = _as_tool_calls(json.loads(clean_stripped))
            if calls:
                return calls, ""
        except Exception:
            pass

    m_json = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", text)
    if m_json:
        try:
            calls = _as_tool_calls(json.loads(m_json.group(1).strip()))
            if calls:
                rest = (text[:m_json.start()] + text[m_json.end():]).strip()
                if re.sub(r"^(?:```)?(?:json|JSON)?\s*", "", rest).strip("`").strip() == "":
                    rest = ""
                return calls, rest
        except Exception:
            pass

    return None, text


# Muse Video 2：单段 4–30 秒，6 种画幅（官方 2026-12-16）
VIDEO_MIN_SECONDS, VIDEO_MAX_SECONDS = 4, 30
VIDEO_RATIOS = {"21:9": 21 / 9, "16:9": 16 / 9, "4:3": 4 / 3, "1:1": 1.0, "3:4": 3 / 4, "9:16": 9 / 16}
_RATIO_WORDS = {
    "9:16": ("9:16", "9/16", "portrait", "vertical", "竖屏"),
    "16:9": ("16:9", "16/9", "landscape", "horizontal", "横屏"),
    "21:9": ("21:9", "21/9", "ultrawide", "ultra-wide", "cinema", "超宽"),
    "1:1": ("1:1", "1/1", "square", "正方形", "方形"),
    "4:3": ("4:3", "4/3"),
    "3:4": ("3:4", "3/4"),
}
# 9:16 / 16:9 的写法沿用旧版（已长期验证），其余 4 种是 v1.6.17 新增
VIDEO_RATIO_TEXT = {
    "21:9": ("21:9超宽银幕横屏", "21:9 ultra-wide cinematic landscape video，宽高比约 2.33:1，严禁生成竖屏"),
    "4:3": ("4:3横向", "4:3 landscape video，宽略大于高，严禁生成竖屏或 16:9 宽屏"),
    "1:1": ("1:1正方形", "1:1 square video，宽高完全相等，严禁生成横屏或竖屏"),
    "3:4": ("3:4竖向", "3:4 portrait video，高略大于宽，严禁生成横屏或 9:16 全屏竖版"),
}


def video_ratio(aspect_ratio: str | None, size: str | None) -> str | None:
    """把 aspect_ratio / size 归到 Muse Video 2 支持的 6 种画幅；WxH 尺寸按最接近的比例；认不出返回 None。"""
    for text in ((aspect_ratio or "").strip().lower(), (size or "").strip().lower()):
        if not text:
            continue
        for ratio in ("21:9", "16:9", "9:16", "4:3", "3:4", "1:1"):
            if any(word in text for word in _RATIO_WORDS[ratio]):
                return ratio
        m = re.match(r"^(\d+(?:\.\d+)?)\s*[x×*:/]\s*(\d+(?:\.\d+)?)$", text)
        if m and float(m.group(2)) > 0:
            value = float(m.group(1)) / float(m.group(2))
            return min(VIDEO_RATIOS, key=lambda k: abs(VIDEO_RATIOS[k] - value))
    return None


def video_seconds(duration: int | None) -> int:
    """时长收紧到 Muse Video 2 的 4–30 秒（不填默认 6 秒）。"""
    try:
        value = int(duration) if duration else 6
    except (TypeError, ValueError):
        value = 6
    return max(VIDEO_MIN_SECONDS, min(VIDEO_MAX_SECONDS, value))


def default_video_timeout(duration: int | None, configured_timeout: int | None = None) -> int:
    """按请求秒数动态分配单段视频生成时限（未显式传 req.timeout 时生效）：
    - <=12s 短段：至少 420s（7 分钟），卡单快速换号；
    - 13~20s 中段：至少 600s（10 分钟）；
    - 21~30s 长段：至少 840s（14 分钟），避免 30s + 多参考图在 7~10 分钟渲染冲线前被误杀。
    若管理员在环境变量显式把 MUSE2API_VIDEO_TIMEOUT 设得更高，则取两者较大值。"""
    sec = video_seconds(duration)
    if sec <= 12:
        tier = 420
    elif sec <= 20:
        tier = 600
    else:
        tier = 840
    base = int(configured_timeout or 0)
    return max(tier, base) if base > 420 else tier


def video_mode_instruction(mode: str | None, kinds: list[str]) -> str:
    """有参考视频时说明它的用途。官方指南：编辑要写明 Edit @Video1, do not continue it，否则常被当成续拍。"""
    if "video" not in kinds:
        return ""
    m = (mode or "").strip().lower()
    if m in ("edit", "restyle", "编辑"):
        return ("这是视频编辑任务：直接编辑 @Video1（[视频1]），不要接着它往下拍（Edit @Video1, do not continue it）；"
                "按下面的要求修改，场景、动作、镜头运动和节奏跟随 @Video1")
    if m in ("extend", "continue", "续拍", "延长"):
        return ("这是视频续拍任务：接着 @Video1（[视频1]）的最后一帧无缝往下拍（Continue seamlessly from the end of @Video1），"
                "人物、服装、场景、光线和声音保持一致，不要重复 @Video1 已有的内容")
    return ""


def videos_first(refs: list[str], kinds: list[str]) -> tuple[list[str], list[str]]:
    """编辑模式把参考视频排到最前面：muse.ai 会把第一个附件当作底片 / 起始画面。"""
    order = sorted(range(len(refs)), key=lambda i: 0 if kinds[i] == "video" else 1)
    return [refs[i] for i in order], [kinds[i] for i in order]


_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_ZH_META_STRIP_RE = re.compile(
    r"【画面文字规则】[^\n]*|"
    r"台词只用声音说出来|"
    r"(?:全片)?(?:无|没有|零|禁止|不要|不出现|不含)[^，,。；;！？!?\n]{0,14}(?:台词|对白|旁白|画外音|口播|人声|说话)",
    re.I,
)
_ZH_SPEECH_CUE_RE = re.compile(
    r"\{[^}\n]{0,80}(?:说|喊|道|问|答|念|讲|唱|叹|画外音|旁白)[：:]?\s*[^}]*[\u4e00-\u9fff][^}]*\}|"
    r"(?:说|喊|道|问|讲|念|画外音|旁白|口播|台词|对白|配音)[：:]?\s*[“\"「][^”\"」\n]*[\u4e00-\u9fff][^”\"」\n]*[”\"」]|"
    r"(?:口播|旁白|画外音|配音|念白|解说)(?:[：:\s]|用中文|女声|男声|说|讲|念)|"
    r"用中文[^。！？!?\n]{0,24}(?:说|讲|念|喊|口播)",
    re.I,
)


def _needs_chinese_speech_segmentation(user_prompt: str, dur: int) -> bool:
    """长于 20 秒的中文对白视频走分段管线，避免后半段音素粘连和抢念。"""
    if dur <= 20 or not user_prompt or not _CJK_CHAR_RE.search(user_prompt):
        return False
    cleaned = _ZH_META_STRIP_RE.sub(" ", user_prompt)
    return bool(_ZH_SPEECH_CUE_RE.search(cleaned))


def build_video_prompt(r: VideoRequest, kinds: list[str] | None = None) -> str:
    user_prompt = r.prompt.strip()
    dur = video_seconds(r.duration if r.duration is not None else r.seconds)
    ratio = video_ratio(r.aspect_ratio or r.ratio, r.size)
    refs = _video_references(r)
    has_ref = bool(refs)
    kinds = kinds or ["image"] * len(refs)
    if any(k != "image" for k in kinds):
        # 不再默认「第一张图作起始画面」：实测会把模型拉回图片场景、忽略参考视频
        reference_instruction = (
            f"基于我本次上传的参考素材（{_describe_kinds(kinds)}）生成视频"
            f"（{_reference_legend(kinds)}；只使用本次上传的这些附件，严禁使用历史素材；"
            "各附件的用途以下面的描述为准）")
    elif has_ref and _REFERENCE_TOKEN.search(user_prompt):
        reference_instruction = (
            f"基于我本次上传的 {len(refs)} 张参考图片生成视频（{_reference_legend(kinds)}；"
            "各图片的用途以下面的描述为准（按分镜安排出场时机，严禁强行把参考图当作第0秒第一帧；仅在完全未说明时以第一张作为起始参考）；"
            "严禁使用历史图片或其他图像）")
    elif len(refs) > 1:
        reference_instruction = (
            f"基于我本次上传的 {len(refs)} 张参考图片生成视频（以第一张作为主要起始画面，"
            "其余图片作为主体、场景与风格参考，严禁使用历史图片或其他图像）")
    else:
        reference_instruction = (
            "基于我本次上传的参考图片附件作为第一帧参考图（严禁使用历史图片或任何其他图像，"
            "必须严格以我当前刚刚上传并附带在此处的这张图片为起始帧）")

    mode_note = video_mode_instruction(r.video_mode, kinds)
    if mode_note:
        reference_instruction = f"{reference_instruction}；{mode_note}"
    has_ref_token = bool(has_ref and _REFERENCE_TOKEN.search(user_prompt))
    gen_word = "视频" if (has_ref_token or not all(k == "image" for k in kinds)) else "图生视频"
    is_vertical = ratio == "9:16"

    parts = []
    if ratio in VIDEO_RATIO_TEXT:
        zh, en = VIDEO_RATIO_TEXT[ratio]
        if has_ref:
            parts.append(f"{reference_instruction}：生成一个严格{zh}{gen_word}（{en}，时长严格为 {dur} 秒）：{user_prompt}")
        else:
            parts.append(f"全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）：生成一个严格{zh}视频（{en}，时长严格为 {dur} 秒）：{user_prompt}")
    elif is_vertical:
        if has_ref:
            parts.append(f"{reference_instruction}：生成一个严格9:16竖屏手机满屏的动态{gen_word}（9:16 vertical portrait video，720x1280，高大于宽的手机全屏竖版画面，严禁生成横屏或黑边，时长严格为 {dur} 秒）：{user_prompt}")
        else:
            parts.append(f"全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）：生成一个严格9:16竖屏手机满屏视频（9:16 vertical portrait video，720x1280，高大于宽的手机全屏竖版画面，严禁生成横屏或带有左右黑边，保持垂直构图，时长严格为 {dur} 秒）：{user_prompt}")
    elif ratio == "16:9":
        if has_ref:
            parts.append(f"{reference_instruction}：生成一个16:9宽屏横屏{gen_word}（16:9 widescreen landscape video，时长严格为 {dur} 秒）：{user_prompt}")
        else:
            parts.append(f"全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）：生成一个16:9横屏宽屏视频（16:9 widescreen landscape video，时长严格为 {dur} 秒）：{user_prompt}")
    else:
        if has_ref:
            parts.append(f"{reference_instruction}：生成动态{gen_word}（时长严格为 {dur} 秒）：{user_prompt}")
        else:
            parts.append(f"全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）：生成一个视频（时长严格为 {dur} 秒）：{user_prompt}")

    # 2026-12-13 起 muse 助手在会话没有 MuseGate 视频连接时会先问「要不要改用内置通道」，
    # 没人回答就一直不出片。这里直接给出授权，避免每次都卡在确认环节（引擎仍会自动点选项兜底）。
    if _needs_chinese_speech_segmentation(user_prompt, dur):
        first = dur // 2
        second = dur - first
        parts.append(
            f"长视频中文语音防乱码强制分段规范（重要）：本片总时长 {dur} 秒且含中文台词/画外音，"
            "底层视频模型单次直出超过 18–20 秒容易造成后半段发音粘连、跨镜抢念或尾音复读。"
            f"严禁单次调用 {dur} 秒一口气直出；必须在沙盒内按分镜时间轴自然切点拆分为 2～3 段生成"
            f"（每段严格控制在 10–15 秒以内，各段时长之和严格等于 {dur} 秒，例如 {first}s+{second}s 或 10s×3）："
            "每段只传入该时间段对应的分镜与台词，严禁把后段台词塞进前段提前抢念；无台词镜头保持纯配乐/环境音，"
            "台词偏密时适度精简并留出自然呼吸，不吞字、不重复念词；后一段沿用前段尾帧并结合本次上传的原参考素材，"
            f"保持人物、商品、场景和声线一致。所有中间分段仅在沙盒本地暂存并用内置 ffmpeg 无缝拼接为统一分辨率与音轨的完整 {dur} 秒视频，"
            f"严禁提前挂载单段半成品，最终只交付唯一一条完整 {dur} 秒成品视频文件"
        )
    parts.append(
        "通道要求：请直接使用 Muse 内置通道按上述 brief 立即生成并交付成品视频文件，"
        "无需再向我确认通道或 MuseGate 连接，也不要只记待生成清单；"
        "直出执行铁律：严禁在生成前停下来核对台词字速、首帧冲突或向我反问定版，严禁只输出修正版选项等我回复确认——"
        "若个别镜头台词略密或参考图在中后段镜头出场，请自行按分镜剧本顺畅微调语速与画面衔接，必须直接生成并交付完整成品视频"
    )
    if r.resolution or r.resolution_name:
        parts.append(f"画质规格：{r.resolution or r.resolution_name}")
    if r.extra:
        parts.append(r.extra)
    return "，".join(parts)


def media_url(name: str) -> str:
    """媒体地址。

    配了 public_base 就返回**绝对 URL** —— OpenAI 兼容客户端（以及各类智能体
    平台）拿到 data[].url 后一般会直接渲染或下载，相对路径会被解析到客户端
    自己的域名上，导致 404。public_base 为空时退回相对路径。
    """
    base = _public_base()
    return f"{base}/v1/media/{name}" if base else f"/v1/media/{name}"


# ------------------------- cookie 解析 -------------------------
def parse_cookie_text(text: str) -> dict[str, str]:
    """把 `a=1; b=2` / JSON / Set-Cookie 行解析成 dict。"""
    text = (text or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        import json
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return {str(k): str(v) for k, v in obj.items()}
        except Exception:  # noqa: BLE001
            pass
    out: dict[str, str] = {}
    for part in re.split(r"[;\n]+", text):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def parse_batch(text: str) -> list[tuple[str, dict]]:
    """批量导入：每行 `标签 | cookie串`，标签可省略。"""
    out: list[tuple[str, dict]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        label = ""
        body = line
        if "|" in line:
            head, tail = line.split("|", 1)
            if "=" not in head:          # `|` 出现在 cookie 里时不算分隔符
                label, body = head.strip(), tail.strip()
        cookies = parse_cookie_text(body)
        if cookies:
            out.append((label, cookies))
    return out


# ------------------------- 核心生成 -------------------------
def _sync_cookies(acc_id: str) -> dict:
    """生成完从浏览器读回 cookie 并写回账号池。

    实测结论：**核心 cookie 的 expires 不会被使用行为续期**（hatch_vml 固定
    约 2 天就到期），这里同步回来的主要是那些每次访问都会重新下发的非核心
    cookie（_fbp / wd / dpr 等）以及可能新增的条目，避免账号信息比实际更旧。

    注意：这个函数**绝不能把生成结果搞失败** —— 生成已经成功了，
    同步只是锦上添花，出任何问题都只记一条日志。
    """
    try:
        live = engine.read_cookies()
        if not live:
            return {"synced": 0}
        acc = store.get_account(acc_id)
        if not acc:
            return {"synced": 0}
        cur = dict(acc.get("cookies") or {})
        new_vals = {k: v["value"] for k, v in live.items()
                    if v.get("value") and k not in EPHEMERAL_AUTH_COOKIES}
        # 有效期要「合并」而不是「覆盖」：核心认证 cookie 仅在值实际发生轮换或原先无记录时才采信浏览器读回的 expires
        _CORE_AUTH_KEYS = {"hatch_sess", "hatch_vml", "__Host-hatch_one_tap",
                           "hatch_native_auth_device", "hatch_gw"}
        exps = dict(acc.get("cookies_exp") or {})
        for k, v in live.items():
            if k in EPHEMERAL_AUTH_COOKIES or not _pos(v.get("expires")):
                continue
            if k in _CORE_AUTH_KEYS and k in exps and cur.get(k) == v.get("value"):
                continue
            exps[k] = int(v["expires"])
        changed = sum(1 for k, v in new_vals.items() if cur.get(k) != v)
        merged_ck, merged_exp = clean_auth_cookies({**cur, **new_vals}, exps)
        store.update_account(acc_id, cookies=merged_ck,
                             cookies_exp=merged_exp, synced_at=int(time.time()))
        updated = store.get_account(acc_id) or {}
        return {"synced": len(new_vals), "changed": changed,
                "expires_at": updated.get("expires_at")}
    except Exception as exc:  # noqa: BLE001
        log.warning("cookie 同步失败（不影响本次生成）: %s", exc)
        return {"synced": 0, "error": str(exc)[:200]}


def _pos(v) -> bool:
    try:
        return int(v) > 0
    except (TypeError, ValueError):
        return False


def _generation_callback(callback, *args):
    if callback:
        try:
            callback(*args)
        except Exception as exc:
            log.warning("Task metadata callback failed: %s", type(exc).__name__)


_TASK_STOP_LOCK = threading.Lock()
_TASK_STOP_EVENTS: dict[str, threading.Event] = {}


def _run_generation(prompt: str, kind: str, timeout: int,
                    account_id: str | None = None, on_progress=None,
                    reference_image: str | None = None,
                    reference_images: list[str] | None = None,
                    on_acquired=None, on_account=None, on_queue=None, on_error=None,
                    allowed_ids: set[str] | None = None,
                    stop_event: threading.Event | None = None) -> tuple[dict, str | None]:
    if stop_event is not None and stop_event.is_set():
        raise MuseCancelledError("任务已手动取消")
    if not any(a.get("enabled", True) and a.get("cookies")
               and (allowed_ids is None or a["id"] in allowed_ids)
               for a in (store.snapshot_accounts() if hasattr(store, "snapshot_accounts") else store.accounts)):
        raise MuseGenerationError("当前 API Key 绑定的可用账号为空或均已禁用" if allowed_ids is not None else "没有可用的生成账号，请检查账号池")
    queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]
    t0 = time.monotonic()
    acquired = GEN_LOCK.acquire(timeout=queue_timeout or None)
    queued = time.monotonic() - t0
    _generation_callback(on_queue, queued)
    if not acquired:
        raise MuseGenerationError("排队时限已到，尚未开始生成；请稍后重试或调整独立排队时限")
    if stop_event is not None and stop_event.is_set():
        GEN_LOCK.release()
        raise MuseCancelledError("任务已手动取消")
    if (kind == "video" and not account_id and VIDEO_HEDGE and _overload_recent()
            and _idle_account_count("video", allowed_ids=allowed_ids) >= 2 and GEN_LOCK.acquire(blocking=False)):
        # Both slots now belong to the two parallel attempts, which release them.
        return _run_generation_hedged(prompt, kind, timeout, on_progress, reference_image,
                                      reference_images, on_acquired, on_account, on_queue,
                                      on_error, queued, queue_timeout, allowed_ids=allowed_ids,
                                      stop_event=stop_event)
    try:
        return _run_generation_locked(prompt, kind, timeout, account_id,
                                      on_progress, reference_image, reference_images,
                                      on_acquired=on_acquired, on_account=on_account,
                                      on_queue=on_queue, on_error=on_error,
                                      queued=queued, queue_timeout=queue_timeout,
                                      stop_event=stop_event,
                                      allowed_ids=allowed_ids)
    finally:
        GEN_LOCK.release()


def _idle_account_count(kind: str | None = None, allowed_ids: set[str] | None = None) -> int:
    now = time.time()
    with ACCOUNT_POOL.cond:
        busy = set(ACCOUNT_POOL.busy_accounts)
    return sum(1 for a in (store.snapshot_accounts() if hasattr(store, "snapshot_accounts") else store.accounts)
               if a.get("enabled", True) and a.get("cookies")
               and a.get("ok") is not False
               and a.get("id") not in busy
               and (allowed_ids is None or a["id"] in allowed_ids)
               and (kind != "video" or (a.get("video_cooldown_until") or 0) <= now))


def _hedge_error(errors: list[BaseException]) -> BaseException:
    """Report the failure that tells the caller the most."""
    real = [e for e in errors if not isinstance(e, MuseCancelledError)] or errors
    for kind in (MuseModelRefusalError, MuseAttachmentRejectedError, MuseQuotaExhaustedError, MuseServiceBusyError):
        for exc in real:
            if isinstance(exc, kind):
                return exc
    return real[0]


def _run_generation_hedged(prompt, kind, timeout, on_progress, reference_image, reference_images,
                           on_acquired, on_account, on_queue, on_error, queued, queue_timeout,
                           allowed_ids: set[str] | None = None,
                           stop_event: threading.Event | None = None):
    """Run one video on two accounts at once; the first delivered video wins.

    The caller already holds two GEN_LOCK slots; each branch releases one.
    """
    results: "queue.Queue[tuple[int, bool, Any]]" = queue.Queue()
    stops = [threading.Event(), threading.Event()]
    if stop_event is not None and stop_event.is_set():
        stops[0].set()
        stops[1].set()
    once = threading.Lock()
    acquired_sent = [False]
    best_progress = [0]

    def _watch_parent():
        if stop_event is None:
            return
        while not (stops[0].is_set() and stops[1].is_set()):
            if stop_event.wait(0.2):
                stops[0].set()
                stops[1].set()
                return

    if stop_event is not None:
        threading.Thread(target=_watch_parent, daemon=True, name="muse-hedge-cancel").start()

    def acquired_once():
        with once:
            if acquired_sent[0]:
                return
            acquired_sent[0] = True
        _generation_callback(on_acquired)

    def progress_max(value):
        with once:
            if value <= best_progress[0]:
                return
            best_progress[0] = value
        _generation_callback(on_progress, value)

    def branch(index: int):
        try:
            res = _run_generation_locked(
                prompt, kind, timeout, None, progress_max, reference_image, reference_images,
                on_acquired=acquired_once, on_account=on_account,
                on_queue=on_queue if index == 0 else None,
                on_error=on_error, queued=queued if index == 0 else 0.0,
                queue_timeout=queue_timeout if index == 0 else VIDEO_HEDGE_LEASE_TIMEOUT,
                stop_event=stops[index], allowed_ids=allowed_ids)
            results.put((index, True, res))
        except BaseException as exc:  # noqa: BLE001 - reported to the waiting caller
            results.put((index, False, exc))
        finally:
            stops[index].set()
            GEN_LOCK.release()

    log.warning("【并行生成】muse.ai 近 %.0f 分钟内出现过载，本次视频同时在 2 个账号上生成，先出片者为准",
                VIDEO_HEDGE_WINDOW / 60)
    for index in range(2):
        threading.Thread(target=branch, args=(index,), daemon=True,
                         name=f"muse-hedge-{index}").start()
    errors: list[BaseException] = []
    for _ in range(2):
        index, ok, value = results.get()
        if ok:
            stops[1 - index].set()
            log.info("【并行生成】第 %d 路先出片（账号 %s），已取消另一路", index + 1, value[1])
            return value
        errors.append(value)
    raise _hedge_error(errors)


def _run_generation_locked(prompt: str, kind: str, timeout: int,
                    account_id: str | None = None, on_progress=None,
                    reference_image: str | None = None,
                    reference_images: list[str] | None = None,
                    deadline=None, on_acquired=None, on_account=None,
                    on_queue=None, on_error=None, queued=0.0, queue_timeout=None,
                    stop_event: threading.Event | None = None,
                    allowed_ids: set[str] | None = None) -> tuple[dict, str | None]:
    def cancelled() -> bool:
        return stop_event is not None and stop_event.is_set()

    if queue_timeout is None:
        queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]

    def lease(**kwargs):
        nonlocal queued, deadline
        remaining = max(0.001, queue_timeout - queued) if queue_timeout else None
        t0 = time.monotonic()
        try:
            return ACCOUNT_POOL.acquire(timeout=remaining, allowed_ids=allowed_ids, **kwargs)
        finally:
            waited = time.monotonic() - t0
            queued += waited
            # Retry account waits also use the queue budget, never the generation budget.
            if deadline is not None:
                deadline += waited
            _generation_callback(on_queue, queued)

    tried_ids: set[str] = set()
    tried_proxies: set[str] = set()
    cur_acc = lease(account_id=account_id, preferred_id=None, rotate=True, kind=kind)
    if deadline is None:
        deadline = time.monotonic() + max(1, timeout)
    last_exc = None
    try:
        if on_acquired:
            on_acquired()
        # Two attempts for ordinary failures; quota exhaustion gets up to QUOTA_RETRIES
        # instant failovers onto fresh accounts; unacknowledged gateway delivery gets
        # DELIVERY_RETRIES extra failover preferring a different proxy exit; global 503
        # gets BUSY_RETRIES after a pause.
        attempt_limit, busy_used, quota_used, delivery_used, attempt, first_busy = 2, 0, 0, 0, -1, None
        while True:
            attempt += 1
            busy = isinstance(last_exc, MuseServiceBusyError)
            quota_hit = isinstance(last_exc, MuseQuotaExhaustedError)
            region_hit = (not account_id) and _is_region_video_refusal(last_exc, kind)
            delivery_hit = isinstance(last_exc, MuseDeliveryError)
            if busy:
                first_busy = first_busy or last_exc
            if busy and busy_used < BUSY_RETRIES:
                busy_used += 1
                attempt_limit += 1
            if (quota_hit or region_hit) and not account_id and quota_used < QUOTA_RETRIES:
                quota_used += 1
                attempt_limit += 1
            if delivery_hit and not account_id and delivery_used < DELIVERY_RETRIES:
                delivery_used += 1
                attempt_limit += 1
            if attempt >= attempt_limit:
                break
            if cancelled():
                raise MuseCancelledError("另一路并行生成已先出片，本路已取消")
            # Preserve the original failure, including a refusal at the deadline boundary.
            # Region-specific video unavailability is per-account/per-exit, so fail over when unpinned.
            if (isinstance(last_exc, (MuseModelRefusalError, MuseAttachmentRejectedError)) and not region_hit) or time.monotonic() >= deadline:
                if last_exc is not None:
                    break
                raise MuseGenerationError("生成时限已到（不含排队时间），已停止等待")
            if (quota_hit or region_hit or delivery_hit) and deadline - time.monotonic() < 60:
                break
            if busy:
                if deadline - time.monotonic() < BUSY_RETRY_DELAY + BUSY_RETRY_MIN_REMAINING:
                    break
                log.warning("Muse 媒体服务暂时不可用，%.0f 秒后第 %d 次重试", BUSY_RETRY_DELAY, attempt + 1)
                if stop_event is not None:
                    if stop_event.wait(BUSY_RETRY_DELAY):
                        raise MuseCancelledError("另一路并行生成已先出片，本路已取消")
                else:
                    time.sleep(BUSY_RETRY_DELAY)
            if attempt > 0:
                old_id = cur_acc["id"] if cur_acc else None
                if old_id:
                    if not busy:
                        tried_ids.add(old_id)
                        tried_proxies.add(store._account_proxy_key(cur_acc))
                    ACCOUNT_POOL.release(old_id)
                cur_acc = None
                try:
                    alt = lease(rotate=True, force_rotate=True, kind=kind,
                                extra_exclude=None if busy else tried_ids,
                                avoid_proxies=None if busy else tried_proxies)
                except (MuseAuthError, MuseGenerationError) as lease_err:
                    raise (lease_err if isinstance(lease_err, MuseQuotaExhaustedError) else last_exc)
                cur_acc = alt
                if not alt or (old_id and alt["id"] == old_id and not busy):
                    break
                if quota_hit:
                    log.info("【额度换号】原账号 %s 已冷却，自动切换新账号 %s 继续生成", old_id, cur_acc["id"])
                elif region_hit:
                    log.info("【地区换号】原账号 %s 所在出口不支持视频生成（已冷却），自动切换新账号 %s（优先避开同代理出口）继续生成",
                             old_id, cur_acc["id"])
                elif delivery_hit:
                    log.info("【送达换号】原账号 %s 未确认送达，已切换新账号 %s（优先避开同代理出口）继续生成",
                             old_id, cur_acc["id"])
            _generation_callback(on_account, cur_acc["id"], attempt + 1)
            attempt_t0 = time.monotonic()
            try:
                _bind_account_proxy(cur_acc)
                refreshed = _renew_and_persist(cur_acc["id"], wake_vm=True, force=(attempt > 0))
                if refreshed:
                    cur_acc = refreshed
                engine.start()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MuseGenerationError("生成准备超时（不含排队时间），尚未发送本次提示词")
                refs = list(reference_images or [])
                engine_kwargs = {}
                if len(refs) == 1 and not reference_image:
                    reference_image = refs[0]
                elif len(refs) > 1:
                    engine_kwargs["reference_images"] = refs
                if stop_event is not None:
                    engine_kwargs["stop_event"] = stop_event
                res = engine.generate(cur_acc["cookies"], prompt, expect=kind,
                                      timeout=remaining, expires=cur_acc.get("cookies_exp"),
                                      account_id=cur_acc["id"], on_progress=on_progress,
                                      reference_image=reference_image, **engine_kwargs)
                store.mark(cur_acc["id"], True, "")
                store.record_account_outcome(cur_acc["id"], True, latency_ms=int((time.monotonic() - attempt_t0) * 1000))
                if kind == "video":
                    res["video_completed_at"] = store.record_video_success(cur_acc["id"])
                _sync_cookies(cur_acc["id"])
                return res, cur_acc["id"]
            except Exception as exc:  # noqa: BLE001 - dispatched below
                if cancelled():
                    raise MuseCancelledError("另一路并行生成已先出片，本路已取消") from exc
                if isinstance(exc, MuseServiceBusyError):
                    _note_overload()
                if not isinstance(exc, (MuseModelRefusalError, MuseAttachmentRejectedError)):
                    store.record_account_outcome(cur_acc["id"], False,
                                                 latency_ms=int((time.monotonic() - attempt_t0) * 1000),
                                                 reason=str(exc))
                last_exc = _record_generation_failure(cur_acc, exc, kind=kind)
            if on_error:
                on_error(str(last_exc))
        # A retry that only ran out of time says less than the outage that caused it.
        if first_busy is not None and not isinstance(last_exc, (MuseServiceBusyError, MuseModelRefusalError,
                                                                 MuseAttachmentRejectedError, MuseAuthError)):
            raise first_busy
        raise last_exc
    finally:
        if cur_acc:
            ACCOUNT_POOL.release(cur_acc.get("id"))
        engine.close_current_page()
        _clear_account_proxy()


def _is_region_video_refusal(exc: BaseException | None, kind: str = "video") -> bool:
    return (
        kind == "video"
        and isinstance(exc, MuseModelRefusalError)
        and store.is_region_video_reason(str(exc))
    )


def _record_generation_failure(cur_acc: dict, exc: Exception, kind: str = "video") -> Exception:
    """Book one failed attempt against its account and return the error to keep."""
    if isinstance(exc, MuseAuthError):
        store.mark(cur_acc["id"], False, str(exc))
        _emit_webhook("account_error", {"account": cur_acc["id"], "label": cur_acc.get("label") or cur_acc["id"],
                                        "error": str(exc)[:300]})
        engine.close_current_page()
        return exc
    if isinstance(exc, MuseProxyError):
        store.touch_keepalive(cur_acc["id"], None, f"代理异常: {str(exc)[:160]}")
        engine.close_current_page()
        return exc
    if isinstance(exc, MuseQuotaExhaustedError):
        if kind == "video":
            weekly = str(exc).startswith("视频周额度已耗尽") or store.is_weekly_video_quota_reason(str(exc))
            until = store.mark_video_cooldown(cur_acc["id"], str(exc), mode="weekly" if weekly else "quota")
            wake_str = store.format_cooldown_wake(until)
            kind_label = "7天" if weekly else "24h"
            log.warning("【额度冷却】账号 %s 触发 %s 视频额度上限，已自动冷却至 %s",
                        cur_acc["id"], kind_label, wake_str)
        else:
            store.mark(cur_acc["id"], True, f"额度受限: {str(exc)[:180]}")
        try:
            engine.reset_thread()
        except Exception:
            pass
        return exc
    if _is_region_video_refusal(exc, kind):
        until = store.mark_video_cooldown(cur_acc["id"], str(exc), mode="region")
        wake_str = store.format_cooldown_wake(until)
        log.warning("【地区冷却】账号 %s 视频通道返回地区限制，已暂停视频调度至 %s",
                    cur_acc["id"], wake_str)
        try:
            engine.reset_thread()
        except Exception:
            pass
        return exc
    if isinstance(exc, MuseDeliveryError):
        store.mark(cur_acc["id"], True, f"任务异常: {str(exc)[:200]}")
        engine.close_current_page()
        return exc
    if isinstance(exc, MuseGenerationError):
        if kind == "video" and "等待生成超时" in str(exc):
            v_cnt = len(store._prune_video_ts(cur_acc))
            if v_cnt >= store.VIDEO_TIMEOUT_HIGH_USAGE or not _overload_recent():
                until = store.mark_video_cooldown(cur_acc["id"], str(exc), mode="timeout")
                log.warning("【超时冷却】账号 %s 视频生成超时，已自动冷却至 %s",
                            cur_acc["id"], time.strftime("%H:%M", time.localtime(until)))
            else:
                store.mark(cur_acc["id"], True, f"过载期间任务超时: {str(exc)[:180]}")
        else:
            store.mark(cur_acc["id"], True, f"任务异常: {str(exc)[:200]}")
        try:
            engine.reset_thread()
        except Exception:
            pass
        return exc
    engine.close_current_page()
    return MuseGenerationError(f"生成失败: {exc}")


# ------------------------- 基础接口 -------------------------
def _recommended_canvas_script(model_id: str, model_type: str) -> str:
    mid = str(model_id or "").lower()
    if mid == "muse-video-2.0":
        return "openai-multimodal-video"
    if model_type == "video" or "video" in mid:
        return "openai-video"
    if model_type == "image" or "image" in mid:
        return "openai-image"
    return "openai-text"


def _model_with_cost(m: dict) -> dict:
    item = dict(m)
    mtype = str(m.get("type") or "chat")
    item["credit_cost"] = _credit_weights().get(mtype, 1)
    item["recommended_script"] = _recommended_canvas_script(m.get("id", ""), mtype)
    return item


@app.get("/healthz")
def healthz(detail: bool = False):
    now = int(time.time())
    if not detail:
        return {"status": "ok", "time": now}
    st = store.stats()
    return {
        "status": "ok",
        "time": now,
        "version": _runtime_app_version(),
        "uptime_sec": max(0, now - int(_SERVER_STARTED_AT)),
        "accounts_healthy": int(st.get("healthy") or 0),
        "active_tasks": store.active_task_count(),
        "cache_entries": _chat_cache_info()["entries"],
    }


@app.get("/readyz")
def readyz(detail: int = 0):
    accs = [a for a in store.list_accounts() if a.get("enabled", True)]
    out = {"status": "ready" if accs else "no_account",
           "accounts": len(accs),
           "browser_running": bool(engine.proc and engine.proc.poll() is None)}
    if detail:
        st = store.stats()
        out.update({
            "healthy": int(st.get("healthy") or 0),
            "cooling": sum(1 for a in accs if (a.get("video_cooldown_left") or 0) > 0),
            "circuit_open": sum(1 for a in accs if (a.get("circuit_open_left") or 0) > 0),
            "active_tasks": int(store.active_task_count()) if hasattr(store, "active_task_count") else 0,
            "version": _runtime_app_version(),
            "uptime_sec": max(0, int(time.time() - _SERVER_STARTED_AT)),
        })
    return out


@app.get("/v1/models")
def models(principal: dict = Depends(api_auth_readonly)):
    allowed_ep = set(principal.get("allowed_endpoints") or []) if (isinstance(principal, dict) and not principal.get("is_master")) else set()
    return {
        "object": "list",
        "data": [
            _model_with_cost(m) for m in MODELS
            if _model_allowed(principal, m["id"]) and (not allowed_ep or m.get("type") in allowed_ep)
        ],
    }


@app.get("/v1/models/{model_id}")
def get_model(model_id: str, principal: dict = Depends(api_auth_readonly)):
    mid = (model_id or "").strip().lower()
    item = _MODEL_MAP.get(mid)
    if not item:
        resolved = resolve_model(mid, default="")
        item = _MODEL_MAP.get(resolved)
    if not item:
        raise HTTPException(404, f"模型不存在: {model_id}")
    if not _model_allowed(principal, item["id"]) and not _model_allowed(principal, mid):
        raise HTTPException(403, f"当前 API Key 无权访问模型 {model_id}")
    if isinstance(principal, dict) and not principal.get("is_master"):
        allowed_ep = {str(e).strip().lower() for e in (principal.get("allowed_endpoints") or []) if str(e).strip()}
        if allowed_ep and item.get("type") not in allowed_ep:
            raise HTTPException(403, f"当前 API Key 无权访问模型 {model_id}")
    return _model_with_cost(item)


@app.get("/v1/templates")
def get_v1_templates(kind: str = "", principal: dict = Depends(api_auth_readonly)):
    return {"object": "list", "data": store.list_templates(kind=kind or None)}


class TemplateRenderRequest(BaseModel):
    variables: dict[str, Any] = Field(default_factory=dict)


@app.post("/v1/templates/{tid}/render")
def render_v1_template(tid: str, req: TemplateRenderRequest,
                       principal: dict = Depends(api_auth_readonly)):
    from store import render_template_prompt
    tpl = store.get_template(tid)
    if not tpl:
        raise HTTPException(404, f"模板不存在: {tid}")
    rendered, missing = render_template_prompt(tpl.get("prompt") or "", req.variables)
    return {
        "ok": True,
        "id": tpl["id"],
        "kind": tpl.get("kind"),
        "prompt": rendered,
        "missing_variables": missing,
        "model": tpl.get("model") or "",
        "size": tpl.get("size") or "",
        "duration": tpl.get("duration"),
        "variables": tpl.get("variables") or [],
    }


class EstimateRequest(BaseModel):
    model: str = "muse-spark"
    kind: str = ""
    n: int = Field(default=1, ge=1, le=4)
    duration: int | None = None

    @field_validator("n", "duration", mode="before")
    @classmethod
    def _reject_bool_ints(cls, value):
        if isinstance(value, bool):
            raise ValueError("must be an integer, not a boolean")
        return value


@app.post("/v1/estimate")
def estimate_request(req: EstimateRequest, principal: dict = Depends(api_auth_readonly)):
    resolved = resolve_model(req.model, default="muse-spark")
    m_item = _MODEL_MAP.get(resolved) or _MODEL_MAP.get(str(req.model or "").lower()) or {}
    model_kind = str(m_item.get("type") or "").strip().lower()
    req_kind = str(req.kind or "").strip().lower()
    if model_kind in ("chat", "image", "video"):
        if req_kind and req_kind != model_kind:
            raise HTTPException(400, f"kind ({req_kind}) 与模型类型 ({model_kind}) 不匹配")
        raw_kind = model_kind
    else:
        raw_kind = req_kind
    if raw_kind not in ("chat", "image", "video"):
        raw_kind = "video" if "video" in resolved else ("image" if "image" in resolved else "chat")
    unit_cost = _credit_weights().get(raw_kind, 1)
    total_credits = unit_cost * int(req.n or 1) if raw_kind == "image" else unit_cost
    allowed_ids = _principal_allowed_accounts(principal)
    now_s = int(time.time())
    avail_accs = 0
    for a in store.list_accounts():
        if not a.get("enabled", True) or a.get("ok") is False or (a.get("cookie_count") or 0) <= 0:
            continue
        if allowed_ids is not None and a["id"] not in allowed_ids:
            continue
        if (a.get("circuit_open_left") or 0) > 0:
            continue
        if raw_kind == "video" and (a.get("video_cooldown_left") or 0) > 0:
            continue
        if a.get("expires_at") and int(a["expires_at"]) <= now_s:
            continue
        avail_accs += 1
    credits_remaining = None
    credits_ok = True
    enabled_ok = True
    expired = False
    model_allowed = True
    endpoint_allowed = True
    quota_ok = True
    reason = None
    if isinstance(principal, dict) and not principal.get("is_master"):
        rec = store.get_api_key(str(principal.get("id") or "")) or {}
        if not rec or not rec.get("enabled", True):
            enabled_ok = False
            reason = reason or "当前密钥已被禁用或删除"
        exp_ts = rec.get("expires_at")
        if exp_ts and not isinstance(exp_ts, bool):
            try:
                if int(exp_ts) <= now_s:
                    expired = True
                    reason = reason or "当前密钥已过期"
            except (TypeError, ValueError):
                pass
        allowed_m = rec.get("allowed_models") or []
        if allowed_m:
            allowed_m_set = {str(m).strip().lower() for m in allowed_m if str(m).strip()}
            raw_m = str(req.model or "").strip().lower()
            model_allowed = resolved.lower() in allowed_m_set or (bool(raw_m) and raw_m in allowed_m_set)
            if not model_allowed and not reason:
                reason = f"当前密钥未授权模型 {resolved}"
        allowed_ep = rec.get("allowed_endpoints") or []
        if allowed_ep:
            allowed_ep_set = {str(e).strip().lower() for e in allowed_ep if str(e).strip()}
            endpoint_allowed = raw_kind in allowed_ep_set
            if not endpoint_allowed and not reason:
                reason = f"当前密钥未授权端点 {raw_kind}"
        lt = time.localtime(now_s)
        today = time.strftime("%Y-%m-%d", lt)
        ym = time.strftime("%Y-%m", lt)
        d_lim = int(rec.get("daily_limit") or 0)
        d_used = int(rec.get("daily_count") or 0) if rec.get("daily_date") == today else 0
        m_lim = int(rec.get("monthly_limit") or 0)
        m_used = int(rec.get("monthly_count") or 0) if rec.get("monthly_ym") == ym else 0
        t_lim = int(rec.get("total_limit") or 0)
        t_used = int(rec.get("use_count") or 0)
        if d_lim > 0 and d_used >= d_lim:
            quota_ok = False
            reason = reason or "今日调用配额已用尽"
        elif m_lim > 0 and m_used >= m_lim:
            quota_ok = False
            reason = reason or "本月调用配额已用尽"
        elif t_lim > 0 and t_used >= t_lim:
            quota_ok = False
            reason = reason or "总调用配额已用尽"
        lim = int(rec.get("credit_limit") or 0)
        with _CREDITS_RESERVE_LOCK:
            cr_reserved = int(_CREDITS_RESERVED.get(str(principal.get("id") or ""), 0))
        if lim > 0:
            credits_remaining = max(0, lim - int(rec.get("credits_used") or 0) - cr_reserved)
            credits_ok = credits_remaining >= total_credits
            if not credits_ok and not reason:
                reason = f"积分不足（需 {total_credits}，剩余 {credits_remaining}）"
    can_afford = bool(enabled_ok and not expired and credits_ok and model_allowed and endpoint_allowed and quota_ok)
    est_timeout = (
        default_video_timeout(req.duration, CFG.video_timeout) if raw_kind == "video"
        else CFG.image_timeout if raw_kind == "image"
        else CFG.chat_timeout
    )
    return {
        "model": resolved,
        "kind": raw_kind,
        "unit_credit_cost": unit_cost,
        "total_credits": total_credits,
        "credits_remaining": credits_remaining,
        "can_afford": can_afford,
        "enabled_ok": enabled_ok,
        "expired": expired,
        "model_allowed": model_allowed,
        "endpoint_allowed": endpoint_allowed,
        "quota_ok": quota_ok,
        "reason": reason,
        "available_accounts": avail_accs,
        "active_tasks": store.active_task_count(),
        "estimated_timeout_sec": est_timeout,
        "recommended_script": _recommended_canvas_script(req.model or resolved, raw_kind),
    }


@app.get("/v1/usage")
@app.get("/v1/dashboard/billing/usage")
def get_v1_usage(principal: dict = Depends(api_auth_readonly)):
    now = int(time.time())
    lt = time.localtime(now)
    today = time.strftime("%Y-%m-%d", lt)
    ym = time.strftime("%Y-%m", lt)
    if not isinstance(principal, dict) or principal.get("is_master"):
        return {
            "object": "usage",
            "key_type": "master",
            "name": "master",
            "unlimited": True,
            "allowed_models": [m["id"] for m in MODELS],
            "allowed_endpoints": list(_VALID_ENDPOINTS),
            "credit_weights": _credit_weights(),
            "total_usage": 0,
            "limits": {"rpm": 0, "daily": 0, "monthly": 0, "total": 0, "credits": 0, "max_concurrency": 0},
            "used": {"daily": 0, "monthly": 0, "total": 0, "credits": 0, "in_flight": 0},
            "remaining": {"daily": None, "monthly": None, "total": None, "credits": None},
            "expires_at": None,
        }
    kid = str(principal.get("id") or "")
    rec = store.get_api_key(kid) or {}
    daily_used = int(rec.get("daily_count") or 0) if rec.get("daily_date") == today else 0
    monthly_used = int(rec.get("monthly_count") or 0) if rec.get("monthly_ym") == ym else 0
    total_used = int(rec.get("use_count") or 0)
    credits_used = int(rec.get("credits_used") or 0)
    d_lim = int(rec.get("daily_limit") or 0)
    m_lim = int(rec.get("monthly_limit") or 0)
    t_lim = int(rec.get("total_limit") or 0)
    cr_lim = int(rec.get("credit_limit") or 0)
    c_lim = int(rec.get("max_concurrency") or 0)
    with _API_KEY_CONC_LOCK:
        in_flight = int(_API_KEY_IN_FLIGHT.get(kid) or 0)
    with _CREDITS_RESERVE_LOCK:
        credits_reserved = int(_CREDITS_RESERVED.get(kid, 0))
    in_flight += _active_tasks_for_key(kid)
    return {
        "object": "usage",
        "key_type": "subkey",
        "id": kid,
        "name": rec.get("name") or kid,
        "unlimited": not (d_lim or m_lim or t_lim or cr_lim),
        "allowed_models": list(rec.get("allowed_models") or [m["id"] for m in MODELS]),
        "allowed_endpoints": list(rec.get("allowed_endpoints") or list(_VALID_ENDPOINTS)),
        "allowed_groups": list(rec.get("allowed_groups") or []),
        "allowed_ips": list(rec.get("allowed_ips") or []),
        "credit_weights": _credit_weights(),
        "total_usage": total_used,
        "limits": {
            "rpm": int(rec.get("rpm_limit") or 0),
            "daily": d_lim,
            "monthly": m_lim,
            "total": t_lim,
            "credits": cr_lim,
            "max_concurrency": c_lim,
        },
        "used": {
            "daily": daily_used,
            "monthly": monthly_used,
            "total": total_used,
            "credits": credits_used,
            "credits_reserved": credits_reserved,
            "in_flight": in_flight,
        },
        "remaining": {
            "daily": max(0, d_lim - daily_used) if d_lim > 0 else None,
            "monthly": max(0, m_lim - monthly_used) if m_lim > 0 else None,
            "total": max(0, t_lim - total_used) if t_lim > 0 else None,
            "credits": max(0, cr_lim - credits_used - credits_reserved) if cr_lim > 0 else None,
        },
        "expires_at": rec.get("expires_at"),
    }


@app.get("/v1/usage/history")
def get_v1_usage_history(days: Annotated[int, Query(ge=1, le=30)] = 7, principal: dict = Depends(api_auth_readonly)):
    """Caller-scoped daily usage breakdown, recent tasks, and current quota summary."""
    safe_days = _clamp_query_int(days, 7, 1, 30)
    is_master = (not isinstance(principal, dict)) or bool(principal.get("is_master"))
    kid = "" if is_master else str(principal.get("id") or "")
    scope_id = "master" if is_master else kid
    now = int(time.time())
    day_keys = [
        time.strftime("%Y-%m-%d", time.localtime(now - i * 86400))
        for i in range(safe_days - 1, -1, -1)
    ]
    day_set = set(day_keys)
    analytics_by_day = store.get_daily_for_key(scope_id, safe_days) if hasattr(store, "get_daily_for_key") else {}

    buckets: dict[str, dict[str, int]] = {
        dk: {"total": 0, "completed": 0, "failed": 0, "cancelled": 0, "image": 0, "video": 0, "chat": 0}
        for dk in day_keys
    }
    recent_tasks: list[dict[str, Any]] = []
    all_tasks = sorted(
        (store.snapshot_tasks() if hasattr(store, "snapshot_tasks") else list(store.tasks.values())),
        key=lambda t: t.get("created_at") or 0,
        reverse=True,
    )
    for t in all_tasks:
        if not is_master and str(t.get("api_key_id") or "") != kid:
            continue
        tkind = str(t.get("kind") or "").lower()
        cur_st = str(t.get("status") or "").lower()
        norm_st = "completed" if cur_st in ("succeeded", "success", "done") else cur_st
        if len(recent_tasks) < 20:
            vurl = t.get("url") or (t.get("result") or {}).get("url") if isinstance(t.get("result"), dict) else t.get("url")
            recent_tasks.append({
                "id": t.get("id"),
                "kind": tkind,
                "status": norm_st,
                "model": t.get("model"),
                "prompt": str(t.get("prompt") or "")[:120],
                "created_at": t.get("created_at"),
                "batch_id": t.get("batch_id"),
                "url": vurl,
            })
        ts = t.get("created_at")
        if ts and not isinstance(ts, bool):
            try:
                dk = time.strftime("%Y-%m-%d", time.localtime(int(ts)))
            except (TypeError, ValueError, OSError):
                continue
            if dk in day_set:
                b = buckets[dk]
                b["total"] += 1
                if norm_st == "completed":
                    b["completed"] += 1
                elif norm_st == "failed":
                    b["failed"] += 1
                elif norm_st == "cancelled":
                    b["cancelled"] += 1
                if tkind in ("image", "video", "chat"):
                    b[tkind] += 1

    days_out = []
    for dk in day_keys:
        b = buckets[dk]
        a_row = analytics_by_day.get(dk) or {"calls": 0, "ok": 0, "fail": 0}
        by_kind = a_row.get("by_kind") if isinstance(a_row.get("by_kind"), dict) else {}
        if by_kind:
            chat_est = max(b["chat"], int(by_kind.get("chat") or 0))
        else:
            chat_est = max(b["chat"], max(0, int(a_row["calls"]) - (b["image"] + b["video"])))
        days_out.append({
            "date": dk,
            "total": b["total"],
            "completed": b["completed"],
            "failed": b["failed"],
            "cancelled": b["cancelled"],
            "image": b["image"],
            "video": b["video"],
            "chat": chat_est,
            "api_calls": int(a_row["calls"]),
            "api_ok": int(a_row["ok"]),
            "api_fail": int(a_row["fail"]),
        })

    return {
        "object": "usage.history",
        "key_type": "master" if is_master else "subkey",
        "id": None if is_master else kid,
        "period_days": safe_days,
        "days": days_out,
        "recent_tasks": recent_tasks,
        "summary": get_v1_usage(principal),
    }


def _send_task_callback_sync(url: str, payload: dict) -> bool:
    import hmac
    import requests
    from urllib.parse import urlsplit
    target_host = ""
    try:
        safe_url = _validate_webhook_url(url)
        pu = urlsplit(safe_url)
        try:
            p_port = pu.port
        except ValueError:
            p_port = None
        target_host = f"{pu.hostname}:{p_port}" if p_port else (pu.hostname or "")
    except Exception as exc:  # noqa: BLE001
        log.warning("任务回调地址校验失败: %s", type(exc).__name__)
        return False

    raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    hdrs = {"Content-Type": "application/json", "User-Agent": "muse2api-callback"}
    try:
        wh_cfg = store.get_webhook() if hasattr(store, "get_webhook") else {}
        secret = str((wh_cfg or {}).get("secret") or "")
        if secret:
            sig = hmac.new(secret.encode("utf-8"), raw_bytes, hashlib.sha256).hexdigest()
            hdrs["X-Muse2api-Signature"] = f"sha256={sig}"
    except Exception:  # noqa: BLE001
        pass

    t0 = time.monotonic()
    last_status = 0
    last_err = ""
    for attempt in range(2):
        try:
            resp = requests.post(safe_url, data=raw_bytes, timeout=10, allow_redirects=False, headers=hdrs)
            try:
                last_status = int(resp.status_code)
                if 200 <= last_status < 300:
                    lat = int((time.monotonic() - t0) * 1000)
                    _record_webhook_delivery("task_callback", "callback", target_host, last_status, True, lat, "", payload_data=payload, callback_url=safe_url)
                    return True
                last_err = f"HTTP {last_status}"
                if attempt == 0 and (last_status == 429 or last_status >= 500):
                    time.sleep(1.0)
                    continue
                break
            finally:
                _close_response(resp)
        except requests.RequestException as exc:
            last_status = 0
            last_err = type(exc).__name__
            if attempt == 0:
                time.sleep(1.0)
                continue
            break
    lat = int((time.monotonic() - t0) * 1000)
    _record_webhook_delivery("task_callback", "callback", target_host, last_status, False, lat, last_err, payload_data=payload, callback_url=safe_url)
    log.warning("任务回调发送失败: %s", last_err or last_status)
    return False


def _fire_task_callback(url: str | None, payload: dict) -> None:
    if not url:
        return
    threading.Thread(target=_send_task_callback_sync, args=(url, payload), daemon=True, name="muse-task-cb").start()


def _enhance_prompt_sync_ex(prompt: str, kind: str = "image",
                            allowed_ids: set[str] | None = None,
                            principal: dict | None = None) -> tuple[str, bool]:
    base = (prompt or "").strip()
    if not base:
        return base, False
    ttl = _effective_chat_cache_ttl()
    ckey = _chat_cache_key("enhance", kind, base, principal) if ttl > 0 else ""
    if ckey:
        cached = _chat_cache_get(ckey)
        if cached:
            return cached, True
    kind_zh = "视频（含镜头运动、运镜、光线、节奏与环境音）" if kind == "video" else "图片（含主体细节、构图、光影、质感与风格）"
    inst = (
        f"请将下面的简短{kind_zh}创意扩写润色成一段高质量、画面感强、可直接用于生成的提示词。"
        "保留原意和语言风格，只输出最终润色后的提示词本身，不要任何解释、标题或引号：\n"
        f"{base}"
    )
    try:
        acc = store.pick_account(rotate=True, **({"allowed_ids": allowed_ids} if allowed_ids is not None else {}))
        if not acc:
            return base, False
        kw: dict[str, Any] = {"account_id": acc["id"]}
        if allowed_ids is not None:
            kw["allowed_accounts"] = allowed_ids
        out = "".join(safe_chat_stream(acc["cookies"], inst, acc.get("cookies_exp"), min(60, CFG.chat_timeout), **kw)).strip()
        if not out:
            return base, False
        final = out[:1500]
        if ckey:
            _chat_cache_put(ckey, final, ttl)
        return final, True
    except Exception:
        return base, False


def _enhance_prompt_sync(prompt: str, kind: str = "image",
                         allowed_ids: set[str] | None = None,
                         principal: dict | None = None) -> str:
    text, _ok = _enhance_prompt_sync_ex(prompt, kind, allowed_ids, principal=principal)
    return text


class PromptEnhanceRequest(BaseModel):
    prompt: str
    kind: str = "image"


@app.post("/v1/prompts/enhance")
async def enhance_prompt_endpoint(req: PromptEnhanceRequest, principal: dict = Depends(api_auth)):
    _enforce_endpoint_access(principal, "chat")
    _enforce_model_access(principal, "muse-spark", "muse-spark")
    orig = (req.prompt or "").strip()
    if not orig:
        raise HTTPException(400, "prompt 不能为空")
    kind = "video" if (req.kind or "").strip().lower() == "video" else "image"
    allowed_ids = _principal_allowed_accounts(principal)
    with _apikey_slot(principal), _reserve_credits(principal, "chat") as _cr_res:
        enhanced, ok = await asyncio.to_thread(_enhance_prompt_sync_ex, orig, kind, allowed_ids, principal)
        if ok:
            _commit_reserved_credits(principal, _cr_res, "chat")
    return {"ok": ok, "kind": kind, "original": orig, "enhanced": enhanced}


_S3_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_S3_REGION_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _s3_validate_fields(cfg_like: dict) -> None:
    from urllib.parse import urlsplit
    bucket = str(cfg_like.get("bucket") or "").strip()
    if bucket and not _S3_BUCKET_RE.match(bucket):
        raise HTTPException(400, "S3 Bucket 名称无效（仅允许小写字母、数字、点与连字符，长度 3–63）")
    region = str(cfg_like.get("region") or "").strip()
    if region and not _S3_REGION_RE.match(region):
        raise HTTPException(400, "S3 Region 名称无效")
    pub_base = str(cfg_like.get("public_url_base") or "")
    if pub_base:
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in pub_base):
            raise HTTPException(400, "公开 CDN URL 前缀包含非法控制字符")
        pub_base = pub_base.strip()
    if pub_base:
        if any(ch.isspace() for ch in pub_base):
            raise HTTPException(400, "公开 CDN URL 前缀包含非法空白字符")
        try:
            parsed_pub = urlsplit(pub_base)
        except ValueError:
            raise HTTPException(400, "S3 公开访问地址格式无效") from None
        if parsed_pub.scheme not in ("http", "https") or not parsed_pub.hostname:
            raise HTTPException(400, "公开 CDN URL 前缀仅支持 http:// 或 https://")
        if parsed_pub.username is not None or parsed_pub.password is not None:
            raise HTTPException(400, "公开 CDN URL 前缀不允许内嵌账号密码")
        try:
            pub_port = parsed_pub.port
        except ValueError:
            raise HTTPException(400, "公开 CDN URL 端口无效") from None
        if pub_port is not None and not (1 <= pub_port <= 65535):
            raise HTTPException(400, "公开 CDN URL 端口无效")


def _s3_validate_endpoint(raw_url: str, *, fail_on_dns: bool = False) -> str:
    import ipaddress
    import socket
    from urllib.parse import urlsplit
    raw_in = str(raw_url or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_in):
        raise HTTPException(400, "S3 Endpoint 包含非法控制字符")
    url = raw_in.strip().rstrip("/")
    if not url:
        return ""
    if any(ch.isspace() for ch in url):
        raise HTTPException(400, "S3 Endpoint 包含非法空白字符")
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise HTTPException(400, "S3 Endpoint URL 格式无效") from None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "S3 Endpoint 仅支持 http:// 或 https://")
    if parsed.query or parsed.fragment:
        raise HTTPException(400, "S3 Endpoint 不允许包含查询参数或片段")
    if parsed.username is not None or parsed.password is not None:
        raise HTTPException(400, "S3 Endpoint 不允许内嵌账号密码")
    try:
        raw_port = parsed.port
    except ValueError:
        raise HTTPException(400, "URL 端口无效") from None
    if raw_port is not None and not (1 <= raw_port <= 65535):
        raise HTTPException(400, "URL 端口无效")
    port = raw_port if raw_port is not None else (443 if parsed.scheme == "https" else 80)
    host_low = parsed.hostname.lower().rstrip(".")
    if host_low in ("169.254.169.254", "100.100.100.200", "fd00:ec2::254", "metadata.google.internal"):
        raise HTTPException(400, "禁止访问云元数据地址")
    _nat64_wk = ipaddress.IPv6Network("64:ff9b::/96")
    _nat64_loc = ipaddress.IPv6Network("64:ff9b:1::/48")

    def _bad_s3_ip(ip_val) -> bool:
        if isinstance(ip_val, ipaddress.IPv6Address) and ip_val.ipv4_mapped is not None:
            ip_val = ip_val.ipv4_mapped
        return (
            ip_val.is_link_local or ip_val.is_unspecified or ip_val.is_multicast
            or str(ip_val) in ("169.254.169.254", "100.100.100.200", "fd00:ec2::254")
            or (isinstance(ip_val, ipaddress.IPv6Address) and (ip_val in _nat64_wk or ip_val in _nat64_loc))
        )

    try:
        ip_obj = ipaddress.ip_address(parsed.hostname)
        if _bad_s3_ip(ip_obj):
            raise HTTPException(400, "S3 Endpoint 地址无效")
    except ValueError:
        try:
            infos = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
        except OSError:
            if fail_on_dns:
                raise HTTPException(400, f"无法解析目标域名: {parsed.hostname}") from None
            infos = []
        else:
            if fail_on_dns and not infos:
                raise HTTPException(400, f"无法解析目标域名: {parsed.hostname}")
        for info in infos:
            if _bad_s3_ip(ipaddress.ip_address(info[4][0])):
                raise HTTPException(400, "禁止访问链路本地/元数据/组播地址")
    return url


def _s3_sigv4_put(cfg: dict, object_key: str, data: bytes, content_type: str) -> str:
    import datetime as _dt
    import hmac
    import requests
    from urllib.parse import quote, unquote, urlsplit

    bucket = str(cfg.get("bucket") or "").strip()
    region = str(cfg.get("region") or "auto").strip() or "auto"
    access_key = str(cfg.get("access_key") or "").strip()
    secret_key = str(cfg.get("secret_key") or "").strip()
    object_key = str(object_key or "").lstrip("/")
    _s3_validate_fields({"bucket": bucket, "region": region, "public_url_base": cfg.get("public_url_base") or ""})
    endpoint = _s3_validate_endpoint(str(cfg.get("endpoint_url") or ""), fail_on_dns=True)
    if not (bucket and access_key and secret_key):
        raise ValueError("S3 配置不完整（需 bucket / access_key / secret_key）")
    if not endpoint:
        endpoint = _s3_validate_endpoint(f"https://{bucket}.s3.{region}.amazonaws.com", fail_on_dns=True)
        parsed_ep = urlsplit(endpoint)
        ep_path = quote(unquote(parsed_ep.path), safe="/").rstrip("/")
        put_url = f"{parsed_ep.scheme}://{parsed_ep.netloc}{ep_path}/{quote(object_key, safe='/')}"
    else:
        parsed_ep = urlsplit(endpoint)
        ep_path = quote(unquote(parsed_ep.path), safe="/").rstrip("/")
        put_url = f"{parsed_ep.scheme}://{parsed_ep.netloc}{ep_path}/{quote(bucket, safe='')}/{quote(object_key, safe='/')}"
    parsed = urlsplit(put_url)
    raw_hostname = (parsed.hostname or "").lower()
    if ":" in raw_hostname and not raw_hostname.startswith("["):
        raw_hostname = f"[{raw_hostname}]"
    try:
        p_port = parsed.port
    except ValueError:
        p_port = None
    default_port = 443 if parsed.scheme.lower() == "https" else 80
    host = f"{raw_hostname}:{p_port}" if (p_port and p_port != default_port) else raw_hostname
    canonical_uri = parsed.path or "/"
    now_dt = _dt.datetime.now(_dt.timezone.utc)
    amz_date = now_dt.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now_dt.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(data).hexdigest()

    canonical_headers = (
        f"content-type:{content_type}\n"
        f"host:{host}\n"
        f"x-amz-content-sha256:{payload_hash}\n"
        f"x-amz-date:{amz_date}\n"
    )
    signed_headers = "content-type;host;x-amz-content-sha256;x-amz-date"
    canonical_request = f"PUT\n{canonical_uri}\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = f"AWS4-HMAC-SHA256\n{amz_date}\n{credential_scope}\n{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"

    def _sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    k_date = _sign(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _sign(k_date, region)
    k_service = _sign(k_region, "s3")
    k_signing = _sign(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    auth_hdr = f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, SignedHeaders={signed_headers}, Signature={signature}"
    resp = requests.put(
        put_url,
        data=data,
        timeout=30,
        allow_redirects=False,
        headers={
            "Content-Type": content_type,
            "Host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
            "Authorization": auth_hdr,
        },
    )
    try:
        if resp.status_code not in (200, 201, 204):
            raise RuntimeError(f"S3 上传失败 HTTP {resp.status_code}")
    finally:
        _close_fn = getattr(resp, "close", None)
        if callable(_close_fn):
            _close_fn()
    pub_base = str(cfg.get("public_url_base") or "").strip().rstrip("/")
    return f"{pub_base}/{quote(object_key, safe='/')}" if pub_base else put_url


def _maybe_sync_media_to_s3(filename: str, full_path: str, *,
                            allow_delete_local: bool = True) -> str | None:
    if not hasattr(store, "get_s3"):
        return None
    try:
        s3_cfg = store.get_s3()
        if not s3_cfg.get("enabled") or not s3_cfg.get("bucket"):
            return None
        raw_prefix = s3_cfg.get("prefix")
        prefix = ("muse2api/" if raw_prefix is None else str(raw_prefix)).strip().strip("/")
        object_key = f"{prefix}/{filename}" if prefix else filename
        import mimetypes
        mime, _ = mimetypes.guess_type(filename)
        with open(full_path, "rb") as f:
            data = f.read()
        ext_url = _s3_sigv4_put(s3_cfg, object_key, data, mime or "application/octet-stream")
        if hasattr(store, "set_media_info"):
            store.set_media_info(filename, external_url=ext_url)
        if allow_delete_local and s3_cfg.get("delete_local"):
            try:
                os.remove(full_path)
                _clear_media_thumbnail(filename)
            except OSError:
                pass
        return ext_url
    except Exception as exc:  # noqa: BLE001
        log.warning("S3 同步上传失败 (%s): %s", filename, type(exc).__name__)
        return None


_INCOMING_HOP_VAR: contextvars.ContextVar[int] = contextvars.ContextVar("muse2api_incoming_hop", default=0)


@app.middleware("http")
async def _track_federation_hop(request: Request, call_next):
    raw_hop = str(request.headers.get("x-muse2api-hop") or "").strip()
    try:
        hop = max(0, int(raw_hop)) if raw_hop else 0
    except ValueError:
        hop = 1
    tok = _INCOMING_HOP_VAR.set(hop)
    try:
        return await call_next(request)
    finally:
        _INCOMING_HOP_VAR.reset(tok)


def _forward_to_peer_sync(endpoint: str, payload: dict, timeout: int = 120) -> dict | None:
    if _INCOMING_HOP_VAR.get() >= 1:
        return None
    if not hasattr(store, "list_nodes"):
        return None
    import requests
    nodes = [n for n in store.list_nodes() if n.get("enabled", True)]
    if not nodes:
        return None
    nodes.sort(key=lambda n: (0 if (n.get("status") or {}).get("ok") else 1, -int(n.get("weight") or 1)))
    deadline = time.monotonic() + max(1.0, float(timeout or 120))
    for idx, meta in enumerate(nodes):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        left_cnt = max(1, len(nodes) - idx)
        per_peer_timeout = max(1.0, min(remaining, max(30.0, remaining / left_cnt))) if left_cnt > 1 else max(1.0, remaining)
        raw_node = store.get_node(meta["id"])
        if not raw_node or not raw_node.get("api_key"):
            continue
        raw_base = str(raw_node["base_url"]).rstrip("/")
        try:
            _s3_validate_endpoint(raw_base, fail_on_dns=True)
        except HTTPException:
            log.warning("联邦节点地址校验失败，跳过 (%s)", raw_node.get("name"))
            continue
        url = raw_base + endpoint
        resp = None
        try:
            resp = requests.post(
                url, json=payload, timeout=per_peer_timeout, allow_redirects=False,
                headers={
                    "Authorization": f"Bearer {raw_node['api_key']}",
                    "Content-Type": "application/json",
                    "X-Muse2api-Hop": "1",
                },
            )
            if 200 <= resp.status_code < 300:
                data = resp.json()
                if isinstance(data, dict):
                    return data
        except Exception as exc:  # noqa: BLE001
            log.warning("联邦节点转发失败 (%s): %s", raw_node.get("name"), type(exc).__name__)
        finally:
            _close_response(resp)
    return None


# ------------------------- 生图 -------------------------
def _image_item(req: ImageRequest, res: dict) -> dict:
    raw_ext_url = str(res.get("external_url") or "").strip()
    safe_ext_url = raw_ext_url if raw_ext_url.startswith(("http://", "https://")) else ""
    raw_res_url = str(res.get("url") or "").strip()
    safe_res_url = raw_res_url if raw_res_url.startswith(("http://", "https://")) else ""
    item = {"revised_prompt": req.prompt, "url": safe_ext_url or safe_res_url or media_url(res["filename"]),
            "size": req.size or "auto", "kind": res["kind"], "bytes": res["size"]}
    if req.response_format == "b64_json":
        fpath = res.get("path") or os.path.join(CFG.media_dir, res["filename"])
        try:
            with open(fpath, "rb") as f:
                item["b64_json"] = base64.b64encode(f.read()).decode()
        except FileNotFoundError:
            raise HTTPException(404, "图片文件已被清理或不存在") from None
        item.pop("url", None)
    return item


def _image_response(req: ImageRequest, res: dict | list[dict]) -> dict:
    items = [_image_item(req, r) for r in res] if isinstance(res, list) else [_image_item(req, res)]
    return {"created": int(time.time()), "data": items}


async def _generate_images_batch(req: ImageRequest, prompt: str, ref_images: list[str],
                                 timeout: int, allowed_ids: set[str] | None,
                                 principal) -> tuple[list[dict], str | None]:
    count = max(1, min(int(req.n or 1), 4))
    gen_kw: dict[str, Any] = {"reference_images": ref_images}
    if allowed_ids is not None:
        gen_kw["allowed_ids"] = allowed_ids
    if count == 1:
        res, acc_id = await asyncio.to_thread(_run_generation, prompt, "image", timeout, **gen_kw)
        return [res], acc_id
    results = await asyncio.gather(
        *(asyncio.to_thread(_run_generation, prompt, "image", timeout, **gen_kw) for _ in range(count)),
        return_exceptions=True,
    )
    ok_results: list[dict] = []
    first_acc: str | None = None
    first_err: BaseException | None = None
    for outcome in results:
        if isinstance(outcome, BaseException):
            if first_err is None:
                first_err = outcome
        else:
            res, acc_id = outcome
            ok_results.append(res)
            if first_acc is None:
                first_acc = acc_id
    if not ok_results:
        raise first_err or MuseGenerationError("生图失败")
    return ok_results, first_acc


def _generic_upload_mime(mime: str) -> bool:
    """multipart 上传常见的笼统类型（交给文件头识别）以及别名写法。"""
    return mime in ("application/octet-stream", "binary/octet-stream") or mime in (
        "image/jpg", "audio/mp3", "audio/x-wav", "audio/wave", "audio/x-m4a",
        "audio/m4a", "audio/x-flac", "audio/x-aac", "video/x-m4v")


def _prepare_reference_images(images: list[str]) -> list[str]:
    """Validate and snapshot all sources before a task is accepted."""
    prepared = []
    total_bytes = 0
    for index, image in enumerate(images):
        try:
            b64, mime = engine._normalize_image(image)
            b64_clean = b64.strip()
            if len(b64_clean) > ((MAX_REFERENCE_IMAGE_BYTES + 2) // 3) * 4 + 4:
                raise MuseGenerationError("参考素材超过大小限制")
            pad = 2 if b64_clean.endswith("==") else (1 if b64_clean.endswith("=") else 0)
            decoded_len = (len(b64_clean) * 3) // 4 - pad
            if decoded_len <= 0:
                raise ValueError("empty base64 payload")
        except (RefImageSafetyError, MuseGenerationError, binascii.Error, ValueError) as exc:
            raise HTTPException(400, f"images[{index}]: {exc}") from exc
        total_bytes += decoded_len
        if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
            raise HTTPException(
                400, f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // (1024 * 1024)} MiB 限制")
        prepared.append(f"data:{mime};base64,{b64}")
    return prepared


def _queue_image(req: ImageRequest, prompt: str, reference_images: list[str],
                 idempotency_key: str | None = None,
                 allowed_ids: set[str] | None = None,
                 api_key_id: str | None = None,
                 principal: dict | None = None,
                 raw_request_hash: str | None = None,
                 charge_image_credit: bool = False):
    """Opt-in polling avoids reverse-proxy timeouts; no generation is repeated by polling."""
    idem_key = _parse_idempotency_key(idempotency_key) if idempotency_key else ""
    key_scope = api_key_id or "master"
    key_hash = hashlib.sha256(f"{key_scope}:{idem_key}".encode()).hexdigest() if idem_key else None
    request_hash = raw_request_hash or hashlib.sha256(json.dumps(
        {"request": req.model_dump(by_alias=True), "references": reference_images},
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    default_cb = str((principal or {}).get("default_callback_url") or "").strip() if isinstance(principal, dict) and not principal.get("is_master") else ""
    callback_url = str(req.callback_url or "").strip() or default_cb or None
    if callback_url:
        callback_url = _validate_webhook_url(callback_url)
    with IMAGE_TASK_LOCK:
        tasks = store.snapshot_tasks() if hasattr(store, "snapshot_tasks") else list(store.tasks.values())
        if key_hash:
            now_idem = int(time.time())
            for existing in tasks:
                if existing.get("image_request_key") == key_hash and existing.get("status") not in ("failed", "cancelled"):
                    if (now_idem - int(existing.get("created_at") or 0)) > int(_IDEMPOTENCY_TTL_SEC):
                        continue
                    if existing.get("image_request_hash") != request_hash:
                        raise HTTPException(409, "Idempotency-Key reused with different request")
                    return JSONResponse(status_code=202, headers={"X-Idempotency-Replayed": "true"}, content={
                        "id": existing["id"], "task_id": existing["id"],
                        "object": "image.task", "status": existing["status"],
                        "progress": existing.get("progress", 0),
                        "created_at": existing["created_at"]})
        with _API_KEY_CONC_LOCK:
            if principal is not None:
                _check_apikey_queue_concurrency_locked(principal)
            # ponytail: one Chromium worker; cap admission instead of adding a broker.
            if sum(t.get("kind") == "image" and t.get("status") in ("queued", "processing")
                   for t in tasks) >= 8:
                raise HTTPException(429, "Image queue is full; retry later")
            charged_img_cost = 0
            if charge_image_credit and isinstance(principal, dict) and not principal.get("is_master"):
                _charge_credits(principal, "image", count=1)
                charged_img_cost = _credit_weights().get("image", 1)
            try:
                task = store.create_task("image", req.prompt)
            except Exception:
                if charged_img_cost > 0 and isinstance(principal, dict) and principal.get("id"):
                    store.refund_api_key_credits(principal["id"], charged_img_cost)
                raise
            tid = task["id"]
            stop_ev = threading.Event()
            with _TASK_STOP_LOCK:
                _TASK_STOP_EVENTS[tid] = stop_ev
            store.update_task(tid, api_prompt=prompt, size=req.size,
                              model=resolve_model(req.model, default="muse-image"),
                              n=max(1, min(int(req.n or 1), 4)),
                              enhance_prompt=bool(req.enhance_prompt),
                              callback_url=callback_url,
                              response_format=req.response_format, progress=0, queue_elapsed=0.0,
                              image_request_key=key_hash, image_request_hash=request_hash,
                              api_key_id=api_key_id,
                              credits_charged=charged_img_cost,
                              credits_refunded=False)
            if idem_key:
                _idempotency_set(key_scope, "image", idem_key, tid)

    def worker():
        timing = TaskTiming(store, tid)
        t0 = time.monotonic()
        resolved_model = resolve_model(req.model, default="muse-image")
        def _on_acquired():
            timing.acquired()
            if hasattr(store, "update_task_if_active"):
                if store.update_task_if_active(tid, progress=5) is None:
                    return
            else:
                store.update_task(tid, progress=5)
            _publish_admin_event("task_updated", {"task_id": tid, "kind": "image", "status": "processing", "progress": 5})
        def _on_progress(p):
            if hasattr(store, "update_task_if_active"):
                if store.update_task_if_active(tid, progress=p) is None:
                    return
            else:
                store.update_task(tid, progress=p)
            _publish_admin_event("task_updated", {"task_id": tid, "kind": "image", "status": "processing", "progress": p})
        try:
            if stop_ev.is_set():
                raise MuseCancelledError("任务已手动取消")
            gen_kw = {}
            if allowed_ids is not None:
                gen_kw["allowed_ids"] = allowed_ids
            res, acc_id = _run_generation(
                prompt, "image", req.timeout or CFG.image_timeout,
                reference_images=reference_images,
                on_progress=_on_progress,
                on_acquired=_on_acquired, on_account=timing.account,
                on_queue=timing.queued, on_error=timing.error,
                stop_event=stop_ev, **gen_kw)
            if stop_ev.is_set():
                raise MuseCancelledError("任务已手动取消")
            # Store only media metadata, not large base64 payloads or reference credentials.
            fpath = res.get("path") or os.path.join(CFG.media_dir, res["filename"])
            ext_url = _maybe_sync_media_to_s3(
                res["filename"], fpath,
                allow_delete_local=(req.response_format != "b64_json"),
            )
            if stop_ev.is_set():
                raise MuseCancelledError("任务已手动取消")
            img_url = ext_url or media_url(res["filename"])
            fin = timing.finish()
            res_payload = {**{k: res[k] for k in ("filename", "size", "kind")},
                           "bytes": res["size"], "url": img_url}
            if ext_url:
                res_payload["external_url"] = ext_url
            updated_done = (
                store.update_task_if_active(
                    tid, status="completed", progress=100, account=acc_id,
                    model=resolved_model, **fin, url=img_url, result=res_payload,
                )
                if hasattr(store, "update_task_if_active")
                else store.update_task(
                    tid, status="completed", progress=100, account=acc_id,
                    model=resolved_model, **fin, url=img_url, result=res_payload,
                )
            )
            if updated_done is None:
                raise MuseCancelledError("任务已手动取消")
            if hasattr(store, "set_media_info"):
                _disp_model = (req.model or "").strip() if (req.model or "").strip().lower() in _MODEL_MAP else resolved_model
                store.set_media_info(res["filename"], prompt=req.prompt, model=_disp_model,
                                     account=acc_id or "", elapsed=time.monotonic() - t0, task_id=tid)
            _record_usage("image", resolved_model,
                          {"is_master": not api_key_id, "id": api_key_id}, acc_id, True, t0)
            _emit_webhook("task_completed", {"task_id": tid, "kind": "image", "account": acc_id,
                                             "url": img_url, "prompt": req.prompt[:160]})
            _publish_admin_event("task_updated", {"task_id": tid, "kind": "image", "status": "completed", "progress": 100, "url": img_url})
            _fire_task_callback(callback_url, {"task_id": tid, "kind": "image", "status": "completed",
                                               "url": img_url, "prompt": req.prompt[:160]})
        except MuseCancelledError as exc:
            if hasattr(store, "update_task_if_active"):
                store.update_task_if_active(tid, status="cancelled", error=str(exc), **timing.finish())
            else:
                store.update_task(tid, status="cancelled", error=str(exc), **timing.finish())
            if hasattr(store, "mark_task_credits_refunded"):
                store.mark_task_credits_refunded(tid)
            _publish_admin_event("task_updated", {"task_id": tid, "kind": "image", "status": "cancelled", "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            if stop_ev.is_set():
                if hasattr(store, "update_task_if_active"):
                    store.update_task_if_active(tid, status="cancelled", error="任务已手动取消", **timing.finish())
                else:
                    store.update_task(tid, status="cancelled", error="任务已手动取消", **timing.finish())
                if hasattr(store, "mark_task_credits_refunded"):
                    store.mark_task_credits_refunded(tid)
                _publish_admin_event("task_updated", {"task_id": tid, "kind": "image", "status": "cancelled", "error": "任务已手动取消"})
                return
            if hasattr(store, "update_task_if_active"):
                store.update_task_if_active(tid, status="failed", error=str(exc), **timing.finish())
            else:
                store.update_task(tid, status="failed", error=str(exc), **timing.finish())
            if hasattr(store, "mark_task_credits_refunded"):
                store.mark_task_credits_refunded(tid)
            _record_usage("image", resolved_model,
                          {"is_master": not api_key_id, "id": api_key_id}, None, False, t0,
                          error_category=_classify_error_category(exc))
            _emit_webhook("task_failed", {"task_id": tid, "kind": "image",
                                          "error": str(exc)[:300], "prompt": req.prompt[:160]})
            _publish_admin_event("task_updated", {"task_id": tid, "kind": "image", "status": "failed", "error": str(exc)[:300]})
            _fire_task_callback(callback_url, {"task_id": tid, "kind": "image", "status": "failed",
                                               "error": str(exc)[:300]})
        finally:
            with _TASK_STOP_LOCK:
                _TASK_STOP_EVENTS.pop(tid, None)

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse(status_code=202, content={
        "id": tid, "task_id": tid, "object": "image.task", "status": "queued",
        "progress": 0, "created_at": task["created_at"]})


@app.post("/v1/images/tasks")
def create_image_task(req: ImageRequest,
                      idempotency_key: str | None = Header(default=None),
                      principal: dict = Depends(api_auth)):
    _enforce_endpoint_access(principal, "image")
    _enforce_model_access(principal, req.model, resolve_model(req.model, default="muse-image"))
    allowed_ids = _principal_allowed_accounts(principal)
    refs = _prepare_reference_images(_image_references(req))
    api_key_id = principal.get("id") if isinstance(principal, dict) else None
    raw_req_hash = hashlib.sha256(json.dumps(
        {"request": req.model_dump(by_alias=True), "references": refs},
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    # Check idempotency hit before prompt enhancement to avoid nondeterministic 409 mismatch
    idem_key = _parse_idempotency_key(idempotency_key) if idempotency_key else ""
    if idem_key:
        key_scope = api_key_id or "master"
        cached_tid = _idempotency_get(key_scope, "image", idem_key)
        if cached_tid:
            existing = store.get_task(cached_tid)
            if existing and existing.get("status") not in ("failed", "cancelled") and str(existing.get("api_key_id") or "master") == str(key_scope):
                if existing.get("image_request_hash") and existing.get("image_request_hash") != raw_req_hash:
                    raise HTTPException(409, "Idempotency-Key reused with different request")
                return JSONResponse(status_code=202, headers={"X-Idempotency-Replayed": "true"}, content={
                    "id": existing["id"], "task_id": existing["id"],
                    "object": "image.task", "status": existing["status"],
                    "progress": existing.get("progress", 0),
                    "created_at": existing["created_at"]})
        key_hash = hashlib.sha256(f"{key_scope}:{idem_key}".encode()).hexdigest()
        with IMAGE_TASK_LOCK:
            tasks = store.snapshot_tasks() if hasattr(store, "snapshot_tasks") else list(store.tasks.values())
            now_idem = int(time.time())
            for existing in tasks:
                if existing.get("image_request_key") == key_hash and existing.get("status") not in ("failed", "cancelled"):
                    if (now_idem - int(existing.get("created_at") or 0)) > int(_IDEMPOTENCY_TTL_SEC):
                        continue
                    if existing.get("image_request_hash") != raw_req_hash:
                        raise HTTPException(409, "Idempotency-Key reused with different request")
                    _idempotency_set(key_scope, "image", idem_key, existing["id"])
                    return JSONResponse(status_code=202, headers={"X-Idempotency-Replayed": "true"}, content={
                        "id": existing["id"], "task_id": existing["id"],
                        "object": "image.task", "status": existing["status"],
                        "progress": existing.get("progress", 0),
                        "created_at": existing["created_at"]})
    if req.enhance_prompt:
        req.prompt = _enhance_prompt_sync(req.prompt, "image", allowed_ids, principal=principal)
    return _queue_image(req, build_image_prompt(req, _reference_kinds(refs)), refs, idem_key or None,
                        allowed_ids=allowed_ids,
                        api_key_id=api_key_id,
                        principal=principal,
                        raw_request_hash=raw_req_hash,
                        charge_image_credit=True)


def _filter_tasks_for_principal(kind: str, principal: dict, limit: int = 20, status: str = "") -> list[dict]:
    safe_limit = _clamp_query_int(limit, 20, 1, 100)
    st_want = str(status or "").strip().lower()
    if st_want in ("succeeded", "success", "done"):
        st_want = "completed"
    elif st_want == "running":
        st_want = "processing"
    elif st_want == "pending":
        st_want = "queued"
    elif st_want == "error":
        st_want = "failed"
    is_master = (not isinstance(principal, dict)) or bool(principal.get("is_master"))
    kid = "" if is_master else str(principal.get("id") or "")
    out: list[dict] = []
    all_tasks = sorted(
        (store.snapshot_tasks() if hasattr(store, "snapshot_tasks") else list(store.tasks.values())),
        key=lambda t: t.get("created_at") or 0,
        reverse=True,
    )
    for t in all_tasks:
        tkind = t.get("kind") or ""
        if tkind != kind:
            continue
        if not is_master and str(t.get("api_key_id") or "") != kid:
            continue
        cur_st = str(t.get("status") or "").lower()
        norm_st = "completed" if cur_st in ("succeeded", "success", "done") else cur_st
        if st_want and norm_st != st_want:
            continue
        row = dict(t)
        row["status"] = norm_st
        if kind == "video":
            row["request_id"] = row.get("id")
            vurl = row.get("url") or (row.get("result") or {}).get("url") if isinstance(row.get("result"), dict) else row.get("url")
            if vurl:
                row["url"] = vurl
                row.setdefault("video", {"url": vurl})
        out.append(row)
        if len(out) >= safe_limit:
            break
    return out


@app.get("/v1/images/tasks")
def list_image_tasks(limit: Annotated[int, Query(ge=1, le=100)] = 20, status: str = "", principal: dict = Depends(api_auth_readonly)):
    return {"object": "list", "data": _filter_tasks_for_principal("image", principal, limit=limit, status=status)}


@app.get("/v1/images/tasks/{task_id}")
def get_image_task(task_id: str, principal: dict = Depends(api_auth_readonly)):
    task = store.get_task(task_id)
    if not task or task.get("kind") != "image":
        raise HTTPException(404, "image task 不存在")
    _check_task_key_access(principal, task)
    out = dict(task)
    if out.get("status") == "completed":
        req = ImageRequest(prompt=out["prompt"], size=out.get("size"),
                           response_format=out.get("response_format") or "url")
        out.update(_image_response(req, out["result"]))
    return out


@app.post("/v1/images/tasks/{task_id}/cancel")
def cancel_image_task(task_id: str, principal: dict = Depends(api_auth_readonly)):
    task = store.get_task(task_id)
    if not task or task.get("kind") != "image":
        raise HTTPException(404, "image task 不存在")
    _check_task_key_access(principal, task)
    updated = _cancel_task(task_id)
    return {"ok": True, "id": task_id, "status": updated.get("status", "cancelled")}


@app.delete("/v1/images/tasks/{task_id}")
def delete_image_task(task_id: str, principal: dict = Depends(api_auth_readonly)):
    task = store.get_task(task_id)
    if not task or task.get("kind") != "image":
        raise HTTPException(404, "image task 不存在")
    _check_task_key_access(principal, task)
    try:
        deleted = store.delete_task(task_id)
    except ActiveTaskError:
        raise HTTPException(409, "排队或处理中的任务不能删除，请先取消") from None
    if not deleted:
        raise HTTPException(404, "image task 不存在")
    return {"id": task_id, "object": "image.task.deleted", "deleted": True}


@app.post("/v1/images/generations")
async def images_generations(req: ImageRequest, principal: dict = Depends(api_auth)):
    _enforce_endpoint_access(principal, "image")
    resolved_model = resolve_model(req.model, default="muse-image")
    _enforce_model_access(principal, req.model, resolved_model)
    allowed_ids = _principal_allowed_accounts(principal)
    ref_images = await asyncio.to_thread(
        _prepare_reference_images, _image_references(req))
    if req.enhance_prompt:
        req.prompt = await asyncio.to_thread(_enhance_prompt_sync, req.prompt, "image", allowed_ids, principal)

    prompt = build_image_prompt(req, _reference_kinds(ref_images))
    timeout = req.timeout or CFG.image_timeout
    if req.async_:
        return _queue_image(req, prompt, ref_images,
                            allowed_ids=allowed_ids,
                            api_key_id=principal.get("id") if isinstance(principal, dict) else None,
                            principal=principal,
                            charge_image_credit=True)
    _accs_snap = store.snapshot_accounts() if hasattr(store, "snapshot_accounts") else list(store.accounts)
    if allowed_ids is None and not any(a.get("enabled", True) and a.get("cookies") for a in _accs_snap) and any(n.get("enabled", True) for n in store.list_nodes()):
        img_cnt = max(1, min(int(req.n or 1), 4))
        with _apikey_slot(principal), _reserve_credits(principal, "image", count=img_cnt) as _cr_res:
            fwd_payload = req.model_dump(by_alias=True, exclude_none=True)
            if req.enhance_prompt:
                fwd_payload["enhance_prompt"] = False
            peer_res = await asyncio.to_thread(_forward_to_peer_sync, "/images/generations", fwd_payload, timeout)
            if isinstance(peer_res, dict) and isinstance(peer_res.get("data"), list) and len(peer_res["data"]) > 0:
                charged_n = min(img_cnt, len(peer_res["data"]))
                _commit_reserved_credits(principal, _cr_res, "image", count=charged_n)
                _record_usage("image", resolved_model, principal, None, True)
                return peer_res
    t0 = time.monotonic()
    if isinstance(principal, dict) and not principal.get("is_master"):
        if not any(a.get("enabled", True) and a.get("cookies") and (allowed_ids is None or a.get("id") in allowed_ids) for a in _accs_snap):
            raise HTTPException(400, "当前 API Key 绑定的可用账号为空" if allowed_ids is not None else "没有可用账号，请先在管理页面导入 cookie")
    try:
        img_req_n = max(1, min(int(req.n or 1), 4))
        with _apikey_slot(principal), _reserve_credits(principal, "image", count=img_req_n) as _cr_res:
            results, acc_id = await _generate_images_batch(
                req, prompt, ref_images, timeout, allowed_ids, principal)
            elapsed_s = time.monotonic() - t0
            if hasattr(store, "set_media_info"):
                _disp_model = (req.model or "").strip() if (req.model or "").strip().lower() in _MODEL_MAP else resolved_model
                for _item_res in results:
                    if isinstance(_item_res, dict) and _item_res.get("filename"):
                        store.set_media_info(_item_res["filename"], prompt=req.prompt,
                                             model=_disp_model, account=acc_id or "", elapsed=elapsed_s)
                        fpath = _item_res.get("path") or os.path.join(CFG.media_dir, _item_res["filename"])
                        ext_url = await asyncio.to_thread(
                            _maybe_sync_media_to_s3,
                            _item_res["filename"], fpath,
                            allow_delete_local=(req.response_format != "b64_json"),
                        )
                        if ext_url:
                            _item_res["external_url"] = ext_url
            resp = _image_response(req, results)
            _commit_reserved_credits(principal, _cr_res, "image", count=len(results))
        _record_usage("image", resolved_model, principal, acc_id, True, t0)
    except HTTPException:
        raise
    except MuseAuthError as exc:
        _record_usage("image", resolved_model, principal, None, False, t0, error_category=_classify_error_category(exc))
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        _record_usage("image", resolved_model, principal, None, False, t0, error_category=_classify_error_category(exc))
        raise HTTPException(502, str(exc)) from exc
    if req.response_format == "b64_json" and hasattr(store, "get_s3") and store.get_s3().get("delete_local"):
        for _item_res in results:
            if isinstance(_item_res, dict) and _item_res.get("external_url") and _item_res.get("filename"):
                fpath = _item_res.get("path") or os.path.join(CFG.media_dir, _item_res["filename"])
                try:
                    os.remove(fpath)
                except OSError:
                    pass
    return resp


@app.post("/v1/images/edits")
async def images_edits(request: Request, principal: dict = Depends(api_auth)):
    """OpenAI 兼容的图生图/图像编辑接口，兼容 multipart/form-data 与 application/json。"""
    content_type = request.headers.get("content-type", "").lower()
    prompt = ""
    model = "muse-image"
    size = None
    aspect_ratio = None
    response_format = "url"
    timeout = None
    ref_image_data: list[str] = []
    async_mode = False
    enhance_prompt_val = False
    callback_url_val: str | None = None

    if "multipart/form-data" in content_type:
        try:
            form = await request.form(
                max_files=MAX_REFERENCE_IMAGES,
                max_fields=20,
                max_part_size=MAX_REFERENCE_IMAGE_BYTES + 1024)
        except Exception as exc:
            raise HTTPException(400, f"multipart 表单解析失败: {type(exc).__name__}") from None
        async_mode = str(form.get("async", False)).strip().lower() in ("1", "true", "yes", "on")
        enhance_prompt_val = str(form.get("enhance_prompt", False)).strip().lower() in ("1", "true", "yes", "on")
        raw_cb = form.get("callback_url")
        if raw_cb and not hasattr(raw_cb, "read"):
            callback_url_val = str(raw_cb).strip() or None
        prompt = form.get("prompt") or ""
        if hasattr(prompt, "read"):
            raise HTTPException(400, "prompt 必须是文本字段")
        model = form.get("model") or "muse-image"
        size = form.get("size")
        aspect_ratio = form.get("aspect_ratio")
        response_format = form.get("response_format") or "url"
        timeout_val = form.get("timeout")
        n_val = form.get("n")
        n_count = 1
        for _fname, _fval in (
            ("model", model),
            ("size", size),
            ("aspect_ratio", aspect_ratio),
            ("response_format", response_format),
            ("timeout", timeout_val),
            ("n", n_val),
        ):
            if hasattr(_fval, "read"):
                raise HTTPException(400, f"{_fname} 必须是文本字段")
        if timeout_val:
            try:
                timeout = int(timeout_val)
            except (TypeError, ValueError):
                raise HTTPException(400, f"timeout 不是有效整数: {str(timeout_val)[:50]}") from None
        if n_val is not None and str(n_val).strip() != "":
            try:
                n_count = int(n_val)
            except (TypeError, ValueError):
                raise HTTPException(400, f"n 不是有效整数: {str(n_val)[:50]}") from None
            if n_count < 1 or n_count > 4:
                raise HTTPException(400, "n 必须在 1 到 4 之间")
        # image 可重复提交；video / audio / file 同样可重复，按字段顺序排在 image 之后
        img_fields = [(name, value) for name in ("image", "image[]", "video", "audio", "file")
                      for value in form.getlist(name)]
        if len(img_fields) > MAX_REFERENCE_IMAGES:
            raise HTTPException(400, f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {len(img_fields)} 个）")
        total_upload_bytes = 0
        mib = 1024 * 1024
        for index, (name, img_field) in enumerate(img_fields):
            if img_field and hasattr(img_field, "read"):
                ref_mime = (getattr(img_field, "content_type", "") or "").split(";", 1)[0].strip().lower()
                if ref_mime and ref_mime not in REFERENCE_MIME_EXT and not _generic_upload_mime(ref_mime):
                    raise HTTPException(400, f"{name}[{index}] 文件类型不受支持（{ref_mime}）")
                content = await img_field.read(MAX_REFERENCE_IMAGE_BYTES + 1)
                if len(content) > MAX_REFERENCE_IMAGE_BYTES:
                    raise HTTPException(400, f"{name}[{index}] 超过 {MAX_REFERENCE_IMAGE_BYTES // mib} MiB 限制")
                total_upload_bytes += len(content)
                if total_upload_bytes > MAX_REFERENCE_TOTAL_BYTES:
                    raise HTTPException(400, f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // mib} MiB 限制")
                ref_mime = ref_mime or "application/octet-stream"
                ref_image_data.append(
                    f"data:{ref_mime};base64,{base64.b64encode(content).decode('ascii')}")
            elif isinstance(img_field, str) and img_field.strip():
                ref_image_data.append(img_field.strip())
            else:
                raise HTTPException(400, f"{name}[{index}] 不是有效素材引用")
    else:
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "请求体不是有效的 JSON") from None
        if not isinstance(body, dict):
            raise HTTPException(400, "JSON 请求体必须是对象")
        async_mode = body.get("async", False)
        enhance_prompt_val = bool(body.get("enhance_prompt", False))
        callback_url_val = str(body.get("callback_url") or "").strip() or None
        prompt = body.get("prompt") or ""
        model = body.get("model") or "muse-image"
        size = body.get("size")
        aspect_ratio = body.get("aspect_ratio")
        response_format = body.get("response_format") or "url"
        timeout = body.get("timeout")
        n_count = _parse_strict_int(body.get("n"), "n", 1, min_val=1, max_val=4)
        raw_images = body.get("images")
        if raw_images is not None and not isinstance(raw_images, list):
            raise HTTPException(400, "images 必须是数组")
        legacy = [body.get("reference_image"), body.get("image_url"), body.get("image")]
        ref_image_data = _reference_list(raw_images, legacy, "images", {
            name: body.get(name) for name in ("videos", "audios", "files")})

    if not prompt:
        prompt = "参考此图片并进行生图创作"

    try:
        req_obj = ImageRequest(
            prompt=prompt if isinstance(prompt, str) else str(prompt),
            model=model if isinstance(model, str) else "muse-image",
            n=max(1, min(int(n_count or 1), 4)),
            size=size if isinstance(size, str) else None,
            aspect_ratio=aspect_ratio if isinstance(aspect_ratio, str) else None,
            response_format=response_format if isinstance(response_format, str) else "url",
            timeout=timeout,
            images=ref_image_data,
            enhance_prompt=enhance_prompt_val,
            callback_url=callback_url_val,
            **{"async": async_mode}
        )
    except ValidationError as exc:
        raise HTTPException(400, f"参数校验失败: {exc.errors()[0].get('loc')} {exc.errors()[0].get('msg')}") from None
    _enforce_endpoint_access(principal, "image")
    resolved_model = resolve_model(req_obj.model, default="muse-image")
    _enforce_model_access(principal, req_obj.model, resolved_model)
    allowed_ids = _principal_allowed_accounts(principal)
    ref_image_data = await asyncio.to_thread(
        _prepare_reference_images, ref_image_data)
    if req_obj.enhance_prompt:
        req_obj.prompt = await asyncio.to_thread(_enhance_prompt_sync, req_obj.prompt, "image", allowed_ids, principal)
    full_prompt = build_image_prompt(req_obj, _reference_kinds(ref_image_data))
    gen_timeout = req_obj.timeout or CFG.image_timeout
    if req_obj.async_:
        return _queue_image(req_obj, full_prompt, ref_image_data,
                            allowed_ids=allowed_ids,
                            api_key_id=principal.get("id") if isinstance(principal, dict) else None,
                            principal=principal,
                            charge_image_credit=True)
    _accs_snap = store.snapshot_accounts() if hasattr(store, "snapshot_accounts") else list(store.accounts)
    if allowed_ids is None and not any(a.get("enabled", True) and a.get("cookies") for a in _accs_snap) and any(n.get("enabled", True) for n in store.list_nodes()):
        img_cnt = max(1, min(int(req_obj.n or 1), 4))
        with _apikey_slot(principal), _reserve_credits(principal, "image", count=img_cnt) as _cr_res:
            fwd_payload = req_obj.model_dump(by_alias=True, exclude_none=True)
            fwd_payload["images"] = ref_image_data
            if req_obj.enhance_prompt:
                fwd_payload["enhance_prompt"] = False
            peer_res = await asyncio.to_thread(
                _forward_to_peer_sync, "/images/edits",
                fwd_payload, gen_timeout,
            )
            if isinstance(peer_res, dict) and isinstance(peer_res.get("data"), list) and len(peer_res["data"]) > 0:
                charged_n = min(img_cnt, len(peer_res["data"]))
                _commit_reserved_credits(principal, _cr_res, "image", count=charged_n)
                _record_usage("image", resolved_model, principal, None, True)
                return peer_res
    t0 = time.monotonic()
    if isinstance(principal, dict) and not principal.get("is_master"):
        if not any(a.get("enabled", True) and a.get("cookies") and (allowed_ids is None or a.get("id") in allowed_ids) for a in _accs_snap):
            raise HTTPException(400, "当前 API Key 绑定的可用账号为空" if allowed_ids is not None else "没有可用账号，请先在管理页面导入 cookie")
    try:
        img_req_n = max(1, min(int(req_obj.n or 1), 4))
        with _apikey_slot(principal), _reserve_credits(principal, "image", count=img_req_n) as _cr_res:
            results, acc_id = await _generate_images_batch(
                req_obj, full_prompt, ref_image_data, gen_timeout, allowed_ids, principal)
            elapsed_s = time.monotonic() - t0
            if hasattr(store, "set_media_info"):
                _disp_model = (req_obj.model or "").strip() if (req_obj.model or "").strip().lower() in _MODEL_MAP else resolved_model
                for _item_res in results:
                    if isinstance(_item_res, dict) and _item_res.get("filename"):
                        store.set_media_info(_item_res["filename"], prompt=req_obj.prompt,
                                             model=_disp_model, account=acc_id or "", elapsed=elapsed_s)
                        fpath = _item_res.get("path") or os.path.join(CFG.media_dir, _item_res["filename"])
                        ext_url = await asyncio.to_thread(
                            _maybe_sync_media_to_s3,
                            _item_res["filename"], fpath,
                            allow_delete_local=(req_obj.response_format != "b64_json"),
                        )
                        if ext_url:
                            _item_res["external_url"] = ext_url
            resp = _image_response(req_obj, results)
            _commit_reserved_credits(principal, _cr_res, "image", count=len(results))
        _record_usage("image", resolved_model, principal, acc_id, True, t0)
    except HTTPException:
        raise
    except MuseAuthError as exc:
        _record_usage("image", resolved_model, principal, None, False, t0, error_category=_classify_error_category(exc))
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        _record_usage("image", resolved_model, principal, None, False, t0, error_category=_classify_error_category(exc))
        raise HTTPException(502, str(exc)) from exc

    if req_obj.response_format == "b64_json" and hasattr(store, "get_s3") and store.get_s3().get("delete_local"):
        for _item_res in results:
            if isinstance(_item_res, dict) and _item_res.get("external_url") and _item_res.get("filename"):
                fpath = _item_res.get("path") or os.path.join(CFG.media_dir, _item_res["filename"])
                try:
                    os.remove(fpath)
                except OSError:
                    pass
    return resp


# ------------------------- 生视频（异步任务） -------------------------
async def _parse_video_request(request: Request) -> VideoRequest:
    content_type = request.headers.get("content-type", "").lower()
    if "multipart/form-data" in content_type:
        try:
            form = await request.form(
                max_files=MAX_REFERENCE_IMAGES * 2,
                max_fields=40,
                max_part_size=MAX_REFERENCE_IMAGE_BYTES + 1024)
        except Exception as exc:
            raise HTTPException(400, f"multipart 表单解析失败: {type(exc).__name__}") from None

        def _text_field(name: str, default: str | None = None) -> str | None:
            val = form.get(name)
            if val is None:
                return default
            if hasattr(val, "read"):
                raise HTTPException(400, f"{name} 必须是文本字段")
            s = str(val).strip()
            return s if s else default

        def _int_field(name: str) -> int | None:
            raw = _text_field(name)
            if raw is None:
                return None
            try:
                fval = float(raw)
                if not math.isfinite(fval):
                    raise ValueError("non-finite")
                return int(fval)
            except (TypeError, ValueError, OverflowError):
                raise HTTPException(400, f"{name} 不是有效整数: {raw[:40]}") from None

        primary_img_fields = [
            (name, value)
            for name in ("input_reference", "first_frame", "last_frame", "image", "image[]")
            for value in form.getlist(name)
        ]
        # infinite-canvas 的 openai-multimodal-video 会同时附带 first_frame/image[] 与 images 副本，仅在无主字段时回退读取 images。
        if not primary_img_fields:
            primary_img_fields = [("images", value) for value in form.getlist("images")]
        media_extra_fields = [
            (name, value)
            for name in ("video", "video[]", "audio", "audio[]", "file")
            for value in form.getlist(name)
        ]
        img_fields = primary_img_fields + media_extra_fields
        if len(img_fields) > MAX_REFERENCE_IMAGES:
            raise HTTPException(400, f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {len(img_fields)} 个）")
        refs_img: list[str] = []
        refs_vid: list[str] = []
        refs_aud: list[str] = []
        refs_file: list[str] = []
        total_upload_bytes = 0
        mib = 1024 * 1024
        for index, (name, field_val) in enumerate(img_fields):
            if field_val and hasattr(field_val, "read"):
                ref_mime = (getattr(field_val, "content_type", "") or "").split(";", 1)[0].strip().lower()
                if ref_mime and ref_mime not in REFERENCE_MIME_EXT and not _generic_upload_mime(ref_mime):
                    raise HTTPException(400, f"{name}[{index}] 文件类型不受支持（{ref_mime}）")
                content = await field_val.read(MAX_REFERENCE_IMAGE_BYTES + 1)
                if len(content) > MAX_REFERENCE_IMAGE_BYTES:
                    raise HTTPException(400, f"{name}[{index}] 超过 {MAX_REFERENCE_IMAGE_BYTES // mib} MiB 限制")
                total_upload_bytes += len(content)
                if total_upload_bytes > MAX_REFERENCE_TOTAL_BYTES:
                    raise HTTPException(400, f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // mib} MiB 限制")
                data_url = f"data:{ref_mime or 'application/octet-stream'};base64,{base64.b64encode(content).decode('ascii')}"
            elif isinstance(field_val, str) and field_val.strip():
                data_url = field_val.strip()
            else:
                raise HTTPException(400, f"{name}[{index}] 不是有效素材引用")
            if name in ("video", "video[]"):
                refs_vid.append(data_url)
            elif name in ("audio", "audio[]"):
                refs_aud.append(data_url)
            elif name == "file":
                refs_file.append(data_url)
            else:
                refs_img.append(data_url)

        prompt = _text_field("prompt", "") or ""
        if not prompt:
            raise HTTPException(400, "prompt 不能为空")
        raw_vmode = _text_field("video_mode")
        if not raw_vmode:
            raw_mode = (_text_field("mode") or "").lower()
            if raw_mode in ("edit", "extend", "restyle", "编辑", "续拍"):
                raw_vmode = raw_mode
        try:
            return VideoRequest(
                prompt=prompt,
                model=_text_field("model", "muse-video") or "muse-video",
                duration=_int_field("duration"),
                seconds=_int_field("seconds"),
                video_mode=raw_vmode,
                size=_text_field("size"),
                aspect_ratio=_text_field("aspect_ratio"),
                ratio=_text_field("ratio"),
                resolution=_text_field("resolution"),
                resolution_name=_text_field("resolution_name"),
                timeout=_int_field("timeout"),
                extra=_text_field("extra"),
                images=refs_img or None,
                videos=refs_vid or None,
                audios=refs_aud or None,
                files=refs_file or None,
                enhance_prompt=(str(_text_field("enhance_prompt") or "").lower() in ("1", "true", "yes", "on")),
                callback_url=_text_field("callback_url"),
            )
        except ValidationError as exc:
            raise HTTPException(400, f"参数校验失败: {exc.errors()[0].get('loc')} {exc.errors()[0].get('msg')}") from None

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "请求体不是有效的 JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON 请求体必须是对象")
    try:
        return VideoRequest.model_validate(body)
    except ValidationError as exc:
        raise HTTPException(400, f"参数校验失败: {exc.errors()[0].get('loc')} {exc.errors()[0].get('msg')}") from None


@app.post("/v1/videos")
@app.post("/v1/videos/generations")
async def create_video_route(request: Request,
                             idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
                             principal: dict = Depends(api_auth)):
    idem_key = _parse_idempotency_key(idempotency_key) if idempotency_key else ""
    req = await _parse_video_request(request)
    return await create_video(req, principal=principal, idempotency_key=idem_key or None)


async def create_video(req: VideoRequest, principal: dict | None = None,
                       api_key_id_override: str | None = None,
                       idempotency_key: str | None = None):
    _enforce_endpoint_access(principal, "video")
    resolved_model = resolve_model(req.model, default="muse-video")
    _enforce_model_access(principal, req.model, resolved_model)
    idem_key = _parse_idempotency_key(idempotency_key) if idempotency_key else ""
    api_key_id_eff = api_key_id_override if api_key_id_override is not None else (principal.get("id") if isinstance(principal, dict) else None)
    idem_scope = str(api_key_id_eff or "master")
    vid_key_hash = hashlib.sha256(f"{idem_scope}:{idem_key}".encode()).hexdigest() if idem_key else None
    raw_req_hash = hashlib.sha256(json.dumps({
        "model": resolved_model,
        "prompt": req.prompt,
        "size": req.size or req.aspect_ratio or req.ratio,
        "duration": req.duration if req.duration is not None else req.seconds,
        "video_mode": req.video_mode,
        "resolution": req.resolution,
        "resolution_name": req.resolution_name,
        "extra": req.extra,
        "enhance_prompt": bool(req.enhance_prompt),
        "callback_url": req.callback_url,
        "timeout": req.timeout,
        "references": _video_references(req),
    }, sort_keys=True, ensure_ascii=False).encode()).hexdigest() if idem_key else None

    def _find_video_idem_match() -> dict | None:
        if not idem_key:
            return None
        cached_tid = _idempotency_get(idem_scope, "video", idem_key)
        if cached_tid:
            ex = store.get_task(cached_tid)
            if ex and ex.get("kind") == "video" and ex.get("status") not in ("failed", "cancelled"):
                if str(ex.get("api_key_id") or "master") == idem_scope:
                    return ex
        now_idem = int(time.time())
        tasks_snap = store.snapshot_tasks() if hasattr(store, "snapshot_tasks") else list(store.tasks.values())
        for ex in tasks_snap:
            if ex.get("video_request_key") == vid_key_hash and ex.get("status") not in ("failed", "cancelled"):
                if (now_idem - int(ex.get("created_at") or 0)) > int(_IDEMPOTENCY_TTL_SEC):
                    continue
                if str(ex.get("api_key_id") or "master") == idem_scope:
                    return ex
        return None

    def _video_replay_response(existing: dict) -> JSONResponse:
        if existing.get("video_request_hash") and existing.get("video_request_hash") != raw_req_hash:
            raise HTTPException(409, "Idempotency-Key reused with different request")
        _idempotency_set(idem_scope, "video", idem_key, existing["id"])
        return JSONResponse(status_code=200, headers={"X-Idempotency-Replayed": "true"}, content={
            "id": existing["id"], "task_id": existing["id"], "request_id": existing["id"],
            "object": "video.task", "status": existing.get("status", "queued"),
            "progress": existing.get("progress", 10), "created_at": existing["created_at"],
        })

    if idem_key:
        with VIDEO_TASK_LOCK:
            hit = _find_video_idem_match()
        if hit is not None:
            return _video_replay_response(hit)
    allowed_ids = _principal_allowed_accounts(principal)
    default_cb = str((principal or {}).get("default_callback_url") or "").strip() if isinstance(principal, dict) and not principal.get("is_master") else ""
    callback_url = str(req.callback_url or "").strip() or default_cb or None
    if callback_url:
        callback_url = _validate_webhook_url(callback_url)
    earliest = store.earliest_video_cooldown(allowed_ids=allowed_ids)
    if earliest is not None and earliest > 0:
        now_s = int(time.time())
        if earliest > now_s:
            wake = store.format_cooldown_wake(earliest, now_s)
            detail = f"无可用渠道：当前可用账号的视频额度均在冷却中，最早于 {wake} 自动恢复"
        else:
            detail = "无可用渠道：暂无未冷却的可用视频账号，请稍后再试或导入新账号"
        raise HTTPException(503, detail=detail)

    ref_images = await asyncio.to_thread(
        _prepare_reference_images, _video_references(req))
    kinds = _reference_kinds(ref_images)
    if (req.video_mode or "").strip().lower() in ("edit", "restyle", "编辑"):
        ref_images, kinds = videos_first(ref_images, kinds)
    if req.enhance_prompt:
        req.prompt = await asyncio.to_thread(_enhance_prompt_sync, req.prompt, "video", allowed_ids, principal)

    prompt = build_video_prompt(req, kinds)
    req_dur = req.duration if req.duration is not None else req.seconds
    timeout = req.timeout or default_video_timeout(req_dur, CFG.video_timeout)
    with VIDEO_TASK_LOCK:
        if idem_key:
            hit = _find_video_idem_match()
            if hit is not None:
                return _video_replay_response(hit)
        with _API_KEY_CONC_LOCK:
            _check_apikey_queue_concurrency_locked(principal)
            all_v_tasks = store.snapshot_tasks() if hasattr(store, "snapshot_tasks") else list(store.tasks.values())
            active_videos = sum(
                t.get("kind") == "video" and t.get("status") in ("queued", "processing")
                for t in all_v_tasks
            )
            if active_videos >= _effective_video_queue_limit():
                raise HTTPException(429, "Video queue is full; retry later")
            charged_vid_cost = 0
            if isinstance(principal, dict) and not principal.get("is_master"):
                _charge_credits(principal, "video")
                charged_vid_cost = _credit_weights().get("video", 1)
            try:
                task = store.create_task("video", req.prompt)
            except Exception:
                if charged_vid_cost > 0 and isinstance(principal, dict) and principal.get("id"):
                    store.refund_api_key_credits(principal["id"], charged_vid_cost)
                raise
            tid = task["id"]
            stop_ev = threading.Event()
            with _TASK_STOP_LOCK:
                _TASK_STOP_EVENTS[tid] = stop_ev
            api_key_id = api_key_id_override if api_key_id_override is not None else (principal.get("id") if isinstance(principal, dict) else None)
            store.update_task(tid, api_prompt=prompt, model=resolved_model,
                              size=req.size or req.aspect_ratio or req.ratio,
                              duration=req.duration if req.duration is not None else req.seconds,
                              video_mode=req.video_mode,
                              enhance_prompt=bool(req.enhance_prompt),
                              callback_url=callback_url,
                              video_request_key=vid_key_hash,
                              video_request_hash=raw_req_hash,
                              queue_elapsed=0.0, progress=10, api_key_id=api_key_id,
                              credits_charged=charged_vid_cost,
                              credits_refunded=False)
            if idem_key:
                _idempotency_set(idem_scope, "video", idem_key, tid)

    def worker():
        timing = TaskTiming(store, tid)
        t0 = time.monotonic()
        def _on_acquired():
            timing.acquired()
            if hasattr(store, "update_task_if_active"):
                if store.update_task_if_active(tid, progress=15) is None:
                    return
            else:
                store.update_task(tid, progress=15)
            _publish_admin_event("task_updated", {"task_id": tid, "kind": "video", "status": "processing", "progress": 15})
        try:
            if stop_ev.is_set():
                raise MuseCancelledError("任务已手动取消")
            def prog_cb(p):
                if hasattr(store, "update_task_if_active"):
                    if store.update_task_if_active(tid, progress=p) is None:
                        return
                else:
                    store.update_task(tid, progress=p)
                _publish_admin_event("task_updated", {"task_id": tid, "kind": "video", "status": "processing", "progress": p})
            gen_kw = {}
            if allowed_ids is not None:
                gen_kw["allowed_ids"] = allowed_ids
            res, acc_id = _run_generation(prompt, "video", timeout, on_progress=prog_cb,
                                          reference_images=ref_images, on_acquired=_on_acquired, on_account=timing.account,
                on_queue=timing.queued, on_error=timing.error, stop_event=stop_ev, **gen_kw)
            if stop_ev.is_set():
                raise MuseCancelledError("任务已手动取消")
            fpath = res.get("path") or os.path.join(CFG.media_dir, res["filename"])
            vurl = _maybe_sync_media_to_s3(res["filename"], fpath) or media_url(res["filename"])
            if stop_ev.is_set():
                raise MuseCancelledError("任务已手动取消")
            fin = timing.finish()
            done_kw = dict(
                status="completed", progress=100, account=acc_id, **fin,
                video_completed_at=res.get("video_completed_at"), url=vurl,
                video={"url": vurl},
                result={"url": vurl, "filename": res["filename"], "bytes": res["size"], "kind": res["kind"]},
            )
            updated_done = (
                store.update_task_if_active(tid, **done_kw)
                if hasattr(store, "update_task_if_active")
                else store.update_task(tid, **done_kw)
            )
            if updated_done is None:
                raise MuseCancelledError("任务已手动取消")
            if hasattr(store, "set_media_info"):
                _disp_model = (req.model or "").strip() if (req.model or "").strip().lower() in _MODEL_MAP else resolved_model
                store.set_media_info(res["filename"], prompt=req.prompt, model=_disp_model,
                                     account=acc_id or "", elapsed=time.monotonic() - t0, task_id=tid)
            _record_usage("video", resolved_model, {"is_master": not api_key_id, "id": api_key_id}, acc_id, True, t0)
            _emit_webhook("task_completed", {"task_id": tid, "kind": "video", "account": acc_id,
                                             "url": vurl, "prompt": req.prompt[:160]})
            _publish_admin_event("task_updated", {"task_id": tid, "kind": "video", "status": "completed", "progress": 100, "url": vurl})
            _fire_task_callback(callback_url, {"task_id": tid, "kind": "video", "status": "completed",
                                               "url": vurl, "prompt": req.prompt[:160]})
        except MuseCancelledError as exc:
            if hasattr(store, "update_task_if_active"):
                store.update_task_if_active(tid, status="cancelled", error=str(exc), **timing.finish())
            else:
                store.update_task(tid, status="cancelled", error=str(exc), **timing.finish())
            if hasattr(store, "mark_task_credits_refunded"):
                store.mark_task_credits_refunded(tid)
            _publish_admin_event("task_updated", {"task_id": tid, "kind": "video", "status": "cancelled", "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            if stop_ev.is_set():
                if hasattr(store, "update_task_if_active"):
                    store.update_task_if_active(tid, status="cancelled", error="任务已手动取消", **timing.finish())
                else:
                    store.update_task(tid, status="cancelled", error="任务已手动取消", **timing.finish())
                if hasattr(store, "mark_task_credits_refunded"):
                    store.mark_task_credits_refunded(tid)
                _publish_admin_event("task_updated", {"task_id": tid, "kind": "video", "status": "cancelled", "error": "任务已手动取消"})
                return
            if hasattr(store, "update_task_if_active"):
                store.update_task_if_active(tid, status="failed", **timing.finish(), error=str(exc))
            else:
                store.update_task(tid, status="failed", **timing.finish(), error=str(exc))
            if hasattr(store, "mark_task_credits_refunded"):
                store.mark_task_credits_refunded(tid)
            _record_usage("video", resolved_model, {"is_master": not api_key_id, "id": api_key_id}, None, False, t0,
                          error_category=_classify_error_category(exc))
            _emit_webhook("task_failed", {"task_id": tid, "kind": "video",
                                          "error": str(exc)[:300], "prompt": req.prompt[:160]})
            _publish_admin_event("task_updated", {"task_id": tid, "kind": "video", "status": "failed", "error": str(exc)[:300]})
            _fire_task_callback(callback_url, {"task_id": tid, "kind": "video", "status": "failed",
                                               "error": str(exc)[:300]})
        finally:
            with _TASK_STOP_LOCK:
                _TASK_STOP_EVENTS.pop(tid, None)

    threading.Thread(target=worker, daemon=True).start()
    return {"id": tid, "task_id": tid, "request_id": tid,
            "object": "video.task", "status": "queued",
            "progress": 10, "created_at": task["created_at"]}


def _cancel_task(tid: str) -> dict:
    task = store.get_task(tid)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task.get("status") not in ("queued", "processing", "pending", "running"):
        raise HTTPException(409, f"当前状态 ({task.get('status')}) 不允许取消")
    if hasattr(store, "update_task_if_active"):
        updated = store.update_task_if_active(tid, status="cancelled", error="任务已手动取消")
        if updated is None:
            cur = store.get_task(tid) or task
            raise HTTPException(409, f"当前状态 ({cur.get('status')}) 不允许取消")
    else:
        updated = store.update_task(tid, status="cancelled", error="任务已手动取消")
    with _TASK_STOP_LOCK:
        ev = _TASK_STOP_EVENTS.get(tid)
        if ev is not None:
            ev.set()
    if hasattr(store, "mark_task_credits_refunded"):
        store.mark_task_credits_refunded(tid)
    _publish_admin_event("task_updated", {"task_id": tid, "kind": task.get("kind") or "", "status": "cancelled"})
    return updated or task


class BatchTaskItem(BaseModel):
    kind: str
    prompt: str
    model: str | None = None
    size: str | None = None
    n: int = Field(default=1, ge=1, le=4)
    duration: int | None = None
    callback_url: str | None = None

    @field_validator("n", "duration", mode="before")
    @classmethod
    def _reject_bool_numbers(cls, v):
        if isinstance(v, bool):
            raise ValueError("boolean not allowed")
        return v


class BatchTaskRequest(BaseModel):
    items: list[BatchTaskItem] = Field(min_length=1, max_length=10)
    batch_id: str | None = None


_BATCH_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
_BATCH_CREATE_LOCK = threading.Lock()
_BATCH_INFLIGHT_IDEM: set[tuple[str, str]] = set()
_BATCH_INFLIGHT_IDS: set[str] = set()
_BATCH_IDEM_LOCK = threading.Lock()
_BATCH_IDEMPOTENCY_CACHE: OrderedDict[tuple[str, str], tuple[float, str, str]] = OrderedDict()
_BATCH_IDEM_MAX_ENTRIES = 500
_BATCH_IDEM_TTL_SEC = 86400.0


def _batch_idem_get(scope: str, key: str) -> tuple[str, str] | None:
    if not key:
        return None
    now_m = time.monotonic()
    ck = (scope, key)
    with _BATCH_IDEM_LOCK:
        entry = _BATCH_IDEMPOTENCY_CACHE.get(ck)
        if not entry:
            return None
        ts, bid, req_hash = entry
        if now_m - ts > _BATCH_IDEM_TTL_SEC:
            _BATCH_IDEMPOTENCY_CACHE.pop(ck, None)
            return None
        _BATCH_IDEMPOTENCY_CACHE.move_to_end(ck)
        return bid, req_hash


def _batch_idem_set(scope: str, key: str, bid: str, req_hash: str) -> None:
    if not key or not bid:
        return
    now_m = time.monotonic()
    ck = (scope, key)
    with _BATCH_IDEM_LOCK:
        while _BATCH_IDEMPOTENCY_CACHE:
            oldest_k, (oldest_ts, _, _) = next(iter(_BATCH_IDEMPOTENCY_CACHE.items()))
            if now_m - oldest_ts > _BATCH_IDEM_TTL_SEC:
                _BATCH_IDEMPOTENCY_CACHE.pop(oldest_k, None)
            else:
                break
        _BATCH_IDEMPOTENCY_CACHE[ck] = (now_m, bid, req_hash)
        _BATCH_IDEMPOTENCY_CACHE.move_to_end(ck)
        while len(_BATCH_IDEMPOTENCY_CACHE) > _BATCH_IDEM_MAX_ENTRIES:
            _BATCH_IDEMPOTENCY_CACHE.popitem(last=False)


def _summarize_batches(tasks: list[dict], limit: int = 20, *, include_owner: bool = False) -> list[dict]:
    safe_limit = _clamp_query_int(limit, 20, 1, 100)
    groups: dict[str, dict[str, Any]] = {}
    key_names: dict[str, str] = {"master": "主密钥"}
    if include_owner and hasattr(store, "list_api_keys"):
        for k in store.list_api_keys():
            key_names[str(k.get("id"))] = str(k.get("name") or k.get("id"))
    for t in tasks:
        bid = str(t.get("batch_id") or "").strip()
        if not bid:
            continue
        cur_st = str(t.get("status") or "").lower()
        norm_st = "completed" if cur_st in ("succeeded", "success", "done") else cur_st
        if norm_st == "pending":
            norm_st = "queued"
        elif norm_st == "running":
            norm_st = "processing"
        elif norm_st == "error":
            norm_st = "failed"
        ts_c = int(t.get("created_at") or 0) if not isinstance(t.get("created_at"), bool) else 0
        ts_u = int(t.get("updated_at") or ts_c) if not isinstance(t.get("updated_at"), bool) else ts_c
        g = groups.get(bid)
        if g is None:
            g = {
                "batch_id": bid,
                "total": 0,
                "queued": 0,
                "processing": 0,
                "completed": 0,
                "failed": 0,
                "cancelled": 0,
                "created_at": ts_c,
                "updated_at": ts_u,
            }
            if include_owner:
                kid = str(t.get("api_key_id") or "") or "master"
                g["api_key_id"] = None if kid == "master" else kid
                g["key_name"] = key_names.get(kid, kid)
            groups[bid] = g
        g["total"] += 1
        if norm_st in ("queued", "processing", "completed", "failed", "cancelled"):
            g[norm_st] += 1
        if ts_c and (not g["created_at"] or ts_c < g["created_at"]):
            g["created_at"] = ts_c
        if ts_u > g["updated_at"]:
            g["updated_at"] = ts_u
    out = []
    for g in groups.values():
        done = g["completed"] + g["failed"] + g["cancelled"]
        g["done"] = done
        g["progress_pct"] = round((done * 100) / g["total"]) if g["total"] > 0 else 0
        out.append(g)
    out.sort(key=lambda x: (-int(x["created_at"] or 0), x["batch_id"]))
    return out[:safe_limit]


def _extract_task_payload(resp: Any) -> dict:
    if isinstance(resp, JSONResponse):
        return json.loads(resp.body.decode("utf-8"))
    if isinstance(resp, dict):
        return dict(resp)
    return {}


@app.post("/v1/batch/tasks")
async def create_batch_tasks(req: BatchTaskRequest,
                             idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
                             principal: dict = Depends(api_auth)):
    """Submit a mixed batch of 1-10 image/video tasks with atomic upfront validation, idempotency, and credit pre-check."""
    idem_key = _parse_idempotency_key(idempotency_key) if idempotency_key else ""
    api_key_id = principal.get("id") if isinstance(principal, dict) else None
    idem_scope = str(api_key_id or "master")
    batch_req_hash = hashlib.sha256(json.dumps(
        req.model_dump(exclude_none=True), sort_keys=True, ensure_ascii=False,
    ).encode()).hexdigest() if idem_key else ""
    raw_bid_in = str(req.batch_id or "").strip()
    if raw_bid_in and not _BATCH_ID_RE.match(raw_bid_in):
        raise HTTPException(400, "batch_id 格式无效（仅支持 1-48 位字母、数字、下划线或连字符）")
    batch_id = raw_bid_in or f"batch_{secrets.token_hex(5)}"
    idem_inflight_key = (idem_scope, idem_key) if idem_key else None
    replay_payload = None
    with _BATCH_CREATE_LOCK:
        if idem_key:
            if idem_inflight_key in _BATCH_INFLIGHT_IDEM:
                raise HTTPException(409, "相同 Idempotency-Key 的批量请求正在处理中")
            hit = _batch_idem_get(idem_scope, idem_key)
            if hit is not None:
                cached_bid, cached_hash = hit
                try:
                    ex_tasks = _batch_tasks_for_principal(cached_bid, principal)
                except HTTPException:
                    ex_tasks = []
                has_live_or_done = bool(ex_tasks) and any(
                    str(t.get("status") or "").lower() not in ("failed", "cancelled")
                    for t in ex_tasks
                )
                if has_live_or_done:
                    if cached_hash != batch_req_hash:
                        raise HTTPException(409, "Idempotency-Key reused with different batch request")
                    replay_payload = (cached_bid, ex_tasks)
        if replay_payload is None:
            if raw_bid_in:
                snap_all_b = store.snapshot_tasks() if hasattr(store, "snapshot_tasks") else list(store.tasks.values())
                if raw_bid_in in _BATCH_INFLIGHT_IDS or any(str(t.get("batch_id") or "") == raw_bid_in for t in snap_all_b):
                    raise HTTPException(409, "batch_id 已存在")
            if idem_inflight_key is not None:
                _BATCH_INFLIGHT_IDEM.add(idem_inflight_key)
            _BATCH_INFLIGHT_IDS.add(batch_id)

    if replay_payload is not None:
        cached_bid, ex_tasks = replay_payload
        return JSONResponse(status_code=202, headers={"X-Idempotency-Replayed": "true"}, content={
            "ok": True,
            "batch_id": cached_bid,
            "total": len(ex_tasks),
            "tasks": ex_tasks,
        })

    try:
        allowed_ids = _principal_allowed_accounts(principal)
        weights = _credit_weights()
        total_cost = 0
        img_count = 0
        vid_count = 0
        prepared: list[tuple[str, Any]] = []

        for idx, item in enumerate(req.items):
            kind = str(item.kind or "").strip().lower()
            if kind not in ("image", "video"):
                raise HTTPException(400, f"items[{idx}].kind 仅支持 image 或 video")
            prompt = str(item.prompt or "").strip()
            if not prompt:
                raise HTTPException(400, f"items[{idx}].prompt 不能为空")
            _enforce_endpoint_access(principal, kind)
            cb_url = str(item.callback_url or "").strip() or None
            if cb_url:
                cb_url = _validate_webhook_url(cb_url)
            if kind == "image":
                resolved_m = resolve_model(item.model, default="muse-image")
                _enforce_model_access(principal, item.model, resolved_m)
                img_req = ImageRequest(
                    prompt=prompt,
                    model=item.model or "muse-image",
                    size=item.size,
                    n=item.n,
                    callback_url=cb_url,
                )
                prepared.append(("image", img_req))
                img_count += 1
                total_cost += weights.get("image", 1)
            else:
                resolved_m = resolve_model(item.model, default="muse-video")
                _enforce_model_access(principal, item.model, resolved_m)
                vid_req = VideoRequest(
                    prompt=prompt,
                    model=item.model or "muse-video",
                    size=item.size,
                    duration=item.duration,
                    callback_url=cb_url,
                )
                prepared.append(("video", vid_req))
                vid_count += 1
                total_cost += weights.get("video", 1)

        if vid_count > 0:
            earliest = store.earliest_video_cooldown(allowed_ids=allowed_ids)
            if earliest is not None and earliest > 0:
                now_s = int(time.time())
                if earliest > now_s:
                    wake = store.format_cooldown_wake(earliest, now_s)
                    raise HTTPException(503, detail=f"无可用渠道：当前可用账号的视频额度均在冷却中，最早于 {wake} 自动恢复")
                raise HTTPException(503, detail="无可用渠道：暂无未冷却的可用视频账号，请稍后再试或导入新账号")

        # Upfront capacity, concurrency and credit check (strict lock order: conc -> credits)
        all_tasks = store.snapshot_tasks() if hasattr(store, "snapshot_tasks") else list(store.tasks.values())
        active_images = sum(t.get("kind") == "image" and t.get("status") in ("queued", "processing") for t in all_tasks)
        active_videos = sum(t.get("kind") == "video" and t.get("status") in ("queued", "processing") for t in all_tasks)
        if img_count > 0 and active_images + img_count > 8:
            raise HTTPException(429, "Image queue capacity insufficient for batch; retry later")
        if vid_count > 0 and active_videos + vid_count > _effective_video_queue_limit():
            raise HTTPException(429, "Video queue capacity insufficient for batch; retry later")

        if isinstance(principal, dict) and not principal.get("is_master"):
            kid = str(principal.get("id") or "")
            max_c = int(principal.get("max_concurrency") or 0)
            with _API_KEY_CONC_LOCK:
                if kid and max_c > 0:
                    in_flight = int(_API_KEY_IN_FLIGHT.get(kid) or 0)
                    if in_flight + _active_tasks_for_key(kid) + len(prepared) > max_c:
                        raise HTTPException(429, f"当前 API Key 并发余量不足以提交 {len(prepared)} 条批量任务（上限 {max_c}）")
                with _CREDITS_RESERVE_LOCK:
                    rec = store.get_api_key(kid)
                    if not rec:
                        raise HTTPException(429, "API Key 不存在或已被删除")
                    lim = int(rec.get("credit_limit") or 0)
                    used = int(rec.get("credits_used") or 0)
                    reserved = _CREDITS_RESERVED.get(kid, 0)
                    if lim > 0 and used + reserved + total_cost > lim:
                        raise HTTPException(429, f"当前 API Key 积分不足以提交整批任务（已用 {used}/{lim}，预占 {reserved}，整批需 {total_cost} 积分）")

        created: list[dict[str, Any]] = []
        created_ids: list[str] = []
        try:
            for kind, req_obj in prepared:
                if kind == "image":
                    resp = _queue_image(
                        req_obj,
                        build_image_prompt(req_obj, []),
                        [],
                        allowed_ids=allowed_ids,
                        api_key_id=api_key_id,
                        principal=principal,
                        charge_image_credit=True,
                    )
                else:
                    resp = await create_video(req_obj, principal=principal)
                item_data = _extract_task_payload(resp)
                tid = str(item_data.get("id") or item_data.get("task_id") or "")
                if tid:
                    created_ids.append(tid)
                    store.update_task(tid, batch_id=batch_id)
                    item_data["batch_id"] = batch_id
                item_data["kind"] = kind
                created.append(item_data)
        except Exception:
            for rollback_tid in created_ids:
                try:
                    _cancel_task(rollback_tid)
                except Exception:
                    pass
            raise

        if idem_key:
            _batch_idem_set(idem_scope, idem_key, batch_id, batch_req_hash)
    finally:
        with _BATCH_CREATE_LOCK:
            if idem_inflight_key is not None:
                _BATCH_INFLIGHT_IDEM.discard(idem_inflight_key)
            _BATCH_INFLIGHT_IDS.discard(batch_id)
    return JSONResponse(status_code=202, content={
        "ok": True,
        "batch_id": batch_id,
        "total": len(created),
        "tasks": created,
    })


@app.get("/v1/batch/tasks")
def list_batch_tasks(limit: Annotated[int, Query(ge=1, le=100)] = 20, principal: dict = Depends(api_auth_readonly)):
    is_master = (not isinstance(principal, dict)) or bool(principal.get("is_master"))
    kid = "" if is_master else str(principal.get("id") or "")
    snap_tasks = store.snapshot_tasks() if hasattr(store, "snapshot_tasks") else list(store.tasks.values())
    tasks = [
        t for t in snap_tasks
        if t.get("batch_id") and (is_master or str(t.get("api_key_id") or "") == kid)
    ]
    return {"object": "list", "data": _summarize_batches(tasks, limit=limit)}


@app.get("/admin/batches")
def admin_list_batches(limit: Annotated[int, Query(ge=1, le=100)] = 30, _=Depends(auth_readonly)):
    snap_tasks = store.snapshot_tasks() if hasattr(store, "snapshot_tasks") else list(store.tasks.values())
    tasks = [t for t in snap_tasks if t.get("batch_id")]
    batches = _summarize_batches(tasks, limit=limit, include_owner=True)
    return {"batches": batches, "total": len(batches)}


def _batch_tasks_for_principal(batch_id: str, principal: dict) -> list[dict]:
    bid = str(batch_id or "").strip()
    if not bid:
        raise HTTPException(400, "batch_id 不能为空")
    is_master = (not isinstance(principal, dict)) or bool(principal.get("is_master"))
    kid = "" if is_master else str(principal.get("id") or "")
    snap_tasks = sorted(
        (store.snapshot_tasks() if hasattr(store, "snapshot_tasks") else list(store.tasks.values())),
        key=lambda t: t.get("created_at") or 0,
        reverse=True,
    )
    matched = []
    for t in snap_tasks:
        if str(t.get("batch_id") or "") != bid:
            continue
        if not is_master and str(t.get("api_key_id") or "") != kid:
            continue
        matched.append(dict(t))
    if not matched:
        raise HTTPException(404, "batch 不存在")
    return matched


@app.get("/v1/batch/tasks/{batch_id}")
def get_batch_tasks(batch_id: str, principal: dict = Depends(api_auth_readonly)):
    matched = _batch_tasks_for_principal(batch_id, principal)
    counts = {"queued": 0, "processing": 0, "completed": 0, "failed": 0, "cancelled": 0}
    formatted = []
    for row in matched:
        cur_st = str(row.get("status") or "").lower()
        norm_st = "completed" if cur_st in ("succeeded", "success", "done") else cur_st
        if norm_st == "pending":
            norm_st = "queued"
        elif norm_st == "running":
            norm_st = "processing"
        elif norm_st == "error":
            norm_st = "failed"
        row["status"] = norm_st
        if norm_st in counts:
            counts[norm_st] += 1
        vurl = row.get("url") or (row.get("result") or {}).get("url") if isinstance(row.get("result"), dict) else row.get("url")
        if vurl:
            row["url"] = vurl
        formatted.append(row)
    total = len(formatted)
    done = counts["completed"] + counts["failed"] + counts["cancelled"]
    return {
        "batch_id": batch_id,
        "total": total,
        **counts,
        "done": done,
        "progress_pct": round((done * 100) / total) if total > 0 else 0,
        "tasks": formatted,
    }


@app.post("/v1/batch/tasks/{batch_id}/cancel")
def cancel_batch_tasks(batch_id: str, principal: dict = Depends(api_auth_readonly)):
    matched = _batch_tasks_for_principal(batch_id, principal)
    cancelled_ids: list[str] = []
    for row in matched:
        if str(row.get("status") or "").lower() in ("queued", "processing", "pending", "running"):
            tid = str(row.get("id") or "")
            if tid:
                try:
                    _cancel_task(tid)
                    cancelled_ids.append(tid)
                except HTTPException as exc:
                    if exc.status_code == 409:
                        continue
                    raise
    return {
        "ok": True,
        "batch_id": batch_id,
        "cancelled": len(cancelled_ids),
        "task_ids": cancelled_ids,
    }


@app.post("/v1/videos/{task_id}/cancel")
def cancel_video_task(task_id: str, principal: dict = Depends(api_auth_readonly)):
    t = store.get_task(task_id)
    if not t or (t.get("kind") and t.get("kind") != "video"):
        raise HTTPException(404, "task 不存在")
    _check_task_key_access(principal, t)
    updated = _cancel_task(task_id)
    return {"ok": True, "id": task_id, "status": updated.get("status", "cancelled")}


@app.delete("/v1/videos/{task_id}")
def delete_video_task(task_id: str, principal: dict = Depends(api_auth_readonly)):
    t = store.get_task(task_id)
    if not t or (t.get("kind") and t.get("kind") != "video"):
        raise HTTPException(404, "task 不存在")
    _check_task_key_access(principal, t)
    try:
        deleted = store.delete_task(task_id)
    except ActiveTaskError:
        raise HTTPException(409, "排队或处理中的任务不能删除，请先取消") from None
    if not deleted:
        raise HTTPException(404, "task 不存在")
    return {"id": task_id, "object": "video.deleted", "deleted": True}


@app.get("/v1/videos")
def list_video_tasks(limit: Annotated[int, Query(ge=1, le=100)] = 20, status: str = "", principal: dict = Depends(api_auth_readonly)):
    return {"object": "list", "data": _filter_tasks_for_principal("video", principal, limit=limit, status=status)}


@app.get("/v1/videos/{task_id}")
@app.get("/v1/videos/generations/{task_id}")
def get_video(task_id: str, principal: dict = Depends(api_auth_readonly)):
    t = store.get_task(task_id)
    if not t or (t.get("kind") and t.get("kind") != "video"):
        raise HTTPException(404, "task 不存在")
    _check_task_key_access(principal, t)
    out = dict(t)
    status = out.get("status")
    if status in ("succeeded", "success", "done"):
        out["status"] = "completed"
    if out.get("status") == "completed":
        out["progress"] = 100
    elif out.get("status") == "processing":
        # Progress reports observed milestones only; Muse exposes no percentage.
        out["progress"] = max(out.get("progress", 0) or 0, 15)
    vurl = out.get("url")
    if not vurl and isinstance(out.get("result"), dict):
        vurl = out["result"].get("url")
    if vurl:
        out["url"] = vurl
        if "video" not in out:
            out["video"] = {"url": vurl}
    return out


async def _task_events_sse(request: Request, task_id: str, kind: str, principal: dict):
    global _TASK_EVENT_SUB_COUNT
    t = store.get_task(task_id)
    if not t or (t.get("kind") != "image" if kind == "image" else (t.get("kind") and t.get("kind") != kind)):
        raise HTTPException(404, "task 不存在")
    _check_task_key_access(principal, t)
    terminal = {"completed", "failed", "cancelled", "succeeded", "success", "done", "error"}
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue(maxsize=50)
    owner_key = "master" if ((not isinstance(principal, dict)) or principal.get("is_master")) else str(principal.get("id") or "")
    with _EVENT_BUS_LOCK:
        owner_cnt = sum(
            1 for bucket in _TASK_EVENT_SUBSCRIBERS.values()
            for _l, _q, ok_k in bucket if ok_k == owner_key
        )
        if _TASK_EVENT_SUB_COUNT >= 40 or owner_cnt >= 10:
            raise HTTPException(503, "事件订阅连接数已达上限")

    def _snapshot(task_obj: dict) -> dict:
        st = str(task_obj.get("status") or "queued").lower()
        if st in ("succeeded", "success", "done"):
            st = "completed"
        elif st == "error":
            st = "failed"
        out = {
            "task_id": task_obj.get("id") or task_id,
            "kind": kind,
            "status": st,
            "progress": 100 if st == "completed" else int(task_obj.get("progress") or 0),
        }
        vurl = task_obj.get("url") or (task_obj.get("result") or {}).get("url")
        if vurl:
            out["url"] = vurl
        if task_obj.get("error"):
            out["error"] = str(task_obj["error"])[:300]
        return out

    async def gen():
        global _TASK_EVENT_SUB_COUNT
        sub_tup = (loop, q, owner_key)
        with _EVENT_BUS_LOCK:
            owner_cnt = sum(
                1 for bucket in _TASK_EVENT_SUBSCRIBERS.values()
                for _l, _q, ok_k in bucket if ok_k == owner_key
            )
            if _TASK_EVENT_SUB_COUNT >= 40 or owner_cnt >= 10:
                yield f"event: error\ndata: {json.dumps({'error': '事件订阅连接数已达上限'}, ensure_ascii=False)}\n\n"
                return
            _TASK_EVENT_SUBSCRIBERS.setdefault(task_id, set()).add(sub_tup)
            _TASK_EVENT_SUB_COUNT += 1
        try:
            # Re-read after subscribing so a transition between lookup and subscribe never hangs.
            fresh_t = store.get_task(task_id)
            if not fresh_t:
                return
            snap = _snapshot(fresh_t)
            ev_name = snap["status"] if snap["status"] in ("completed", "failed", "cancelled") else "progress"
            yield f"event: {ev_name}\ndata: {json.dumps(snap, ensure_ascii=False)}\n\n"
            if snap["status"] in terminal:
                return
            next_ping = time.monotonic() + 15.0
            while True:
                if await request.is_disconnected():
                    break
                wait_sec = max(0.5, min(15.0, next_ping - time.monotonic()))
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=wait_sec)
                    d = ev.get("data") if isinstance(ev, dict) else None
                    if isinstance(d, dict) and d.get("task_id") == task_id:
                        cur_t = store.get_task(task_id)
                        if not cur_t:
                            break
                        cur_snap = _snapshot(cur_t)
                        ev_name = cur_snap["status"] if cur_snap["status"] in ("completed", "failed", "cancelled") else "progress"
                        yield f"event: {ev_name}\ndata: {json.dumps(cur_snap, ensure_ascii=False)}\n\n"
                        if cur_snap["status"] in terminal:
                            return
                        next_ping = time.monotonic() + 15.0
                        continue
                except asyncio.TimeoutError:
                    pass
                if time.monotonic() >= next_ping:
                    cur_t = store.get_task(task_id)
                    if not cur_t:
                        return
                    cur_snap = _snapshot(cur_t)
                    if cur_snap["status"] in terminal:
                        yield f"event: {cur_snap['status']}\ndata: {json.dumps(cur_snap, ensure_ascii=False)}\n\n"
                        return
                    yield ": keepalive\n\n"
                    next_ping = time.monotonic() + 15.0
        finally:
            with _EVENT_BUS_LOCK:
                bucket = _TASK_EVENT_SUBSCRIBERS.get(task_id)
                if bucket and sub_tup in bucket:
                    bucket.discard(sub_tup)
                    _TASK_EVENT_SUB_COUNT = max(0, _TASK_EVENT_SUB_COUNT - 1)
                    if not bucket:
                        _TASK_EVENT_SUBSCRIBERS.pop(task_id, None)

    return StreamingResponse(gen(), media_type="text/event-stream", headers=_SSE_HEADERS)


@app.get("/v1/images/tasks/{task_id}/events")
async def image_task_events(task_id: str, request: Request, principal: dict = Depends(api_auth_readonly)):
    return await _task_events_sse(request, task_id, "image", principal)


@app.get("/v1/videos/{task_id}/events")
async def video_task_events(task_id: str, request: Request, principal: dict = Depends(api_auth_readonly)):
    return await _task_events_sse(request, task_id, "video", principal)


async def _extract_frame_for_task(task_id: str, mode: str = "last",
                                  at_sec: Any = None, principal: dict | None = None) -> dict:
    _enforce_endpoint_access(principal, "video")
    t = store.get_task(task_id)
    if not t or (t.get("kind") and t.get("kind") != "video"):
        raise HTTPException(404, "task 不存在")
    _check_task_key_access(principal, t)
    result = t.get("result") if isinstance(t.get("result"), dict) else {}
    url = t.get("url") or result.get("url") or ""
    fname = result.get("filename") or os.path.basename(str(url).split("?", 1)[0])
    fname = os.path.basename(str(fname or ""))
    if not fname or fname.startswith(".") or fname in (".", ".."):
        raise HTTPException(404, "该任务还没有可用的视频文件")
    local_path = _safe_media_path(fname)
    if not os.path.isfile(local_path):
        raise HTTPException(404, "该任务没有可用的本地视频文件")
    mode_norm = str(mode or "last").strip().lower()
    try:
        out_path = await asyncio.to_thread(extract_video_frame, CFG.media_dir, fname, mode_norm, at_sec)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except FileNotFoundError:
        raise HTTPException(404, "视频文件不存在") from None
    except ThumbnailUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    out_name = out_path.name
    size = out_path.stat().st_size
    if hasattr(store, "set_media_info"):
        parent_meta = store.get_media_meta(fname) if hasattr(store, "get_media_meta") else {}
        p_txt = parent_meta.get("prompt") or ""
        store.set_media_info(
            out_name,
            prompt=(f"[抽帧:{mode_norm}] {p_txt}".strip()[:500] if p_txt else f"[抽帧:{mode_norm}] {fname}"),
            model="ffmpeg-frame",
        )
    ext_url = await asyncio.to_thread(_maybe_sync_media_to_s3, out_name, str(out_path))
    return {
        "ok": True,
        "task_id": task_id,
        "filename": out_name,
        "url": ext_url or media_url(out_name),
        "bytes": size,
        "mode": mode_norm,
    }


@app.post("/v1/videos/{task_id}/frame")
async def extract_video_task_frame(task_id: str, payload: Any = Body(default=None),
                                   principal: dict = Depends(api_auth)):
    body = payload if isinstance(payload, dict) else {}
    mode = str(body.get("mode") or "last").strip().lower()
    return await _extract_frame_for_task(task_id, mode=mode, at_sec=body.get("at_sec"), principal=principal)


@app.get("/v1/videos/{task_id}/content")
@app.head("/v1/videos/{task_id}/content")
def get_video_content(task_id: str, principal: dict = Depends(api_auth_readonly)):
    """OpenAI Videos 兼容取片：把任务结果作为 video/mp4 流返回。

    网关（New API / One API 等）在拿不到上游直链时，会退回到
    `GET /v1/videos/{task_id}/content`；补上这个路由后，网关即可代理成片，
    不必再把结果地址写回它自己的 /content（那会形成 410 代理回环）。
    """
    t = store.get_task(task_id)
    if not t:
        raise HTTPException(404, "task 不存在")
    if t.get("kind") and t.get("kind") != "video":
        raise HTTPException(404, "该任务不是视频任务")
    _check_task_key_access(principal, t)
    result = t.get("result") if isinstance(t.get("result"), dict) else {}
    url = t.get("url") or result.get("url") or ""
    name = result.get("filename") or os.path.basename(str(url).split("?", 1)[0])
    name = os.path.basename(str(name or ""))
    if not name or name.startswith(".") or name in (".", ".."):
        ext_url = _safe_external_media_url("", fallback_url=str(url or ""))
        if ext_url:
            return RedirectResponse(ext_url, status_code=302, headers={"Cache-Control": "private, no-store"})
        raise HTTPException(404, "该任务还没有可用的视频文件")
    base_dir = os.path.realpath(CFG.media_dir)
    path = os.path.join(CFG.media_dir, name)
    if os.path.islink(path) or os.path.commonpath([base_dir, os.path.realpath(path)]) != base_dir or not os.path.isfile(path):
        ext_url = _safe_external_media_url(name, fallback_url=str(url or ""))
        if ext_url:
            return RedirectResponse(ext_url, status_code=302, headers={"Cache-Control": "private, no-store"})
        raise HTTPException(404, "文件不存在")
    import mimetypes
    media_type, _ = mimetypes.guess_type(path)
    return FileResponse(path, media_type=media_type or "video/mp4", filename=name,
                        headers={"Cache-Control": "private, no-store",
                                 "X-Content-Type-Options": "nosniff"})


# ------------------------- 对话（OpenAI 兼容） -------------------------
def _sse(obj: dict) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def _chat_chunk(cid: str, created: int, model: str, delta: dict,
                finish: str | None = None) -> dict:
    return {"id": cid, "object": "chat.completion.chunk", "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _want_usage(stream_options) -> bool:
    """下游（LangChain、部分 SDK / 智能体框架）会带
    `stream_options.include_usage=true`，要求在 [DONE] 之前补一个
    `choices: []` + `usage` 的分片。不发的话少数框架会一直等 usage 而卡住。"""
    if isinstance(stream_options, dict):
        return bool(stream_options.get("include_usage"))
    return False


_CJK_CHARS = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_ZERO_USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def estimate_tokens(text: str | None) -> int:
    """粗估 token：CJK 字符每字 1 个，其余每 4 个字符 1 个（向上取整）。不是真实计量。"""
    if not text:
        return 0
    cjk = len(_CJK_CHARS.findall(text))
    return cjk + -(-(len(text) - cjk) // 4)


def _chat_usage(prompt: str, completion: str) -> dict:
    """MUSE2API_ESTIMATE_USAGE=1 时返回估算用量，否则保持原来的全 0。"""
    if not CFG.estimate_usage:
        return dict(_ZERO_USAGE)
    p, c = estimate_tokens(prompt), estimate_tokens(completion)
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def _usage_headers(headers: dict | None = None) -> dict:
    out = dict(headers or {})
    if CFG.estimate_usage:
        out["X-Muse2api-Usage"] = "estimated"
    return out


def _pace_text(text: str, chunk_size: int = 2, delay: float = 0.012):
    """把大块文本平滑切分为仿原生 LLM 打字机的微流式 Token。
    若传入文本本身微小（<= 3 字），直接秒级放行，零延迟；
    若传入文本是大块（如 DOM 批量刷新），按每 chunk_size 字间隔 delay 平滑输出。
    """
    if not text:
        return
    if len(text) <= 3 or delay <= 0:
        yield text
        return
    for i in range(0, len(text), chunk_size):
        yield text[i:i + chunk_size]
        if i + chunk_size < len(text):
            time.sleep(delay)


_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


@app.post("/v1/chat/completions")
async def chat_completions(req: ChatRequest, response: Response = None, request: Request = None, principal: dict = Depends(api_auth)):
    """OpenAI 兼容的对话接口 —— 各类智能体客户端都能接。

    说明：muse.ai 网页是**自动路由**的 agent，界面上没有模型选择器，所有请求
    都会落到同一个网页助手（自称 Koda，底层是 Muse 系列语言模型）。所以
    `model` 字段只用于兼容下游，不影响路由结果。

    请求带 `tools` 时，会注入【工具调用协议】并把模型输出的 JSON 解析回
    `tool_calls`（muse.ai 没有原生 function calling，这层属于协议适配）。

    对话与生图/生视频共用同一个浏览器实例，靠 `GEN_LOCK` 串行。
    """
    prompt = build_chat_prompt(req.messages) or (req.prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "messages 为空")

    # 工具调用协议默认不注入 —— 实测 muse.ai 的助手会明确拒绝输出"伪工具调用"，
    # 注入反而污染正常回答；详见 config.py 的 tool_protocol 注释。
    tool_note = build_tools_prompt(req.tools) if CFG.tool_protocol else ""
    if tool_note:
        # 放在末尾：开头是 agent 自己的 system 提示，夹在中间容易被忽略；
        # 紧贴用户消息之前，模型对末尾指令的遵守度明显更高。
        prompt = prompt + "\n\n" + tool_note

    model = resolve_model(req.model, default="muse-spark")
    _enforce_endpoint_access(principal, "chat")
    _enforce_model_access(principal, req.model, model)

    # 图片先校验/归一成 Data URL（非法或超限直接 400），纯文本时这里什么都不做。
    refs = chat_images(req.messages)
    images = await asyncio.to_thread(_prepare_reference_images, refs) if refs else []

    allowed_ids = _principal_allowed_accounts(principal)
    timeout = int(req.timeout or CFG.chat_timeout)
    cache_ttl = _effective_chat_cache_ttl() if (not req.stream and not images and not tool_note) else 0
    cache_key = _chat_cache_key("chat", model, prompt, principal) if cache_ttl > 0 else ""
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    if cache_key:
        cached_text = _chat_cache_get(cache_key)
        if cached_text is not None:
            _charge_credits(principal, "chat")
            _record_usage("chat", model, principal, None, True)
            if response is not None:
                response.headers.update(_usage_headers())
                response.headers["X-Muse2api-Cache"] = "HIT"
            return {"id": cid, "object": "chat.completion", "created": created,
                    "model": model,
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": cached_text}}],
                    "usage": _chat_usage(prompt, cached_text)}

    acc = store.pick_account(rotate=True, **({"allowed_ids": allowed_ids} if allowed_ids is not None else {}))
    if not acc:
        if allowed_ids is None and not req.stream and not images and any(n.get("enabled", True) for n in store.list_nodes()):
            with _apikey_slot(principal), _reserve_credits(principal, "chat") as _cr_res:
                peer_res = await asyncio.to_thread(
                    _forward_to_peer_sync, "/chat/completions",
                    req.model_dump(exclude_none=True), timeout,
                )
                if isinstance(peer_res, dict) and isinstance(peer_res.get("choices"), list) and len(peer_res["choices"]) > 0:
                    _commit_reserved_credits(principal, _cr_res, "chat")
                    _record_usage("chat", model, principal, None, True)
                    return peer_res
        raise HTTPException(400, "当前 API Key 绑定的可用账号为空" if allowed_ids is not None else "没有可用账号，请先在管理页面导入 cookie")

    acc_id = acc["id"]
    cookies = acc["cookies"]
    expires = acc.get("cookies_exp")

    def tool_call_deltas(calls: list[dict]) -> list[list[dict]]:
        """按 OpenAI 习惯分两片发：先 id/name，再 arguments 全文。"""
        head = [{"index": i, "id": c["id"], "type": "function",
                 "function": {"name": c["function"]["name"], "arguments": ""}}
                for i, c in enumerate(calls)]
        body = [{"index": i, "function": {"arguments": c["function"]["arguments"]}}
                for i, c in enumerate(calls)]
        return [head, body]

    if req.stream:
        stream_stack = ExitStack()
        try:
            stream_stack.enter_context(_apikey_slot(principal))
            _cr_res = stream_stack.enter_context(_reserve_credits(principal, "chat"))
        except BaseException:
            stream_stack.close()
            raise

        async def async_stream():
            t0 = time.monotonic()
            charged = False
            try:
                def _charge_once():
                    nonlocal charged
                    if not charged:
                        _commit_reserved_credits(principal, _cr_res, "chat")
                        charged = True
                # 握手建立瞬间立即发送 role: assistant 首包，让下游客户端秒级捕获光标
                yield _sse(_chat_chunk(cid, created, model, {"role": "assistant"}))

                raw_out: list[str] = []
                chat_kw = {"account_id": acc_id, "reference_images": images}
                if allowed_ids is not None:
                    chat_kw["allowed_accounts"] = allowed_ids
                async_gen = _async_iter_chat_stream(
                    lambda: safe_chat_stream(cookies, prompt, expires, timeout, **chat_kw),
                    request=request,
                )
                if not tool_note:
                    async for chunk in async_gen:
                        if chunk:
                            _charge_once()
                        raw_out.append(chunk)
                        for piece in _pace_text(chunk):
                            yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                    yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                else:
                    buf, mode = "", None
                    async for chunk in async_gen:
                        if chunk:
                            _charge_once()
                        raw_out.append(chunk)
                        if mode == "text":
                            for piece in _pace_text(chunk):
                                yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            continue
                        buf += chunk
                        if mode is None:
                            head = buf.lstrip()
                            if len(head) >= 3 or (len(head) >= 2 and not head.startswith("`")):
                                if head[0] in "{[" or head.startswith("```"):
                                    mode = "maybe_tool"
                                else:
                                    mode = "text"
                                    for piece in _pace_text(buf):
                                        yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                                    buf = ""
                    if mode == "text":
                        yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                    else:
                        calls, rest = parse_tool_calls(buf)
                        if calls:
                            if rest:
                                for piece in _pace_text(rest):
                                    yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            for piece in tool_call_deltas(calls):
                                yield _sse(_chat_chunk(cid, created, model, {"tool_calls": piece}))
                            yield _sse(_chat_chunk(cid, created, model, {}, finish="tool_calls"))
                        else:
                            if buf:
                                for piece in _pace_text(buf):
                                    yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                if _want_usage(req.stream_options):
                    yield _sse({"id": cid, "object": "chat.completion.chunk",
                                "created": created, "model": model,
                                "choices": [],
                                "usage": _chat_usage(prompt, "".join(raw_out))})
                _record_usage("chat", model, principal, acc_id, True, t0)
                yield "data: [DONE]\n\n"
            except HTTPException as exc:
                _record_usage("chat", model, principal, acc_id, False, t0, error_category=_classify_error_category(exc))
                yield _sse({"error": {"message": str(exc.detail), "type": _err_type(exc.status_code), "code": exc.status_code}})
                yield "data: [DONE]\n\n"
            except MuseAuthError as exc:
                _record_usage("chat", model, principal, acc_id, False, t0, error_category=_classify_error_category(exc))
                yield _sse({"error": {"message": str(exc), "type": "auth_error", "code": 401}})
                yield "data: [DONE]\n\n"
            except MuseGenerationError as exc:
                _record_usage("chat", model, principal, acc_id, False, t0, error_category=_classify_error_category(exc))
                yield _sse({"error": {"message": str(exc), "type": "server_error", "code": 502}})
                yield "data: [DONE]\n\n"
            except Exception as exc:
                _record_usage("chat", model, principal, acc_id, False, t0, error_category=_classify_error_category(exc))
                yield _sse({"error": {"message": f"内部错误: {_redact_log_text(str(exc))}", "type": "server_error", "code": 500}})
                yield "data: [DONE]\n\n"
            finally:
                stream_stack.close()
        try:
            return StreamingResponse(async_stream(), media_type="text/event-stream",
                                     headers=_usage_headers(_SSE_HEADERS))
        except BaseException:
            stream_stack.close()
            raise

    def run() -> str:
        chat_kw = {"account_id": acc_id, "reference_images": images}
        if allowed_ids is not None:
            chat_kw["allowed_accounts"] = allowed_ids
        return "".join(safe_chat_stream(
            cookies, prompt, expires, timeout, **chat_kw))

    t0 = time.monotonic()
    try:
        with _apikey_slot(principal), _reserve_credits(principal, "chat") as _cr_res:
            text = await asyncio.to_thread(run)
            _commit_reserved_credits(principal, _cr_res, "chat")
        _record_usage("chat", model, principal, acc_id, True, t0)
    except HTTPException:
        raise
    except MuseAuthError as exc:
        _record_usage("chat", model, principal, acc_id, False, t0, error_category=_classify_error_category(exc))
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        _record_usage("chat", model, principal, acc_id, False, t0, error_category=_classify_error_category(exc))
        raise HTTPException(502, str(exc))

    usage = _chat_usage(prompt, text)
    if cache_key and text:
        _chat_cache_put(cache_key, text, cache_ttl)
    if response is not None:
        response.headers.update(_usage_headers())
        if cache_key:
            response.headers["X-Muse2api-Cache"] = "MISS"
    if tool_note:
        calls, rest = parse_tool_calls(text)
        if calls:
            return {"id": cid, "object": "chat.completion", "created": created,
                    "model": model,
                    "choices": [{"index": 0, "finish_reason": "tool_calls",
                                 "message": {"role": "assistant",
                                             "content": rest or None,
                                             "tool_calls": calls}}],
                    "usage": usage}
    return {"id": cid, "object": "chat.completion", "created": created,
            "model": model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": text}}],
            "usage": usage}


def _responses_messages(req: ResponsesRequest) -> list[ChatMessage]:
    """把 Responses API 的 instructions / input 归一成 messages。"""
    msgs: list[ChatMessage] = []
    if req.instructions:
        msgs.append(ChatMessage(role="system", content=req.instructions))
    inp = req.input
    if isinstance(inp, str):
        msgs.append(ChatMessage(role="user", content=inp))
        return msgs
    if isinstance(inp, list):
        for item in inp:
            if isinstance(item, str):
                msgs.append(ChatMessage(role="user", content=item))
                continue
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if item.get("role"):                      # message 形态
                msgs.append(ChatMessage(role=item["role"],
                                        content=item.get("content")))
            elif itype == "input_text":
                msgs.append(ChatMessage(role="user", content=item.get("text")))
            elif itype == "input_image":              # 顶层图片输入项
                msgs.append(ChatMessage(role="user", content=[item]))
            elif itype == "function_call_output":
                msgs.append(ChatMessage(role="user", content="【工具执行结果】\n"
                                        + str(item.get("output") or "")))
            elif itype == "function_call":
                msgs.append(ChatMessage(role="assistant", content="【请求调用工具】"
                                        + str(item.get("name") or "")))
    return msgs


def _sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/v1/responses")
async def responses_api(req: ResponsesRequest, response: Response = None, request: Request = None, principal: dict = Depends(api_auth)):
    """OpenAI Responses API —— 新版 Codex 默认走这个端点。

    只实现 Codex 实际用到的子集：文本进 → 文本出（含流式事件）。
    muse.ai 不会返回结构化的 tool_calls，关于工具调用的边界见 README。
    """
    messages = _responses_messages(req)
    prompt = build_chat_prompt(messages)
    if not prompt:
        raise HTTPException(400, "input 为空")

    model = resolve_model(req.model, default="muse-spark")
    _enforce_endpoint_access(principal, "chat")
    _enforce_model_access(principal, req.model, model)

    # 同 /v1/chat/completions：input_image 走真实的图片上传，纯文本零开销。
    refs = chat_images(messages)
    images = await asyncio.to_thread(_prepare_reference_images, refs) if refs else []

    allowed_ids = _principal_allowed_accounts(principal)
    timeout = int(req.timeout or CFG.chat_timeout)
    cache_ttl = _effective_chat_cache_ttl() if (not req.stream and not images) else 0
    cache_key = _chat_cache_key("responses", model, prompt, principal) if cache_ttl > 0 else ""

    rid = "resp_" + uuid.uuid4().hex[:24]
    mid = "msg_" + uuid.uuid4().hex[:24]
    created = int(time.time())

    def envelope(status: str, text: str = "") -> dict:
        done = status == "completed"
        u = _chat_usage(prompt, text) if done else _ZERO_USAGE
        return {"id": rid, "object": "response", "created_at": created,
                "status": status, "model": model,
                "output": [{"type": "message", "id": mid, "role": "assistant",
                            "status": "completed" if done else "in_progress",
                            "content": ([{"type": "output_text", "text": text,
                                          "annotations": []}] if text else [])}],
                "usage": {"input_tokens": u["prompt_tokens"],
                          "output_tokens": u["completion_tokens"],
                          "total_tokens": u["total_tokens"]}}

    if cache_key:
        cached_text = _chat_cache_get(cache_key)
        if cached_text is not None:
            _charge_credits(principal, "chat")
            _record_usage("chat", model, principal, None, True)
            if response is not None:
                response.headers.update(_usage_headers())
                response.headers["X-Muse2api-Cache"] = "HIT"
            return envelope("completed", cached_text)

    acc = store.pick_account(rotate=True, **({"allowed_ids": allowed_ids} if allowed_ids is not None else {}))
    if not acc:
        if allowed_ids is None and not req.stream and not images and any(n.get("enabled", True) for n in store.list_nodes()):
            with _apikey_slot(principal), _reserve_credits(principal, "chat") as _cr_res:
                peer_res = await asyncio.to_thread(
                    _forward_to_peer_sync, "/responses",
                    req.model_dump(exclude_none=True), timeout,
                )
                if isinstance(peer_res, dict) and not peer_res.get("error") and (isinstance(peer_res.get("output"), list) or bool(peer_res.get("output_text"))):
                    _commit_reserved_credits(principal, _cr_res, "chat")
                    _record_usage("chat", model, principal, None, True)
                    return peer_res
        raise HTTPException(400, "当前 API Key 绑定的可用账号为空" if allowed_ids is not None else "没有可用账号，请先在管理页面导入 cookie")

    acc_id, cookies, expires = acc["id"], acc["cookies"], acc.get("cookies_exp")

    if req.stream:
        stream_stack = ExitStack()
        try:
            stream_stack.enter_context(_apikey_slot(principal))
            _cr_res = stream_stack.enter_context(_reserve_credits(principal, "chat"))
        except BaseException:
            stream_stack.close()
            raise

        async def async_stream():
            t0 = time.monotonic()
            charged = False
            try:
                yield _sse_event("response.created", {
                    "type": "response.created",
                    "response": envelope("in_progress")})
                yield _sse_event("response.output_item.added", {
                    "type": "response.output_item.added", "output_index": 0,
                    "item": {"id": mid, "type": "message", "role": "assistant",
                             "status": "in_progress", "content": []}})
                yield _sse_event("response.content_part.added", {
                    "type": "response.content_part.added", "item_id": mid,
                    "output_index": 0, "content_index": 0,
                    "part": {"type": "output_text", "text": "",
                             "annotations": []}})
                full = ""
                resp_kw = {"account_id": acc_id, "reference_images": images}
                if allowed_ids is not None:
                    resp_kw["allowed_accounts"] = allowed_ids
                async for chunk in _async_iter_chat_stream(
                        lambda: safe_chat_stream(cookies, prompt, expires, timeout, **resp_kw),
                        request=request):
                    if chunk and not charged:
                        _commit_reserved_credits(principal, _cr_res, "chat")
                        charged = True
                    full += chunk
                    yield _sse_event("response.output_text.delta", {
                        "type": "response.output_text.delta", "item_id": mid,
                        "output_index": 0, "content_index": 0, "delta": chunk})
                yield _sse_event("response.output_text.done", {
                    "type": "response.output_text.done", "item_id": mid,
                    "output_index": 0, "content_index": 0, "text": full})
                yield _sse_event("response.output_item.done", {
                    "type": "response.output_item.done", "output_index": 0,
                    "item": {"id": mid, "type": "message", "role": "assistant",
                             "status": "completed",
                             "content": [{"type": "output_text", "text": full,
                                          "annotations": []}]}})
                _record_usage("chat", model, principal, acc_id, True, t0)
                yield _sse_event("response.completed", {
                    "type": "response.completed",
                    "response": envelope("completed", full)})
            except Exception as exc:  # noqa: BLE001
                _record_usage("chat", model, principal, acc_id, False, t0, error_category=_classify_error_category(exc))
                log.warning("responses 流式失败: %s", type(exc).__name__)
                code = exc.status_code if isinstance(exc, HTTPException) else (401 if isinstance(exc, MuseAuthError) else 502)
                msg = str(exc.detail) if isinstance(exc, HTTPException) else _redact_log_text(str(exc))
                failed_env = envelope("failed")
                failed_env["error"] = {"code": _err_type(code), "message": msg}
                if failed_env.get("output"):
                    failed_env["output"][0]["status"] = "failed"
                yield _sse_event("response.failed", {
                    "type": "response.failed",
                    "response": failed_env})
            finally:
                stream_stack.close()
        try:
            return StreamingResponse(async_stream(), media_type="text/event-stream",
                                     headers=_usage_headers(_SSE_HEADERS))
        except BaseException:
            stream_stack.close()
            raise

    def run() -> str:
        resp_kw = {"account_id": acc_id, "reference_images": images}
        if allowed_ids is not None:
            resp_kw["allowed_accounts"] = allowed_ids
        return "".join(safe_chat_stream(
            cookies, prompt, expires, timeout, **resp_kw))

    t0 = time.monotonic()
    try:
        with _apikey_slot(principal), _reserve_credits(principal, "chat") as _cr_res:
            text = await asyncio.to_thread(run)
            _commit_reserved_credits(principal, _cr_res, "chat")
        _record_usage("chat", model, principal, acc_id, True, t0)
    except HTTPException:
        raise
    except MuseAuthError as exc:
        _record_usage("chat", model, principal, acc_id, False, t0, error_category=_classify_error_category(exc))
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        _record_usage("chat", model, principal, acc_id, False, t0, error_category=_classify_error_category(exc))
        raise HTTPException(502, str(exc))

    if cache_key and text:
        _chat_cache_put(cache_key, text, cache_ttl)
    if response is not None:
        response.headers.update(_usage_headers())
        if cache_key:
            response.headers["X-Muse2api-Cache"] = "MISS"
    return envelope("completed", text)


class AnthropicMessagesRequest(BaseModel):
    model: str = "claude-3-5-sonnet-20241022"
    messages: list[dict] = Field(default_factory=list)
    system: Any = None
    max_tokens: int | None = 4096
    stream: bool = False
    temperature: float | None = None
    timeout: int | None = Field(default=None, ge=1, le=1800)
    tools: list[dict] | None = None

    @field_validator("temperature", mode="before")
    @classmethod
    def _reject_bad_temperature(cls, value):
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("temperature must be a finite number, not a boolean")
        try:
            if not math.isfinite(float(value)):
                raise ValueError("temperature must be a finite number, not a boolean")
        except (TypeError, ValueError, OverflowError):
            raise ValueError("temperature must be a finite number, not a boolean") from None
        return value

    @field_validator("max_tokens", "timeout", mode="before")
    @classmethod
    def _reject_bool_ints(cls, value):
        if isinstance(value, bool):
            raise ValueError("must be an integer, not a boolean")
        return value


_MEDIA_TYPE_RE = re.compile(r"^[A-Za-z0-9.+_-]+/[A-Za-z0-9.+_-]+$")


def _extract_anthropic_images(messages: list[dict]) -> list[str]:
    refs: list[str] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").strip().lower()
        if role != "user":
            continue
        content = m.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "image":
                continue
            src = block.get("source")
            if not isinstance(src, dict):
                continue
            stype = str(src.get("type") or "").strip().lower()
            if stype == "base64":
                media_type = str(src.get("media_type") or "image/png").strip()
                if not _MEDIA_TYPE_RE.match(media_type):
                    raise HTTPException(400, f"无效的 image media_type: {media_type[:40]}")
                data = str(src.get("data") or "").strip()
                if data:
                    refs.append(f"data:{media_type};base64,{data}")
            elif stype == "url":
                url = str(src.get("url") or "").strip()
                if url:
                    refs.append(url)
            if len(refs) > MAX_REFERENCE_IMAGES:
                raise HTTPException(400, f"参考图片数量超过上限 ({MAX_REFERENCE_IMAGES})")
    return refs


@app.post("/v1/messages")
async def anthropic_messages(req: AnthropicMessagesRequest, response: Response = None, request: Request = None, principal: dict = Depends(api_auth)):
    """Anthropic Messages API 兼容端点 —— 支持文本与图片多模态对话（含流式事件）。

    历史 tool_use / tool_result 块扁平化为纯文本上下文，不处理 req.tools，
    也不会返回结构化的 tool_use，固定输出 text_delta 与 stop_reason: "end_turn"。
    关于工具调用的边界见 README。
    """
    system_text = ""
    if isinstance(req.system, str):
        system_text = req.system.strip()
    elif isinstance(req.system, list):
        parts = []
        for item in req.system:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
            elif isinstance(item, str):
                parts.append(item)
        system_text = "\n".join(parts).strip()

    turns = []
    for m in req.messages:
        role = (m.get("role") or "").strip().lower()
        content = m.get("content")
        text = ""
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text_blocks = []
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        text_blocks.append(str(block.get("text") or ""))
                    elif block.get("type") == "tool_result":
                        content_sub = block.get("content")
                        if isinstance(content_sub, list):
                            sub_texts = [str(x.get("text") or "") for x in content_sub if isinstance(x, dict)]
                            text_blocks.append("【工具结果】\n" + "\n".join(sub_texts))
                        else:
                            text_blocks.append("【工具结果】\n" + str(content_sub or ""))
                    elif block.get("type") == "tool_use":
                        text_blocks.append(f"【调用工具 {block.get('name')}】: {json.dumps(block.get('input') or {}, ensure_ascii=False)}")
                elif isinstance(block, str):
                    text_blocks.append(block)
            text = "\n".join(text_blocks)
        if text.strip():
            turns.append((role, text.strip()))

    model = resolve_model(req.model, default="muse-spark")
    _enforce_endpoint_access(principal, "chat")
    _enforce_model_access(principal, req.model, model)

    refs = _extract_anthropic_images(req.messages)
    images = await asyncio.to_thread(_prepare_reference_images, refs) if refs else []

    full_parts = []
    if system_text:
        full_parts.append(f"【系统设定】\n{system_text}\n")
    for r, t in turns:
        r_name = "User" if r == "user" else "Assistant"
        full_parts.append(f"{r_name}: {t}")
    prompt = "\n\n".join(full_parts)
    if not turns and not images:
        raise HTTPException(400, "messages 为空")
    if not prompt:
        prompt = "请描述并分析这些图片"

    allowed_ids = _principal_allowed_accounts(principal)
    timeout = int(req.timeout or CFG.chat_timeout)
    msg_id = "msg_" + uuid.uuid4().hex[:24]
    cache_ttl = _effective_chat_cache_ttl() if (not req.stream and not images) else 0
    cache_key = _chat_cache_key("anthropic", model, prompt, principal) if cache_ttl > 0 else ""
    if cache_key:
        cached_text = _chat_cache_get(cache_key)
        if cached_text is not None:
            _charge_credits(principal, "chat")
            _record_usage("chat", model, principal, None, True)
            if response is not None:
                response.headers.update(_usage_headers())
                response.headers["X-Muse2api-Cache"] = "HIT"
            usage = _chat_usage(prompt, cached_text)
            return {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": cached_text}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": usage["prompt_tokens"],
                    "output_tokens": usage["completion_tokens"],
                },
            }
    acc = store.pick_account(rotate=True, **({"allowed_ids": allowed_ids} if allowed_ids is not None else {}))
    if not acc:
        if allowed_ids is None and not req.stream and not images and any(n.get("enabled", True) for n in store.list_nodes()):
            with _apikey_slot(principal), _reserve_credits(principal, "chat") as _cr_res:
                peer_res = await asyncio.to_thread(
                    _forward_to_peer_sync, "/messages",
                    req.model_dump(exclude_none=True), timeout,
                )
                if isinstance(peer_res, dict) and isinstance(peer_res.get("content"), list) and len(peer_res["content"]) > 0:
                    _commit_reserved_credits(principal, _cr_res, "chat")
                    _record_usage("chat", model, principal, None, True)
                    return peer_res
        raise HTTPException(400, "当前 API Key 绑定的可用账号为空" if allowed_ids is not None else "没有可用账号，请先在管理页面导入 cookie")

    acc_id, cookies, expires = acc["id"], acc["cookies"], acc.get("cookies_exp")
    stream_kw: dict[str, Any] = {"account_id": acc_id}
    if images:
        stream_kw["reference_images"] = images
    if allowed_ids is not None:
        stream_kw["allowed_accounts"] = allowed_ids

    if req.stream:
        stream_stack = ExitStack()
        try:
            stream_stack.enter_context(_apikey_slot(principal))
            _cr_res = stream_stack.enter_context(_reserve_credits(principal, "chat"))
        except BaseException:
            stream_stack.close()
            raise

        async def async_stream():
            t0 = time.monotonic()
            charged = False
            try:
                start_usage = _chat_usage(prompt, "")
                yield _sse_event("message_start", {
                    "type": "message_start",
                    "message": {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": model,
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": start_usage["prompt_tokens"],
                            "output_tokens": 0,
                        },
                    },
                })
                yield _sse_event("content_block_start", {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                })
                raw_out: list[str] = []
                async for chunk in _async_iter_chat_stream(
                        lambda: safe_chat_stream(cookies, prompt, expires, timeout, **stream_kw),
                        request=request):
                    if chunk and not charged:
                        _commit_reserved_credits(principal, _cr_res, "chat")
                        charged = True
                    raw_out.append(chunk)
                    for piece in _pace_text(chunk):
                        yield _sse_event("content_block_delta", {
                            "type": "content_block_delta",
                            "index": 0,
                            "delta": {"type": "text_delta", "text": piece},
                        })
                yield _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0})
                final_usage = _chat_usage(prompt, "".join(raw_out))
                _record_usage("chat", model, principal, acc_id, True, t0)
                yield _sse_event("message_delta", {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": final_usage["completion_tokens"]},
                })
                yield _sse_event("message_stop", {"type": "message_stop"})
            except HTTPException as exc:
                _record_usage("chat", model, principal, acc_id, False, t0, error_category=_classify_error_category(exc))
                yield _sse_event("error", {"type": "error", "error": {"type": _anthropic_err_type(exc.status_code), "message": str(exc.detail)}})
            except MuseAuthError as exc:
                _record_usage("chat", model, principal, acc_id, False, t0, error_category=_classify_error_category(exc))
                yield _sse_event("error", {"type": "error", "error": {"type": "authentication_error", "message": str(exc)}})
            except MuseGenerationError as exc:
                _record_usage("chat", model, principal, acc_id, False, t0, error_category=_classify_error_category(exc))
                yield _sse_event("error", {"type": "error", "error": {"type": "api_error", "message": str(exc)}})
            except Exception as exc:  # noqa: BLE001
                _record_usage("chat", model, principal, acc_id, False, t0, error_category=_classify_error_category(exc))
                log.warning("anthropic messages 流式失败: %s", type(exc).__name__)
                yield _sse_event("error", {"type": "error", "error": {"type": "api_error", "message": _redact_log_text(str(exc))}})
            finally:
                stream_stack.close()

        try:
            return StreamingResponse(
                async_stream(),
                media_type="text/event-stream; charset=utf-8",
                headers=_usage_headers(_SSE_HEADERS),
            )
        except BaseException:
            stream_stack.close()
            raise

    def run() -> str:
        return "".join(safe_chat_stream(cookies, prompt, expires, timeout, **stream_kw))

    t0 = time.monotonic()
    try:
        with _apikey_slot(principal), _reserve_credits(principal, "chat") as _cr_res:
            text = await asyncio.to_thread(run)
            _commit_reserved_credits(principal, _cr_res, "chat")
        _record_usage("chat", model, principal, acc_id, True, t0)
    except HTTPException:
        raise
    except MuseAuthError as exc:
        _record_usage("chat", model, principal, acc_id, False, t0, error_category=_classify_error_category(exc))
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        _record_usage("chat", model, principal, acc_id, False, t0, error_category=_classify_error_category(exc))
        raise HTTPException(502, str(exc))

    usage = _chat_usage(prompt, text)
    if cache_key and text:
        _chat_cache_put(cache_key, text, cache_ttl)
    if response is not None:
        response.headers.update(_usage_headers())
        if cache_key:
            response.headers["X-Muse2api-Cache"] = "MISS"
    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage["prompt_tokens"],
            "output_tokens": usage["completion_tokens"],
        },
    }


def _safe_media_path(name: str) -> str:
    if (not isinstance(name, str) or not name or "/" in name or "\\" in name
            or ":" in name or name in (".", "..") or "\x00" in name or name.startswith(".")):
        raise HTTPException(400, "非法文件名")
    candidate = os.path.join(CFG.media_dir, name)
    if os.path.islink(candidate):
        raise HTTPException(404, "文件不存在")
    base_real = os.path.realpath(CFG.media_dir)
    full_real = os.path.realpath(candidate)
    try:
        if os.path.commonpath([base_real, full_real]) != base_real:
            raise HTTPException(400, "非法文件名")
    except ValueError:
        raise HTTPException(400, "非法文件名") from None
    return candidate


def _safe_external_media_url(name: str, fallback_url: str = "") -> str | None:
    from urllib.parse import urlsplit
    cand = ""
    if name and hasattr(store, "get_media_meta"):
        meta = store.get_media_meta(name) or {}
        cand = str(meta.get("external_url") or "").strip()
    if not cand and fallback_url:
        cand = str(fallback_url).strip()
    if not cand:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cand):
        return None
    try:
        parsed = urlsplit(cand)
    except ValueError:
        return None
    if (parsed.scheme.lower() not in ("http", "https")
            or not parsed.netloc
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None):
        return None
    path_low = (parsed.path or "").rstrip("/").lower()
    if re.search(r"/v1/videos/[^/]+/content$", path_low):
        return None
    if name and path_low.endswith("/v1/media/" + name.lower()):
        return None
    return cand


_SAFE_INLINE_MEDIA_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif",
    ".mp4", ".webm", ".mov", ".m4v",
    ".mp3", ".wav", ".ogg", ".m4a",
})


@app.get("/v1/media/{name}")
@app.head("/v1/media/{name}")
def get_media(name: str, request: Request = None):
    _enforce_ip_access(_client_ip(request))
    p = _safe_media_path(name)
    if not os.path.isfile(p) or os.path.islink(p):
        ext_url = _safe_external_media_url(name)
        if ext_url:
            return RedirectResponse(ext_url, status_code=302,
                                    headers={"Cache-Control": "private, max-age=300"})
        raise HTTPException(404, "文件不存在")
    sec_headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    }
    if os.path.splitext(name)[1].lower() not in _SAFE_INLINE_MEDIA_EXTS:
        return FileResponse(p, media_type="application/octet-stream", filename=name, headers=sec_headers)
    return FileResponse(p, headers={**sec_headers, "Cache-Control": "public, max-age=604800"})


def _generation_queue_payload() -> dict:
    st = QUEUE_POLICY.settings()
    return {
        **st,
        "effective_max_concurrency": GEN_LOCK.limit,
        "in_use": GEN_LOCK.in_use,
        "env_default_concurrency": CFG.max_concurrency,
    }


@app.get("/admin/generation-queue")
def get_generation_queue(_=Depends(auth_readonly)):
    return _generation_queue_payload()

@app.put("/admin/generation-queue")
def save_generation_queue(req: QueueSettings, _=Depends(auth)):
    QUEUE_POLICY.save(req)
    target_conc = req.max_concurrency if req.max_concurrency is not None else CFG.max_concurrency
    GEN_LOCK.set_limit(target_conc)
    _record_audit("queue_settings_updated", f"timeout={req.queue_timeout},max_concurrency={GEN_LOCK.limit}")
    return _generation_queue_payload()


@app.get("/admin/queue/live")
def get_live_queue(_=Depends(auth_readonly)):
    """Real-time snapshot of running jobs, FIFO queued jobs, and busy accounts."""
    now_s = int(time.time())
    with ACCOUNT_POOL.cond:
        busy_ids = sorted(ACCOUNT_POOL.busy_accounts)
    accs = store.list_accounts() if hasattr(store, "list_accounts") else []
    acc_labels = {str(a.get("id")): str(a.get("label") or a.get("id")) for a in accs}
    busy_accounts = [{"id": aid, "label": acc_labels.get(aid, aid)} for aid in busy_ids]
    snap = store.snapshot_tasks() if hasattr(store, "snapshot_tasks") else list(store.tasks.values())
    running_raw = []
    queued_raw = []
    for t in snap:
        st = str(t.get("status") or "").lower()
        if st in ("processing", "running"):
            running_raw.append(t)
        elif st in ("queued", "pending"):
            queued_raw.append(t)
    running_raw.sort(key=lambda t: float(t.get("started_at") or t.get("created_at") or 0))
    queued_raw.sort(key=lambda t: float(t.get("created_at") or 0))
    running_out = []
    for t in running_raw:
        acc_id = str(t.get("account") or "")
        started = float(t.get("started_at") or t.get("created_at") or now_s)
        running_out.append({
            "id": t.get("id"),
            "kind": t.get("kind") or "",
            "model": t.get("model") or "",
            "account": acc_id,
            "account_label": acc_labels.get(acc_id, acc_id) if acc_id else "",
            "prompt": str(t.get("prompt") or "")[:120],
            "elapsed_sec": max(0, int(now_s - started)),
            "queue_elapsed": t.get("queue_elapsed") or 0,
            "attempt": _clamp_query_int(t.get("attempt"), 1, 1, 100),
            "progress": _clamp_query_int(t.get("progress"), 0, 0, 100),
        })
    queued_out = []
    for pos, t in enumerate(queued_raw, 1):
        created = float(t.get("created_at") or now_s)
        queued_out.append({
            "position": pos,
            "id": t.get("id"),
            "kind": t.get("kind") or "",
            "model": t.get("model") or "",
            "prompt": str(t.get("prompt") or "")[:120],
            "wait_sec": max(0, int(now_s - created)),
        })
    active_videos = sum(1 for t in (running_raw + queued_raw) if (t.get("kind") or "") == "video")
    return {
        "now": now_s,
        "concurrency": {
            "limit": GEN_LOCK.limit,
            "in_use": GEN_LOCK.in_use,
            "available": max(0, GEN_LOCK.limit - GEN_LOCK.in_use),
        },
        "video_queue": {
            "active": active_videos,
            "limit": _effective_video_queue_limit(),
        },
        "queue_timeout": QUEUE_POLICY.settings().get("queue_timeout", 3600),
        "busy_accounts": busy_accounts,
        "running": running_out,
        "queued": queued_out,
    }


@app.get("/admin/model-aliases")
def get_model_aliases_endpoint(_=Depends(auth_readonly)):
    return {
        "aliases": store.get_model_aliases(),
        "targets": list(store.CANONICAL_MODEL_TARGETS),
        "builtin_count": len(MODEL_ALIASES),
    }


@app.put("/admin/model-aliases")
def save_model_aliases_endpoint(payload: Any = Body(...), _=Depends(auth)):
    raw = payload.get("aliases") if isinstance(payload, dict) and "aliases" in payload else payload
    if not isinstance(raw, dict):
        raise HTTPException(400, "aliases 必须是对象")
    try:
        saved = store.save_model_aliases(raw)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    _record_audit("model_aliases_updated", f"count={len(saved)}")
    return {
        "ok": True,
        "aliases": saved,
        "targets": list(store.CANONICAL_MODEL_TARGETS),
    }

@app.get("/v1/media/{name}/thumbnail")
@app.head("/v1/media/{name}/thumbnail")
def get_media_thumbnail(name: str, request: Request = None):
    _enforce_ip_access(_client_ip(request))
    try:
        _safe_media_path(name)
        path = video_thumbnail(CFG.media_dir, os.path.join(CFG.data_dir, "thumbnails"), name)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except FileNotFoundError:
        raise HTTPException(404, "文件不存在")
    except ThumbnailUnavailable:
        raise HTTPException(503, "视频缩略图暂不可用")
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})


def _clear_media_thumbnail(name: str):
    try:
        clear_thumbnail(os.path.join(CFG.data_dir, "thumbnails"), name)
    except OSError:
        log.warning("Could not remove cached thumbnail for %s", name)


# ------------------------- 管理：总览 -------------------------
@app.get("/admin/status")
def admin_status(role: str = Depends(auth_readonly)):
    base = _public_base()
    media_count = 0
    media_bytes = 0
    if os.path.isdir(CFG.media_dir):
        for name in os.listdir(CFG.media_dir):
            if name.startswith("."):
                continue
            p = os.path.join(CFG.media_dir, name)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            media_count += 1
            try:
                media_bytes += os.stat(p).st_size
            except OSError:
                pass
    active_tasks = store.active_task_count()
    return {
        "role": role,
        "version": _runtime_app_version(),
        "uptime_sec": max(0, int(time.time() - _SERVER_STARTED_AT)),
        "concurrency": {"limit": GEN_LOCK.limit, "in_use": GEN_LOCK.in_use},
        "active_tasks": active_tasks,
        "accounts": store.list_accounts(),
        "stats": store.stats(),
        "generation_queue": QUEUE_POLICY.settings(),
        "tasks": store.list_tasks(20),
        "media_count": media_count,
        "media_bytes": media_bytes,
        "browser_running": bool(engine.proc and engine.proc.poll() is None),
        "essential_cookies": list(ESSENTIAL_COOKIES),
        "base_url": f"{base}/v1" if base else "",
        "config": {"site": CFG.site_url, "cdp_port": CFG.cdp_port,
                   "image_timeout": CFG.image_timeout,
                   "video_timeout": CFG.video_timeout,
                   "host": CFG.host, "port": CFG.port,
                   "public_base": base},
    }


_AUDIT_CATEGORIES = {
    "security": {"master_key_rotated", "master_key_updated", "subkey_created", "subkey_batch_created", "subkey_updated",
                 "subkey_deleted", "subkey_rotated", "subkey_reset_usage", "auth_rate_limited", "ip_blocked"},
    "account": {"account_added", "account_deleted", "account_cookies_updated", "account_groups_batch",
                "account_disable_error", "account_disable_expired", "account_recover_errors", "account_enable_all", "circuit_cleared", "proxy_assigned"},
    "system": {"tasks_cleared", "task_cancelled", "storage_cleanup", "online_upgrade", "backup_exported", "backup_imported",
               "maintenance_updated", "webhook_updated", "s3_updated", "s3_backfill", "templates_updated", "cache_cleared",
               "media_tagged", "media_favorite_batch"},
}


@app.get("/admin/audit")
def admin_audit(limit: int = 50, category: str = "", q: str = "", _=Depends(auth_readonly)):
    safe_limit = _clamp_query_int(limit, 50, 1, 200)
    cat = (category or "").strip().lower()
    allowed_events = _AUDIT_CATEGORIES.get(cat)
    kw = (q or "").strip().lower()
    with _AUDIT_LOCK:
        items = list(reversed(_AUDIT_LOG))
    if allowed_events is not None:
        items = [e for e in items if e.get("event") in allowed_events]
    if kw:
        items = [
            e for e in items
            if kw in str(e.get("event") or "").lower()
            or kw in str(e.get("target") or "").lower()
            or kw in str(e.get("detail") or "").lower()
        ]
    return {"events": items[:safe_limit], "total": len(items)}


@app.get("/admin/logs")
def admin_logs(limit: int = 100, level: str = "", q: str = "", _=Depends(auth_readonly)):
    safe_limit = _clamp_query_int(limit, 100, 1, 300)
    lvl = (level or "").strip().upper()
    if lvl in ("", "ALL"):
        lvl = ""
    kw = (q or "").strip().lower()
    with _LOG_BUFFER_LOCK:
        items = list(reversed(_LOG_BUFFER))
    if lvl:
        items = [x for x in items if x.get("level") == lvl]
    if kw:
        items = [x for x in items if kw in str(x.get("message") or "").lower()]
    return {"logs": items[:safe_limit], "total": len(items)}


WEBHOOK_EVENTS = ("task_completed", "task_failed", "account_error", "account_expiring", "subkey_quota_low", "daily_digest")
WEBHOOK_FORMATS = ("generic", "feishu", "telegram", "wecom", "dingtalk", "discord")


def _validate_webhook_url(raw_url: str) -> str:
    import ipaddress
    import socket
    from urllib.parse import urlsplit
    raw_in = str(raw_url or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_in):
        raise HTTPException(400, "Webhook URL 包含非法字符")
    url = raw_in.strip()
    if not url:
        raise HTTPException(400, "请填写 Webhook URL")
    if any(ch.isspace() for ch in url):
        raise HTTPException(400, "Webhook URL 包含非法字符")
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise HTTPException(400, "Webhook URL 格式无效") from None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "Webhook URL 仅支持 http:// 或 https://")
    try:
        raw_port = parsed.port
    except ValueError:
        raise HTTPException(400, "URL 端口无效") from None
    if raw_port is not None and not (1 <= raw_port <= 65535):
        raise HTTPException(400, "URL 端口无效")
    port = raw_port if raw_port is not None else (443 if parsed.scheme == "https" else 80)
    if not getattr(CFG, "webhook_allow_private", False):
        host = parsed.hostname
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            raise HTTPException(400, f"无法解析 Webhook 域名: {host}") from None
        if not infos:
            raise HTTPException(400, f"无法解析 Webhook 域名: {host}")
        _nat64_wk = ipaddress.IPv6Network("64:ff9b::/96")
        _nat64_loc = ipaddress.IPv6Network("64:ff9b:1::/48")
        for info in infos:
            ip_str = info[4][0]
            try:
                ip_obj = ipaddress.ip_address(ip_str)
                if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
                    ip_obj = ip_obj.ipv4_mapped
            except ValueError:
                raise HTTPException(400, "Webhook 目标地址无效") from None
            if (not ip_obj.is_global or ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local
                    or ip_obj.is_multicast or ip_obj.is_reserved or ip_obj.is_unspecified
                    or (isinstance(ip_obj, ipaddress.IPv6Address) and (ip_obj in _nat64_wk or ip_obj in _nat64_loc))):
                raise HTTPException(400, "默认禁止向内网/回环/CGNAT/元数据地址发送 Webhook（可设 MUSE2API_WEBHOOK_ALLOW_PRIVATE=1 解除）")
    return url


def _public_webhook(cfg_obj: dict) -> dict:
    raw_ev = cfg_obj.get("events")
    ev_src = list(WEBHOOK_EVENTS) if raw_ev is None else (list(raw_ev) if isinstance(raw_ev, (list, tuple, set)) else list(WEBHOOK_EVENTS))
    events = [e for e in ev_src if e in WEBHOOK_EVENTS]
    return {
        "enabled": bool(cfg_obj.get("enabled", False)),
        "url": str(cfg_obj.get("url") or ""),
        "format": str(cfg_obj.get("format") or "generic") if cfg_obj.get("format") in WEBHOOK_FORMATS else "generic",
        "telegram_chat_id": str(cfg_obj.get("telegram_chat_id") or ""),
        "events": events,
        "has_secret": bool(cfg_obj.get("secret")),
        "quiet_hours_enabled": bool(cfg_obj.get("quiet_hours_enabled", False)),
        "quiet_start": str(cfg_obj.get("quiet_start") or "23:00"),
        "quiet_end": str(cfg_obj.get("quiet_end") or "08:00"),
        "quiet_allow_critical": bool(cfg_obj.get("quiet_allow_critical", True)),
    }


def _parse_hhmm(val: Any, default: str) -> str:
    s = str(val or "").strip()
    if not s:
        return default
    m = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if not m:
        raise HTTPException(400, f"免打扰时间格式无效: {s}（应为 HH:MM）")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise HTTPException(400, f"免打扰时间范围无效: {s}")
    return f"{hh:02d}:{mm:02d}"


def _in_quiet_hours(cfg_obj: dict, now_ts: float | None = None) -> bool:
    if not cfg_obj.get("quiet_hours_enabled"):
        return False
    try:
        sh, sm = map(int, str(cfg_obj.get("quiet_start") or "23:00").split(":"))
        eh, em = map(int, str(cfg_obj.get("quiet_end") or "08:00").split(":"))
    except ValueError:
        return False
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        return False
    lt = time.localtime(now_ts if now_ts is not None else time.time())
    cur_m = lt.tm_hour * 60 + lt.tm_min
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m


def _format_webhook_payload(fmt: str, event: str, data: dict, chat_id: str = "", secret: str = "") -> tuple[dict, dict]:
    title_map = {
        "task_completed": "✅ 任务完成",
        "task_failed": "❌ 任务失败",
        "account_error": "⚠️ 账号异常",
        "account_expiring": "⏳ 账号即将过期",
        "subkey_quota_low": "📉 子密钥额度预警",
        "daily_digest": "📊 每日运行日报",
        "webhook_test": "🔔 测试通知",
    }
    head = title_map.get(event, event)
    parts = [f"[muse2api] {head}"]
    if data.get("task_id"):
        parts.append(f"任务：{data['task_id']} ({data.get('kind', '')})")
    if data.get("account"):
        parts.append(f"账号：{data.get('label') or data['account']}")
    if data.get("url"):
        parts.append(f"结果：{data['url']}")
    if data.get("prompt"):
        parts.append(f"提示词：{str(data['prompt'])[:120]}")
    if data.get("error"):
        parts.append(f"错误：{str(data['error'])[:200]}")
    if data.get("message"):
        parts.append(str(data["message"])[:200])
    summary = "\n".join(parts)

    headers = {"Content-Type": "application/json", "User-Agent": "muse2api-webhook"}
    if fmt == "feishu":
        payload = {"msg_type": "text", "content": {"text": summary}}
    elif fmt in ("wecom", "dingtalk"):
        payload = {"msgtype": "text", "text": {"content": summary}}
    elif fmt == "discord":
        payload = {"content": summary[:1900]}
    elif fmt == "telegram":
        payload = {"chat_id": chat_id, "text": summary}
    else:
        payload = {"event": event, "timestamp": int(time.time()), "version": _runtime_app_version(), "data": data}
    if secret:
        import hmac
        raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        sig = hmac.new(secret.encode("utf-8"), raw_bytes, hashlib.sha256).hexdigest()
        headers["X-Muse2api-Signature"] = f"sha256={sig}"
    return payload, headers


@app.get("/admin/pool/capacity")
def get_pool_capacity(_=Depends(auth_readonly)):
    """Real-time pool capacity and 24h rolling video slot forecast."""
    now_s = int(time.time())
    slots_per_account = 30
    accs = store.list_accounts() if hasattr(store, "list_accounts") else []
    with ACCOUNT_POOL.cond:
        busy_set = set(ACCOUNT_POOL.busy_accounts)
    total = len(accs)
    enabled = 0
    busy = 0
    chat_ready = 0
    image_ready = 0
    video_ready = 0
    video_cooldown_count = 0
    circuit_open_count = 0
    expired_count = 0
    error_count = 0
    video_24h_used = 0
    video_slots_total = 0
    video_slots_remaining = 0
    next_video_slot_at = None
    next_recovery_at = None
    group_map: dict[str, dict[str, Any]] = {}

    for a in accs:
        aid = str(a.get("id") or "")
        is_en = bool(a.get("enabled", True))
        if is_en:
            enabled += 1
        if aid and aid in busy_set:
            busy += 1
        raw_exp = a.get("expires_at")
        is_exp = False
        if raw_exp is not None and not isinstance(raw_exp, bool):
            try:
                exp_f = float(raw_exp)
                is_exp = math.isfinite(exp_f) and exp_f <= now_s
            except (TypeError, ValueError, OverflowError):
                is_exp = False
        is_err = (a.get("ok") is False) or (_clamp_query_int(a.get("cookie_count"), 0, 0, 10000) <= 0)
        is_circ = _clamp_query_int(a.get("circuit_open_left"), 0, 0, 10**9) > 0
        is_vcool = _clamp_query_int(a.get("video_cooldown_left"), 0, 0, 10**9) > 0
        if is_en:
            if is_exp:
                expired_count += 1
            if is_err:
                error_count += 1
            if is_circ:
                circuit_open_count += 1
                cu = _clamp_query_int(a.get("circuit_open_until"), 0, 0, 10**12)
                if cu > now_s and (next_recovery_at is None or cu < next_recovery_at):
                    next_recovery_at = cu
            if is_vcool:
                video_cooldown_count += 1
                vu = _clamp_query_int(a.get("video_cooldown_until"), 0, 0, 10**12)
                if vu > now_s and (next_recovery_at is None or vu < next_recovery_at):
                    next_recovery_at = vu
            v_used = _clamp_query_int(a.get("video_24h_count"), 0, 0, 10**6)
            if v_used > 0:
                ns = _clamp_query_int(a.get("video_next_slot_at"), 0, 0, 10**12)
                if ns > now_s and (next_video_slot_at is None or ns < next_video_slot_at):
                    next_video_slot_at = ns
        c_ok = is_en and not is_err and not is_exp and not is_circ
        v_ok = c_ok and not is_vcool
        rem_slots = 0
        if c_ok:
            chat_ready += 1
            image_ready += 1
        if v_ok:
            video_ready += 1
            used_v = _clamp_query_int(a.get("video_24h_count"), 0, 0, 10**6)
            rem_slots = max(0, slots_per_account - used_v)
            video_24h_used += used_v
            video_slots_total += slots_per_account
            video_slots_remaining += rem_slots
        raw_groups = a.get("groups")
        if isinstance(raw_groups, list):
            for g in raw_groups:
                gn = str(g or "").strip().lower()
                if not gn:
                    continue
                row = group_map.setdefault(gn, {
                    "group": gn,
                    "total": 0,
                    "chat_ready": 0,
                    "image_ready": 0,
                    "video_ready": 0,
                    "video_slots_remaining": 0,
                })
                row["total"] += 1
                if c_ok:
                    row["chat_ready"] += 1
                    row["image_ready"] += 1
                if v_ok:
                    row["video_ready"] += 1
                    row["video_slots_remaining"] += rem_slots

    return {
        "now": now_s,
        "concurrency": {"limit": GEN_LOCK.limit, "in_use": GEN_LOCK.in_use},
        "total": total,
        "enabled": enabled,
        "busy": busy,
        "chat_ready": chat_ready,
        "image_ready": image_ready,
        "video_ready": video_ready,
        "video_cooldown_count": video_cooldown_count,
        "circuit_open_count": circuit_open_count,
        "expired_count": expired_count,
        "error_count": error_count,
        "video_slots_per_account": slots_per_account,
        "video_24h_used": video_24h_used,
        "video_slots_total": video_slots_total,
        "video_slots_remaining": video_slots_remaining,
        "next_video_slot_at": next_video_slot_at,
        "next_recovery_at": next_recovery_at,
        "groups": [group_map[k] for k in sorted(group_map)],
    }


@app.get("/admin/pool/advisor")
def get_pool_advisor(_=Depends(auth_readonly)):
    """Analyze live pool, proxy, subkey, and storage state and return prioritized recommendations."""
    now = int(time.time())
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    accs = store.list_accounts() if hasattr(store, "list_accounts") else []
    enabled_accs = [a for a in accs if a.get("enabled", True)]
    proxies = store.list_proxies() if hasattr(store, "list_proxies") else []
    keys = store.list_api_keys() if hasattr(store, "list_api_keys") else []

    expired_cnt = 0
    expiring_24h_cnt = 0
    circuit_cnt = 0
    error_cnt = 0
    healthy_accs = []
    proxy_usage: dict[str, int] = {}

    for a in enabled_accs:
        exp = a.get("expires_at")
        is_exp = False
        if exp and not isinstance(exp, bool):
            try:
                exp_i = int(exp)
                if exp_i <= now:
                    expired_cnt += 1
                    is_exp = True
                elif exp_i <= now + 86400:
                    expiring_24h_cnt += 1
            except (TypeError, ValueError):
                pass
        if (a.get("circuit_open_left") or 0) > 0:
            circuit_cnt += 1
        if a.get("ok") is False:
            error_cnt += 1
        elif (not is_exp
              and (a.get("circuit_open_left") or 0) <= 0
              and (a.get("cookie_count") or 0) > 0):
            healthy_accs.append(a)
        px = a.get("proxy")
        if isinstance(px, dict) and px.get("server"):
            srv = str(px["server"]).strip()
            proxy_usage[srv] = proxy_usage.get(srv, 0) + 1

    video_saturated = bool(healthy_accs) and all((a.get("video_cooldown_left") or 0) > 0 for a in healthy_accs)
    concentrated_proxy = max(proxy_usage.values(), default=0) > 5
    no_proxy_crowd = len(enabled_accs) > 5 and len(proxies) == 0

    near_limit_keys = 0
    for k in keys:
        if not k.get("enabled", True):
            continue
        cr_lim = int(k.get("credit_limit") or 0)
        cr_used = int(k.get("credits_used") or 0)
        d_lim = int(k.get("daily_limit") or 0)
        d_used = int(k.get("daily_count") or 0) if k.get("daily_date") == today else 0
        if (cr_lim > 0 and cr_used / cr_lim >= 0.85) or (d_lim > 0 and d_used / d_lim >= 0.85):
            near_limit_keys += 1

    media_bytes = 0
    if int(getattr(CFG, "media_retention_days", 0) or 0) == 0 and os.path.isdir(CFG.media_dir):
        try:
            for name in os.listdir(CFG.media_dir):
                if name.startswith("."):
                    continue
                fp = os.path.join(CFG.media_dir, name)
                if os.path.isfile(fp) and not os.path.islink(fp):
                    media_bytes += os.stat(fp).st_size
        except OSError:
            pass
    media_large = media_bytes > 2 * 1024 * 1024 * 1024

    score = 100
    recs: list[dict[str, str]] = []

    def _rec(severity: str, penalty: int, code: str, title: str, detail: str, action_hint: str) -> None:
        nonlocal score
        score -= penalty
        recs.append({
            "severity": severity,
            "code": code,
            "title": title,
            "detail": detail,
            "action_hint": action_hint,
        })

    if not enabled_accs:
        _rec("critical", 60, "no_enabled_accounts", "没有已启用的账号", "当前无可用账号，所有生成请求都会失败。", "add_account")
    if expired_cnt:
        _rec("critical", 25, "accounts_expired", f"{expired_cnt} 个启用账号已过期", "会话已到期，建议禁用或重新导入 Cookie。", "disable_expired")
    if expiring_24h_cnt:
        _rec("warn", 12, "accounts_expiring_24h", f"{expiring_24h_cnt} 个账号将于 24 小时内过期", "请及时执行保活续签或提前补充 Cookie。", "keepalive")
    if circuit_cnt:
        _rec("warn", 15, "accounts_circuit_open", f"{circuit_cnt} 个账号处于熔断保护中", "连续失败已触发熔断，排除故障后可解除熔断。", "clear_circuits")
    if error_cnt:
        _rec("warn", 12, "accounts_error", f"{error_cnt} 个启用账号状态异常", "建议测试连通性或尝试恢复异常账号。", "recover_errors")
    if video_saturated:
        _rec("warn", 15, "video_quota_saturated", "可用视频账号额度已全部进入冷却", "建议扩容账号池或等待冷却窗口自动恢复。", "clear_cooldowns")
    if no_proxy_crowd or concentrated_proxy:
        detail_msg = "超过 5 个启用账号但未配置代理池。" if no_proxy_crowd else "超过 5 个启用账号共享同一个代理出口。"
        _rec("info", 5, "proxy_concentration", "代理出口较为集中", detail_msg + "建议分散出口降低风控风险。", "add_proxy")
    if near_limit_keys:
        _rec("info", 5, "subkey_near_limit", f"{near_limit_keys} 个子密钥额度接近上限", "已用积分或今日配额达到 85% 以上，可提前充值或扩容。", "topup_apikey")
    if media_large:
        gb = media_bytes / (1024 ** 3)
        _rec("info", 5, "media_storage_large", f"本地媒体占用 {gb:.2f} GiB", "未开启自动保留天数，建议预览清理或配置保留策略。", "cleanup_storage")

    score = max(0, min(100, score))
    grade = "healthy" if score >= 85 else ("degraded" if score >= 60 else "critical")
    return {
        "score": score,
        "grade": grade,
        "summary": {
            "total_accounts": len(accs),
            "enabled_accounts": len(enabled_accs),
            "healthy_accounts": len(healthy_accs),
            "expired_accounts": expired_cnt,
            "expiring_24h": expiring_24h_cnt,
            "circuit_open": circuit_cnt,
            "error_accounts": error_cnt,
            "proxies": len(proxies),
            "near_limit_keys": near_limit_keys,
            "media_bytes": media_bytes,
            "active_tasks": store.active_task_count(),
        },
        "recommendations": recs,
        "checked_at": now,
    }


@app.post("/admin/pool/advisor/auto-fix")
def pool_advisor_autofix(payload: Any = Body(default=None), _=Depends(auth)):
    """Preview or apply safe automated remediations identified by the Pool Health Advisor."""
    if payload is not None and not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    body = payload if isinstance(payload, dict) else {}
    if "dry_run" in body and not isinstance(body["dry_run"], bool):
        raise HTTPException(400, "dry_run 必须是布尔值")
    dry_run = bool(body.get("dry_run", True))
    allowed_actions = ("disable_expired", "clear_circuits", "recover_errors", "clear_cooldowns")
    raw_actions = body.get("actions")
    if raw_actions is None:
        actions = ["disable_expired", "clear_circuits"]
    elif isinstance(raw_actions, list):
        actions = []
        for item in raw_actions:
            act = str(item or "").strip().lower()
            if act not in allowed_actions:
                raise HTTPException(400, f"不支持的自动修复动作: {act}（可选：{', '.join(allowed_actions)}）")
            if act not in actions:
                actions.append(act)
    else:
        raise HTTPException(400, "actions 必须是数组")

    now = int(time.time())
    details: dict[str, dict[str, Any]] = {}
    total_affected = 0
    total_skipped_busy = 0
    disabled_ids: set[str] = set()

    with ACCOUNT_POOL.cond:
        busy_set = set(ACCOUNT_POOL.busy_accounts)
        accs = store.list_accounts() if hasattr(store, "list_accounts") else []
        for act in actions:
            targets: list[str] = []
            skipped_busy = 0
            for a in accs:
                if not a.get("enabled", True):
                    continue
                aid = str(a.get("id") or "")
                if not aid or aid in disabled_ids:
                    continue
                exp = a.get("expires_at")
                is_exp = False
                if exp and not isinstance(exp, bool):
                    try:
                        is_exp = int(exp) <= now
                    except (TypeError, ValueError):
                        is_exp = False
                matched = False
                if act == "disable_expired" and is_exp:
                    matched = True
                elif act == "clear_circuits" and (a.get("circuit_open_left") or 0) > 0:
                    matched = True
                elif act == "recover_errors" and a.get("ok") is False and (a.get("cookie_count") or 0) > 0 and not is_exp:
                    matched = True
                elif act == "clear_cooldowns" and (a.get("video_cooldown_left") or 0) > 0:
                    matched = True
                if not matched:
                    continue
                if aid in busy_set:
                    skipped_busy += 1
                    continue
                targets.append(aid)

            applied = 0
            for aid in targets:
                if act == "disable_expired":
                    if dry_run:
                        disabled_ids.add(aid)
                    elif store.update_account(aid, enabled=False):
                        applied += 1
                        disabled_ids.add(aid)
                elif not dry_run:
                    if act == "clear_circuits":
                        if hasattr(store, "clear_circuit_breaker") and store.clear_circuit_breaker(aid):
                            applied += 1
                        elif store.update_account(aid, circuit_open_until=0, consecutive_failures=0):
                            applied += 1
                    elif act == "recover_errors":
                        if store.update_account(aid, ok=None, note="已通过智能巡检重置异常状态"):
                            applied += 1
                    elif act == "clear_cooldowns":
                        if hasattr(store, "clear_video_cooldown") and store.clear_video_cooldown(aid):
                            applied += 1
                        elif store.update_account(aid, video_cooldown_until=0):
                            applied += 1
            cnt = len(targets) if dry_run else applied
            total_affected += cnt
            total_skipped_busy += skipped_busy
            details[act] = {
                "count": cnt,
                "skipped_busy": skipped_busy,
                "account_ids": targets[:50],
                "applied": not dry_run,
            }

    if not dry_run and total_affected > 0:
        summary = ",".join(f"{k}={v['count']}" for k, v in details.items() if v["count"] > 0)
        _record_audit("pool_advisor_autofix", summary)
        _publish_admin_event("account_updated", {"action": "advisor_autofix", "affected": total_affected})

    advisor = get_pool_advisor(_="admin")
    return {
        "ok": True,
        "dry_run": dry_run,
        "total_affected": total_affected,
        "skipped_busy": total_skipped_busy,
        "actions": details,
        "advisor": advisor,
    }


_WEBHOOK_DELIVERIES_LOCK = threading.Lock()
_WEBHOOK_DELIVERIES: deque[dict[str, Any]] = deque(maxlen=50)


def _sanitize_webhook_replay_data(payload_data: dict | None) -> dict[str, Any] | None:
    if not isinstance(payload_data, dict):
        return None
    out: dict[str, Any] = {}
    for k, v in list(payload_data.items())[:16]:
        ks = str(k)[:60]
        if any(s in ks.lower() for s in ("secret", "token", "password", "cookie", "api_key")):
            continue
        if isinstance(v, (bool, int, float)) or v is None:
            out[ks] = v
        elif isinstance(v, str):
            out[ks] = v[:300]
        else:
            out[ks] = str(v)[:300]
    return out


def _record_webhook_delivery(event: str, fmt: str, target_host: str, status_code: int | None,
                             ok: bool, latency_ms: int, error: str = "",
                             payload_data: dict | None = None,
                             callback_url: str | None = None) -> None:
    safe_data = _sanitize_webhook_replay_data(payload_data)
    entry = {
        "id": f"wh_{secrets.token_hex(5)}",
        "ts": int(time.time()),
        "event": str(event)[:40],
        "format": str(fmt)[:20],
        "target_host": str(target_host)[:120],
        "status_code": int(status_code) if status_code is not None else 0,
        "ok": bool(ok),
        "latency_ms": max(0, int(latency_ms)),
        "error": str(error)[:160],
        "replayable": safe_data is not None,
        "_data": safe_data,
    }
    if callback_url:
        entry["_callback_url"] = str(callback_url)
    with _WEBHOOK_DELIVERIES_LOCK:
        _WEBHOOK_DELIVERIES.append(entry)


@app.get("/admin/webhook/deliveries")
def list_webhook_deliveries(limit: int = 20, _=Depends(auth_readonly)):
    safe_limit = _clamp_query_int(limit, 20, 1, 50)
    with _WEBHOOK_DELIVERIES_LOCK:
        items = [
            {k: v for k, v in entry.items() if not k.startswith("_")}
            for entry in reversed(_WEBHOOK_DELIVERIES)
        ]
    return {"deliveries": items[:safe_limit], "total": len(items)}


@app.post("/admin/webhook/deliveries/clear")
def clear_webhook_deliveries(_=Depends(auth)):
    with _WEBHOOK_DELIVERIES_LOCK:
        cleared = len(_WEBHOOK_DELIVERIES)
        _WEBHOOK_DELIVERIES.clear()
    _record_audit("webhook_deliveries_cleared", f"cleared={cleared}")
    return {"ok": True, "cleared": cleared}


@app.post("/admin/webhook/deliveries/{delivery_id}/replay")
async def replay_webhook_delivery(delivery_id: str, _=Depends(auth)):
    did = str(delivery_id or "").strip()
    with _WEBHOOK_DELIVERIES_LOCK:
        entry = next((x for x in _WEBHOOK_DELIVERIES if x.get("id") == did), None)
        if not entry:
            raise HTTPException(404, "投递记录不存在")
        if not entry.get("replayable") or not isinstance(entry.get("_data"), dict):
            raise HTTPException(400, "该投递记录不包含可重放负载")
        ev_name = str(entry["event"])
        ev_fmt = str(entry.get("format") or "")
        ev_cb_url = str(entry.get("_callback_url") or "")
        ev_data = dict(entry["_data"])
    if ev_fmt == "callback":
        if not ev_cb_url:
            raise HTTPException(400, "该回调记录缺少原始回调地址，无法重放")
        safe_cb = _validate_webhook_url(ev_cb_url)
        ok = await asyncio.to_thread(_send_task_callback_sync, safe_cb, ev_data)
        if not ok:
            raise HTTPException(502, "任务回调重放失败")
        _record_audit("webhook_replayed", f"replayed={did},event={ev_name},format=callback,status=200", target=did)
        return {"ok": True, "replayed_id": did, "format": "callback", "status_code": 200}
    cfg_obj = store.get_webhook()
    if not cfg_obj.get("url"):
        raise HTTPException(400, "请先配置 Webhook URL")
    res = await asyncio.to_thread(_send_webhook_sync, cfg_obj, ev_name, ev_data)
    _record_audit("webhook_replayed", f"replayed={did},event={ev_name},status={res.get('status_code')}", target=did)
    return {"ok": True, "replayed_id": did, "status_code": res.get("status_code")}


def _send_webhook_sync(cfg_obj: dict, event: str, data: dict) -> dict:
    from urllib.parse import urlsplit
    import requests
    url = _validate_webhook_url(cfg_obj.get("url") or "")
    parsed_u = urlsplit(url)
    try:
        p_port = parsed_u.port
    except ValueError:
        p_port = None
    target_host = f"{parsed_u.hostname}:{p_port}" if p_port else (parsed_u.hostname or "")
    fmt = str(cfg_obj.get("format") or "generic")
    if fmt not in WEBHOOK_FORMATS:
        fmt = "generic"
    chat_id = str(cfg_obj.get("telegram_chat_id") or "").strip()
    if fmt == "telegram" and not chat_id:
        raise HTTPException(400, "Telegram 格式需填写 Chat ID")
    payload, headers = _format_webhook_payload(fmt, event, data, chat_id=chat_id, secret=str(cfg_obj.get("secret") or ""))
    raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    t0 = time.monotonic()
    try:
        resp = requests.post(url, data=raw_bytes, headers=headers, timeout=10, allow_redirects=False)
    except requests.RequestException as exc:
        lat = int((time.monotonic() - t0) * 1000)
        _record_webhook_delivery(event, fmt, target_host, 0, False, lat, type(exc).__name__, payload_data=data)
        raise HTTPException(502, f"Webhook 推送失败: {type(exc).__name__}") from None
    try:
        lat = int((time.monotonic() - t0) * 1000)
        status_code = resp.status_code
    finally:
        _close_response(resp)
    if not (200 <= status_code < 300):
        _record_webhook_delivery(event, fmt, target_host, status_code, False, lat, f"HTTP {status_code}", payload_data=data)
        raise HTTPException(502, f"Webhook 目标返回 HTTP {status_code}")
    _record_webhook_delivery(event, fmt, target_host, status_code, True, lat, "", payload_data=data)
    return {"ok": True, "status_code": status_code}


def _emit_webhook(event: str, data: dict) -> None:
    try:
        cfg_obj = store.get_webhook()
        if not cfg_obj.get("enabled") or not cfg_obj.get("url"):
            return
        raw_ev = cfg_obj.get("events")
        events = list(WEBHOOK_EVENTS) if raw_ev is None else (list(raw_ev) if isinstance(raw_ev, (list, tuple, set)) else list(WEBHOOK_EVENTS))
        if event not in events:
            return
        if _in_quiet_hours(cfg_obj):
            allow_crit = bool(cfg_obj.get("quiet_allow_critical", True))
            if not (allow_crit and event == "account_error"):
                return
    except Exception:
        return

    def _run():
        for attempt in range(2):
            try:
                _send_webhook_sync(cfg_obj, event, data)
                return
            except HTTPException as exc:
                if attempt == 0 and exc.status_code == 502:
                    time.sleep(1.5)
                    continue
                log.warning("Webhook 通知发送失败 (%s): HTTP %s", event, exc.status_code)
                return
            except Exception as exc:  # noqa: BLE001
                log.warning("Webhook 通知发送失败 (%s): %s", event, type(exc).__name__)
                return

    threading.Thread(target=_run, daemon=True).start()


@app.get("/admin/webhook")
def get_webhook_config(_=Depends(auth)):
    return _public_webhook(store.get_webhook())


@app.put("/admin/webhook")
def save_webhook_config(payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    old = store.get_webhook()
    enabled = bool(payload.get("enabled", False))
    url = str(payload.get("url") or "").strip()
    if enabled or url:
        url = _validate_webhook_url(url)
    fmt = str(payload.get("format") or "generic").strip().lower()
    if fmt not in WEBHOOK_FORMATS:
        raise HTTPException(400, f"format 仅支持 {', '.join(WEBHOOK_FORMATS)}")
    chat_id = str(payload.get("telegram_chat_id") or "").strip()
    if enabled and fmt == "telegram" and not chat_id:
        raise HTTPException(400, "启用 Telegram 通知需填写 Chat ID")
    raw_events = payload.get("events")
    if raw_events is None:
        events = list(WEBHOOK_EVENTS)
    elif isinstance(raw_events, list):
        events = [str(e).strip() for e in raw_events if str(e).strip() in WEBHOOK_EVENTS]
    else:
        raise HTTPException(400, "events 必须是数组")
    if payload.get("clear_secret"):
        secret = ""
    elif "secret" in payload and str(payload.get("secret") or "").strip():
        secret = str(payload["secret"]).strip()[:200]
    else:
        secret = str(old.get("secret") or "")
    quiet_enabled = bool(payload.get("quiet_hours_enabled", old.get("quiet_hours_enabled", False)))
    quiet_start = _parse_hhmm(payload.get("quiet_start", old.get("quiet_start")), "23:00")
    quiet_end = _parse_hhmm(payload.get("quiet_end", old.get("quiet_end")), "08:00")
    quiet_allow_critical = bool(payload.get("quiet_allow_critical", old.get("quiet_allow_critical", True)))
    saved = store.save_webhook({
        "enabled": enabled,
        "url": url,
        "format": fmt,
        "telegram_chat_id": chat_id,
        "events": events,
        "secret": secret,
        "quiet_hours_enabled": quiet_enabled,
        "quiet_start": quiet_start,
        "quiet_end": quiet_end,
        "quiet_allow_critical": quiet_allow_critical,
    })
    _record_audit("webhook_updated", f"enabled={enabled},format={fmt},events={','.join(events)}")
    return {"ok": True, "webhook": _public_webhook(saved)}


@app.post("/admin/webhook/test")
async def test_webhook_config(_=Depends(auth)):
    cfg_obj = store.get_webhook()
    if not cfg_obj.get("url"):
        raise HTTPException(400, "请先保存 Webhook URL")
    res = await asyncio.to_thread(
        _send_webhook_sync, cfg_obj, "webhook_test",
        {"message": "来自 muse2api 管理台的测试通知"},
    )
    return res


@app.get("/admin/diagnostics")
def admin_diagnostics(download: bool = False, _=Depends(auth_readonly)):
    """返回不含任何密钥/Cookie 的系统诊断快照，便于排障或提交反馈。"""
    import platform as _plat
    now = int(time.time())
    media_count = 0
    media_bytes = 0
    if os.path.isdir(CFG.media_dir):
        for name in os.listdir(CFG.media_dir):
            if name.startswith("."):
                continue
            p = os.path.join(CFG.media_dir, name)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            media_count += 1
            try:
                media_bytes += os.stat(p).st_size
            except OSError:
                pass
    temp_items = 0
    if os.path.isdir(CFG.download_dir):
        try:
            temp_items = len(os.listdir(CFG.download_dir))
        except OSError:
            pass
    thumb_dir = os.path.join(CFG.data_dir, "thumbnails")
    thumb_items = 0
    if os.path.isdir(thumb_dir):
        try:
            thumb_items = len(os.listdir(thumb_dir))
        except OSError:
            pass
    acc_stats = store.stats()
    acc_stats["cooling"] = sum(
        1 for a in store.list_accounts()
        if a.get("enabled", True) and (a.get("video_cooldown_left") or 0) > 0
    )
    keys = store.list_api_keys()
    key_summary = {
        "total": len(keys),
        "enabled": sum(1 for k in keys if k.get("enabled", True)),
        "expired": sum(1 for k in keys if k.get("expires_at") and now >= int(k["expires_at"])),
    }
    task_counts = {"total": 0, "queued": 0, "processing": 0, "completed": 0, "failed": 0, "cancelled": 0}
    for t in store.list_tasks(5000):
        task_counts["total"] += 1
        st = str(t.get("status") or "").lower()
        if st in ("queued", "pending"):
            task_counts["queued"] += 1
        elif st in ("processing", "running"):
            task_counts["processing"] += 1
        elif st in ("completed", "succeeded"):
            task_counts["completed"] += 1
        elif st in ("failed", "error"):
            task_counts["failed"] += 1
        elif st == "cancelled":
            task_counts["cancelled"] += 1
    with _WEBHOOK_DELIVERIES_LOCK:
        wh_fails = sum(1 for d in _WEBHOOK_DELIVERIES if not d.get("ok"))
    c_avail = _canvas_available()
    c_ext = _safe_canvas_url(getattr(CFG, "canvas_url", ""))
    snap = {
        "version": _runtime_app_version(),
        "uptime_sec": max(0, now - int(_SERVER_STARTED_AT)),
        "python_version": sys.version.split()[0],
        "platform": _plat.platform(),
        "browser_running": bool(engine.proc and engine.proc.poll() is None),
        "concurrency": {"limit": GEN_LOCK.limit, "in_use": GEN_LOCK.in_use},
        "generation_queue": QUEUE_POLICY.settings(),
        "accounts": acc_stats,
        "api_keys": key_summary,
        "tasks": task_counts,
        "storage": {
            "media_count": media_count,
            "media_bytes": media_bytes,
            "temp_items": temp_items,
            "thumb_items": thumb_items,
        },
        "cache": _chat_cache_info(),
        "canvas": {"available": c_avail or bool(c_ext), "mode": "embedded" if c_avail else ("external" if c_ext else "unavailable")},
        "webhook_recent_failures": wh_fails,
        "login_import_active": sum(
            1 for s in LOGIN_IMPORT_MANAGER.list_sessions()
            if s.get("status") not in ("imported", "cancelled", "expired", "error")
        ),
        "config": {
            "image_timeout": CFG.image_timeout,
            "video_timeout": CFG.video_timeout,
            "chat_timeout": CFG.chat_timeout,
            "max_tasks": int(getattr(CFG, "max_tasks", 2000) or 0),
            "media_retention_days": int(getattr(CFG, "media_retention_days", 0) or 0),
            "download_temp_ttl": int(getattr(CFG, "download_temp_ttl", 7200) or 7200),
            "estimate_usage": bool(getattr(CFG, "estimate_usage", False)),
            "keepalive_disabled_accounts": bool(getattr(CFG, "keepalive_disabled_accounts", False)),
            "login_import_max_sessions": int(getattr(LOGIN_IMPORT_MANAGER, "max_sessions", 2)),
            "login_import_ttl": int(getattr(LOGIN_IMPORT_MANAGER, "default_ttl_sec", 300)),
        },
    }
    if download:
        return Response(
            json.dumps(snap, ensure_ascii=False, indent=2),
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="muse2api-diagnostics.json"'},
        )
    return snap


@app.get("/admin/analytics")
def admin_analytics(days: int = 7, _=Depends(auth_readonly)):
    safe_days = _clamp_query_int(days, 7, 1, 30)
    return store.get_analytics(days=safe_days)


@app.get("/admin/analytics/export")
def export_analytics(days: int = 7, format: str = "csv", _=Depends(auth_readonly)):
    fmt = str(format or "csv").strip().lower()
    if fmt not in ("csv", "json"):
        raise HTTPException(400, "format 仅支持 csv 或 json")
    safe_days = _clamp_query_int(days, 7, 1, 30)
    data = store.get_analytics(days=safe_days)
    if fmt == "json":
        return data
    import csv
    buf = io.StringIO()
    cols = ["date", "calls", "ok", "fail", "avg_latency_ms"]
    writer = csv.DictWriter(buf, fieldnames=cols)
    writer.writeheader()
    for row in data.get("daily_series") or []:
        writer.writerow({c: _csv_safe_cell(row.get(c, 0)) for c in cols})
    return PlainTextResponse(
        "\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="muse2api-analytics.csv"'},
    )


@app.get("/admin/summary")
def admin_summary(_=Depends(auth_readonly)):
    now_s = int(time.time())
    accs = store.list_accounts() if hasattr(store, "list_accounts") else []
    st = store.stats() if hasattr(store, "stats") else {}
    cooling = sum(1 for a in accs if a.get("enabled", True) and (a.get("video_cooldown_left") or 0) > 0)
    circuit_open = sum(1 for a in accs if a.get("enabled", True) and (a.get("circuit_open_left") or 0) > 0)
    keys = store.list_api_keys() if hasattr(store, "list_api_keys") else []
    keys_enabled = sum(1 for k in keys if k.get("enabled", True))
    keys_expired = 0
    for k in keys:
        raw_exp = k.get("expires_at")
        if raw_exp is None or isinstance(raw_exp, bool):
            continue
        try:
            exp_f = float(raw_exp)
            if math.isfinite(exp_f) and exp_f <= now_s:
                keys_expired += 1
        except (TypeError, ValueError, OverflowError):
            continue
    nodes = store.list_nodes() if hasattr(store, "list_nodes") else []
    nodes_online = sum(1 for n in nodes if isinstance(n.get("status"), dict) and n["status"].get("ok"))
    an = store.get_analytics(days=1) if hasattr(store, "get_analytics") else {}
    c_info = _chat_cache_info()
    total_c = int(c_info.get("hits") or 0) + int(c_info.get("misses") or 0)
    hit_rate = round(float(c_info.get("hits") or 0) / total_c, 4) if total_c > 0 else 0.0
    sc = admin_self_check(_="viewer")
    adv = get_pool_advisor(_="viewer")
    return {
        "version": _runtime_app_version(),
        "uptime_sec": max(0, now_s - int(_SERVER_STARTED_AT)),
        "browser_running": bool(engine.proc and engine.proc.poll() is None),
        "accounts": {**st, "cooling": cooling, "circuit_open": circuit_open},
        "tasks": {
            "active": int(store.active_task_count()) if hasattr(store, "active_task_count") else 0,
            "total": int(store.task_count()) if hasattr(store, "task_count") else 0,
        },
        "api_keys": {"total": len(keys), "enabled": keys_enabled, "expired": keys_expired},
        "federation": {"total": len(nodes), "online": nodes_online},
        "analytics_24h": (an.get("totals") if isinstance(an, dict) else {}) or {},
        "failure_reasons_24h": (an.get("failure_reasons") if isinstance(an, dict) else {}) or {},
        "cache": {**c_info, "hit_rate": hit_rate},
        "self_check": {"ok": bool(sc.get("ok")), "score": int(sc.get("score") or 0)},
        "advisor": {"score": int(adv.get("score") or 0), "grade": adv.get("grade", "healthy"), "recommendations": len(adv.get("recommendations") or [])},
    }


@app.get("/admin/self-check")
def admin_self_check(_=Depends(auth_readonly)):
    checks = []

    def _add(cid: str, label: str, status: str, detail: str):
        checks.append({"id": cid, "label": label, "status": status, "detail": detail})

    key_len = len(str(getattr(CFG, "api_key", "") or ""))
    if key_len >= 16:
        _add("api_key", "管理员密钥", "ok", f"已配置（长度 {key_len}）")
    elif key_len > 0:
        _add("api_key", "管理员密钥", "warn", f"长度较短（{key_len} < 16）")
    else:
        _add("api_key", "管理员密钥", "fail", "未配置主 API Key")

    st = store.stats()
    accs = store.list_accounts()
    cooling = sum(1 for a in accs if a.get("enabled", True) and (a.get("video_cooldown_left") or 0) > 0)
    circuit = sum(1 for a in accs if a.get("enabled", True) and (a.get("circuit_open_left") or 0) > 0)
    if st.get("healthy", 0) > 0 and not st.get("expired", 0) and not circuit:
        _add("accounts", "账号池健康", "ok", f"健康 {st['healthy']} / 启用 {st['enabled']}（冷却 {cooling}）")
    elif st.get("enabled", 0) > 0:
        _add("accounts", "账号池健康", "warn", f"健康 {st['healthy']} / 异常 {st['error']} / 过期 {st['expired']} / 熔断 {circuit} / 冷却 {cooling}")
    else:
        _add("accounts", "账号池健康", "fail", "没有已启用的账号")

    chrom = str(getattr(CFG, "chromium", "") or "")
    if chrom and (os.path.isfile(chrom) or shutil.which(chrom)):
        _add("chromium", "浏览器内核", "ok", chrom)
    else:
        _add("chromium", "浏览器内核", "fail", f"未找到 Chromium: {chrom or '未设置'}")

    ff = shutil.which("ffmpeg")
    if ff:
        _add("ffmpeg", "FFmpeg 抽帧/缩略图", "ok", ff)
    else:
        _add("ffmpeg", "FFmpeg 抽帧/缩略图", "warn", "未安装 ffmpeg（视频缩略图与抽帧不可用）")

    if _canvas_available():
        _add("canvas", "内置无限画布", "ok", f"已挂载 ({_canvas_root()})")
    elif _safe_canvas_url(getattr(CFG, "canvas_url", "")):
        _add("canvas", "内置无限画布", "ok", "已配置外部画布地址")
    else:
        _add("canvas", "内置无限画布", "warn", "未检测到静态画布产物（Docker 镜像默认内置）")

    try:
        os.makedirs(CFG.media_dir, exist_ok=True)
        du = shutil.disk_usage(CFG.data_dir)
        free_gb = du.free / (1024 ** 3)
        writable = os.access(CFG.data_dir, os.W_OK) and os.access(CFG.media_dir, os.W_OK)
        if writable and free_gb >= 1.0:
            _add("storage", "数据目录与磁盘", "ok", f"可写，剩余 {free_gb:.1f} GiB")
        elif writable:
            _add("storage", "数据目录与磁盘", "warn", f"可写，但磁盘剩余偏低 ({free_gb:.2f} GiB)")
        else:
            _add("storage", "数据目录与磁盘", "fail", "数据或媒体目录不可写")
    except OSError as exc:
        _add("storage", "数据目录与磁盘", "fail", f"检测失败: {type(exc).__name__}")

    wh_cfg = store.get_webhook() if hasattr(store, "get_webhook") else {}
    s3_cfg = store.get_s3() if hasattr(store, "get_s3") else {}
    int_issues = []
    if wh_cfg.get("enabled") and not wh_cfg.get("url"):
        int_issues.append("Webhook 已启用但缺少 URL")
    if s3_cfg.get("enabled") and not s3_cfg.get("bucket"):
        int_issues.append("S3 已启用但缺少 Bucket")
    if int_issues:
        _add("integrations", "外部集成配置", "warn", "；".join(int_issues))
    else:
        _add("integrations", "外部集成配置", "ok", f"Webhook={'开' if wh_cfg.get('enabled') else '关'} · S3={'开' if s3_cfg.get('enabled') else '关'}")

    sec_warns = []
    if int(getattr(CFG, "auth_fail_limit", 30) or 0) <= 0:
        sec_warns.append("防爆破限流已关闭")
    if getattr(CFG, "ref_image_local_files", False):
        sec_warns.append("允许本地文件参考图")
    if getattr(CFG, "ref_image_private_fetch", False):
        sec_warns.append("允许私网 URL 抓取")
    if sec_warns:
        _add("security", "安全基线", "warn", "；".join(sec_warns))
    else:
        _add("security", "安全基线", "ok", "防爆破与 SSRF 默认防护已开启")

    now_hyg = int(time.time())
    exp_keys = 0
    if hasattr(store, "list_api_keys"):
        for k in store.list_api_keys():
            if not k.get("enabled", True):
                continue
            raw_exp = k.get("expires_at")
            if raw_exp is None or isinstance(raw_exp, bool):
                continue
            try:
                exp_f = float(raw_exp)
                if math.isfinite(exp_f) and exp_f <= now_hyg:
                    exp_keys += 1
            except (TypeError, ValueError, OverflowError):
                continue
    orphan_thumbs = 0
    thumb_dir = os.path.join(CFG.data_dir, "thumbnails")
    if os.path.isdir(thumb_dir):
        valid_thumbs = set()
        if os.path.isdir(CFG.media_dir):
            for mn in os.listdir(CFG.media_dir):
                _, ext = os.path.splitext(mn)
                if ext.lower() not in VIDEO_FORMATS:
                    continue
                mp = os.path.join(CFG.media_dir, mn)
                try:
                    if os.path.isfile(mp) and not os.path.islink(mp):
                        digest = hashlib.sha256(mn.encode()).hexdigest()
                        valid_thumbs.add(f"{digest}-{source_version(os.stat(mp))}.jpg")
                except OSError:
                    continue
        for tn in os.listdir(thumb_dir):
            if tn.lower().endswith(".jpg") and tn not in valid_thumbs:
                orphan_thumbs += 1
    dup_sess = 0
    if hasattr(store, "list_accounts") and hasattr(store, "get_account"):
        sess_counts: dict[str, int] = {}
        for a in store.list_accounts():
            if not a.get("enabled", True):
                continue
            raw_a = store.get_account(str(a.get("id") or "")) or {}
            ck = raw_a.get("cookies") if isinstance(raw_a.get("cookies"), dict) else {}
            sv = str(ck.get("hatch_sess") or "").strip()
            if sv:
                sess_counts[sv] = sess_counts.get(sv, 0) + 1
        dup_sess = sum(c - 1 for c in sess_counts.values() if c > 1)
    if exp_keys > 0 or orphan_thumbs > 0 or dup_sess > 0:
        detail = f"过期未禁用子密钥 {exp_keys} 个；孤立缩略图 {orphan_thumbs} 张"
        if dup_sess > 0:
            detail += f"；重复会话账号 {dup_sess} 个"
        _add("hygiene", "密钥与缓存卫生", "warn", detail)
    else:
        _add("hygiene", "密钥与缓存卫生", "ok", "无过期未禁用子密钥，无孤立缩略图，无重复会话账号")

    pts = sum(100 if c["status"] == "ok" else (60 if c["status"] == "warn" else 0) for c in checks)
    score = int(round(pts / max(1, len(checks))))
    return {
        "ok": all(c["status"] != "fail" for c in checks),
        "score": score,
        "checked_at": int(time.time()),
        "checks": checks,
    }


@app.post("/admin/cache/clear")
def clear_chat_cache(_=Depends(auth)):
    cleared = _chat_cache_clear()
    _record_audit("cache_cleared", f"cleared={cleared}")
    return {"ok": True, "cleared": cleared}


@app.get("/metrics")
def prometheus_metrics(request: Request = None,
                       authorization: str | None = Header(default=None),
                       x_api_key: str | None = Header(default=None, alias="x-api-key")):
    _enforce_ip_access(_client_ip(request))
    if not getattr(CFG, "metrics_public", False):
        auth_readonly(request, authorization, x_api_key)
    now = int(time.time())
    uptime = max(0, now - int(_SERVER_STARTED_AT))
    browser_up = 1 if (engine.proc and engine.proc.poll() is None) else 0
    accs = store.list_accounts()
    acc_counts = {
        "total": len(accs),
        "enabled": sum(1 for a in accs if a.get("enabled", True)),
        "healthy": sum(1 for a in accs if a.get("enabled", True) and a.get("ok") is True),
        "error": sum(1 for a in accs if a.get("enabled", True) and a.get("ok") is False),
        "cooling": sum(1 for a in accs if a.get("enabled", True) and (a.get("video_cooldown_left") or 0) > 0),
        "circuit_open": sum(1 for a in accs if a.get("enabled", True) and (a.get("circuit_open_left") or 0) > 0),
        "disabled": sum(1 for a in accs if not a.get("enabled", True)),
    }
    task_counts = {"queued": 0, "processing": 0, "completed": 0, "failed": 0, "cancelled": 0}
    _prom_tasks = store.snapshot_tasks() if hasattr(store, "snapshot_tasks") else list(store.tasks.values())
    for t in _prom_tasks:
        st = str(t.get("status") or "").lower()
        if st in ("queued", "pending"):
            task_counts["queued"] += 1
        elif st in ("processing", "running"):
            task_counts["processing"] += 1
        elif st in ("completed", "succeeded"):
            task_counts["completed"] += 1
        elif st in ("failed", "error"):
            task_counts["failed"] += 1
        elif st == "cancelled":
            task_counts["cancelled"] += 1
    media_files = 0
    media_bytes = 0
    if os.path.isdir(CFG.media_dir):
        for name in os.listdir(CFG.media_dir):
            if name.startswith("."):
                continue
            p = os.path.join(CFG.media_dir, name)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            media_files += 1
            try:
                media_bytes += os.stat(p).st_size
            except OSError:
                pass
    keys = store.list_api_keys()
    key_counts = {
        "total": len(keys),
        "enabled": sum(1 for k in keys if k.get("enabled", True)),
        "expired": sum(1 for k in keys if k.get("expires_at") and now >= int(k["expires_at"])),
    }
    an_full = store.get_analytics(days=1) if hasattr(store, "get_analytics") else {}
    an_24h = (an_full.get("totals") if isinstance(an_full, dict) else {}) or {}
    an_reasons = (an_full.get("failure_reasons") if isinstance(an_full, dict) else {}) or {}
    lines = [
        "# HELP muse2api_up Whether the service is up.",
        "# TYPE muse2api_up gauge",
        "muse2api_up 1",
        "# HELP muse2api_uptime_seconds Process uptime in seconds.",
        "# TYPE muse2api_uptime_seconds gauge",
        f"muse2api_uptime_seconds {uptime}",
        "# HELP muse2api_browser_running Whether Chromium is running.",
        "# TYPE muse2api_browser_running gauge",
        f"muse2api_browser_running {browser_up}",
        "# HELP muse2api_concurrency_limit Configured generation slot limit.",
        "# TYPE muse2api_concurrency_limit gauge",
        f"muse2api_concurrency_limit {GEN_LOCK.limit}",
        "# HELP muse2api_concurrency_in_use Active generation slots in use.",
        "# TYPE muse2api_concurrency_in_use gauge",
        f"muse2api_concurrency_in_use {GEN_LOCK.in_use}",
        "# HELP muse2api_accounts_total Account counts by status.",
        "# TYPE muse2api_accounts_total gauge",
    ]
    for st, cnt in acc_counts.items():
        lines.append(f'muse2api_accounts_total{{status="{st}"}} {cnt}')
    lines.extend([
        "# HELP muse2api_tasks_total Task counts by status.",
        "# TYPE muse2api_tasks_total gauge",
    ])
    for st, cnt in task_counts.items():
        lines.append(f'muse2api_tasks_total{{status="{st}"}} {cnt}')
    lines.extend([
        "# HELP muse2api_media_files_total Total stored media files.",
        "# TYPE muse2api_media_files_total gauge",
        f"muse2api_media_files_total {media_files}",
        "# HELP muse2api_media_bytes_total Total stored media bytes.",
        "# TYPE muse2api_media_bytes_total gauge",
        f"muse2api_media_bytes_total {media_bytes}",
        "# HELP muse2api_api_keys_total Sub-API-key counts by status.",
        "# TYPE muse2api_api_keys_total gauge",
    ])
    for st, cnt in key_counts.items():
        lines.append(f'muse2api_api_keys_total{{status="{st}"}} {cnt}')
    cache_info = _chat_cache_info()
    agg_reasons: dict[str, int] = {}
    for rk, rv in an_reasons.items():
        safe_rk = re.sub(r"[^a-z0-9_]", "_", str(rk).lower())
        agg_reasons[safe_rk] = agg_reasons.get(safe_rk, 0) + int(rv or 0)
    with _IDEMPOTENCY_LOCK:
        idem_cnt = len(_IDEMPOTENCY_CACHE)
    with _BATCH_IDEM_LOCK:
        batch_idem_cnt = len(_BATCH_IDEMPOTENCY_CACHE)
    with _WEBHOOK_DELIVERIES_LOCK:
        wh_snap = list(_WEBHOOK_DELIVERIES)
    wh_total = len(wh_snap)
    wh_failed = sum(1 for d in wh_snap if not d.get("ok"))
    lines.extend([
        "# HELP muse2api_requests_today_total Requests recorded today by outcome.",
        "# TYPE muse2api_requests_today_total gauge",
        f'muse2api_requests_today_total{{outcome="ok"}} {int(an_24h.get("ok") or 0)}',
        f'muse2api_requests_today_total{{outcome="fail"}} {int(an_24h.get("fail") or 0)}',
        "# HELP muse2api_failures_by_reason_total Failures recorded today by error category.",
        "# TYPE muse2api_failures_by_reason_total gauge",
        *[f'muse2api_failures_by_reason_total{{reason="{safe_rk}"}} {cnt}'
          for safe_rk, cnt in agg_reasons.items()],
        "# HELP muse2api_cache_entries Current cached chat/enhance entries.",
        "# TYPE muse2api_cache_entries gauge",
        f'muse2api_cache_entries {cache_info["entries"]}',
        "# HELP muse2api_cache_hits_total Total chat/enhance cache hits.",
        "# TYPE muse2api_cache_hits_total counter",
        f'muse2api_cache_hits_total {cache_info["hits"]}',
        "# HELP muse2api_cache_misses_total Total chat/enhance cache misses.",
        "# TYPE muse2api_cache_misses_total counter",
        f'muse2api_cache_misses_total {cache_info["misses"]}',
        "# HELP muse2api_chat_cache_entries Current cached chat/enhance entries.",
        "# TYPE muse2api_chat_cache_entries gauge",
        f'muse2api_chat_cache_entries {cache_info["entries"]}',
        "# HELP muse2api_chat_cache_hit_ratio Chat/enhance cache hit ratio (0-1).",
        "# TYPE muse2api_chat_cache_hit_ratio gauge",
        f'muse2api_chat_cache_hit_ratio {round(cache_info["hits"] / max(1, cache_info["hits"] + cache_info["misses"]), 4) if (cache_info["hits"] + cache_info["misses"]) > 0 else 0.0}',
        "# HELP muse2api_pool_advisor_score Pool health advisor score (0-100).",
        "# TYPE muse2api_pool_advisor_score gauge",
        f'muse2api_pool_advisor_score {int(get_pool_advisor(_="viewer").get("score") or 0)}',
        "# HELP muse2api_idempotency_cache_entries Active async and batch idempotency cache entries.",
        "# TYPE muse2api_idempotency_cache_entries gauge",
        f'muse2api_idempotency_cache_entries {idem_cnt + batch_idem_cnt}',
        "# HELP muse2api_webhook_deliveries_total Retained webhook/callback delivery entries.",
        "# TYPE muse2api_webhook_deliveries_total gauge",
        f'muse2api_webhook_deliveries_total {wh_total}',
        "# HELP muse2api_webhook_deliveries_failed Retained failed webhook/callback delivery entries.",
        "# TYPE muse2api_webhook_deliveries_failed gauge",
        f'muse2api_webhook_deliveries_failed {wh_failed}',
        "",
    ])
    return PlainTextResponse("\n".join(lines), media_type="text/plain; version=0.0.4; charset=utf-8")


# ------------------------- 管理：代理池 -------------------------
@app.get("/admin/proxies")
def list_proxy_pool(_=Depends(auth_readonly)):
    return {"proxies": store.list_proxies()}


@app.post("/admin/proxies")
def create_proxy_entry(payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    added = []
    batch = str(payload.get("batch") or "").strip()
    if batch:
        pending: list[tuple[str, dict]] = []
        for raw_line in batch.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "|" in line:
                name_part, url_part = line.split("|", 1)
                name, url = name_part.strip(), url_part.strip()
            else:
                name, url = "", line
            try:
                px_obj = AccountProxy.model_validate({"server": url})
            except ValidationError as exc:
                raise HTTPException(400, f"代理格式无效 ({url[:40]}): {exc.errors()[0].get('msg')}") from None
            pending.append((name or url.split("://")[-1].split("@")[-1][:24], px_obj.configuration()))
        for pname, pcfg in pending:
            added.append(store.add_proxy(pname, pcfg, tags=payload.get("tags")))
    else:
        raw_px = {
            "server": payload.get("server") or "",
            "username": payload.get("username") or "",
        }
        if payload.get("password"):
            raw_px["password"] = payload.get("password")
        try:
            px_obj = AccountProxy.model_validate(raw_px)
        except ValidationError as exc:
            raise HTTPException(400, f"代理配置无效: {exc.errors()[0].get('msg')}") from None
        name = str(payload.get("name") or "").strip() or raw_px["server"].split("://")[-1].split("@")[-1][:24]
        added.append(store.add_proxy(name, px_obj.configuration(), tags=payload.get("tags"), enabled=bool(payload.get("enabled", True))))
    if not added:
        raise HTTPException(400, "未解析到任何有效代理")
    return {"ok": True, "added": added, "count": len(added)}


@app.patch("/admin/proxies/{pid}")
def patch_proxy_entry(pid: str, payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    existing = store.get_proxy(pid)
    if not existing:
        raise HTTPException(404, "代理不存在")
    kw: dict[str, Any] = {}
    if "name" in payload:
        kw["name"] = payload.get("name")
    if "tags" in payload:
        kw["tags"] = payload.get("tags")
    if "enabled" in payload:
        kw["enabled"] = bool(payload.get("enabled"))
    if any(k in payload for k in ("server", "username", "password")):
        raw_px = {
            "server": payload.get("server", (existing.get("proxy") or {}).get("server", "")),
            "username": payload.get("username", (existing.get("proxy") or {}).get("username", "")),
        }
        if payload.get("password"):
            raw_px["password"] = payload.get("password")
        try:
            px_obj = AccountProxy.model_validate(raw_px)
        except ValidationError as exc:
            raise HTTPException(400, f"代理配置无效: {exc.errors()[0].get('msg')}") from None
        kw["proxy"] = px_obj.configuration(existing.get("proxy"))
    updated = store.update_proxy(pid, **kw)
    return {"ok": True, "proxy": updated}


@app.delete("/admin/proxies/{pid}")
def delete_proxy_entry(pid: str, _=Depends(auth)):
    if not store.delete_proxy(pid):
        raise HTTPException(404, "代理不存在")
    return {"ok": True, "deleted": pid}


@app.post("/admin/proxies/failover")
def failover_dead_proxies(payload: Any = Body(default=None), _=Depends(auth)):
    """Migrate non-busy accounts off disabled/failed pool proxies onto healthy enabled entries."""
    body = payload if isinstance(payload, dict) else {}
    dry_run = bool(body.get("dry_run", False))
    all_proxies = store.list_raw_proxies() if hasattr(store, "list_raw_proxies") else []

    def _px_key(px: dict | None) -> tuple[str, str]:
        if not isinstance(px, dict):
            return ("", "")
        return (str(px.get("server") or "").strip().lower(), str(px.get("username") or "").strip())

    dead_keys: set[tuple[str, str]] = set()
    healthy: list[dict] = []
    healthy_keys: set[tuple[str, str]] = set()
    for p in all_proxies:
        k = _px_key(p.get("proxy"))
        if not k[0]:
            continue
        st = p.get("status") if isinstance(p.get("status"), dict) else {}
        if not p.get("enabled", True) or st.get("ok") is False:
            dead_keys.add(k)
        elif p.get("enabled", True) and st.get("ok") is True:
            healthy.append(p)
            healthy_keys.add(k)
    # Never "failover" an account onto the exact same (server, username) that also has a healthy entry.
    dead_keys -= healthy_keys

    plan: list[dict] = []
    skipped_busy = 0
    if not healthy:
        return {
            "ok": True,
            "dry_run": dry_run,
            "migrated": 0,
            "skipped_busy": 0,
            "healthy_proxies": 0,
            "plan": [],
        }

    rr_idx = 0
    with ACCOUNT_POOL.cond:
        busy_set = set(ACCOUNT_POOL.busy_accounts)
        for a in (store.snapshot_accounts() if hasattr(store, "snapshot_accounts") else list(store.accounts)):
            if not a.get("enabled", True):
                continue
            aid = str(a.get("id") or "")
            k = _px_key(a.get("proxy"))
            if not k[0] or k not in dead_keys:
                continue
            if aid in busy_set:
                skipped_busy += 1
                continue
            target_p = healthy[rr_idx % len(healthy)]
            rr_idx += 1
            plan.append({
                "account_id": aid,
                "label": a.get("label") or aid,
                "from_server": str((a.get("proxy") or {}).get("server") or ""),
                "to_proxy_id": target_p.get("id"),
                "to_name": target_p.get("name") or target_p.get("id"),
                "to_server": str((target_p.get("proxy") or {}).get("server") or ""),
            })
            if not dry_run:
                new_px = dict(target_p.get("proxy") or {})
                store.update_account(
                    aid, proxy=new_px, proxy_status={}, ok=None,
                    note=f"代理故障转移至 {target_p.get('name') or target_p.get('id')}",
                )
                _PROXY_TEST_RECEIPTS.pop(aid, None)
                if hasattr(engine, "_last_http_renew"):
                    engine._last_http_renew.pop(aid, None)

    if not dry_run and plan:
        _record_audit("proxies_failover", f"migrated={len(plan)}, skipped_busy={skipped_busy}")
        _publish_admin_event("account_updated", {"action": "proxy_failover", "migrated": len(plan)})
    return {
        "ok": True,
        "dry_run": dry_run,
        "migrated": len(plan),
        "skipped_busy": skipped_busy,
        "healthy_proxies": len(healthy),
        "plan": plan,
    }


def _test_proxy_entry_sync(pid: str) -> dict:
    import ipaddress
    import requests
    entry = store.get_proxy(pid)
    if not entry:
        raise HTTPException(404, "代理不存在")
    proxy = entry.get("proxy") or {}
    t0 = time.monotonic()
    res = {"ok": False, "exit_ip": None, "latency_ms": 0, "message": "", "checked_at": int(time.time())}
    try:
        with request_proxy_context(proxy) as proxy_options, requests.Session() as session:
            session.trust_env = False
            resp = session.get("https://api.ipify.org?format=json",
                               timeout=(5, 10), allow_redirects=False, **proxy_options)
        res["latency_ms"] = int(round((time.monotonic() - t0) * 1000))
        if resp.status_code != 200:
            res["message"] = f"HTTP {resp.status_code}"
        else:
            res["exit_ip"] = str(ipaddress.ip_address(resp.json()["ip"]))
            res["ok"] = True
            res["message"] = "连通正常"
    except MuseProxyError as exc:
        res["latency_ms"] = int(round((time.monotonic() - t0) * 1000))
        res["message"] = str(exc)[:160]
    except Exception:
        res["latency_ms"] = int(round((time.monotonic() - t0) * 1000))
        res["message"] = "检测失败，请检查地址、认证或网络"
    updated = store.update_proxy_test(pid, res)
    st_out = updated["status"] if isinstance(updated, dict) and isinstance(updated.get("status"), dict) else res
    return {"ok": res["ok"], "result": st_out, "proxy": updated}


@app.post("/admin/proxies/{pid}/test")
async def test_proxy_entry(pid: str, _=Depends(auth)):
    return await asyncio.to_thread(_test_proxy_entry_sync, pid)


@app.post("/admin/proxies/test-all")
async def test_all_proxies(_=Depends(auth)):
    entries = store.list_proxies()
    results = []
    for p in entries:
        try:
            r = await asyncio.to_thread(_test_proxy_entry_sync, p["id"])
            results.append({"id": p["id"], "name": p["name"], **r["result"]})
        except HTTPException:
            continue
    return {"ok": True, "results": results, "passed": sum(1 for r in results if r.get("ok")), "total": len(results)}


@app.post("/admin/proxies/assign")
def assign_proxy_pool(payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    mode = str(payload.get("mode") or "single").strip().lower()
    if mode == "round_robin":
        raw_px_ids = payload.get("proxy_ids")
        if raw_px_ids is not None and not isinstance(raw_px_ids, list):
            raise HTTPException(400, "proxy_ids 必须是数组")
        px_ids = raw_px_ids if raw_px_ids else [p["id"] for p in store.list_proxies() if p.get("enabled", True)]
        pool = [store.get_proxy(pid) for pid in px_ids]
        pool = [p for p in pool if p and p.get("proxy")]
        if not pool:
            raise HTTPException(400, "代理池中没有可用代理")
    else:
        pid = str(payload.get("proxy_id") or "").strip()
        px_item = store.get_proxy(pid)
        if not px_item or not px_item.get("proxy"):
            raise HTTPException(404, "指定的代理不存在")
        pool = [px_item]

    target_ids: list[str] = []
    raw_accs = payload.get("account_ids")
    raw_grp = str(payload.get("group") or "").strip().lower()
    if isinstance(raw_accs, list) and raw_accs:
        target_ids = [str(x).strip() for x in raw_accs if str(x).strip()]
    elif raw_grp:
        target_ids = sorted(store.account_ids_for_groups([raw_grp]))
    else:
        target_ids = [a["id"] for a in (store.snapshot_accounts() if hasattr(store, "snapshot_accounts") else store.accounts)]

    assigned = 0
    skipped_busy = 0
    with ACCOUNT_POOL.cond:
        for idx, aid in enumerate(target_ids):
            if aid in ACCOUNT_POOL.busy_accounts:
                skipped_busy += 1
                continue
            acc = store.get_account(aid)
            if not acc:
                continue
            chosen = dict(pool[idx % len(pool)]["proxy"])
            store.update_account(aid, proxy=chosen, synced_at=0, last_keepalive=0,
                                 checked_at=0, proxy_status={}, ok=None,
                                 note="代理已通过代理池分配，请测试")
            engine._last_http_renew.pop(aid, None)
            _PROXY_TEST_RECEIPTS.pop(aid, None)
            assigned += 1
    _record_audit("proxy_assigned", f"mode={mode},assigned={assigned},skipped_busy={skipped_busy}")
    return {"ok": True, "assigned": assigned, "skipped_busy": skipped_busy}


# ------------------------- 管理：配置备份与恢复 -------------------------
@app.post("/admin/backup/export")
def export_config_backup(payload: Any = Body(default=None), _=Depends(auth)):
    include_secrets = bool((payload or {}).get("include_secrets", False)) if isinstance(payload, dict) else False
    bundle = store.export_backup(include_secrets=include_secrets, queue_settings=QUEUE_POLICY.settings())
    _record_audit("backup_exported", f"include_secrets={include_secrets}")
    return bundle


@app.post("/admin/backup/import")
def import_config_backup(payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    bundle = payload.get("backup") if isinstance(payload.get("backup"), dict) else payload
    mode = str(payload.get("mode") or "merge").strip().lower()
    if mode not in ("merge", "replace"):
        raise HTTPException(400, "mode 仅支持 merge 或 replace")
    wh = bundle.get("webhook")
    if wh is not None and not isinstance(wh, dict):
        raise HTTPException(400, "备份中的 webhook 必须是对象")
    if isinstance(wh, dict):
        eff_enabled = bool(wh["enabled"]) if "enabled" in wh else (mode == "merge" and bool((store.get_webhook() if hasattr(store, "get_webhook") else {}).get("enabled")))
        eff_url = str(wh["url"]) if "url" in wh else (str((store.get_webhook() if hasattr(store, "get_webhook") else {}).get("url") or "") if mode == "merge" else "")
        if eff_enabled or wh.get("url"):
            fmt = str(wh.get("format") or "generic").strip().lower()
            if fmt not in WEBHOOK_FORMATS:
                raise HTTPException(400, f"备份中的 Webhook format 无效: {fmt}")
            _validate_webhook_url(eff_url)
        if wh.get("quiet_start"):
            _parse_hhmm(wh.get("quiet_start"), "23:00")
        if wh.get("quiet_end"):
            _parse_hhmm(wh.get("quiet_end"), "08:00")
    px_list = bundle.get("proxies")
    if isinstance(px_list, list):
        for p_item in px_list:
            if isinstance(p_item, dict) and isinstance(p_item.get("proxy"), dict) and p_item["proxy"].get("server"):
                px_raw = {"server": p_item["proxy"]["server"], "username": p_item["proxy"].get("username") or ""}
                if p_item["proxy"].get("password"):
                    px_raw["password"] = p_item["proxy"]["password"]
                try:
                    px_obj = AccountProxy.model_validate(px_raw)
                except ValidationError as exc:
                    raise HTTPException(400, f"备份中的代理配置无效: {exc.errors()[0].get('msg')}") from None
                norm_px = {"server": px_obj.server, "username": px_obj.username}
                if px_obj.password is not None:
                    norm_px["password"] = px_obj.password.get_secret_value()
                p_item["proxy"] = norm_px
    acc_list = bundle.get("accounts")
    if isinstance(acc_list, list):
        for a_item in acc_list:
            if isinstance(a_item, dict) and isinstance(a_item.get("proxy"), dict) and a_item["proxy"].get("server"):
                px_raw = {"server": a_item["proxy"]["server"], "username": a_item["proxy"].get("username") or ""}
                if a_item["proxy"].get("password"):
                    px_raw["password"] = a_item["proxy"]["password"]
                try:
                    px_obj = AccountProxy.model_validate(px_raw)
                except ValidationError as exc:
                    raise HTTPException(400, f"备份中的账号代理配置无效: {exc.errors()[0].get('msg')}") from None
                norm_px = {"server": px_obj.server, "username": px_obj.username}
                if px_obj.password is not None:
                    norm_px["password"] = px_obj.password.get_secret_value()
                a_item["proxy"] = norm_px
    ak_list = bundle.get("api_keys")
    if isinstance(ak_list, list):
        for k_item in ak_list:
            if not isinstance(k_item, dict):
                continue
            if "allowed_ips" in k_item and k_item["allowed_ips"]:
                k_item["allowed_ips"] = _validate_allowed_ips(k_item["allowed_ips"])
            if "allowed_endpoints" in k_item and k_item["allowed_endpoints"]:
                k_item["allowed_endpoints"] = _validate_allowed_endpoints(k_item["allowed_endpoints"])
            if "allowed_models" in k_item and k_item["allowed_models"]:
                k_item["allowed_models"] = _validate_allowed_models(k_item["allowed_models"])
            for nf in ("rpm_limit", "daily_limit", "monthly_limit", "total_limit", "credit_limit", "max_concurrency", "credits_used", "use_count", "daily_count", "monthly_count"):
                if nf in k_item and k_item[nf] is not None:
                    k_item[nf] = _parse_nonneg_int(k_item[nf], nf)
            if "expires_at" in k_item and k_item["expires_at"] is not None:
                k_item["expires_at"] = _parse_expires_at(k_item["expires_at"])
            if k_item.get("default_callback_url"):
                _validate_webhook_url(str(k_item["default_callback_url"]))
    s3_in = bundle.get("s3")
    if isinstance(s3_in, dict):
        _s3_validate_fields(s3_in)
        if s3_in.get("endpoint_url"):
            _s3_validate_endpoint(str(s3_in["endpoint_url"]))
    nd_list = bundle.get("nodes")
    if isinstance(nd_list, list):
        for n_item in nd_list:
            if isinstance(n_item, dict) and n_item.get("base_url"):
                _s3_validate_endpoint(str(n_item["base_url"]))
    if mode == "replace" and "accounts" in bundle:
        with ACCOUNT_POOL.cond:
            if ACCOUNT_POOL.busy_accounts:
                raise HTTPException(409, "仍有账号正在执行任务，请等待完成后再替换账号池")
    try:
        counts = store.import_backup(bundle, mode=mode)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    qs = bundle.get("queue_settings")
    if isinstance(qs, dict) and ("queue_timeout" in qs or "max_concurrency" in qs):
        qs_clean = {k: qs[k] for k in ("queue_timeout", "max_concurrency") if k in qs}
        try:
            parsed_qs = QueueSettings.model_validate(qs_clean)
            QUEUE_POLICY.save(parsed_qs)
            target_conc = parsed_qs.max_concurrency if parsed_qs.max_concurrency is not None else CFG.max_concurrency
            GEN_LOCK.set_limit(target_conc)
        except Exception:
            pass
    _record_audit("backup_imported", f"mode={mode},counts={json.dumps(counts, ensure_ascii=False)}")
    return {"ok": True, "mode": mode, "imported": counts}


# ------------------------- 管理：定时维护与每日日报 -------------------------
def _build_daily_digest() -> dict:
    st = store.stats()
    accs = store.list_accounts()
    cooling = sum(1 for a in accs if a.get("enabled", True) and (a.get("video_cooldown_left") or 0) > 0)
    circuit = sum(1 for a in accs if a.get("enabled", True) and (a.get("circuit_open_left") or 0) > 0)
    an = store.get_analytics(days=1).get("totals") or {}
    msg = (
        f"账号总数 {st['total']}（可用 {st['healthy']} / 异常 {st['error']} / 临期 {st['expiring']} / 冷却 {cooling} / 熔断 {circuit}）\n"
        f"今日调用 {an.get('calls', 0)} 次（成功 {an.get('ok', 0)} / 失败 {an.get('fail', 0)} / 成功率 {an.get('success_rate', 0)}%）"
    )
    return {"message": msg, "accounts": st, "cooling": cooling, "circuit_open": circuit, "today_usage": an}


def _run_daily_digest_sync(*, force: bool = False) -> dict:
    digest = _build_daily_digest()
    cfg_obj = store.get_webhook()
    if cfg_obj.get("url") and (force or cfg_obj.get("enabled")):
        _send_webhook_sync(cfg_obj, "daily_digest", digest)
    today = time.strftime("%Y-%m-%d", time.localtime())
    store.save_maintenance({"last_digest_date": today})
    return {"ok": True, "digest": digest}


@app.get("/admin/maintenance")
def get_maintenance_config(_=Depends(auth_readonly)):
    return store.get_maintenance()


@app.put("/admin/maintenance")
def save_maintenance_config(payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    saved = store.save_maintenance(payload)
    _record_audit("maintenance_updated", f"interval={saved['keepalive_interval_min']}m,digest={saved['daily_digest_enabled']}")
    return {"ok": True, "maintenance": saved}


@app.post("/admin/maintenance/digest-now")
async def send_digest_now(_=Depends(auth)):
    cfg_obj = store.get_webhook()
    if not cfg_obj.get("url"):
        raise HTTPException(400, "请先在 Webhook 通知中配置并保存 URL")
    return await asyncio.to_thread(_run_daily_digest_sync, force=True)


# ------------------------- 管理：账号池 -------------------------
@app.get("/admin/accounts")
def list_accounts(_=Depends(auth_readonly)):
    return {"accounts": store.list_accounts(), "stats": store.stats()}


def _disable_expired_accounts_sync() -> dict:
    now = int(time.time())
    disabled_ids: list[str] = []
    skipped_busy = 0
    with ACCOUNT_POOL.cond:
        busy = set(ACCOUNT_POOL.busy_accounts)
        for acc in store.list_accounts():
            if not acc.get("enabled", True):
                continue
            exp_at = acc.get("expires_at")
            if not exp_at or isinstance(exp_at, bool):
                continue
            try:
                if int(exp_at) > now:
                    continue
            except (TypeError, ValueError):
                continue
            aid = acc["id"]
            if aid in busy:
                skipped_busy += 1
                continue
            store.update_account(aid, enabled=False)
            disabled_ids.append(aid)
    return {"disabled": len(disabled_ids), "skipped_busy": skipped_busy, "ids": disabled_ids}


@app.post("/admin/accounts/disable-expired")
def disable_expired_accounts(_=Depends(auth)):
    res = _disable_expired_accounts_sync()
    _record_audit("account_disable_expired", f"disabled={res['disabled']},skipped_busy={res['skipped_busy']}")
    _publish_admin_event("account_updated", {"action": "disable_expired", "disabled": res["disabled"]})
    return {"ok": True, **res}


@app.post("/admin/accounts/deduplicate")
def deduplicate_accounts(payload: Any = Body(default=None), _=Depends(auth)):
    body = payload if isinstance(payload, dict) else {}
    mode = str(body.get("mode") or "disable").strip().lower()
    if mode not in ("disable", "delete"):
        raise HTTPException(400, "mode 仅支持 disable 或 delete")
    groups: dict[str, list[dict]] = {}
    for a in store.list_accounts():
        aid = str(a.get("id") or "")
        if not aid:
            continue
        raw_a = store.get_account(aid) or {}
        ck = raw_a.get("cookies") if isinstance(raw_a.get("cookies"), dict) else {}
        sv = str(ck.get("hatch_sess") or "").strip()
        if not sv:
            continue
        groups.setdefault(sv, []).append(raw_a)
    dup_groups = 0
    kept_ids: list[str] = []
    affected_ids: list[str] = []
    skipped_busy: list[str] = []
    with ACCOUNT_POOL.cond:
        busy_set = set(ACCOUNT_POOL.busy_accounts)
        for _, items in groups.items():
            if len(items) < 2:
                continue
            dup_groups += 1
            ranked = sorted(
                items,
                key=lambda x: (
                    bool(x.get("enabled", True)),
                    bool(x.get("ok") is True),
                    int(x.get("priority") or 0),
                    int(x.get("expires_at") or 0),
                    int(x.get("created_at") or 0),
                ),
                reverse=True,
            )
            kept_ids.append(str(ranked[0]["id"]))
            for dup in ranked[1:]:
                did = str(dup["id"])
                if did in busy_set:
                    skipped_busy.append(did)
                    continue
                if mode == "delete":
                    if store.delete_account(did):
                        affected_ids.append(did)
                        _PROXY_TEST_RECEIPTS.pop(did, None)
                        if hasattr(engine, "_last_http_renew"):
                            engine._last_http_renew.pop(did, None)
                else:
                    if dup.get("enabled", True):
                        store.update_account(did, enabled=False)
                        affected_ids.append(did)
    if affected_ids:
        _record_audit("accounts_deduplicated", f"mode={mode}, groups={dup_groups}, affected={len(affected_ids)}")
        _publish_admin_event("account_updated", {"action": "deduplicate", "mode": mode, "affected": len(affected_ids)})
    return {
        "ok": True,
        "mode": mode,
        "duplicate_groups": dup_groups,
        "affected": len(affected_ids),
        "skipped_busy": len(skipped_busy),
        "kept_ids": kept_ids,
        "affected_ids": affected_ids,
    }


@app.post("/admin/accounts/delete-disabled")
def delete_disabled_accounts(payload: Any = Body(default=None), _=Depends(auth)):
    body = payload if isinstance(payload, dict) else {}
    only_expired = bool(body.get("only_expired", False))
    raw_ids = body.get("account_ids")
    allowed_set = None
    if isinstance(raw_ids, list) and raw_ids:
        allowed_set = {str(x).strip() for x in raw_ids if str(x).strip()}
    now_s = int(time.time())
    deleted_ids: list[str] = []
    skipped_busy: list[str] = []
    with ACCOUNT_POOL.cond:
        busy_set = set(ACCOUNT_POOL.busy_accounts)
        for a in list(store.list_accounts()):
            aid = str(a.get("id") or "")
            if not aid or a.get("enabled", True):
                continue
            if allowed_set is not None and aid not in allowed_set:
                continue
            if only_expired:
                exp_at = a.get("expires_at")
                if not exp_at or int(exp_at) > now_s:
                    continue
            if aid in busy_set:
                skipped_busy.append(aid)
                continue
            if store.delete_account(aid):
                deleted_ids.append(aid)
                _PROXY_TEST_RECEIPTS.pop(aid, None)
                if hasattr(engine, "_last_http_renew"):
                    engine._last_http_renew.pop(aid, None)
    if deleted_ids:
        _record_audit("accounts_deleted_batch", f"deleted={len(deleted_ids)}, only_expired={only_expired}")
        _publish_admin_event("account_updated", {"action": "delete_disabled", "deleted": len(deleted_ids)})
    return {"ok": True, "deleted": len(deleted_ids), "skipped_busy": len(skipped_busy), "ids": deleted_ids}


@app.post("/admin/accounts/groups-batch")
def batch_group_accounts(payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    raw_ids = payload.get("account_ids") or []
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(400, "请提供至少一个账号 ID")
    mode = str(payload.get("mode") or "add").strip().lower()
    if mode not in ("set", "add", "remove"):
        raise HTTPException(400, "mode 仅支持 set / add / remove")
    norm = normalize_groups(payload.get("groups"))
    updated = 0
    for aid in [str(x).strip() for x in raw_ids if str(x).strip()]:
        acc = store.get_account(aid)
        if not acc:
            continue
        cur = normalize_groups(acc.get("groups"))
        if mode == "set":
            new_groups = list(norm)
        elif mode == "add":
            new_groups = normalize_groups(cur + norm)
        else:
            drop = set(norm)
            new_groups = [g for g in cur if g not in drop]
        store.update_account(aid, groups=new_groups)
        updated += 1
    _record_audit("account_groups_batch", f"mode={mode},updated={updated}")
    _publish_admin_event("account_updated", {"action": "groups_batch", "updated": updated})
    return {"ok": True, "updated": updated}


@app.get("/admin/accounts/export")
def export_accounts_report(format: str = "csv", _=Depends(auth_readonly)):
    now = int(time.time())
    fmt = str(format or "csv").strip().lower()
    rows = []
    for a in store.list_accounts():
        exp_at = a.get("expires_at")
        if not a.get("enabled", True):
            st_lbl = "disabled"
        elif exp_at and int(exp_at) <= now:
            st_lbl = "expired"
        elif a.get("ok") is False:
            st_lbl = "error"
        elif (a.get("circuit_open_left") or 0) > 0:
            st_lbl = "circuit"
        elif (a.get("video_cooldown_left") or 0) > 0:
            st_lbl = "cooling"
        elif a.get("ok") is True:
            st_lbl = "healthy"
        else:
            st_lbl = "unknown"
        px = a.get("proxy")
        px_srv = str(px.get("server") or "") if isinstance(px, dict) else ""
        rows.append({
            "id": str(a.get("id") or ""),
            "label": str(a.get("label") or ""),
            "enabled": bool(a.get("enabled", True)),
            "status": st_lbl,
            "groups": ",".join(a.get("groups") or []),
            "priority": int(a.get("priority") or 0),
            "preferred_kinds": ",".join(a.get("preferred_kinds") or []),
            "health_score": int(a.get("health_score") or 0),
            "avg_latency_ms": int(a.get("avg_latency_ms") or 0),
            "video_24h": int(a.get("video_24h_count") or 0),
            "proxy": px_srv,
            "session_expires_at": int(exp_at) if exp_at else "",
            "note": str(a.get("note") or "")[:200],
        })
    if fmt == "json":
        return {"accounts": rows, "count": len(rows), "exported_at": now}
    import csv
    buf = io.StringIO()
    cols = ["id", "label", "enabled", "status", "groups", "priority", "preferred_kinds",
            "health_score", "avg_latency_ms", "video_24h", "proxy", "session_expires_at", "note"]
    writer = csv.DictWriter(buf, fieldnames=cols)
    writer.writeheader()
    for r in rows:
        writer.writerow({k: _csv_safe_cell(v) for k, v in r.items()})
    return PlainTextResponse(
        "\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="muse2api-accounts.csv"'},
    )


@app.post("/admin/accounts/clear-cooldowns")
def clear_all_cooldowns(_=Depends(auth)):
    cleared = store.clear_all_video_cooldowns()
    return {"ok": True, "cleared": cleared}


@app.post("/admin/accounts/clear-circuits")
def clear_all_circuits(_=Depends(auth)):
    cleared = store.clear_all_circuit_breakers()
    _record_audit("circuit_cleared", f"批量解除 {cleared} 个账号熔断")
    _publish_admin_event("account_updated", {"action": "clear_circuits", "cleared": cleared})
    return {"ok": True, "cleared": cleared}


@app.post("/admin/accounts/{aid}/clear-circuit")
def clear_account_circuit(aid: str, _=Depends(auth)):
    if not store.get_account(aid):
        raise HTTPException(404, "账号不存在")
    store.clear_circuit_breaker(aid)
    _record_audit("circuit_cleared", "手动解除账号熔断", target=aid)
    return {"ok": True}


@app.post("/admin/accounts/disable-error")
def disable_error_accounts(_=Depends(auth)):
    disabled = 0
    skipped_busy = 0
    with ACCOUNT_POOL.cond:
        busy = set(ACCOUNT_POOL.busy_accounts)
        for a in store.list_accounts():
            if not (a.get("enabled", True) and a.get("ok") is False):
                continue
            if a["id"] in busy:
                skipped_busy += 1
                continue
            if store.update_account(a["id"], enabled=False):
                disabled += 1
    _record_audit("account_disable_error", f"已禁用 {disabled} 个异常账号（跳过忙碌 {skipped_busy} 个）")
    _publish_admin_event("account_updated", {"action": "disable_error", "disabled": disabled})
    res = {"ok": True, "disabled": disabled}
    if skipped_busy:
        res["skipped_busy"] = skipped_busy
    return res


@app.post("/admin/accounts/recover-errors")
async def recover_error_accounts(_=Depends(auth)):
    targets = [a["id"] for a in store.list_accounts() if a.get("enabled", True) and a.get("ok") is False]
    results = []
    recovered = 0
    still_failed = 0
    for aid in targets:
        res = await asyncio.to_thread(_probe_account_sync, aid, False)
        results.append(res)
        if res.get("ok"):
            recovered += 1
        else:
            still_failed += 1
    _record_audit("account_recover_errors", f"tested={len(targets)},recovered={recovered},failed={still_failed}")
    _publish_admin_event("account_updated", {"action": "recover_errors", "recovered": recovered})
    return {"ok": True, "tested": len(targets), "recovered": recovered, "still_failed": still_failed, "results": results}


@app.post("/admin/accounts/enable-all")
def enable_all_accounts(_=Depends(auth)):
    enabled = 0
    for a in store.list_accounts():
        if not a.get("enabled", True) and (a.get("cookie_count") or 0) > 0:
            store.update_account(a["id"], enabled=True)
            enabled += 1
    _record_audit("account_enable_all", f"已批量启用 {enabled} 个账号")
    return {"ok": True, "enabled": enabled}


@app.post("/admin/accounts")
def add_account(req: AccountRequest, _=Depends(auth)):
    proxy = req.proxy.configuration() if req.proxy else None
    added: list[dict] = []
    seen: list[dict] = []          # 本次导入的所有 cookie，用来检查核心项是否齐全

    if req.batch:
        for label, cookies in parse_batch(req.batch):
            acc = store.add_account(cookies, label, proxy=proxy, groups=req.groups)
            seen.append(cookies)
            added.append({"id": acc["id"], "label": acc["label"],
                          "cookie_count": len(cookies),
                          "expires_at": acc.get("expires_at")})

    cookies = dict(req.cookies)
    if req.cookie_header:
        cookies.update(parse_cookie_text(req.cookie_header))
    if cookies:
        acc = store.add_account(cookies, req.label, cookies_exp=req.expires, proxy=proxy, groups=req.groups)
        seen.append(cookies)
        added.append({"id": acc["id"], "label": acc["label"],
                      "cookie_count": len(cookies),
                      "expires_at": acc.get("expires_at")})

    if not added:
        raise HTTPException(400, "未解析到任何 cookie，请检查格式")

    # 只要有一个账号把核心 cookie 凑齐就算通过（批量时按整体判断）
    missing = [n for n in ESSENTIAL_COOKIES
               if not any(n in c for c in seen)]
    _record_audit("account_added", f"新增 {len(added)} 个账号", target=",".join(x["id"] for x in added[:3]))
    return {"added": added, "count": len(added),
            "essential_missing": missing,
            "warning": (f"缺少核心 cookie：{', '.join(missing)}，该账号可能无法生成"
                        if missing else "")}


# One short-lived receipt per account; credentials are represented only by a hash.
_PROXY_TEST_RECEIPTS: dict[str, dict] = {}
_PROXY_TEST_RECEIPT_TTL = 300


def _proxy_test_identity(proxy: dict, cookies: dict | None) -> str:
    value = json.dumps({"proxy": proxy, "cookies": cookies or {}},
                       sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(value.encode()).hexdigest()


@app.patch("/admin/accounts/{aid}")
def patch_account(aid: str, req: AccountPatch, _=Depends(auth)):
    with ACCOUNT_POOL.cond:
        existing = store.get_account(aid)
        if not existing:
            raise HTTPException(404, "账号不存在")
        changes = {"label": req.label, "enabled": req.enabled}
        if req.note is not None:
            changes["note"] = str(req.note).strip()[:300]
        if req.groups is not None:
            changes["groups"] = req.groups
        if req.priority is not None:
            changes["priority"] = req.priority
        if req.preferred_kinds is not None:
            changes["preferred_kinds"] = req.preferred_kinds
        if "proxy" in req.model_fields_set:
            if aid in ACCOUNT_POOL.busy_accounts:
                raise HTTPException(409, "账号正在执行任务或检测，请稍后再修改代理")
            proxy = req.proxy.configuration(existing.get("proxy")) if req.proxy else {}
            if proxy != (existing.get("proxy") or {}):
                changes.update(proxy=proxy, synced_at=0, last_keepalive=0,
                               checked_at=0, proxy_status={}, ok=None,
                               note="代理已修改，请重新测试")
                if store.is_region_video_reason(str(existing.get("video_cooldown_reason") or "")):
                    changes.update(video_cooldown_until=0, video_cooldown_reason="",
                                   video_cooldown_cleared_at=int(time.time()))
                receipt = _PROXY_TEST_RECEIPTS.get(aid)
                if (proxy and receipt and 0 <= time.monotonic() - receipt["at"] <= _PROXY_TEST_RECEIPT_TTL
                        and receipt["identity"] == _proxy_test_identity(proxy, existing.get("cookies"))):
                    changes["proxy_status"] = dict(receipt["result"])
                    changes["note"] = "代理配置已保存，账号浏览器状态待测试"
                engine._last_http_renew.pop(aid, None)
            _PROXY_TEST_RECEIPTS.pop(aid, None)
        acc = store.update_account(aid, **changes)
        return store.public_account(acc)


@app.post("/admin/accounts/{aid}/proxy/test")
def test_account_proxy(aid: str, req: ProxyTestRequest | None = None, _=Depends(auth)):
    import ipaddress
    import requests
    with _account_operation(aid) as acc:
        proxy = req.proxy.configuration(acc.get("proxy")) if req is not None else _account_proxy(acc)
        if not proxy:
            raise HTTPException(400, "请输入代理链接或先保存该账号的代理")
        identity = _proxy_test_identity(proxy, acc.get("cookies"))
        result = {"ok": False, "proxy_configured": True, "proxy_reachable": False,
                  "exit_ip": None, "session_ok": None, "workspace_status": None}
        try:
            # Fixed HTTPS endpoint receives no Muse cookies or proxy credentials.
            with request_proxy_context(proxy) as proxy_options, requests.Session() as session:
                session.trust_env = False
                response = session.get("https://api.ipify.org?format=json",
                                       timeout=(5, 10), allow_redirects=False,
                                       **proxy_options)
            if response.status_code != 200:
                raise MuseProxyError("代理出口检测未成功，请检查代理连接或认证")
            result["exit_ip"] = str(ipaddress.ip_address(response.json()["ip"]))
            result["proxy_reachable"] = True
            checked = engine.renew_session_http(acc.get("cookies") or {}, acc.get("cookies_exp"),
                                                wake_vm=False, proxy=proxy)
            if checked.get("cookies"):
                _persist_session_cookies(aid, checked["cookies"], checked.get("cookies_exp"))
                if checked.get("muse_uid"):
                    store.update_account(aid, muse_uid=checked["muse_uid"])
                current_for_receipt = store.get_account(aid) or acc
                identity = _proxy_test_identity(proxy, current_for_receipt.get("cookies"))
            result.update(ok=True, session_ok=True, workspace_status=checked.get("status"),
                          message="代理出口与 Muse 会话检查通过；生成能力请使用账号测试和实际任务验证")
        except MuseAuthError as exc:
            if isinstance(getattr(exc, "cookies", None), dict) and exc.cookies:
                _persist_session_cookies(aid, exc.cookies, getattr(exc, "cookies_exp", None))
            result.update(session_ok=False,
                          message=f"代理可连接，但 Muse 会话认证失败: {str(exc)[:200]}")
        except MuseProxyError as exc:
            if isinstance(getattr(exc, "cookies", None), dict) and exc.cookies:
                _persist_session_cookies(aid, exc.cookies, getattr(exc, "cookies_exp", None))
            result["message"] = str(exc)
        except MuseSessionUnavailable as exc:
            _persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
            result.update(session_ok=False, message=str(exc))
        except MuseGenerationError as exc:
            if isinstance(getattr(exc, "cookies", None), dict) and exc.cookies:
                _persist_session_cookies(aid, exc.cookies, getattr(exc, "cookies_exp", None))
            result.update(session_ok=False, message=str(exc))
        except (requests.RequestException, ValueError, KeyError, TypeError):
            result["message"] = "代理出口检测失败，请检查代理地址、认证和网络"
        recorded = {**result, "checked_at": int(time.time())}
        tested_saved = False
        with ACCOUNT_POOL.cond:
            current = store.get_account(aid)
            if current and identity == _proxy_test_identity(proxy, current.get("cookies")):
                # Unsaved routes stay only in memory; saving the exact configuration may adopt this proof.
                _PROXY_TEST_RECEIPTS[aid] = {"identity": identity, "at": time.monotonic(),
                                           "result": dict(recorded)}
                tested_saved = proxy == _account_proxy(current)
                if tested_saved:
                    store.update_account(aid, proxy_status=dict(recorded))
        result["tested_saved_proxy"] = tested_saved
        return result


@app.delete("/admin/accounts/{aid}")
def del_account(aid: str, _=Depends(auth)):
    with ACCOUNT_POOL.cond:
        if aid in ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, "账号正在执行任务或检测，请稍后再删除")
        ok = store.delete_account(aid)
        if not ok:
            raise HTTPException(404, "账号不存在")
        _PROXY_TEST_RECEIPTS.pop(aid, None)
        if hasattr(engine, "_last_http_renew"):
            engine._last_http_renew.pop(aid, None)
    _record_audit("account_deleted", "删除账号", target=aid)
    return {"deleted": True, "id": aid}


@app.post("/admin/accounts/{aid}/test")
async def test_account(aid: str, _=Depends(auth)):
    """真实打开 muse.ai 验证该账号 cookie 是否仍可登录。"""
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号没有 cookie")

    def _probe():
        with GEN_LOCK, _account_operation(aid) as acc:
            try:
                engine.start()
                engine.refresh(acc["cookies"], acc.get("cookies_exp"), account_id=aid)
                synced = _sync_cookies(aid)
                quota = None
                quota_error = None
                try:  # Session validity and quota readability are independent results.
                    quota = engine.quota(acc["cookies"],
                                         acc.get("cookies_exp"), account_id=aid)
                    if quota.get("found"):
                        quota["checked_at"] = int(time.time())
                        store.update_account(aid, quota=quota)
                    else:
                        quota_error = "额度面板未读到有效数据；旧缓存未覆盖"
                        quota = None
                except Exception as exc:  # noqa: BLE001
                    quota_error = f"{type(exc).__name__}；额度缓存未更新"
                store.mark(aid, True, "会话有效" + ("；额度读取失败" if quota_error else ""))
                store.clear_circuit_breaker(aid)
                return {"ok": True, "message": "会话有效，可正常生成",
                        "synced": synced, "quota": quota,
                        "quota_error": quota_error}
            except MuseAuthError as exc:
                store.mark(aid, False, str(exc)[:200])
                _emit_webhook("account_error", {"account": aid, "error": str(exc)[:200]})
                return {"ok": False, "message": str(exc)[:200]}
            except Exception as exc:  # noqa: BLE001
                store.touch_keepalive(aid, None, f"测试未确认（保留账号状态）: {str(exc)[:200]}")
                return {"ok": False, "message": str(exc)[:200]}

    res = await asyncio.to_thread(_probe)
    if not res["ok"]:
        return JSONResponse(res, status_code=200)
    return res


@app.post("/admin/accounts/{aid}/relogin")
async def relogin_account(aid: str, _=Depends(auth)):
    return await test_account(aid, _)


@app.post("/admin/accounts/{aid}/cookies")
def update_cookies(aid: str, payload: dict = Body(...), _=Depends(auth)):
    """更新某个账号的 cookie（用于会话过期后补新 cookie）。"""
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    raw_cookies = payload.get("cookies") or {}
    if not isinstance(raw_cookies, dict):
        raise HTTPException(400, "cookies 必须是对象")
    cookies = {str(k): str(v).strip() for k, v in raw_cookies.items() if v is not None and str(v).strip()}
    if payload.get("cookie_header"):
        cookies.update(parse_cookie_text(str(payload["cookie_header"])))
    if not cookies:
        raise HTTPException(400, "未解析到 cookie")
    raw_exp = payload.get("expires") or {}
    if not isinstance(raw_exp, dict):
        raise HTTPException(400, "expires 必须是对象")
    exp = {}
    for k, v in raw_exp.items():
        try:
            iv = int(v)
        except (TypeError, ValueError):
            continue
        if iv > 0:
            exp[str(k)] = iv
    # 补入的是「全新会话」的 cookie，有效期估算锚点必须重置到当下，
    # 且绝不把旧会话的过期时间戳直接套到不同值的新 Cookie 上。
    with ACCOUNT_POOL.cond:
        if aid in ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, "账号正在执行任务或检测，请稍后再更新 Cookie")
        existing = store.get_account(aid)
        if not existing:
            raise HTTPException(404, "账号不存在")
        old_cookies = existing.get("cookies") or {}
        old_exp = existing.get("cookies_exp") or {}
        merged_exp = {k: old_exp[k] for k, v in cookies.items()
                      if k not in exp and k in old_exp and old_cookies.get(k) == v}
        merged_exp.update(exp)
        acc = store.update_account(aid, cookies=cookies, cookies_exp=merged_exp, ok=None,
                                   note="已更新 cookie",
                                   expiry_anchor=int(time.time()))
        if acc is None:
            raise HTTPException(404, "账号不存在")
        _PROXY_TEST_RECEIPTS.pop(aid, None)
        if hasattr(engine, "_last_http_renew"):
            engine._last_http_renew.pop(aid, None)
        store.clear_circuit_breaker(aid)
    _record_audit("account_cookies_updated", f"更新 {len(cookies)} 条 cookie", target=aid)
    return {"ok": True, "id": aid, "cookie_count": len(cookies),
            "expires_at": acc.get("expires_at")}


@app.post("/admin/relogin")
def relogin(_=Depends(auth)):
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号")
    try:
        with GEN_LOCK, _account_operation(acc["id"]) as selected:
            engine.start()
            engine.refresh(selected["cookies"], selected.get("cookies_exp"), account_id=selected["id"])
            _sync_cookies(selected["id"])
            store.mark(selected["id"], True, "会话有效")
            return {"ok": True, "account": selected["id"]}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


# ------------------------- 管理：额度 -------------------------
@app.post("/admin/accounts/{aid}/quota")
async def query_quota(aid: str, _=Depends(auth)):
    """打开 muse.ai 的 Settings 面板读该账号的额度（实时），并缓存到账号记录。

    返回例：{"plan":"Free plan","weekly_reset":"Sep 30",
             "weekly_used_pct":1,"extra_left":"2B tokens left",
             "extra_used_pct":0,"extra_expires":"never"}
    """
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号没有 cookie")

    def _probe():
        with GEN_LOCK, _account_operation(aid) as acc:
            engine.start()
            q = engine.quota(acc["cookies"], acc.get("cookies_exp"), account_id=aid)
            if not q.get("found"):
                raise MuseGenerationError("额度面板未读到有效数据；旧缓存未覆盖")
            q["checked_at"] = int(time.time())
            store.update_account(aid, quota=q)
            store.mark(aid, True, "额度读取成功，会话有效")
            return q

    try:
        return await asyncio.to_thread(_probe)
    except HTTPException:
        raise
    except MuseAuthError as exc:
        store.mark(aid, False, str(exc)[:200])
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"额度查询失败: {exc}") from exc


@app.post("/admin/accounts/{aid}/clear-cooldown")
async def clear_account_cooldown(aid: str, _=Depends(auth)):
    if not store.get_account(aid):
        raise HTTPException(404, "账号不存在")
    store.clear_video_cooldown(aid)
    return {"ok": True}


@app.post("/admin/quota")
async def query_any_quota(_=Depends(auth)):
    """用当前最久未用的可用账号查一次额度（同池账号共享同一 muse.ai 计划的
    通常只有一人使用时够用；多账号时建议按账号查）。"""
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号")
    return await query_quota(acc["id"], _)


# ------------------------- 管理：接入信息 / API Key -------------------------
def _public_base() -> str:
    return (CFG.public_base or "").rstrip("/")


@app.get("/admin/apikey")
def get_apikey(_=Depends(auth)):
    base = _public_base()
    base_url = f"{base}/v1" if base else ""
    return {"api_key": CFG.api_key, "base_url": base_url,
            "models_url": f"{base}/v1/models" if base else "",
            "media_url": f"{base}/v1/media/{{name}}" if base else "/v1/media/{name}"}


_KEY_LOCK = threading.RLock()


def _data_key_file():
    if os.getenv("MUSE2API_DOCKER") == "1":
        return os.path.join(CFG.data_dir, "muse2api.key")
    return None


def _save_api_key(key: str):
    path = _data_key_file()
    if path is None:
        _persist_env("MUSE2API_KEY", key)
        return
    _atomic_secret(path, key + "\n")


def _atomic_secret(path: str, contents: str):
    # mkstemp creates a private file before any secret is written.
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".muse2api-key-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(contents)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _init_api_key():
    if API_KEY_FROM_ENV:
        return
    path = _data_key_file()
    if path:
        try:
            with open(path, encoding="utf-8") as f:
                saved = f.read().strip()
        except FileNotFoundError:
            pass
        else:
            if not saved or "\n" in saved:
                raise RuntimeError("持久化 API Key 文件无效，请恢复备份或显式配置 MUSE2API_KEY")
            CFG.api_key = saved
            return
    if not CFG.api_key or path:
        key = CFG.api_key or "m2a_" + secrets.token_hex(24)
        _save_api_key(key)
        CFG.api_key = key
        log.info("API Key 已保存至 %s，请在服务器本地查看", path or os.path.join(CFG.base_dir, ".env"))


@app.post("/admin/apikey/rotate")
def rotate_apikey(_=Depends(auth)):
    """Publish the new key only after its durable write succeeds."""
    if API_KEY_FROM_ENV and _data_key_file():
        raise HTTPException(409, "密钥由部署环境指定，请修改 MUSE2API_KEY 后重建容器或重启服务")
    with _KEY_LOCK:
        new_key = "m2a_" + secrets.token_hex(24)
        old = CFG.api_key
        _save_api_key(new_key)
        CFG.api_key = new_key
    _record_audit("master_key_rotated", "管理员主 API Key 已轮换")
    return {"ok": True, "api_key": new_key, "previous": old,
            "message": "已生成新 Key 并立即生效；旧 Key 已失效，请更新下游项目"}


@app.put("/admin/apikey")
def set_master_apikey(payload: dict = Body(...), _=Depends(auth)):
    """自定义管理员主 API Key。"""
    if API_KEY_FROM_ENV and _data_key_file():
        raise HTTPException(409, "密钥由部署环境指定，请修改 MUSE2API_KEY 后重建容器或重启服务")
    new_key = _validate_custom_apikey(payload.get("api_key") or "")
    existing_sub = store.find_api_key_by_secret(new_key)
    if existing_sub is not None:
        raise HTTPException(409, "该密钥已被某个子 API Key 使用，请换一个")
    with _KEY_LOCK:
        _save_api_key(new_key)
        CFG.api_key = new_key
    _record_audit("master_key_updated", "管理员主 API Key 已自定义更新")
    return {"ok": True, "api_key": new_key, "message": "主 API Key 已更新并立即生效"}


@app.get("/admin/apikeys")
def list_apikeys(_=Depends(auth)):
    return {
        "api_keys": [_public_apikey(k) for k in store.list_api_keys()],
        "models": MODELS,
    }


@app.get("/admin/apikeys/export")
def export_apikeys_report(format: str = "csv", _=Depends(auth_readonly)):
    now = int(time.time())
    lt = time.localtime(now)
    today = time.strftime("%Y-%m-%d", lt)
    ym = today[:7]
    fmt = str(format or "csv").strip().lower()
    rows = []
    for k in store.list_api_keys():
        rows.append({
            "id": str(k.get("id") or ""),
            "name": str(k.get("name") or ""),
            "enabled": bool(k.get("enabled", True)),
            "allowed_models": ",".join(k.get("allowed_models") or []),
            "allowed_endpoints": ",".join(k.get("allowed_endpoints") or []),
            "rpm_limit": int(k.get("rpm_limit") or 0),
            "daily_count": int(k.get("daily_count") or 0) if k.get("daily_date") == today else 0,
            "daily_limit": int(k.get("daily_limit") or 0),
            "monthly_count": int(k.get("monthly_count") or 0) if k.get("monthly_ym") == ym else 0,
            "monthly_limit": int(k.get("monthly_limit") or 0),
            "use_count": int(k.get("use_count") or 0),
            "total_limit": int(k.get("total_limit") or 0),
            "credits_used": int(k.get("credits_used") or 0),
            "credit_limit": int(k.get("credit_limit") or 0),
            "expires_at": int(k["expires_at"]) if k.get("expires_at") else "",
            "last_used": int(k["last_used"]) if k.get("last_used") else "",
            "note": str(k.get("note") or "")[:200],
        })
    if fmt == "json":
        return {"api_keys": rows, "count": len(rows), "exported_at": now}
    import csv
    buf = io.StringIO()
    cols = ["id", "name", "enabled", "allowed_models", "allowed_endpoints", "rpm_limit",
            "daily_count", "daily_limit", "monthly_count", "monthly_limit", "use_count",
            "total_limit", "credits_used", "credit_limit", "expires_at", "last_used", "note"]
    writer = csv.DictWriter(buf, fieldnames=cols)
    writer.writeheader()
    for r in rows:
        writer.writerow({k: _csv_safe_cell(v) for k, v in r.items()})
    return PlainTextResponse(
        "\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="muse2api-apikeys.csv"'},
    )


@app.post("/admin/apikeys")
def create_apikey(payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "请填写密钥名称")
    raw_key = str(payload.get("key") or "").strip()
    key_val = _validate_custom_apikey(raw_key) if raw_key else ("m2a_" + secrets.token_hex(20))
    if CFG.api_key and _const_eq(key_val, CFG.api_key):
        raise HTTPException(409, "该密钥不能与管理员主密钥相同")
    if _is_viewer_token(key_val):
        raise HTTPException(409, "该密钥不能与只读观察者密钥相同")
    if store.find_api_key_by_secret(key_val) is not None:
        raise HTTPException(409, "该 API Key 已存在，请换一个")
    allowed_accounts = payload.get("allowed_accounts") or []
    if not isinstance(allowed_accounts, list):
        raise HTTPException(400, "allowed_accounts 必须是数组")
    allowed_groups = payload.get("allowed_groups") or []
    if not isinstance(allowed_groups, list):
        raise HTTPException(400, "allowed_groups 必须是数组")
    allowed_models = _validate_allowed_models(payload.get("allowed_models"))
    allowed_endpoints = _validate_allowed_endpoints(payload.get("allowed_endpoints"))
    allowed_ips = _validate_allowed_ips(payload.get("allowed_ips"))
    default_cb = str(payload.get("default_callback_url") or "").strip()
    if default_cb:
        default_cb = _validate_webhook_url(default_cb)
    item = store.add_api_key(
        name=name,
        key=key_val,
        allowed_accounts=[str(x).strip() for x in allowed_accounts if str(x).strip()],
        allowed_groups=allowed_groups,
        allowed_models=allowed_models,
        allowed_endpoints=allowed_endpoints,
        allowed_ips=allowed_ips,
        enabled=bool(payload.get("enabled", True)),
        note=str(payload.get("note") or ""),
        rpm_limit=_parse_nonneg_int(payload.get("rpm_limit"), "rpm_limit"),
        daily_limit=_parse_nonneg_int(payload.get("daily_limit"), "daily_limit"),
        monthly_limit=_parse_nonneg_int(payload.get("monthly_limit"), "monthly_limit"),
        total_limit=_parse_nonneg_int(payload.get("total_limit"), "total_limit"),
        credit_limit=_parse_nonneg_int(payload.get("credit_limit"), "credit_limit"),
        max_concurrency=_parse_nonneg_int(payload.get("max_concurrency"), "max_concurrency"),
        expires_at=_parse_expires_at(payload.get("expires_at")),
        default_callback_url=default_cb,
    )
    _record_audit("subkey_created", f"创建子密钥：{name}", target=item["id"])
    return {"ok": True, "api_key": _public_apikey(item)}


@app.post("/admin/apikeys/batch")
def create_apikeys_batch(payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    prefix = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "", str(payload.get("prefix") or "key").strip())[:32] or "key"
    raw_count = payload.get("count", 1)
    if isinstance(raw_count, bool) or (isinstance(raw_count, float) and not math.isfinite(raw_count)):
        raise HTTPException(400, "count 必须是整数 (1–50)")
    try:
        count = int(raw_count)
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(400, "count 必须是整数 (1–50)") from None
    if count < 1 or count > 50:
        raise HTTPException(400, "单次批量生成数量须在 1–50 之间")
    allowed_accounts = payload.get("allowed_accounts") or []
    if not isinstance(allowed_accounts, list):
        raise HTTPException(400, "allowed_accounts 必须是数组")
    allowed_groups = payload.get("allowed_groups") or []
    if not isinstance(allowed_groups, list):
        raise HTTPException(400, "allowed_groups 必须是数组")
    allowed_models = _validate_allowed_models(payload.get("allowed_models"))
    allowed_endpoints = _validate_allowed_endpoints(payload.get("allowed_endpoints"))
    allowed_ips = _validate_allowed_ips(payload.get("allowed_ips"))
    default_cb = str(payload.get("default_callback_url") or "").strip()
    if default_cb:
        default_cb = _validate_webhook_url(default_cb)
    rpm_limit = _parse_nonneg_int(payload.get("rpm_limit"), "rpm_limit")
    daily_limit = _parse_nonneg_int(payload.get("daily_limit"), "daily_limit")
    monthly_limit = _parse_nonneg_int(payload.get("monthly_limit"), "monthly_limit")
    total_limit = _parse_nonneg_int(payload.get("total_limit"), "total_limit")
    credit_limit = _parse_nonneg_int(payload.get("credit_limit"), "credit_limit")
    max_concurrency = _parse_nonneg_int(payload.get("max_concurrency"), "max_concurrency")
    expires_at = _parse_expires_at(payload.get("expires_at"))
    note = str(payload.get("note") or "")
    created = []
    for i in range(1, count + 1):
        name = f"{prefix}-{i:02d}"
        key_val = "m2a_" + secrets.token_hex(20)
        item = store.add_api_key(
            name=name,
            key=key_val,
            allowed_accounts=[str(x).strip() for x in allowed_accounts if str(x).strip()],
            allowed_groups=allowed_groups,
            allowed_models=allowed_models,
            allowed_endpoints=allowed_endpoints,
            allowed_ips=allowed_ips,
            enabled=True,
            note=note,
            rpm_limit=rpm_limit,
            daily_limit=daily_limit,
            monthly_limit=monthly_limit,
            total_limit=total_limit,
            credit_limit=credit_limit,
            max_concurrency=max_concurrency,
            expires_at=expires_at,
            default_callback_url=default_cb,
        )
        created.append(_public_apikey(item))
    _record_audit("subkey_batch_created", f"prefix={prefix},count={len(created)}")
    return {"ok": True, "count": len(created), "api_keys": created}


@app.patch("/admin/apikeys/{kid}")
def patch_apikey(kid: str, payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    existing = store.get_api_key(kid)
    if not existing:
        raise HTTPException(404, "API Key 不存在")
    updates: dict[str, Any] = {}
    if "name" in payload:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise HTTPException(400, "密钥名称不能为空")
        updates["name"] = name
    if "key" in payload and payload.get("key") is not None and str(payload.get("key")).strip():
        new_key = _validate_custom_apikey(str(payload["key"]))
        if CFG.api_key and _const_eq(new_key, CFG.api_key):
            raise HTTPException(409, "该密钥不能与管理员主密钥相同")
        if _is_viewer_token(new_key):
            raise HTTPException(409, "该密钥不能与只读观察者密钥相同")
        dup = store.find_api_key_by_secret(new_key)
        if dup is not None and dup.get("id") != kid:
            raise HTTPException(409, "该 API Key 已被占用")
        updates["key"] = new_key
    if "enabled" in payload:
        updates["enabled"] = bool(payload.get("enabled"))
    if "allowed_accounts" in payload:
        raw_accs = payload.get("allowed_accounts") or []
        if not isinstance(raw_accs, list):
            raise HTTPException(400, "allowed_accounts 必须是数组")
        updates["allowed_accounts"] = [str(x).strip() for x in raw_accs if str(x).strip()]
    if "allowed_groups" in payload:
        raw_grps = payload.get("allowed_groups") or []
        if not isinstance(raw_grps, list):
            raise HTTPException(400, "allowed_groups 必须是数组")
        updates["allowed_groups"] = raw_grps
    if "allowed_models" in payload:
        updates["allowed_models"] = _validate_allowed_models(payload.get("allowed_models"))
    if "allowed_endpoints" in payload:
        updates["allowed_endpoints"] = _validate_allowed_endpoints(payload.get("allowed_endpoints"))
    if "allowed_ips" in payload:
        updates["allowed_ips"] = _validate_allowed_ips(payload.get("allowed_ips"))
    if "rpm_limit" in payload:
        updates["rpm_limit"] = _parse_nonneg_int(payload.get("rpm_limit"), "rpm_limit")
    if "daily_limit" in payload:
        updates["daily_limit"] = _parse_nonneg_int(payload.get("daily_limit"), "daily_limit")
    if "monthly_limit" in payload:
        updates["monthly_limit"] = _parse_nonneg_int(payload.get("monthly_limit"), "monthly_limit")
    if "total_limit" in payload:
        updates["total_limit"] = _parse_nonneg_int(payload.get("total_limit"), "total_limit")
    if "credit_limit" in payload:
        updates["credit_limit"] = _parse_nonneg_int(payload.get("credit_limit"), "credit_limit")
    if "max_concurrency" in payload:
        updates["max_concurrency"] = _parse_nonneg_int(payload.get("max_concurrency"), "max_concurrency")
    if "default_callback_url" in payload:
        dcb = str(payload.get("default_callback_url") or "").strip()
        updates["default_callback_url"] = _validate_webhook_url(dcb) if dcb else ""
    if "expires_at" in payload:
        updates["expires_at"] = _parse_expires_at(payload.get("expires_at"))
    if "note" in payload:
        updates["note"] = str(payload.get("note") or "")
    updated = store.update_api_key(kid, **updates)
    if not updated:
        raise HTTPException(404, "API Key 不存在")
    _record_audit("subkey_updated", f"更新子密钥字段：{','.join(sorted(updates.keys()))}", target=kid)
    return {"ok": True, "api_key": _public_apikey(updated)}


@app.delete("/admin/apikeys/{kid}")
def remove_apikey(kid: str, _=Depends(auth)):
    if not store.delete_api_key(kid):
        raise HTTPException(404, "API Key 不存在")
    with _API_KEY_RPM_LOCK:
        _API_KEY_RPM_BUCKETS.pop(kid, None)
    _record_audit("subkey_deleted", "删除子密钥", target=kid)
    return {"ok": True, "deleted": kid}


@app.post("/admin/apikeys/{kid}/reset-usage")
def reset_apikey_usage(kid: str, payload: Any = Body(default=None), _=Depends(auth)):
    reset_monthly = bool((payload or {}).get("reset_monthly", False)) if isinstance(payload, dict) else False
    reset_total = bool((payload or {}).get("reset_total", False)) if isinstance(payload, dict) else False
    reset_credits = bool((payload or {}).get("reset_credits", False)) if isinstance(payload, dict) else False
    item = store.reset_api_key_daily(kid, reset_monthly=reset_monthly, reset_total=reset_total, reset_credits=reset_credits)
    if not item:
        raise HTTPException(404, "API Key 不存在")
    with _API_KEY_RPM_LOCK:
        _API_KEY_RPM_BUCKETS.pop(kid, None)
    _record_audit("subkey_reset_usage", "重置配额与 RPM 计数", target=kid)
    return {"ok": True, "api_key": _public_apikey(item)}


@app.post("/admin/apikeys/{kid}/topup")
def topup_apikey(kid: str, payload: Any = Body(default=None), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    raw_c = payload.get("add_credits", 0)
    raw_d = payload.get("extend_days", 0)
    if (isinstance(raw_c, bool) or isinstance(raw_d, bool)
            or isinstance(raw_c, (list, dict)) or isinstance(raw_d, (list, dict))
            or raw_c == "" or raw_d == ""
            or (isinstance(raw_c, float) and not math.isfinite(raw_c))
            or (isinstance(raw_d, float) and not math.isfinite(raw_d))):
        raise HTTPException(400, "add_credits 和 extend_days 必须是整数")
    try:
        add_credits = int(0 if raw_c is None else raw_c)
        extend_days = int(0 if raw_d is None else raw_d)
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(400, "add_credits 和 extend_days 必须是整数") from None
    if add_credits < 0 or add_credits > 10_000_000:
        raise HTTPException(400, "add_credits 必须在 0–10000000 之间")
    if extend_days < 0 or extend_days > 3650:
        raise HTTPException(400, "extend_days 必须在 0–3650 之间")
    if add_credits == 0 and extend_days == 0:
        raise HTTPException(400, "请至少指定 add_credits 或 extend_days 大于 0")
    if not hasattr(store, "topup_api_key_credits"):
        raise HTTPException(500, "当前存储后端不支持充值")
    updated = store.topup_api_key_credits(kid, add_credits=add_credits, extend_days=extend_days)
    if not updated:
        raise HTTPException(404, "API Key 不存在")
    _record_audit("subkey_topup", f"add_credits={add_credits}, extend_days={extend_days}", target=kid)
    return {"ok": True, "api_key": _public_apikey(updated)}


@app.post("/admin/apikeys/batch-action")
def batch_action_apikeys(payload: Any = Body(default=None), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    raw_ids = payload.get("ids")
    action = str(payload.get("action") or "").strip().lower()
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(400, "ids 必须是非空数组")
    if len(raw_ids) > 100:
        raise HTTPException(400, "单次批量操作最多 100 个子密钥")
    if action not in ("enable", "disable", "delete", "reset_daily"):
        raise HTTPException(400, "action 仅支持 enable / disable / delete / reset_daily")
    seen: list[str] = []
    for x in raw_ids:
        s = str(x or "").strip()
        if s and s not in seen:
            seen.append(s)
    affected = 0
    not_found: list[str] = []
    for kid in seen:
        if action == "enable":
            if store.update_api_key(kid, enabled=True):
                affected += 1
            else:
                not_found.append(kid)
        elif action == "disable":
            if store.update_api_key(kid, enabled=False):
                affected += 1
            else:
                not_found.append(kid)
        elif action == "delete":
            if store.delete_api_key(kid):
                with _API_KEY_RPM_LOCK:
                    _API_KEY_RPM_BUCKETS.pop(kid, None)
                affected += 1
            else:
                not_found.append(kid)
        elif action == "reset_daily":
            if store.reset_api_key_daily(kid):
                with _API_KEY_RPM_LOCK:
                    _API_KEY_RPM_BUCKETS.pop(kid, None)
                affected += 1
            else:
                not_found.append(kid)
    _record_audit("subkey_batch_action", f"action={action}, affected={affected}, not_found={len(not_found)}")
    return {"ok": True, "action": action, "affected": affected, "not_found": not_found}


@app.post("/admin/apikeys/{kid}/rotate")
def rotate_sub_apikey(kid: str, _=Depends(auth)):
    existing = store.get_api_key(kid)
    if not existing:
        raise HTTPException(404, "API Key 不存在")
    new_key = ""
    for _ in range(10):
        cand = "m2a_" + secrets.token_hex(20)
        if CFG.api_key and _const_eq(cand, CFG.api_key):
            continue
        if _is_viewer_token(cand):
            continue
        if store.find_api_key_by_secret(cand) is not None:
            continue
        new_key = cand
        break
    if not new_key:
        raise HTTPException(500, "无法生成唯一新密钥，请重试")
    updated = store.update_api_key(kid, key=new_key)
    if not updated:
        raise HTTPException(404, "API Key 不存在")
    _record_audit("subkey_rotated", "轮换子密钥", target=kid)
    return {"ok": True, "api_key": _public_apikey(updated)}


def _persist_env(key: str, value: str):
    """把配置写回 .env（保留其它行，原子替换，并拒绝换行注入）。"""
    key_str = str(key or "").strip()
    val_str = str(value if value is not None else "")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_str):
        raise ValueError(f"非法的环境变量名: {key_str[:40]}")
    if any(ch in val_str for ch in ("\r", "\n", "\x00")):
        raise ValueError("配置值不能包含换行符或空字符")
    path = os.path.join(CFG.base_dir, ".env")
    with _KEY_LOCK:
        try:
            with open(path, encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError:
            lines = []
        found = False
        for i, ln in enumerate(lines):
            if ln.strip().startswith(key_str + "="):
                lines[i] = f"{key_str}={val_str}"
                found = True
        if not found:
            lines.append(f"{key_str}={val_str}")
        _atomic_secret(path, "\n".join(lines).strip() + "\n")


# ------------------------- 管理：Cookie 获取 -------------------------
@app.get("/admin/cookie-helper")
def cookie_helper(download: int = 0):
    """返回本机取 cookie 的助手脚本（进阶方式，需要装 Python）。"""
    p = os.path.join(BASE_DIR, "tools", "get_muse_cookie.py")
    if not os.path.isfile(p):
        raise HTTPException(404, "助手脚本缺失")
    headers = {}
    if download:
        headers["Content-Disposition"] = 'attachment; filename="get_muse_cookie.py"'
    return FileResponse(p, media_type="text/x-python", headers=headers)


@app.get("/admin/extension")
def extension_zip():
    """把浏览器扩展打包成 zip 返回（推荐方式，零命令行）。

    用户下载后解压 → chrome://extensions 开发者模式加载 → 点一下就导入 cookie。
    """
    src = os.path.join(BASE_DIR, "extension")
    if not os.path.isdir(src):
        raise HTTPException(404, "扩展目录缺失")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, names in os.walk(src):
            dirs.sort()
            for name in sorted(names):
                p = os.path.join(root, name)
                if os.path.islink(p):
                    continue
                relative_path = os.path.relpath(p, src).replace(os.sep, "/")
                z.write(p, f"muse2api-extension/{relative_path}")
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition":
                 'attachment; filename="muse2api-extension.zip"',
                 "Cache-Control": "no-store"})


@app.get("/admin/extension/files")
def extension_files():
    """列出扩展目录内容（前端展示用）。"""
    src = os.path.join(BASE_DIR, "extension")
    if not os.path.isdir(src):
        raise HTTPException(404, "扩展目录缺失")
    files = []
    for root, dirs, names in os.walk(src):
        dirs.sort()
        for name in sorted(names):
            p = os.path.join(root, name)
            if os.path.islink(p):
                continue
            files.append(os.path.relpath(p, src).replace(os.sep, "/"))
    return {"files": sorted(files)}


# ------------------------- 管理：任务 / 媒体 -------------------------
@app.get("/admin/tasks")
def admin_tasks(limit: int = 50, _=Depends(auth_readonly)):
    tasks = store.list_tasks(_clamp_query_int(limit, 50, 0, 5000))
    total = store.task_count()
    return {"tasks": tasks, "total": total, "truncated": total > len(tasks)}


@app.get("/admin/tasks/export")
def export_tasks_report(format: str = "csv", status: str = "", kind: str = "",
                        limit: int = 5000, _=Depends(auth_readonly)):
    fmt = str(format or "csv").strip().lower()
    if fmt not in ("csv", "json"):
        raise HTTPException(400, "format 仅支持 csv 或 json")
    safe_limit = _clamp_query_int(limit, 5000, 1, 5000)
    st_want = str(status or "").strip().lower()
    if st_want in ("succeeded", "success", "done"):
        st_want = "completed"
    elif st_want == "running":
        st_want = "processing"
    elif st_want == "pending":
        st_want = "queued"
    elif st_want == "error":
        st_want = "failed"
    kind_want = str(kind or "").strip().lower()
    rows = []
    for t in store.list_tasks(safe_limit):
        cur_st = str(t.get("status") or "").lower()
        norm_st = "completed" if cur_st in ("succeeded", "success", "done") else cur_st
        if st_want and norm_st != st_want:
            continue
        if kind_want and str(t.get("kind") or "").lower() != kind_want:
            continue
        rows.append(t)
    if fmt == "json":
        return {"count": len(rows), "tasks": rows}
    import csv
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "kind", "status", "model", "account", "api_key_id",
                     "elapsed", "created_at", "url", "error", "prompt"])
    for t in rows:
        res_obj = t.get("result") if isinstance(t.get("result"), dict) else {}
        url_val = str(t.get("url") or res_obj.get("url") or "")
        err_val = str(t.get("error") or "").replace("\r", " ").replace("\n", " ")[:400]
        p_val = str(t.get("prompt") or "").replace("\r", " ").replace("\n", " ")[:400]
        writer.writerow([
            _csv_safe_cell(t.get("id", "")),
            _csv_safe_cell(t.get("kind", "")),
            _csv_safe_cell(t.get("status", "")),
            _csv_safe_cell(t.get("model", "")),
            _csv_safe_cell(t.get("account", "")),
            _csv_safe_cell(t.get("api_key_id", "")),
            t.get("total_elapsed") if t.get("total_elapsed") is not None else t.get("elapsed", ""),
            t.get("created_at", ""),
            _csv_safe_cell(url_val),
            _csv_safe_cell(err_val),
            _csv_safe_cell(p_val),
        ])
    return Response(
        content=buf.getvalue().encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="muse2api-tasks.csv"'},
    )


async def _retry_single_task(tid: str) -> dict:
    task = store.get_task(tid)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task.get("status") not in ("failed", "cancelled", "error"):
        raise HTTPException(409, f"仅失败或已取消的任务支持重试（当前：{task.get('status')}）")
    kind = task.get("kind") or "image"
    prompt = str(task.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(400, "原任务缺少提示词，无法重试")
    orig_kid = task.get("api_key_id") or None
    if kind == "video":
        try:
            vreq = VideoRequest(
                prompt=prompt,
                model=str(task.get("model") or "muse-video"),
                duration=task.get("duration"),
                size=task.get("size"),
                video_mode=task.get("video_mode"),
                enhance_prompt=bool(task.get("enhance_prompt", False)),
                callback_url=task.get("callback_url"),
            )
        except ValidationError as exc:
            raise HTTPException(400, f"原任务参数无效，无法重试: {exc.errors()[0].get('loc')}") from None
        res = await create_video(vreq, principal=_master_principal(), api_key_id_override=orig_kid)
        new_id = res["id"]
        return {"ok": True, "old_task_id": tid, "new_task_id": new_id, "status": res.get("status", "queued")}
    raw_n = task.get("n")
    try:
        img_n = max(1, min(int(raw_n or 1), 4))
    except (TypeError, ValueError):
        img_n = 1
    try:
        ireq = ImageRequest(
            prompt=prompt,
            model=str(task.get("model") or "muse-image"),
            n=img_n,
            size=task.get("size"),
            enhance_prompt=bool(task.get("enhance_prompt", False)),
            response_format=str(task.get("response_format") or "url"),
            callback_url=task.get("callback_url"),
        )
    except ValidationError as exc:
        raise HTTPException(400, f"原任务参数无效，无法重试: {exc.errors()[0].get('loc')}") from None
    resp = _queue_image(ireq, build_image_prompt(ireq), [], api_key_id=orig_kid)
    data = json.loads(resp.body.decode("utf-8"))
    new_id = data["id"]
    return {"ok": True, "old_task_id": tid, "new_task_id": new_id, "status": data.get("status", "queued")}


@app.post("/admin/tasks/retry-failed")
async def retry_failed_tasks_batch(payload: Any = Body(default=None), _=Depends(auth)):
    body = payload if isinstance(payload, dict) else {}
    raw_lim = body.get("limit", 10)
    if isinstance(raw_lim, bool) or (isinstance(raw_lim, float) and not math.isfinite(raw_lim)):
        raise HTTPException(400, "limit 必须是整数")
    try:
        lim = max(1, min(int(raw_lim if raw_lim is not None else 10), 20))
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(400, "limit 必须是整数") from None
    kind_filter = str(body.get("kind") or "").strip().lower()
    if kind_filter and kind_filter not in ("image", "video"):
        raise HTTPException(400, "kind 仅支持 image 或 video")
    raw_ids = body.get("task_ids")
    if isinstance(raw_ids, list) and raw_ids:
        candidates = []
        seen_ids: set[str] = set()
        for x in raw_ids:
            tid_s = str(x or "").strip()
            if not tid_s or tid_s in seen_ids:
                continue
            seen_ids.add(tid_s)
            t = store.get_task(tid_s)
            if t:
                candidates.append(t)
    else:
        candidates = store.list_tasks(500)
    eligible = [
        t for t in candidates
        if t.get("status") in ("failed", "cancelled", "error")
        and (not kind_filter or (t.get("kind") or "image") == kind_filter)
        and str(t.get("prompt") or "").strip()
    ][:lim]
    results = []
    retried = 0
    skipped = 0
    for t in eligible:
        tid = str(t.get("id") or "")
        try:
            r = await _retry_single_task(tid)
            results.append(r)
            retried += 1
        except HTTPException as exc:
            skipped += 1
            results.append({"ok": False, "old_task_id": tid, "error": str(exc.detail)})
        except Exception as exc:  # noqa: BLE001
            skipped += 1
            results.append({"ok": False, "old_task_id": tid, "error": str(exc)})
    _record_audit("tasks_batch_retried", f"retried={retried}, skipped={skipped}, kind={kind_filter or 'all'}")
    return {"ok": True, "retried": retried, "skipped": skipped, "results": results}


@app.post("/admin/tasks/{tid}/retry")
async def retry_admin_task(tid: str, _=Depends(auth)):
    return await _retry_single_task(tid)


@app.post("/admin/media/{name}/frame")
async def extract_media_frame_endpoint(name: str, payload: Any = Body(default=None), _=Depends(auth)):
    _safe_media_path(name)
    body = payload if isinstance(payload, dict) else {}
    mode = str(body.get("mode") or "last").strip().lower()
    at_sec = body.get("at_sec")
    try:
        out_path = await asyncio.to_thread(extract_video_frame, CFG.media_dir, name, mode, at_sec)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except FileNotFoundError:
        raise HTTPException(404, "视频文件不存在") from None
    except ThumbnailUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    out_name = out_path.name
    size = out_path.stat().st_size
    if hasattr(store, "set_media_info"):
        parent_meta = store.get_media_meta(name) if hasattr(store, "get_media_meta") else {}
        p_txt = parent_meta.get("prompt") or ""
        store.set_media_info(out_name, prompt=(f"[抽帧:{mode}] {p_txt}".strip()[:500] if p_txt else f"[抽帧:{mode}] {name}"),
                             model="ffmpeg-frame")
    ext_url = await asyncio.to_thread(_maybe_sync_media_to_s3, out_name, str(out_path))
    return {"ok": True, "filename": out_name, "url": ext_url or media_url(out_name), "bytes": size}


@app.get("/admin/media/{name}/probe")
async def probe_media_endpoint(name: str, _=Depends(auth_readonly)):
    _safe_media_path(name)
    try:
        info = await asyncio.to_thread(probe_video, CFG.media_dir, name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except FileNotFoundError:
        raise HTTPException(404, "视频文件不存在") from None
    except ThumbnailUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    return {"ok": True, **info}


async def _contact_sheet_for_media(name: str, cols: int = 3, rows: int = 2) -> dict:
    _safe_media_path(name)
    c = _clamp_query_int(cols, 3, 2, 4)
    r = _clamp_query_int(rows, 2, 2, 4)
    try:
        out_path = await asyncio.to_thread(generate_contact_sheet, CFG.media_dir, name, c, r)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except FileNotFoundError:
        raise HTTPException(404, "视频文件不存在") from None
    except ThumbnailUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    out_name = out_path.name
    size = out_path.stat().st_size
    if hasattr(store, "set_media_info"):
        store.set_media_info(out_name, prompt=f"[分镜拼图:{c}x{r}] {name}", model="ffmpeg-sheet")
    ext_url = await asyncio.to_thread(_maybe_sync_media_to_s3, out_name, str(out_path))
    return {"ok": True, "filename": out_name, "url": ext_url or media_url(out_name),
            "bytes": size, "cols": c, "rows": r}


@app.post("/admin/media/{name}/contact-sheet")
async def contact_sheet_media_endpoint(name: str, payload: Any = Body(default=None), _=Depends(auth)):
    body = payload if isinstance(payload, dict) else {}
    cols = _parse_strict_int(body.get("cols"), "cols", 3, min_val=2, max_val=4)
    rows = _parse_strict_int(body.get("rows"), "rows", 2, min_val=2, max_val=4)
    return await _contact_sheet_for_media(name, cols=cols, rows=rows)


@app.post("/v1/videos/{task_id}/contact-sheet")
async def video_task_contact_sheet(task_id: str, payload: Any = Body(default=None),
                                   principal: dict = Depends(api_auth)):
    _enforce_endpoint_access(principal, "video")
    t = store.get_task(task_id)
    if not t or (t.get("kind") and t.get("kind") != "video"):
        raise HTTPException(404, "task 不存在")
    _check_task_key_access(principal, t)
    result = t.get("result") if isinstance(t.get("result"), dict) else {}
    url = t.get("url") or result.get("url") or ""
    fname = os.path.basename(str(result.get("filename") or os.path.basename(str(url).split("?", 1)[0]) or ""))
    if not fname or fname.startswith(".") or fname in (".", ".."):
        raise HTTPException(404, "该任务没有可用的本地视频文件")
    body = payload if isinstance(payload, dict) else {}
    cols = _parse_strict_int(body.get("cols"), "cols", 3, min_val=2, max_val=4)
    rows = _parse_strict_int(body.get("rows"), "rows", 2, min_val=2, max_val=4)
    out = await _contact_sheet_for_media(fname, cols=cols, rows=rows)
    out["task_id"] = task_id
    return out


_DUP_MEDIA_EXTS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg",
    ".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v",
    ".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac",
}


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _scan_media_duplicates() -> dict:
    by_size: dict[int, list[tuple[str, str, int, float]]] = {}
    entries, failures = _storage_entries(CFG.media_dir)
    if failures:
        raise HTTPException(503, "暂时无法完整读取媒体库")
    for path, info in entries:
        if not stat.S_ISREG(info.st_mode):
            continue
        name = os.path.basename(path)
        if os.path.splitext(name)[1].lower() not in _DUP_MEDIA_EXTS:
            continue
        by_size.setdefault(int(info.st_size), []).append((name, path, int(info.st_size), float(info.st_mtime)))
    meta_all = store.all_media_meta() if hasattr(store, "all_media_meta") else {}
    groups: list[dict] = []
    dup_files = 0
    reclaimable = 0
    for fsize, items in by_size.items():
        if len(items) < 2 or fsize <= 0:
            continue
        by_hash: dict[str, list[dict]] = {}
        for name, path, sz, mtime in items:
            try:
                digest = _file_sha256(path)
            except OSError:
                continue
            fav = bool((meta_all.get(name) or {}).get("favorite"))
            by_hash.setdefault(digest, []).append({
                "name": name, "size": sz, "mtime": int(mtime), "favorite": fav,
            })
        for digest, g_items in by_hash.items():
            if len(g_items) < 2:
                continue
            g_items.sort(key=lambda x: (-int(x["favorite"]), -x["mtime"], x["name"]))
            non_fav_extra = [x for x in g_items[1:] if not x["favorite"]]
            dup_files += len(non_fav_extra)
            reclaimable += sum(x["size"] for x in non_fav_extra)
            groups.append({"sha256": digest[:16], "full_sha256": digest, "size": fsize, "files": g_items})
    groups.sort(key=lambda g: (-(len(g["files"]) - 1) * g["size"], g["sha256"]))
    return {"groups": groups, "duplicate_files": dup_files, "reclaimable_bytes": reclaimable}


@app.get("/admin/media/duplicates")
def media_duplicates_preview(_=Depends(auth_readonly)):
    res = _scan_media_duplicates()
    for g in res["groups"]:
        g.pop("full_sha256", None)
    return res


@app.post("/admin/media/duplicates/clean")
def media_duplicates_clean(payload: Any = Body(default=None), _=Depends(auth)):
    body = payload if isinstance(payload, dict) else {}
    keep = str(body.get("keep") or "newest").strip().lower()
    if keep not in ("newest", "oldest"):
        raise HTTPException(400, "keep 仅支持 newest 或 oldest")
    removed: list[str] = []
    kept: list[str] = []
    freed_bytes = 0
    with _STORAGE_CLEANUP_LOCK:
        scan = _scan_media_duplicates()
        for g in scan["groups"]:
            expected_digest = g.get("full_sha256") or ""
            files = list(g["files"])
            if keep == "oldest":
                files.sort(key=lambda x: (-int(x["favorite"]), x["mtime"], x["name"]))
            else:
                files.sort(key=lambda x: (-int(x["favorite"]), -x["mtime"], x["name"]))
            keeper = files[0]
            try:
                keeper_path = _safe_media_path(keeper["name"])
                st_keep = os.lstat(keeper_path)
                if (not stat.S_ISREG(st_keep.st_mode)
                        or (getattr(st_keep, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
                        or int(st_keep.st_size) != int(keeper.get("size") or 0)
                        or (expected_digest and _file_sha256(keeper_path) != expected_digest)):
                    kept.extend(f["name"] for f in files)
                    continue
            except (OSError, HTTPException):
                kept.extend(f["name"] for f in files)
                continue
            kept.append(keeper["name"])
            for item in files[1:]:
                if item.get("favorite"):
                    kept.append(item["name"])
                    continue
                name = item["name"]
                # Re-verify favorite & content digest right before unlink to prevent TOCTOU loss.
                cur_meta = store.get_media_meta(name) if hasattr(store, "get_media_meta") else {}
                if (cur_meta or {}).get("favorite"):
                    kept.append(name)
                    continue
                try:
                    path = _safe_media_path(name)
                    st_now = os.lstat(path)
                    if (not stat.S_ISREG(st_now.st_mode)
                            or (getattr(st_now, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
                            or int(st_now.st_size) != int(item.get("size") or 0)):
                        kept.append(name)
                        continue
                    if expected_digest and _file_sha256(path) != expected_digest:
                        kept.append(name)
                        continue
                    os.remove(path)
                except (OSError, HTTPException):
                    continue
                removed.append(name)
                freed_bytes += int(st_now.st_size)
                _clear_media_thumbnail(name)
                # Preserve metadata if the file still points to an external S3 URL.
                if not str((cur_meta or {}).get("external_url") or "").strip():
                    if hasattr(store, "remove_media_meta"):
                        store.remove_media_meta(name)
    if removed:
        _record_audit("media_duplicates_cleaned", f"removed={len(removed)}, freed={freed_bytes}, keep={keep}")
    return {"ok": True, "removed": len(removed), "freed_bytes": freed_bytes, "kept": len(kept), "files": removed}


_SHARE_SECRET_LOCK = threading.Lock()


def _share_secret() -> bytes:
    sec_path = os.path.join(CFG.data_dir, "share.secret")
    with _SHARE_SECRET_LOCK:
        try:
            with open(sec_path, "rb") as f:
                raw = f.read()
            if len(raw) >= 16:
                return raw
            # Empty/corrupt existing file: treat as invalid and regenerate below.
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.error("无法读取 share.secret: %s", exc)
            raise HTTPException(500, "分享密钥读取失败") from None
        raw = secrets.token_bytes(32)
        os.makedirs(CFG.data_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".share-", dir=CFG.data_dir)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
            if os.name != "nt":
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
            os.replace(tmp, sec_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return raw


def _share_stream_xor(secret: bytes, nonce: bytes, data: bytes) -> bytes:
    import hmac
    out = bytearray(len(data))
    counter = 0
    pos = 0
    while pos < len(data):
        block = hmac.new(secret, b"m2a-share-v2|" + nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        take = min(len(block), len(data) - pos)
        for i in range(take):
            out[pos + i] = data[pos + i] ^ block[i]
        pos += take
        counter += 1
    return bytes(out)


def _sign_share_token(name: str, ttl_sec: int, download: bool = False) -> tuple[str, int]:
    import hmac
    secret = _share_secret()
    exp = int(time.time()) + max(60, min(int(ttl_sec or 86400), 604800))
    payload = json.dumps({"f": name, "exp": exp, "dl": bool(download)}, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    nonce = secrets.token_bytes(12)
    envelope = b"\x02" + nonce + _share_stream_xor(secret, nonce, payload)
    b64 = base64.urlsafe_b64encode(envelope).rstrip(b"=").decode("ascii")
    sig = hmac.new(secret, b64.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return f"{b64}.{sig}", exp


def _verify_share_token(token: str) -> dict:
    import hmac
    if not token or "." not in token:
        raise HTTPException(403, "分享链接签名无效")
    b64, sig = token.rsplit(".", 1)
    if not b64.isascii() or not sig.isascii():
        raise HTTPException(403, "分享链接签名无效")
    secret = _share_secret()
    expected = hmac.new(secret, b64.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig.encode("ascii"), expected.encode("ascii")):
        raise HTTPException(403, "分享链接签名无效")
    pad = "=" * ((4 - len(b64) % 4) % 4)
    try:
        raw_bytes = base64.urlsafe_b64decode(b64 + pad)
        if raw_bytes.startswith(b"\x02") and len(raw_bytes) > 13:
            plain = _share_stream_xor(secret, raw_bytes[1:13], raw_bytes[13:])
        else:
            plain = raw_bytes
        data = json.loads(plain.decode("utf-8"))
    except Exception:
        raise HTTPException(403, "分享链接格式无效") from None
    if not isinstance(data, dict) or not data.get("f"):
        raise HTTPException(403, "分享链接格式无效")
    raw_exp = data.get("exp")
    if isinstance(raw_exp, bool):
        raise HTTPException(403, "分享链接格式无效")
    try:
        exp_ts = int(raw_exp or 0)
    except (TypeError, ValueError):
        raise HTTPException(403, "分享链接格式无效") from None
    if exp_ts < int(time.time()):
        raise HTTPException(410, "分享链接已过期")
    return data


@app.post("/admin/media/{name}/share")
def create_media_share_link(name: str, payload: Any = Body(default=None), _=Depends(auth)):
    fpath = _safe_media_path(name)
    ext_url = _safe_external_media_url(name)
    if (os.path.islink(fpath) or not os.path.isfile(fpath)) and not ext_url:
        raise HTTPException(404, "媒体文件不存在")
    body = payload if isinstance(payload, dict) else {}
    ttl_sec = _parse_strict_int(body.get("ttl_sec"), "ttl_sec", 86400, min_val=60, max_val=604800)
    if "download" in body and not isinstance(body["download"], bool):
        raise HTTPException(400, "download 必须是布尔值")
    download = bool(body.get("download", False))
    tok, exp = _sign_share_token(name, ttl_sec, download=download)
    rel_url = f"/v1/media/share/{tok}"
    base = _public_base()
    abs_url = f"{base.rstrip('/')}{rel_url}" if base else rel_url
    return {"ok": True, "token": tok, "url": abs_url, "path": rel_url, "expires_at": exp}


@app.get("/v1/media/share/{token}")
@app.head("/v1/media/share/{token}")
def serve_media_share_link(token: str, request: Request = None):
    _enforce_ip_access(_client_ip(request))
    data = _verify_share_token(token)
    name = str(data["f"])
    download = bool(data.get("dl"))
    fpath = _safe_media_path(name)
    headers = {
        "Cache-Control": "private, no-store",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "X-Content-Type-Options": "nosniff",
    }
    if os.path.islink(fpath) or not os.path.isfile(fpath):
        ext_url = _safe_external_media_url(name)
        if ext_url:
            return RedirectResponse(ext_url, status_code=302, headers=headers)
        raise HTTPException(404, "媒体文件不存在")
    ext = os.path.splitext(name)[1].lower()
    if download or ext not in _SAFE_INLINE_MEDIA_EXTS:
        return FileResponse(fpath, media_type="application/octet-stream", filename=name, headers=headers)
    return FileResponse(fpath, headers=headers)


@app.get("/admin/requests")
def admin_requests(limit: int = 50, status: str = "", q: str = "", _=Depends(auth_readonly)):
    safe_limit = _clamp_query_int(limit, 50, 1, 100)
    st_filter = str(status or "").strip()
    kw = str(q or "").strip().lower()
    with _REQ_TRACE_LOCK:
        items = list(reversed(_REQ_TRACE))
    if st_filter:
        if st_filter == "2xx":
            items = [x for x in items if 200 <= x["status"] < 300]
        elif st_filter == "4xx":
            items = [x for x in items if 400 <= x["status"] < 500]
        elif st_filter == "5xx":
            items = [x for x in items if x["status"] >= 500]
        elif st_filter.isdigit():
            code = int(st_filter)
            items = [x for x in items if x["status"] == code]
    if kw:
        items = [
            x for x in items
            if kw in str(x.get("path") or "").lower()
            or kw in str(x.get("client_ip") or "").lower()
            or kw in str(x.get("key_hint") or "").lower()
            or kw in str(x.get("request_id") or "").lower()
            or kw in str(x.get("method") or "").lower()
        ]
    return {"requests": items[:safe_limit], "total": len(items)}


@app.get("/admin/storage/s3")
def get_s3_config(_=Depends(auth)):
    return store.public_s3()


@app.put("/admin/storage/s3")
def save_s3_config(payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    _s3_validate_fields(payload)
    if payload.get("endpoint_url"):
        _s3_validate_endpoint(str(payload["endpoint_url"]))
    if payload.get("enabled") and not str(payload.get("bucket") or store.get_s3().get("bucket") or "").strip():
        raise HTTPException(400, "启用 S3/R2 需填写 Bucket 名称")
    saved = store.save_s3(payload)
    _record_audit("s3_updated", f"enabled={saved.get('enabled')},bucket={saved.get('bucket')}")
    return {"ok": True, "s3": saved}


@app.post("/admin/storage/s3/test")
async def test_s3_config(_=Depends(auth)):
    cfg_obj = store.get_s3()
    if not cfg_obj.get("bucket"):
        raise HTTPException(400, "请先保存 S3/R2 配置")
    raw_prefix = cfg_obj.get("prefix")
    prefix = ("muse2api/" if raw_prefix is None else str(raw_prefix)).strip().strip("/")
    key = f"{prefix}/.muse2api-probe.txt" if prefix else ".muse2api-probe.txt"
    try:
        url = await asyncio.to_thread(_s3_sigv4_put, cfg_obj, key, b"muse2api s3 ok", "text/plain")
        return {"ok": True, "url": url}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"S3 写入测试失败: {type(exc).__name__}") from None


@app.post("/admin/storage/s3/sync-all")
async def sync_all_media_to_s3(payload: Any = Body(default=None), _=Depends(auth)):
    cfg_obj = store.get_s3()
    if not cfg_obj.get("enabled") or not cfg_obj.get("bucket"):
        raise HTTPException(400, "请先启用并保存 S3/R2 配置")
    if not (str(cfg_obj.get("access_key") or "").strip() and str(cfg_obj.get("secret_key") or "").strip()):
        raise HTTPException(400, "请先配置 S3 Access Key 和 Secret Key")
    body = payload if isinstance(payload, dict) else {}
    limit = _parse_strict_int(body.get("limit"), "limit", 50, min_val=1, max_val=200)
    force = bool(body.get("force", False))
    entries, failures = _storage_entries(CFG.media_dir)
    if failures:
        raise HTTPException(503, "暂时无法完整读取媒体库")
    synced = 0
    skipped = 0
    failed = 0
    errors: list[str] = []
    for path, info in entries:
        if not stat.S_ISREG(info.st_mode):
            continue
        name = os.path.basename(path)
        meta = store.get_media_meta(name) if hasattr(store, "get_media_meta") else {}
        if not force and meta.get("external_url"):
            skipped += 1
            continue
        if synced + failed >= limit:
            break
        ext_url = await asyncio.to_thread(_maybe_sync_media_to_s3, name, path)
        if ext_url:
            synced += 1
        else:
            failed += 1
            if len(errors) < 10:
                errors.append(name)
    _record_audit("s3_backfill", f"synced={synced},skipped={skipped},failed={failed}")
    return {"ok": failed == 0, "synced": synced, "skipped": skipped, "failed": failed, "errors": errors}


@app.get("/admin/nodes")
def list_federation_nodes(_=Depends(auth_readonly)):
    return {"nodes": store.list_nodes()}


@app.get("/admin/templates")
def admin_list_templates(kind: str = "", _=Depends(auth_readonly)):
    return {"templates": store.list_templates(kind=kind or None)}


@app.get("/admin/templates/export")
def admin_export_templates(include_builtin: bool = False, _=Depends(auth_readonly)):
    items = store.list_templates(include_builtin=bool(include_builtin))
    return {
        "format": "muse2api-templates-v1",
        "exported_at": int(time.time()),
        "count": len(items),
        "templates": items,
    }


@app.post("/admin/templates/import")
def admin_import_templates(payload: Any = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    raw_list = payload.get("templates")
    if not isinstance(raw_list, list) or not raw_list:
        raise HTTPException(400, "templates 必须是非空数组")
    if len(raw_list) > 200:
        raise HTTPException(400, "单次最多导入 200 条模板")
    mode = str(payload.get("mode") or "merge").strip().lower()
    if mode not in ("merge", "replace"):
        raise HTTPException(400, "mode 仅支持 merge 或 replace")

    valid_items: list[dict[str, Any]] = []
    skipped = 0
    for raw in raw_list:
        if not isinstance(raw, dict):
            skipped += 1
            continue
        kind = str(raw.get("kind") or "").strip().lower()
        name = str(raw.get("name") or "").strip()[:80]
        prompt = str(raw.get("prompt") or "").strip()[:4000]
        if kind not in ("chat", "image", "video") or not name or not prompt:
            skipped += 1
            continue
        dur = raw.get("duration")
        if isinstance(dur, bool) or dur in (None, ""):
            dur_val = None
        else:
            try:
                dur_val = max(4, min(30, int(dur)))
            except (TypeError, ValueError):
                dur_val = None
        valid_items.append({
            "name": name,
            "kind": kind,
            "prompt": prompt,
            "model": str(raw.get("model") or "").strip()[:80],
            "size": str(raw.get("size") or "").strip()[:20],
            "duration": dur_val,
            "tags": raw.get("tags") if isinstance(raw.get("tags"), (list, str)) else [],
        })

    if not valid_items:
        raise HTTPException(400, "未找到有效的模板条目")

    imported = 0
    updated = 0
    if mode == "replace":
        imported = store.replace_custom_templates(valid_items)
    else:
        existing = store.list_templates(include_builtin=False)
        by_key = {(str(t.get("kind") or "").lower(), str(t.get("name") or "").strip().lower()): t for t in existing}
        for item in valid_items:
            key = (item["kind"], item["name"].lower())
            if key in by_key:
                tid = by_key[key]["id"]
                store.update_template(tid, **item)
                updated += 1
            else:
                try:
                    created = store.add_template(**item)
                    by_key[key] = created
                    imported += 1
                except ValueError:
                    skipped += 1
    total_custom = len(store.list_templates(include_builtin=False))
    _record_audit("templates_imported", f"mode={mode},imported={imported},updated={updated},skipped={skipped}")
    return {
        "ok": True,
        "mode": mode,
        "imported": imported,
        "updated": updated,
        "skipped": skipped,
        "total_custom": total_custom,
    }


@app.post("/admin/templates")
def admin_create_template(payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    try:
        tpl = store.add_template(
            name=payload.get("name") or "",
            kind=payload.get("kind") or "chat",
            prompt=payload.get("prompt") or "",
            model=payload.get("model") or "",
            size=payload.get("size") or "",
            duration=payload.get("duration"),
            tags=payload.get("tags"),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    _record_audit("templates_updated", f"created={tpl['id']},kind={tpl['kind']}", target=tpl["id"])
    return {"ok": True, "template": tpl}


@app.patch("/admin/templates/{tid}")
def admin_update_template(tid: str, payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    if tid.startswith("tpl_builtin_"):
        raise HTTPException(400, "内置模板不可修改")
    allowed = {k: payload[k] for k in ("name", "kind", "prompt", "model", "size", "duration", "tags") if k in payload}
    try:
        tpl = store.update_template(tid, **allowed)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if not tpl:
        raise HTTPException(404, "模板不存在")
    _record_audit("templates_updated", f"updated={tid}", target=tid)
    return {"ok": True, "template": tpl}


@app.delete("/admin/templates/{tid}")
def admin_delete_template(tid: str, _=Depends(auth)):
    if tid.startswith("tpl_builtin_"):
        raise HTTPException(400, "内置模板不可删除")
    if not store.delete_template(tid):
        raise HTTPException(404, "模板不存在")
    _record_audit("templates_updated", f"deleted={tid}", target=tid)
    return {"ok": True, "deleted": tid}


def _validate_node_base_url(raw_url: str) -> str:
    from urllib.parse import urlsplit
    raw_in = str(raw_url or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_in):
        raise HTTPException(400, "节点 Base URL 包含非法空白或控制字符")
    raw = raw_in.strip()
    if not raw:
        return ""
    if any(ch.isspace() for ch in raw):
        raise HTTPException(400, "节点 Base URL 包含非法空白或控制字符")
    try:
        parsed = urlsplit(raw)
    except ValueError:
        raise HTTPException(400, "节点 Base URL 格式无效") from None
    if parsed.username is not None or parsed.password is not None:
        raise HTTPException(400, "节点 Base URL 不允许内嵌账号密码，请使用 API Key 字段")
    return _s3_validate_endpoint(raw).rstrip("/")


@app.post("/admin/nodes")
def create_federation_node(payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    base_url = _validate_node_base_url(str(payload.get("base_url") or ""))
    if not base_url:
        raise HTTPException(400, "请填写节点 Base URL（例如 https://node2.example.com/v1）")
    api_key = str(payload.get("api_key") or "").strip()
    if not api_key:
        raise HTTPException(400, "请填写节点 API Key")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or not ch.isascii() for ch in api_key):
        raise HTTPException(400, "节点 API Key 不能包含空白、控制字符或非 ASCII 字符")
    name = str(payload.get("name") or base_url).strip()
    weight = _parse_strict_int(payload.get("weight"), "weight", 1, min_val=1, max_val=100)
    node = store.add_node(name, base_url, api_key, weight=weight, enabled=bool(payload.get("enabled", True)))
    return {"ok": True, "node": node}


@app.patch("/admin/nodes/{nid}")
def patch_federation_node(nid: str, payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    allowed = {k: payload[k] for k in ("name", "base_url", "api_key", "weight", "enabled") if k in payload}
    if "base_url" in allowed:
        val = _validate_node_base_url(str(allowed["base_url"] or ""))
        if not val:
            raise HTTPException(400, "节点 Base URL 不能为空")
        allowed["base_url"] = val
    if "api_key" in allowed and allowed["api_key"] is not None:
        ak_val = str(allowed["api_key"]).strip()
        if ak_val and any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or not ch.isascii() for ch in ak_val):
            raise HTTPException(400, "节点 API Key 不能包含空白、控制字符或非 ASCII 字符")
        allowed["api_key"] = ak_val
    if "weight" in allowed and allowed["weight"] is not None:
        allowed["weight"] = _parse_strict_int(allowed["weight"], "weight", 1, min_val=1, max_val=100)
    updated = store.update_node(nid, **allowed)
    if not updated:
        raise HTTPException(404, "节点不存在")
    return {"ok": True, "node": updated}


@app.delete("/admin/nodes/{nid}")
def delete_federation_node(nid: str, _=Depends(auth)):
    if not store.delete_node(nid):
        raise HTTPException(404, "节点不存在")
    return {"ok": True, "deleted": nid}


def _test_node_sync(nid: str) -> dict:
    import requests
    node = store.get_node(nid)
    if not node:
        raise HTTPException(404, "节点不存在")
    base = str(node["base_url"]).rstrip("/")
    t0 = time.monotonic()
    st = {"ok": False, "latency_ms": 0, "models_count": 0, "checked_at": int(time.time()), "message": ""}
    try:
        _s3_validate_endpoint(base, fail_on_dns=True)
        r = requests.get(f"{base}/models", timeout=10, allow_redirects=False,
                         headers={"Authorization": f"Bearer {node['api_key']}"})
        try:
            st["latency_ms"] = int((time.monotonic() - t0) * 1000)
            if r.status_code == 200:
                try:
                    data = r.json()
                except ValueError:
                    data = None
                if not isinstance(data, dict):
                    st["message"] = "响应非有效 JSON"
                else:
                    st["models_count"] = len(data.get("data") or [])
                    st["ok"] = True
                    st["message"] = f"在线（{st['models_count']} 个模型）"
            else:
                st["message"] = f"HTTP {r.status_code}"
        finally:
            _close_response(r)
    except HTTPException as exc:
        st["latency_ms"] = int((time.monotonic() - t0) * 1000)
        st["message"] = f"地址被拒绝: {exc.detail}"
    except Exception as exc:  # noqa: BLE001
        st["latency_ms"] = int((time.monotonic() - t0) * 1000)
        st["message"] = f"连接失败: {type(exc).__name__}"
    updated = store.update_node_status(nid, st)
    return {"ok": st["ok"], "status": st, "node": updated}


@app.post("/admin/nodes/test-all")
async def test_all_federation_nodes(_=Depends(auth)):
    from concurrent.futures import ThreadPoolExecutor
    nodes = store.list_nodes()

    def _run_all() -> list[dict]:
        if not nodes:
            return []
        with ThreadPoolExecutor(max_workers=min(4, len(nodes))) as ex:
            futs = [(n["id"], n.get("name") or n["id"], ex.submit(_test_node_sync, n["id"])) for n in nodes]
            out = []
            for nid, name, fut in futs:
                try:
                    r = fut.result()
                    out.append({"id": nid, "name": name, "ok": bool(r.get("ok")), "status": r.get("status")})
                except HTTPException as exc:
                    out.append({"id": nid, "name": name, "ok": False, "error": str(exc.detail)})
                except Exception as exc:  # noqa: BLE001
                    out.append({"id": nid, "name": name, "ok": False, "error": type(exc).__name__})
            return out

    results = await asyncio.to_thread(_run_all)
    online = sum(1 for r in results if r.get("ok"))
    offline = len(results) - online
    return {"ok": True, "total": len(results), "online": online, "offline": offline, "results": results}


@app.post("/admin/nodes/{nid}/test")
async def test_federation_node(nid: str, _=Depends(auth)):
    return await asyncio.to_thread(_test_node_sync, nid)


@app.post("/admin/tasks/{tid}/cancel")
def cancel_admin_task(tid: str, _=Depends(auth)):
    updated = _cancel_task(tid)
    _record_audit("task_cancelled", "手动取消任务", target=tid)
    return {"ok": True, "id": tid, "status": updated.get("status", "cancelled")}


@app.delete("/admin/tasks/{tid}")
def del_task(tid: str, _=Depends(auth)):
    try:
        deleted = store.delete_task(tid)
    except ActiveTaskError:
        raise HTTPException(409, "排队或处理中的任务不能删除") from None
    if not deleted:
        raise HTTPException(404, "任务不存在")
    _record_audit("task_deleted", "删除任务记录", target=tid)
    return {"deleted": True}


@app.post("/admin/tasks/clear")
def clear_tasks(payload: Any = Body(default=None), _=Depends(auth)):
    if not isinstance(payload, dict) or payload.keys() - {"only_failed", "keep"}:
        raise HTTPException(400, "清理参数只支持 only_failed 和 keep")
    only_failed = payload.get("only_failed", False)
    keep = payload.get("keep", 0)
    if not isinstance(only_failed, bool):
        raise HTTPException(400, "only_failed 必须是布尔值")
    if not only_failed and "keep" not in payload:
        raise HTTPException(400, "请指定保留条数 keep，或传 only_failed: true")
    if only_failed and "keep" in payload:
        raise HTTPException(400, "仅清理失败任务时不能同时指定 keep")
    if type(keep) is not int or keep < 0:
        raise HTTPException(400, "keep 必须是非负整数")
    if only_failed:
        removed = store.clear_tasks(only_failed=True)
        _record_audit("tasks_cleared", f"清理失败任务 {removed} 条")
        return {"removed": removed}
    removed = store.clear_tasks(keep)
    _record_audit("tasks_cleared", f"清理任务 {removed} 条（保留 {keep}）")
    return {"removed": removed}


@app.get("/admin/storage/cleanup/preview")
async def preview_storage_cleanup(include_media: bool = False, _=Depends(auth_readonly)):
    return await asyncio.to_thread(_cleanup_storage_sync, preview=True, include_media=include_media)


@app.post("/admin/storage/cleanup")
async def trigger_storage_cleanup(include_media: bool = True, _=Depends(auth)):
    res = await asyncio.to_thread(_cleanup_storage_sync, include_media=include_media)
    failed = res.get("failures", 0)
    _record_audit("storage_cleanup", f"temp={res.get('removed_temp',0)},media={res.get('removed_media',0)},thumbs={res.get('removed_thumbs',0)},failures={failed}")
    return {"ok": not failed, **res}


@app.get("/admin/media")
def admin_media(_=Depends(auth_readonly)):
    items = []
    entries, failures = _storage_entries(CFG.media_dir)
    if failures:
        raise HTTPException(503, "暂时无法完整读取媒体库")
    task_by_file: dict[str, dict] = {}
    _media_tasks = store.snapshot_tasks() if hasattr(store, "snapshot_tasks") else list(store.tasks.values())
    for t in _media_tasks:
        res = t.get("result")
        if isinstance(res, dict) and res.get("filename"):
            task_by_file[str(res["filename"])] = {
                "task_id": t.get("id"),
                "prompt": str(t.get("prompt") or "")[:500],
                "model": str(t.get("model") or ("muse-video" if t.get("kind") == "video" else "muse-image")),
                "account": t.get("account") or "",
                "elapsed": t.get("total_elapsed") or t.get("generation_elapsed") or None,
            }
    fav_names = store.favorite_media_names()
    seen_names: set[str] = set()
    for path, info in entries:
        if not stat.S_ISREG(info.st_mode):
            continue
        name = os.path.basename(path)
        seen_names.add(name)
        is_video = os.path.splitext(name)[1].lower() in VIDEO_FORMATS
        item = {"name": name, "url": media_url(name), "bytes": info.st_size,
                "mtime": int(info.st_mtime), "kind": "video" if is_video else "image",
                "storage": "local",
                "favorite": name in fav_names, "tags": [], "external_url": ""}
        stored_meta = store.get_media_meta(name) if hasattr(store, "get_media_meta") else {}
        if stored_meta:
            for mk in ("task_id", "prompt", "model", "account", "elapsed", "external_url"):
                if stored_meta.get(mk):
                    item[mk] = stored_meta[mk]
            if isinstance(stored_meta.get("tags"), list):
                item["tags"] = list(stored_meta["tags"])
        meta = task_by_file.get(name)
        if meta:
            for mk, mv in meta.items():
                if not item.get(mk) and mv:
                    item[mk] = mv
        if is_video:
            from urllib.parse import quote
            item["thumbnail_url"] = f"/v1/media/{quote(name, safe='')}/thumbnail?v={source_version(info)}"
        items.append(item)
    if hasattr(store, "all_media_meta"):
        for name, stored_meta in store.all_media_meta().items():
            if name in seen_names or not isinstance(stored_meta, dict):
                continue
            ext_u = str(stored_meta.get("external_url") or "").strip()
            if not ext_u.lower().startswith(("http://", "https://")):
                continue
            is_video = os.path.splitext(name)[1].lower() in VIDEO_FORMATS
            s3_item = {
                "name": name,
                "url": ext_u,
                "external_url": ext_u,
                "bytes": 0,
                "mtime": _clamp_query_int(stored_meta.get("updated_at"), 0, 0, 10**12),
                "kind": "video" if is_video else "image",
                "storage": "s3",
                "favorite": name in fav_names,
                "tags": list(stored_meta["tags"]) if isinstance(stored_meta.get("tags"), list) else [],
            }
            for mk in ("task_id", "prompt", "model", "account", "elapsed"):
                if stored_meta.get(mk):
                    s3_item[mk] = stored_meta[mk]
            items.append(s3_item)
    items.sort(key=lambda x: (-x["mtime"], x["name"]))
    return {"media": items, "count": len(items), "favorites": sum(1 for x in items if x.get("favorite"))}


@app.post("/admin/media/tags")
def tag_media_batch(payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    names = payload.get("names") or []
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list) or not names:
        raise HTTPException(400, "请选择至少一个媒体文件")
    safe_names: list[str] = []
    for n in names[:200]:
        _safe_media_path(str(n))
        safe_names.append(str(n))
    mode = str(payload.get("mode") or "set").strip().lower()
    try:
        updated = store.set_media_tags(safe_names, payload.get("tags") or [], mode=mode)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    _record_audit("media_tagged", f"mode={mode},updated={updated}")
    return {"ok": True, "updated": updated}


@app.post("/admin/media/favorite-batch")
def favorite_media_batch(payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    names = payload.get("names") or []
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list) or not names:
        raise HTTPException(400, "请选择至少一个媒体文件")
    safe_names: list[str] = []
    for n in names[:200]:
        _safe_media_path(str(n))
        safe_names.append(str(n))
    fav = bool(payload.get("favorite", True))
    updated = store.set_media_favorites_batch(safe_names, fav)
    _record_audit("media_favorite_batch", f"favorite={fav},updated={updated}")
    return {"ok": True, "updated": updated}


@app.post("/admin/media/favorite")
def toggle_media_favorite(payload: dict = Body(...), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    name = str(payload.get("name") or "").strip()
    p = _safe_media_path(name)
    if not os.path.isfile(p):
        meta = store.get_media_meta(name) if hasattr(store, "get_media_meta") else {}
        if not (isinstance(meta, dict) and str(meta.get("external_url") or "").strip()):
            raise HTTPException(404, "文件不存在")
    fav = bool(payload.get("favorite", True))
    return {"ok": True, **store.set_media_favorite(name, fav)}


@app.post("/admin/media/download-zip")
def download_media_zip(payload: Any = Body(default=None), _=Depends(auth)):
    from starlette.background import BackgroundTask
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    names = payload.get("names", [])
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list) or not names:
        raise HTTPException(400, "请选择至少一个媒体文件")
    if len(names) > 100:
        raise HTTPException(400, "单次打包下载最多支持 100 个文件")
    max_total_bytes = 512 * 1024 * 1024
    total_bytes = 0
    files: list[tuple[str, str]] = []
    s3_links: list[tuple[str, str]] = []
    seen_names: set[str] = set()
    for name in names:
        p = _safe_media_path(name)
        if name in seen_names:
            continue
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            st = None
        is_reparse = bool(st and (getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)))
        if st is None or is_reparse or not stat.S_ISREG(st.st_mode):
            ext_u = _safe_external_media_url(name)
            if ext_u:
                seen_names.add(name)
                s3_links.append((name, ext_u))
                continue
            raise HTTPException(404, f"文件不存在: {name}")
        size = st.st_size
        total_bytes += size
        if total_bytes > max_total_bytes:
            raise HTTPException(413, "所选文件总大小超过 512 MiB 上限")
        seen_names.add(name)
        files.append((name, p))
    if not files and s3_links:
        raise HTTPException(400, "所选文件均仅存于对象存储 S3，请直接通过外链下载")
    zip_dir = getattr(CFG, "download_dir", None) or None
    if zip_dir:
        os.makedirs(zip_dir, exist_ok=True)
    tmp_fd, tmp_path = tempfile.mkstemp(prefix=".m2a-media-", suffix=".zip", dir=zip_dir)
    os.close(tmp_fd)
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED) as zf:
            for arc_name, full_path in files:
                zf.write(full_path, arcname=arc_name)
            if s3_links:
                lines = [f"{nm}\t{url}" for nm, url in s3_links]
                zf.writestr("s3_links.txt", "\n".join(lines).encode("utf-8"))
    except FileNotFoundError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise HTTPException(404, "部分所选文件已被删除，请刷新重试") from None
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise HTTPException(500, "生成 ZIP 包失败") from None

    def _cleanup_zip(path: str):
        try:
            os.unlink(path)
        except OSError:
            pass

    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    resp_headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if s3_links:
        resp_headers["X-Muse2api-S3-Skipped"] = str(len(s3_links))
    return FileResponse(
        tmp_path,
        media_type="application/zip",
        filename=f"muse2api-media-{stamp}.zip",
        headers=resp_headers,
        background=BackgroundTask(_cleanup_zip, tmp_path),
    )


@app.post("/admin/media/delete")
def delete_media(payload: Any = Body(default=None), _=Depends(auth)):
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    names = payload.get("names", [])
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list):
        raise HTTPException(400, "names 必须是文件名数组")
    removed = 0
    errors = []
    with _STORAGE_CLEANUP_LOCK:
        for name in names:
            try:
                p = _safe_media_path(name)
            except HTTPException:
                errors.append(f"非法文件名: {str(name)[:120]}")
                continue
            try:
                st = os.lstat(p)
            except FileNotFoundError:
                st = None
            except OSError as e:
                errors.append(f"{name}: {type(e).__name__}")
                continue
            if st is not None:
                if stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                    errors.append(f"非法符号链接: {name}")
                    continue
                if stat.S_ISREG(st.st_mode):
                    try:
                        os.remove(p)
                        _clear_media_thumbnail(name)
                        store.remove_media_meta(name)
                        removed += 1
                    except OSError as e:
                        errors.append(f"{name}: {type(e).__name__}")
                    continue
            if hasattr(store, "get_media_meta") and store.get_media_meta(name):
                _clear_media_thumbnail(name)
                store.remove_media_meta(name)
                removed += 1
    return {"removed": removed, "errors": errors}


@app.delete("/admin/media/{name}")
def delete_single_media(name: str, _=Depends(auth)):
    p = _safe_media_path(name)
    with _STORAGE_CLEANUP_LOCK:
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            st = None
        except OSError as e:
            raise HTTPException(500, f"删除失败: {type(e).__name__}") from None
        if st is not None:
            if stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                raise HTTPException(400, "不支持删除符号链接")
            if stat.S_ISREG(st.st_mode):
                try:
                    os.remove(p)
                    _clear_media_thumbnail(name)
                    store.remove_media_meta(name)
                    return {"status": "ok", "deleted": name}
                except OSError as e:
                    raise HTTPException(500, f"删除失败: {type(e).__name__}") from None
        if hasattr(store, "get_media_meta") and store.get_media_meta(name):
            _clear_media_thumbnail(name)
            store.remove_media_meta(name)
            return {"status": "ok", "deleted": name, "storage": "s3"}
        raise HTTPException(404, "文件不存在")


# ------------------------- 前端页面 -------------------------
def _admin_html() -> str:
    p = os.path.join(BASE_DIR, "admin.html")
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ("<!doctype html><meta charset=utf-8><body style='background:#0b0f19;"
                "color:#e6e8ee;font-family:system-ui;padding:40px'>"
                "<h2>muse2api</h2><p>管理页面文件 admin.html 缺失。</p>"
                "<p>接口可用：<code>/v1/images/generations</code>、"
                "<code>/v1/videos</code></p></body>")


@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})


def _portal_html() -> str:
    return """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>muse2api · 子密钥自助查询门户</title>
<style>
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;background:#0b1020;color:#edf1f9;min-height:100vh;display:flex;align-items:flex-start;justify-content:center;padding:28px 16px}
.wrap{width:100%;max-width:860px;background:#11192b;border:1px solid #24314c;border-radius:14px;padding:24px;box-shadow:0 12px 32px rgba(0,0,0,.35)}
.hd{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;flex-wrap:wrap}
h1{margin:0 0 6px;font-size:20px}h2{margin:18px 0 8px;font-size:14px;color:#dbe7ff}p{margin:0 0 16px;color:#93a0b8;font-size:13px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
input,select{padding:9px 11px;border-radius:8px;border:1px solid #2c3a57;background:#080c15;color:#edf1f9;font-family:ui-monospace,monospace;font-size:13px}
input.grow{flex:1;min-width:200px}
button{padding:9px 15px;border-radius:8px;border:0;background:#2563eb;color:#fff;cursor:pointer;font-weight:600;font-size:13px}
button:disabled{opacity:.55;cursor:not-allowed}
button.ghost{background:#1f2a40;color:#dbe7ff;border:1px solid #2c3a57}
button.accent{background:#059669;color:#fff}
button.danger{background:rgba(248,113,113,.14);color:#fca5a5;border:1px solid rgba(248,113,113,.4)}
button.mini{padding:5px 10px;font-size:12px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:10px;margin:16px 0}
.kpi,.panel{background:#0b1222;border:1px solid #24314c;border-radius:10px;padding:12px}
.panel{margin-top:14px}
.kpi .k{font-size:12px;color:#93a0b8}.kpi .v{font-size:18px;font-weight:600;margin-top:4px;font-family:ui-monospace,monospace}
.bar{height:6px;background:#1f2a40;border-radius:99px;margin-top:8px;overflow:hidden}.bar i{display:block;height:100%;background:#4f8cff}
.badge{display:inline-block;padding:2px 8px;border-radius:999px;background:#1e293b;border:1px solid #334155;font-size:12px;margin:2px 4px 2px 0;color:#e2e8f0}
.badge.ok{background:rgba(52,211,153,.14);border-color:rgba(52,211,153,.4);color:#6ee7b7}
.badge.bad{background:rgba(248,113,113,.14);border-color:rgba(248,113,113,.4);color:#fca5a5}
.badge.info{background:rgba(79,140,255,.14);border-color:rgba(79,140,255,.4);color:#93c5fd}
table{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px}
th,td{padding:6px 8px;border-bottom:1px solid #1f2a40;text-align:left;vertical-align:middle}
th{color:#93a0b8;font-weight:500}
td.ellip{max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
pre{background:#080c15;border:1px solid #24314c;border-radius:8px;padding:12px;font-size:12px;overflow:auto;white-space:pre-wrap;color:#b8cdf8;margin:6px 0 0}
.err{color:#f87171;margin-top:10px;font-size:13px}.warn{color:#fbbf24;margin-top:8px;font-size:12px}
#portalToast{position:fixed;right:20px;bottom:20px;background:#1e293b;color:#edf1f9;border:1px solid #3b82f6;border-radius:8px;padding:8px 14px;font-size:13px;display:none;box-shadow:0 8px 24px rgba(0,0,0,.4)}
.chip{background:#1e293b;border:1px solid #334155;color:#dbe7ff;border-radius:999px;padding:3px 9px;font-size:12px;cursor:pointer;font-family:ui-monospace,monospace}
</style></head><body><div class="wrap">
<div class="hd">
  <div>
    <h1 id="tTitle">muse2api 子密钥自助门户</h1>
    <p id="tSub">输入你的子 API Key 查看实时配额、7 日用量趋势、费用预检、批量任务进度与模型配置。</p>
  </div>
  <button type="button" class="ghost mini" id="portalLang">EN / 中文</button>
</div>
<div class="row">
  <input id="k" class="grow" type="password" placeholder="粘贴 m2a_... API Key">
  <button type="button" id="qBtn">查询</button>
</div>
<div id="err" class="err"></div>
<div id="warn" class="warn"></div>
<div id="out" style="display:none">
  <div class="grid" id="kpis"></div>
  <div style="font-size:13px;color:#93a0b8;margin-bottom:8px"><span id="tModels">允许模型与积分单价：</span><div id="models" style="margin-top:4px"></div></div>
  <div class="row" style="margin:12px 0">
    <button type="button" class="accent" id="openCanvasBtn">🎨 一键以此密钥打开无限画布</button>
    <button type="button" class="ghost" id="copyCfgBtn">复制无限画布 JSON</button>
    <button type="button" class="ghost" id="copyCurlBtn">复制 curl 测试命令</button>
  </div>

  <div class="panel">
    <h2 id="tHist" style="margin-top:0">近 7 日调用趋势</h2>
    <div id="histChart" style="min-height:92px"></div>
    <h2 id="tRecent">最近任务</h2>
    <div style="overflow-x:auto"><table><thead><tr><th id="thId">任务 ID</th><th id="thKind">类型</th><th id="thStatus">状态</th><th id="thPrompt">提示词</th></tr></thead><tbody id="recentTasks"></tbody></table></div>
  </div>

  <div class="panel">
    <h2 id="tEst" style="margin-top:0">实时费用与容量预检</h2>
    <div class="row">
      <select id="estModel"></select>
      <input id="estN" type="number" min="1" max="4" value="1" style="width:76px" title="n">
      <input id="estDur" type="number" min="4" max="30" value="5" style="width:84px" title="duration">
      <button type="button" class="ghost" id="estBtn">预检</button>
    </div>
    <div id="estOut" style="margin-top:8px;font-size:12.5px;color:#b8cdf8"></div>
  </div>

  <div class="panel">
    <h2 id="tBatch" style="margin-top:0">批量任务进度追踪</h2>
    <div class="row">
      <input id="batchIdInput" class="grow" type="text" placeholder="输入 batch_id">
      <button type="button" class="ghost" id="batchCheckBtn">查询批次</button>
      <button type="button" class="danger mini" id="batchCancelBtn">取消未完成</button>
    </div>
    <div id="recentBatches" class="row" style="margin-top:8px;gap:6px"></div>
    <div id="batchOut" style="margin-top:8px;font-size:12.5px;color:#b8cdf8"></div>
  </div>

  <h2 id="tCfg">无限画布渠道配置</h2>
  <pre id="cfg"></pre>
  <h2 id="tCurl">curl 快速验证</h2>
  <pre id="curlCmd"></pre>
</div></div>
<div id="portalToast"></div>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const LANG_KEY='muse2api_portal_lang';
const I18N={
  zh:{
    title:'muse2api 子密钥自助门户',
    sub:'输入你的子 API Key 查看实时配额、7 日用量趋势、费用预检、批量任务进度与模型配置。',
    ph:'粘贴 m2a_... API Key',query:'查询',models:'允许模型与积分单价：',
    openCanvas:'🎨 一键以此密钥打开无限画布',copyCfg:'复制无限画布 JSON',copyCurl:'复制 curl 测试命令',
    hist:'近 7 日调用趋势',recent:'最近任务',thId:'任务 ID',thKind:'类型',thStatus:'状态',thPrompt:'提示词',
    est:'实时费用与容量预检',estBtn:'预检',batch:'批量任务进度追踪',batchPh:'输入 batch_id',
    batchCheck:'查询批次',batchCancel:'取消未完成',cfg:'无限画布渠道配置',curl:'curl 快速验证',
    today:'今日调用',month:'本月调用',total:'总调用',credits:'积分用量',conc:'并发中 / 上限',exp:'有效期',perm:'永久',
    pts:'积分',noKey:'请输入 API Key',failed:'查询失败：',modelsWarn:'模型列表获取失败：',
    copied:'已复制到剪贴板',copyFail:'复制失败，请手动选中复制',noHist:'暂无调用记录',noTasks:'暂无任务记录',
    noBatches:'暂无近期批量任务',needBatch:'请输入 batch_id',batchConfirm:'确定取消该批次中所有排队/处理中的任务？',
    estOk:'可执行',estNo:'不可执行',avail:'可用账号',timeout:'预计超时',cost:'消耗积分',
    done:'已完成',cancelled:'已取消',recentBatches:'最近批次：',
  },
  en:{
    title:'muse2api Sub-key Portal',
    sub:'Enter your sub-key to inspect quotas, 7-day trends, cost estimates, batch progress, and client setup.',
    ph:'Paste m2a_... API Key',query:'Inspect',models:'Allowed models & credit cost: ',
    openCanvas:'🎨 Open Infinite Canvas with this Key',copyCfg:'Copy Canvas JSON',copyCurl:'Copy curl Command',
    hist:'7-Day Usage Trend',recent:'Recent Tasks',thId:'Task ID',thKind:'Kind',thStatus:'Status',thPrompt:'Prompt',
    est:'Cost & Capacity Estimator',estBtn:'Estimate',batch:'Batch Progress Tracker',batchPh:'Enter batch_id',
    batchCheck:'Check Batch',batchCancel:'Cancel Active',cfg:'Infinite Canvas Channel Config',curl:'Quick curl Check',
    today:'Today Calls',month:'Month Calls',total:'Total Calls',credits:'Credits Used',conc:'In-flight / Limit',exp:'Expires',perm:'Never',
    pts:' cr',noKey:'Please enter an API Key',failed:'Request failed: ',modelsWarn:'Failed to load models: ',
    copied:'Copied to clipboard',copyFail:'Copy failed; please copy manually',noHist:'No usage history yet',noTasks:'No tasks yet',
    noBatches:'No recent batches',needBatch:'Please enter a batch_id',batchConfirm:'Cancel all queued/processing tasks in this batch?',
    estOk:'Allowed',estNo:'Blocked',avail:'Available accounts',timeout:'Est. timeout',cost:'Credits',
    done:'Done',cancelled:'Cancelled',recentBatches:'Recent batches: ',
  }
};
let _lang='zh';
try{const s=localStorage.getItem(LANG_KEY);if(s==='en'||s==='zh')_lang=s;}catch(_){}
let _lastKey='',_lastBridge=null,_lastData=null,_toastTimer=null,_qSeq=0;
function tr(k){return (I18N[_lang]&&I18N[_lang][k])||I18N.zh[k]||k;}
function applyLang(){
  document.documentElement.lang=_lang==='en'?'en':'zh-CN';
  document.title=tr('title');
  $('tTitle').textContent=tr('title');$('tSub').textContent=tr('sub');
  $('k').placeholder=tr('ph');$('qBtn').textContent=tr('query');
  $('tModels').textContent=tr('models');$('openCanvasBtn').textContent=tr('openCanvas');
  $('copyCfgBtn').textContent=tr('copyCfg');$('copyCurlBtn').textContent=tr('copyCurl');
  $('tHist').textContent=tr('hist');$('tRecent').textContent=tr('recent');
  $('thId').textContent=tr('thId');$('thKind').textContent=tr('thKind');
  $('thStatus').textContent=tr('thStatus');$('thPrompt').textContent=tr('thPrompt');
  $('tEst').textContent=tr('est');$('estBtn').textContent=tr('estBtn');
  $('tBatch').textContent=tr('batch');$('batchIdInput').placeholder=tr('batchPh');
  $('batchCheckBtn').textContent=tr('batchCheck');$('batchCancelBtn').textContent=tr('batchCancel');
  $('tCfg').textContent=tr('cfg');$('tCurl').textContent=tr('curl');
  if(_lastData)renderAll(_lastData.u,_lastData.items,_lastData.hist,_lastData.batches);
}
function showToast(msg){
  const el=$('portalToast');el.textContent=msg;el.style.display='block';
  clearTimeout(_toastTimer);_toastTimer=setTimeout(()=>{el.style.display='none';},2200);
}
async function copyStr(text){
  const s=String(text||'');
  if(navigator.clipboard&&window.isSecureContext){
    try{await navigator.clipboard.writeText(s);showToast(tr('copied'));return;}catch(_){}
  }
  try{
    const ta=document.createElement('textarea');ta.value=s;ta.setAttribute('readonly','');
    ta.style.position='fixed';ta.style.opacity='0';document.body.appendChild(ta);
    ta.select();const ok=document.execCommand('copy');ta.remove();
    showToast(ok?tr('copied'):tr('copyFail'));
  }catch(_){showToast(tr('copyFail'));}
}
function scriptFor(id){
  if(id==='muse-video-2.0')return 'openai-multimodal-video';
  if(id.includes('video'))return 'openai-video';
  if(id.includes('image'))return 'openai-image';
  return 'openai-text';
}
function renderHistChart(days){
  const box=$('histChart');
  if(!Array.isArray(days)||!days.length){box.innerHTML=`<span style="color:#93a0b8;font-size:12px">${esc(tr('noHist'))}</span>`;return;}
  const vals=days.map(d=>Math.max(Number(d.api_calls||0),Number(d.total||0)));
  const maxV=Math.max(1,...vals);
  const w=720,h=104,pad=22,bw=Math.floor((w-pad*2)/days.length)-8;
  const bars=days.map((d,i)=>{
    const v=vals[i];const bh=Math.max(2,Math.round((v/maxV)*58));
    const x=pad+i*(bw+8);const y=72-bh;const lbl=String(d.date||'').slice(5);
    return `<rect x="${x}" y="${y}" width="${bw}" height="${bh}" rx="4" fill="#4f8cff" opacity="${v>0?0.9:0.25}"><title>${esc(d.date)}: ${esc(v)}</title></rect>`+
      `<text x="${x+bw/2}" y="${y-4}" fill="#dbe7ff" font-size="10" text-anchor="middle">${esc(v)}</text>`+
      `<text x="${x+bw/2}" y="90" fill="#93a0b8" font-size="10" text-anchor="middle">${esc(lbl)}</text>`;
  }).join('');
  box.innerHTML=`<svg viewBox="0 0 ${w} ${h}" style="width:100%;height:104px;display:block">${bars}</svg>`;
}
function renderAll(u,items,hist,batches){
  const mk=(t,used,lim)=>{const pct=lim>0?Math.min(100,Math.round(used/lim*100)):0;return `<div class="kpi"><div class="k">${esc(t)}</div><div class="v">${esc(used)} / ${lim>0?esc(lim):'∞'}</div>${lim>0?`<div class="bar"><i style="width:${pct}%"></i></div>`:''}</div>`;};
  $('kpis').innerHTML=mk(tr('today'),u.used.daily,u.limits.daily)+mk(tr('month'),u.used.monthly,u.limits.monthly)+mk(tr('total'),u.used.total,u.limits.total)+mk(tr('credits'),u.used.credits||0,u.limits.credits||0)+
    `<div class="kpi"><div class="k">${esc(tr('conc'))}</div><div class="v">${esc(u.used.in_flight)} / ${esc(u.limits.max_concurrency||'∞')}</div></div>`+
    `<div class="kpi"><div class="k">${esc(tr('exp'))}</div><div class="v" style="font-size:13px">${u.expires_at?esc(new Date(u.expires_at*1000).toLocaleDateString()):esc(tr('perm'))}</div></div>`;
  $('models').innerHTML=items.length?items.map(x=>`<span class="badge">${esc(x.id)} · ${esc(x.credit_cost??1)}${esc(tr('pts'))}</span>`).join(''):'—';
  const estSel=$('estModel');const prevEst=estSel.value;
  estSel.innerHTML=items.map(x=>`<option value="${esc(x.id)}">${esc(x.id)}</option>`).join('')||'<option value="muse-spark">muse-spark</option>';
  if(prevEst&&items.some(x=>x.id===prevEst))estSel.value=prevEst;
  renderHistChart(hist&&hist.days);
  const rt=Array.isArray(hist&&hist.recent_tasks)?hist.recent_tasks:[];
  $('recentTasks').innerHTML=rt.length?rt.map(t=>{
    const cls=t.status==='completed'?'ok':(t.status==='failed'?'bad':'info');
    return `<tr><td style="font-family:ui-monospace,monospace">${esc(t.id)}</td><td>${esc(t.kind||'—')}</td><td><span class="badge ${cls}">${esc(t.status||'—')}</span></td><td class="ellip" title="${esc(t.prompt||'')}">${esc(t.prompt||'—')}</td></tr>`;
  }).join(''):`<tr><td colspan="4" style="color:#93a0b8">${esc(tr('noTasks'))}</td></tr>`;
  const rb=$('recentBatches');
  const bList=Array.isArray(batches)?batches:[];
  rb.innerHTML=bList.length?`<span style="font-size:12px;color:#93a0b8">${esc(tr('recentBatches'))}</span>`+bList.map(b=>`<button type="button" class="chip" data-batch-id="${esc(b.batch_id)}">${esc(b.batch_id)} (${esc(b.progress_pct||0)}%)</button>`).join(''):`<span style="font-size:12px;color:#93a0b8">${esc(tr('noBatches'))}</span>`;
}
async function q(){
  const seq=++_qSeq;
  $('err').textContent='';$('warn').textContent='';$('out').style.display='none';
  $('estOut').innerHTML='';$('batchOut').innerHTML='';
  _lastKey='';_lastBridge=null;_lastData=null;
  const key=$('k').value.trim();if(!key){$('err').textContent=tr('noKey');return;}
  const btn=$('qBtn');btn.disabled=true;
  try{
    const h={Authorization:'Bearer '+key};
    const [uRes,mRes,hRes,bRes]=await Promise.all([
      fetch('/v1/usage',{headers:h}),
      fetch('/v1/models',{headers:h}),
      fetch('/v1/usage/history?days=7',{headers:h}).catch(()=>null),
      fetch('/v1/batch/tasks?limit=5',{headers:h}).catch(()=>null),
    ]);
    if(seq!==_qSeq)return;
    if(!uRes.ok){const d=await uRes.json().catch(()=>({}));throw new Error(d.error?.message||d.detail||('HTTP '+uRes.status));}
    const u=await uRes.json();
    if(seq!==_qSeq)return;
    let items=[];
    if(!mRes.ok){$('warn').textContent=tr('modelsWarn')+'HTTP '+mRes.status;}
    else{const m=await mRes.json().catch(()=>({}));items=Array.isArray(m.data)?m.data:[];}
    const hist=(hRes&&hRes.ok)?await hRes.json().catch(()=>null):null;
    const bJson=(bRes&&bRes.ok)?await bRes.json().catch(()=>null):null;
    if(seq!==_qSeq)return;
    const batches=bJson&&Array.isArray(bJson.data)?bJson.data:[];
    const base=location.origin+'/v1';
    const mapped=items.map(x=>({name:x.id,capability:x.type==='video'||x.id.includes('video')?'video':x.type==='image'||x.id.includes('image')?'image':'text',scriptId:x.recommended_script||scriptFor(x.id)}));
    _lastKey=key;
    _lastBridge={baseUrl:base,apiKey:key,keyName:u.name||'muse2api',models:items.map(x=>x.id),mappedModels:mapped,updatedAt:Date.now()};
    _lastData={u,items,hist,batches};
    renderAll(u,items,hist,batches);
    $('cfg').textContent=JSON.stringify({id:'muse2api',name:'muse2api',baseUrl:base,groups:[{id:'muse2api-default',name:u.name||'muse2api',apiKey:key,hasApiKey:true,models:mapped}]},null,2);
    $('curlCmd').textContent=`curl -sS "${base}/models" -H "Authorization: Bearer ${key}"`;
    $('out').style.display='block';
  }catch(e){if(seq===_qSeq)$('err').textContent=tr('failed')+e.message;}
  finally{if(seq===_qSeq)btn.disabled=false;}
}
async function runEstimate(){
  const reqKey=_lastKey,seq=_qSeq;
  if(!reqKey)return;
  const btn=$('estBtn'),out=$('estOut'),model=$('estModel').value||'muse-spark';
  const n=Math.max(1,Math.min(4,parseInt($('estN').value||'1',10)||1));
  const duration=parseInt($('estDur').value||'5',10)||5;
  btn.disabled=true;
  try{
    const r=await fetch('/v1/estimate',{method:'POST',headers:{Authorization:'Bearer '+reqKey,'Content-Type':'application/json'},body:JSON.stringify({model,n,duration})});
    const d=await r.json().catch(()=>({}));
    if(reqKey!==_lastKey||seq!==_qSeq)return;
    if(!r.ok)throw new Error(d.error?.message||d.detail||('HTTP '+r.status));
    const cls=d.can_afford?'ok':'bad';
    out.innerHTML=`<span class="badge ${cls}">${esc(d.can_afford?tr('estOk'):tr('estNo'))}</span> `+
      `${esc(tr('cost'))}: <b>${esc(d.total_credits)}</b> · ${esc(tr('avail'))}: <b>${esc(d.available_accounts)}</b> · ${esc(tr('timeout'))}: <b>${esc(d.estimated_timeout_sec)}s</b>`+
      (d.reason?` <span style="color:#f87171">(${esc(d.reason)})</span>`:'');
  }catch(e){if(reqKey===_lastKey&&seq===_qSeq)out.innerHTML=`<span style="color:#f87171">${esc(e.message)}</span>`;}
  finally{btn.disabled=false;}
}
async function checkBatch(bidOverride){
  const reqKey=_lastKey,seq=_qSeq;
  if(!reqKey)return;
  const bid=(bidOverride!==undefined?bidOverride:$('batchIdInput').value).trim();
  const btn=$('batchCheckBtn'),out=$('batchOut');
  if(!bid){out.innerHTML=`<span style="color:#fbbf24">${esc(tr('needBatch'))}</span>`;return;}
  $('batchIdInput').value=bid;
  btn.disabled=true;
  try{
    const r=await fetch('/v1/batch/tasks/'+encodeURIComponent(bid),{headers:{Authorization:'Bearer '+reqKey}});
    const d=await r.json().catch(()=>({}));
    if(reqKey!==_lastKey||seq!==_qSeq)return;
    if(!r.ok)throw new Error(d.error?.message||d.detail||('HTTP '+r.status));
    out.innerHTML=`<span class="badge info">${esc(d.batch_id)}</span> ${esc(tr('done'))} <b>${esc(d.done)}/${esc(d.total)}</b> (${esc(d.progress_pct)}%) · ` +
      `queued:${esc(d.queued)} processing:${esc(d.processing)} completed:${esc(d.completed)} failed:${esc(d.failed)} cancelled:${esc(d.cancelled)}`+
      `<div class="bar"><i style="width:${Math.min(100,Number(d.progress_pct||0))}%"></i></div>`;
  }catch(e){if(reqKey===_lastKey&&seq===_qSeq)out.innerHTML=`<span style="color:#f87171">${esc(e.message)}</span>`;}
  finally{btn.disabled=false;}
}
async function cancelBatch(){
  const reqKey=_lastKey,seq=_qSeq;
  if(!reqKey)return;
  const bid=$('batchIdInput').value.trim();
  const btn=$('batchCancelBtn'),out=$('batchOut');
  if(!bid){out.innerHTML=`<span style="color:#fbbf24">${esc(tr('needBatch'))}</span>`;return;}
  if(!confirm(tr('batchConfirm')))return;
  btn.disabled=true;
  try{
    const r=await fetch('/v1/batch/tasks/'+encodeURIComponent(bid)+'/cancel',{method:'POST',headers:{Authorization:'Bearer '+reqKey}});
    const d=await r.json().catch(()=>({}));
    if(reqKey!==_lastKey||seq!==_qSeq)return;
    if(!r.ok)throw new Error(d.error?.message||d.detail||('HTTP '+r.status));
    showToast(`${tr('cancelled')}: ${d.cancelled||0}`);
    checkBatch(bid);
  }catch(e){if(reqKey===_lastKey&&seq===_qSeq)out.innerHTML=`<span style="color:#f87171">${esc(e.message)}</span>`;}
  finally{btn.disabled=false;}
}
function openCanvasWithKey(){
  if(!_lastBridge)return;
  var b=_lastBridge;
  try{localStorage.setItem('muse2api_canvas_bridge',JSON.stringify(b));localStorage.removeItem('muse2api_canvas_synced_fp');}catch(_){}
  if(!window.indexedDB){location.href='/canvas';return;}
  var STORES=['app_state','projects_v1','works','device_preferences','image_files','image_previews','media_files','image_generation_logs','video_generation_logs','audio_generation_logs','create_agent_records','agent_chat','prompt_cache','workspace_config','channels','plugin_video_tasks','local-forage-detect-blob-support'];
  var _went=false;
  var go=function(){if(_went)return;_went=true;clearTimeout(_timer);location.href='/canvas';};
  var _timer=setTimeout(go,4000);
  var ensure=function(db){for(var i=0;i<STORES.length;i++){if(!db.objectStoreNames.contains(STORES[i]))db.createObjectStore(STORES[i]);}};
  var write=function(db){
    if(!db.objectStoreNames.contains('channels')){db.close();go();return;}
    try{
      var tx=db.transaction(['channels'],'readwrite'),st=tx.objectStore('channels'),g=st.get('channels');
      g.onsuccess=function(){
        var list=Array.isArray(g.result)?g.result.slice():[];
        var modelsArr=(Array.isArray(b.mappedModels)&&b.mappedModels.length)?b.mappedModels:(b.models||[]).map(function(id){return{name:id,capability:id.includes('video')?'video':id.includes('image')?'image':'text',scriptId:scriptFor(id)};});
        var ch={id:'muse2api',name:'muse2api',baseUrl:b.baseUrl,groups:[{id:'muse2api-default',name:b.keyName||'muse2api',apiKey:b.apiKey,hasApiKey:true,models:modelsArr}]};
        var idx=list.findIndex(function(x){return x&&x.id==='muse2api';});
        if(idx>=0)list[idx]=ch;else list.unshift(ch);
        st.put(list,'channels');
      };
      tx.oncomplete=function(){db.close();go();};
      tx.onerror=function(){db.close();go();};
      tx.onabort=function(){db.close();go();};
    }catch(_){db.close();go();}
  };
  var req=indexedDB.open('infinite-canvas-v1');
  req.onblocked=go;
  req.onupgradeneeded=function(){ensure(req.result);};
  req.onsuccess=function(){
    var db=req.result;
    if(!db.objectStoreNames.contains('channels')){
      var nv=db.version+1;db.close();
      var r2=indexedDB.open('infinite-canvas-v1',nv);
      r2.onblocked=go;
      r2.onupgradeneeded=function(){ensure(r2.result);};
      r2.onsuccess=function(){write(r2.result);};r2.onerror=go;
      return;
    }
    write(db);
  };
  req.onerror=go;
}
$('portalLang').addEventListener('click',()=>{_lang=_lang==='zh'?'en':'zh';try{localStorage.setItem(LANG_KEY,_lang);}catch(_){}applyLang();});
$('qBtn').addEventListener('click',q);
$('openCanvasBtn').addEventListener('click',openCanvasWithKey);
$('copyCfgBtn').addEventListener('click',()=>copyStr($('cfg').textContent));
$('copyCurlBtn').addEventListener('click',()=>copyStr($('curlCmd').textContent));
$('estBtn').addEventListener('click',runEstimate);
$('batchCheckBtn').addEventListener('click',()=>checkBatch());
$('batchCancelBtn').addEventListener('click',cancelBatch);
$('recentBatches').addEventListener('click',e=>{const btn=e.target.closest('[data-batch-id]');if(btn)checkBatch(btn.dataset.batchId||'');});
$('k').addEventListener('keydown',e=>{if(e.key==='Enter'&&!$('qBtn').disabled)q();});
$('batchIdInput').addEventListener('keydown',e=>{if(e.key==='Enter')checkBatch();});
applyLang();
</script></body></html>"""


def _verify_login_import_cookies(cookies: dict, expires: dict, proxy: dict | None) -> dict:
    return MuseEngine.renew_session_http(
        cookies, expires, proxy=proxy, wake_vm=False, allow_one_tap=False,
    )


def _finalize_login_import_account(sess, cookies: dict, expires: dict,
                                   verified_ok: bool | None, note: str) -> dict:
    eff_label = sess.label or ("muse-" + time.strftime("%m%d-%H%M"))
    one_tap_ready = bool(cookies.get("__Host-hatch_one_tap"))
    uid = str(getattr(sess, "muse_uid", "") or "").strip()[:64]
    sess_val = str(cookies.get("hatch_sess") or "").strip()
    deduplicated = False
    if sess.account_id:
        with ACCOUNT_POOL.cond:
            if sess.account_id in ACCOUNT_POOL.busy_accounts:
                raise RuntimeError("目标账号正在执行任务，无法写入新 Cookie")
            existing = store.get_account(sess.account_id)
            if not existing:
                raise RuntimeError("目标账号不存在")
            if hasattr(store, "find_matching_account") and (uid or sess_val):
                conflict = store.find_matching_account(
                    muse_uid=uid, hatch_sess=sess_val, exclude_id=sess.account_id,
                )
                if conflict:
                    c_name = conflict.get("label") or conflict.get("id")
                    raise ValueError(
                        f"登录的账户与账号池中已有账号「{c_name}」重复，为防串号已取消覆盖，请重新登录目标账号"
                    )
            acc = store.update_account(
                sess.account_id,
                cookies=cookies,
                cookies_exp=expires,
                ok=verified_ok,
                note=note,
                expiry_anchor=int(time.time()),
                **({"muse_uid": uid} if uid else {}),
            )
            if acc is None:
                raise RuntimeError("目标账号不存在")
            _PROXY_TEST_RECEIPTS.pop(sess.account_id, None)
            if hasattr(engine, "_last_http_renew"):
                engine._last_http_renew.pop(sess.account_id, None)
            store.clear_circuit_breaker(sess.account_id)
        acc_id = sess.account_id
        eff_label = str(acc.get("label") or eff_label)
        mode = "updated"
    else:
        matched = (
            store.find_matching_account(muse_uid=uid, hatch_sess=sess_val)
            if hasattr(store, "find_matching_account") and (uid or sess_val)
            else None
        )
        if matched:
            mid = str(matched["id"])
            with ACCOUNT_POOL.cond:
                if mid in ACCOUNT_POOL.busy_accounts:
                    m_name = matched.get("label") or mid
                    raise ValueError(
                        f"检测到与已有账号「{m_name}」为同一账户，且该账号正在执行任务，请稍后重试"
                    )
                acc = store.update_account(
                    mid,
                    cookies=cookies,
                    cookies_exp=expires,
                    ok=verified_ok,
                    note=f"{note}（自动去重原位更新）",
                    expiry_anchor=int(time.time()),
                    **({"muse_uid": uid} if uid else {}),
                )
                if acc is None:
                    raise RuntimeError("目标账号不存在")
                _PROXY_TEST_RECEIPTS.pop(mid, None)
                if hasattr(engine, "_last_http_renew"):
                    engine._last_http_renew.pop(mid, None)
                store.clear_circuit_breaker(mid)
            acc_id = mid
            eff_label = str(acc.get("label") or matched.get("label") or eff_label)
            mode = "updated"
            deduplicated = True
        else:
            acc = store.add_account(
                cookies,
                label=eff_label,
                cookies_exp=expires,
                proxy=sess.proxy,
                groups=sess.groups,
                muse_uid=uid or None,
            )
            acc_id = acc["id"]
            if verified_ok is True:
                store.mark(acc_id, True, note)
            else:
                store.update_account(acc_id, ok=verified_ok, note=note)
            acc = store.get_account(acc_id) or acc
            mode = "created"
    _record_audit(
        "login_session_imported",
        f"mode={mode}, dedup={deduplicated}, cookies={len(cookies)}, verified={verified_ok}",
        target=acc_id,
    )
    _publish_admin_event("account_updated", {"action": "web_login_import", "account_id": acc_id})
    return {
        "id": acc_id,
        "label": eff_label,
        "mode": mode,
        "deduplicated": deduplicated,
        "cookie_count": len(cookies),
        "expires_at": acc.get("expires_at"),
        "one_tap_ready": one_tap_ready,
        "verified_ok": verified_ok,
        "note": note,
    }


LOGIN_IMPORT_MANAGER = LoginImportManager(
    engine,
    max_sessions=CFG.login_import_max_sessions,
    default_ttl_sec=CFG.login_import_ttl,
    verify_fn=_verify_login_import_cookies,
    import_fn=_finalize_login_import_account,
)


def _login_import_html(token: str, info: dict) -> str:
    tok_json = json.dumps(token).replace("<", "\\u003c")
    info_json = json.dumps(info, ensure_ascii=False).replace("<", "\\u003c")
    return """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>muse2api · 网页登录导入</title>
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;background:#080c15;color:#edf1f9;font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",system-ui,sans-serif;display:flex;flex-direction:column}
.bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:10px 14px;background:#0d1322;border-bottom:1px solid #1f2a40}
.brand{font-weight:700;font-size:14px;display:flex;align-items:center;gap:7px;margin-right:4px}
.dot{width:8px;height:8px;border-radius:50%;background:#4f8cff}
.badge{display:inline-flex;align-items:center;gap:5px;padding:3px 9px;border-radius:999px;font-size:12px;border:1px solid #2c3a57;background:#11192b;color:#93a0b8;white-space:nowrap}
.badge.ok{color:#34d399;border-color:rgba(52,211,153,.4);background:rgba(52,211,153,.1)}
.badge.warn{color:#fbbf24;border-color:rgba(251,191,36,.4);background:rgba(251,191,36,.1)}
.badge.bad{color:#f87171;border-color:rgba(248,113,113,.4);background:rgba(248,113,113,.1)}
.url{flex:1;min-width:140px;font:12px ui-monospace,monospace;color:#93a0b8;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
button,a.btn{background:#162036;border:1px solid #2c3a57;color:#edf1f9;border-radius:8px;padding:6px 11px;font-size:12.5px;cursor:pointer;text-decoration:none;white-space:nowrap}
button:hover,a.btn:hover{border-color:#4f8cff;background:#1b2844}
button.primary{background:#2563eb;border-color:#3b82f6;color:#fff}
button.danger{border-color:rgba(248,113,113,.45);color:#fca5a5}
button:disabled{opacity:.45;cursor:not-allowed}
.stage{flex:1;position:relative;display:flex;align-items:center;justify-content:center;padding:12px;overflow:auto;background:#050810}
#screen{display:block;max-width:100%;max-height:calc(100vh - 138px);width:auto;height:auto;border:1px solid #1f2a40;border-radius:10px;background:#0b1120;outline:none;cursor:pointer;touch-action:none}
#screen:focus{border-color:#4f8cff;box-shadow:0 0 0 3px rgba(79,140,255,.22)}
.overlay{position:absolute;inset:12px;display:none;align-items:center;justify-content:center;background:rgba(5,8,16,.84);backdrop-filter:blur(6px);border-radius:10px;padding:20px}
.overlay.show{display:flex}
.card{max-width:460px;width:100%;background:#11192b;border:1px solid #2c3a57;border-radius:14px;padding:22px;box-shadow:0 20px 50px rgba(0,0,0,.55)}
.card h2{margin:0 0 8px;font-size:18px}
.card p{margin:6px 0;color:#cbd5e1;font-size:13px}
.kv{display:grid;grid-template-columns:110px 1fr;gap:6px 10px;margin:12px 0;font-size:13px;background:#0d1322;border:1px solid #1f2a40;border-radius:9px;padding:10px 12px}
.kv span{color:#93a0b8}
.foot{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:10px 14px;background:#0d1322;border-top:1px solid #1f2a40}
.foot input{flex:1;min-width:180px;background:#080c15;border:1px solid #2c3a57;border-radius:8px;padding:8px 11px;color:#edf1f9;font-size:13px;outline:none}
.foot input:focus{border-color:#4f8cff}
.tip{font-size:12px;color:#93a0b8;width:100%}
</style></head>
<body>
<div class="bar">
  <div class="brand"><span class="dot"></span><span id="tTitle">muse2api 网页登录导入</span></div>
  <span class="badge" id="statusBadge">连接中…</span>
  <span class="badge" id="ttlBadge">--:--</span>
  <span class="badge" id="metaBadge" style="display:none"></span>
  <div class="url" id="urlText"></div>
  <button type="button" id="btnRefresh">刷新画面</button>
  <button type="button" id="btnReload">重载网页</button>
  <button type="button" id="btnHome">返回 muse.ai</button>
  <button type="button" class="primary" id="btnCheck">立即检测导入</button>
  <button type="button" class="danger" id="btnCancel">取消并关闭</button>
</div>
<div class="stage">
  <canvas id="screen" width="1280" height="800" tabindex="0"></canvas>
  <div class="overlay" id="overlay"><div class="card" id="overlayCard"></div></div>
</div>
<div class="foot">
  <input id="quickText" type="text" autocomplete="off" placeholder="在此输入或粘贴邮箱、验证码或中文，点击发送文字…">
  <button type="button" class="primary" id="btnSendText">发送文字</button>
  <button type="button" id="btnSendEnter">发送回车</button>
  <div class="tip" id="tTip">点击画面可交互操作（推荐使用邮箱验证码登录）。登录完成后会自动抓取 httpOnly Cookie 并导入账号池，无需安装插件。</div>
</div>
<script>
const TOKEN=__TOKEN__;
let INFO=__INFO__;
const W=1280,H=800;
const $=id=>document.getElementById(id);
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let LANG='zh';
try{if(localStorage.getItem('muse2api_lang')==='en')LANG='en';}catch(_){}
const TR={
  zh:{title:'muse2api 网页登录导入',refresh:'刷新画面',reload:'重载网页',home:'返回 muse.ai',check:'立即检测导入',cancel:'取消并关闭',
      ph:'在此输入或粘贴邮箱、验证码或中文，点击发送文字…',send:'发送文字',enter:'发送回车',
      tip:'点击画面可交互操作（推荐使用邮箱验证码登录）。登录完成后会自动抓取 httpOnly Cookie 并导入账号池，无需安装插件。',
      connecting:'连接中…',starting:'正在启动…',ready:'等待登录',importing:'正在验证导入…',imported:'✓ 导入成功',
      cancelled:'已取消',expired:'已超时',error:'发生错误',back:'返回管理台',okTitle:'账号已自动导入成功！',
      label:'账号标签',id:'账号 ID',cookies:'Cookie 条数',onetap:'免密续签',readyTxt:'已就绪',noneTxt:'未获取',
      note:'验证状态',dedupNote:'已识别为同一账户，已自动原位更新原账号（未重复导入）',confirmCancel:'确定取消本次登录导入并销毁临时浏览器会话？',connErr:'连接断开，正在重连…',superseded:'已在其他标签页打开此登录会话',closeTab:'可以关闭此页面。'},
  en:{title:'muse2api Web Login Import',refresh:'Refresh Frame',reload:'Reload Page',home:'Back to muse.ai',check:'Check & Import Now',cancel:'Cancel & Close',
      ph:'Type or paste email, OTP code, or text here, then click Send…',send:'Send Text',enter:'Send Enter',
      tip:'Click the canvas to interact (email OTP login is recommended). Once signed in, httpOnly cookies are captured and imported automatically.',
      connecting:'Connecting…',starting:'Starting…',ready:'Waiting for login',importing:'Verifying & importing…',imported:'✓ Imported',
      cancelled:'Cancelled',expired:'Expired',error:'Error',back:'Back to Admin',okTitle:'Account imported automatically!',
      label:'Label',id:'Account ID',cookies:'Cookies',onetap:'One-Tap',readyTxt:'Ready',noneTxt:'Not set',
      note:'Status',dedupNote:'Matched an existing account; updated it in place without creating a duplicate.',confirmCancel:'Cancel this login import session and close the temporary browser context?',connErr:'Disconnected, reconnecting…',superseded:'Session opened in another tab',closeTab:'You may close this tab.'}
};
const t=k=>(TR[LANG]&&TR[LANG][k])||TR.zh[k]||k;
document.documentElement.lang=LANG==='en'?'en':'zh-CN';
document.title='muse2api · '+t('title');
$('tTitle').textContent=t('title');
$('btnRefresh').textContent=t('refresh');
$('btnReload').textContent=t('reload');
$('btnHome').textContent=t('home');
$('btnCheck').textContent=t('check');
$('btnCancel').textContent=t('cancel');
$('quickText').placeholder=t('ph');
$('btnSendText').textContent=t('send');
$('btnSendEnter').textContent=t('enter');
$('tTip').textContent=t('tip');

const canvas=$('screen'),ctx=canvas.getContext('2d');
let ws=null,terminal=false,retries=0,ttlLeft=Number(INFO.ttl_left||0),lastMove=0,drawSeq=0;

function fmtTtl(s){s=Math.max(0,Math.floor(s||0));return String(Math.floor(s/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0');}
setInterval(()=>{if(!terminal&&ttlLeft>0){ttlLeft--;$('ttlBadge').textContent=fmtTtl(ttlLeft);}},1000);

function applyStatus(s){
  if(!s)return;
  INFO=s;
  ttlLeft=Number(s.ttl_left||0);
  $('ttlBadge').textContent=fmtTtl(ttlLeft);
  if(s.current_url)$('urlText').textContent=s.current_url;
  const parts=[];if(s.label)parts.push(s.label);if(s.proxy_label)parts.push('Proxy: '+s.proxy_label);
  if(parts.length){$('metaBadge').textContent=parts.join(' · ');$('metaBadge').style.display='';}
  const b=$('statusBadge');
  b.textContent=t(s.status)||s.status;
  b.className='badge '+(s.status==='imported'?'ok':(s.status==='ready'||s.status==='importing'?'warn':(s.status==='starting'?'':'bad')));
  if(['imported','cancelled','expired','error'].includes(s.status)){
    terminal=true;
    for(const id of ['btnRefresh','btnReload','btnHome','btnCheck','btnCancel','btnSendText','btnSendEnter','quickText'])$(id).disabled=true;
    const card=$('overlayCard');
    if(s.status==='imported'&&s.result){
      const r=s.result;
      card.innerHTML=`<h2 style="color:#34d399">${esc(t('okTitle'))}</h2>`+
        `<div class="kv"><span>${esc(t('label'))}</span><b>${esc(r.label||'—')}</b>`+
        `<span>${esc(t('id'))}</span><code style="color:#93c5fd">${esc(r.id||'—')}</code>`+
        `<span>${esc(t('cookies'))}</span><b>${esc(r.cookie_count||0)}</b>`+
        `<span>${esc(t('onetap'))}</span><b>${esc(r.one_tap_ready?t('readyTxt'):t('noneTxt'))}</b>`+
        `<span>${esc(t('note'))}</span><span>${esc(r.note||'—')}</span></div>`+
        (r.deduplicated?`<p style="color:#fbbf24;font-size:12px;margin-top:10px">${esc(t('dedupNote'))}</p>`:'')+
        `<p>${esc(t('closeTab'))}</p><div style="margin-top:14px"><a class="btn" href="/admin">${esc(t('back'))}</a></div>`;
    }else{
      card.innerHTML=`<h2>${esc(t(s.status)||s.status)}</h2><p>${esc(s.error||'')}</p><div style="margin-top:14px"><a class="btn" href="/admin">${esc(t('back'))}</a></div>`;
    }
    $('overlay').classList.add('show');
  }
}
applyStatus(INFO);

function drawFrame(b64,seq){
  const img=new Image();
  img.onload=()=>{if(seq&&seq<drawSeq)return;if(seq)drawSeq=seq;ctx.drawImage(img,0,0,W,H);};
  img.src='data:image/jpeg;base64,'+b64;
}
function send(obj){
  if(ws&&ws.readyState===1&&!terminal){ws.send(JSON.stringify(obj));}
}
function coords(ev){
  const r=canvas.getBoundingClientRect();
  return {
    x:Math.max(0,Math.min(W,(ev.clientX-r.left)*(W/Math.max(1,r.width)))),
    y:Math.max(0,Math.min(H,(ev.clientY-r.top)*(H/Math.max(1,r.height))))
  };
}
function mods(ev){return (ev.altKey?1:0)|(ev.ctrlKey?2:0)|(ev.metaKey?4:0)|(ev.shiftKey?8:0);}
const BTN=['left','middle','right'];

canvas.addEventListener('mousedown',ev=>{canvas.focus();const p=coords(ev);send({type:'mouse',action:'mousePressed',x:p.x,y:p.y,button:BTN[ev.button]||'left',clickCount:ev.detail||1,modifiers:mods(ev)});});
canvas.addEventListener('mouseup',ev=>{const p=coords(ev);send({type:'mouse',action:'mouseReleased',x:p.x,y:p.y,button:BTN[ev.button]||'left',clickCount:ev.detail||1,modifiers:mods(ev)});});
canvas.addEventListener('mousemove',ev=>{const now=Date.now();if(now-lastMove<30)return;lastMove=now;const p=coords(ev);send({type:'mouse',action:'mouseMoved',x:p.x,y:p.y,button:'none',modifiers:mods(ev)});});
canvas.addEventListener('wheel',ev=>{ev.preventDefault();const p=coords(ev);send({type:'mouse',action:'mouseWheel',x:p.x,y:p.y,button:'none',deltaX:ev.deltaX,deltaY:ev.deltaY,modifiers:mods(ev)});},{passive:false});
canvas.addEventListener('contextmenu',ev=>ev.preventDefault());

canvas.addEventListener('touchstart',ev=>{if(!ev.touches.length)return;ev.preventDefault();canvas.focus();const p=coords(ev.touches[0]);send({type:'mouse',action:'mousePressed',x:p.x,y:p.y,button:'left',clickCount:1,modifiers:0});},{passive:false});
canvas.addEventListener('touchmove',ev=>{if(!ev.touches.length)return;const now=Date.now();if(now-lastMove<35)return;lastMove=now;ev.preventDefault();const p=coords(ev.touches[0]);send({type:'mouse',action:'mouseMoved',x:p.x,y:p.y,button:'none',modifiers:0});},{passive:false});
canvas.addEventListener('touchend',ev=>{ev.preventDefault();const t0=(ev.changedTouches&&ev.changedTouches[0]);const p=t0?coords(t0):{x:0,y:0};send({type:'mouse',action:'mouseReleased',x:p.x,y:p.y,button:'left',clickCount:1,modifiers:0});},{passive:false});

window.addEventListener('keydown',ev=>{
  if(document.activeElement===$('quickText')||terminal||ev.isComposing||ev.key==='Process')return;
  if((ev.ctrlKey||ev.metaKey)&&ev.key.toLowerCase()==='v')return;
  if(['Tab','Backspace','ArrowUp','ArrowDown','ArrowLeft','ArrowRight',' '].includes(ev.key))ev.preventDefault();
  send({type:'key',action:'keyDown',key:ev.key,code:ev.code,keyCode:ev.keyCode||0,modifiers:mods(ev)});
});
window.addEventListener('keyup',ev=>{
  if(document.activeElement===$('quickText')||terminal)return;
  send({type:'key',action:'keyUp',key:ev.key,code:ev.code,keyCode:ev.keyCode||0,modifiers:mods(ev)});
});
document.addEventListener('paste',ev=>{
  if(document.activeElement===$('quickText')||terminal)return;
  const txt=ev.clipboardData&&ev.clipboardData.getData('text');
  if(txt){ev.preventDefault();send({type:'text',text:txt});}
});

$('btnRefresh').addEventListener('click',()=>send({type:'action',action:'refresh_frame'}));
$('btnReload').addEventListener('click',()=>send({type:'action',action:'reload'}));
$('btnHome').addEventListener('click',()=>send({type:'action',action:'home'}));
$('btnCheck').addEventListener('click',()=>send({type:'action',action:'check_now'}));
$('btnCancel').addEventListener('click',()=>{if(confirm(t('confirmCancel')))send({type:'action',action:'cancel'});});
function sendQuickText(){const el=$('quickText');const v=el.value;if(!v)return;send({type:'text',text:v});el.value='';canvas.focus();}
$('btnSendText').addEventListener('click',sendQuickText);
$('quickText').addEventListener('keydown',ev=>{if(ev.key==='Enter'){ev.preventDefault();sendQuickText();}});
$('btnSendEnter').addEventListener('click',()=>{send({type:'key',action:'keyDown',key:'Enter',code:'Enter',keyCode:13,modifiers:0});send({type:'key',action:'keyUp',key:'Enter',code:'Enter',keyCode:13,modifiers:0});canvas.focus();});

function connect(){
  if(terminal)return;
  const proto=location.protocol==='https:'?'wss:':'ws:';
  ws=new WebSocket(proto+'//'+location.host+'/ws/login-import/'+encodeURIComponent(TOKEN));
  ws.onopen=()=>{retries=0;$('statusBadge').textContent=t(INFO.status)||t('ready');};
  ws.onmessage=ev=>{
    let m;try{m=JSON.parse(ev.data);}catch(_){return;}
    if(m.type==='frame'&&m.data)drawFrame(m.data,m.seq||0);
    else if(m.type==='status'&&m.session)applyStatus(m.session);
  };
  ws.onclose=ev=>{
    if(terminal)return;
    if(ev.code===4409){applyStatus({...INFO,status:'cancelled',error:t('superseded')});return;}
    if(ev.code===4404||ev.code===4410){applyStatus({...INFO,status:'expired',error:t('expired')});return;}
    if(retries<3){retries++;$('statusBadge').textContent=t('connErr');setTimeout(connect,1500);}
  };
}
connect();
</script></body></html>""".replace("__TOKEN__", tok_json).replace("__INFO__", info_json)


@app.post("/admin/login-sessions")
async def create_login_session(payload: Any = Body(default=None), _=Depends(auth)):
    body = payload if isinstance(payload, dict) else {}
    label = str(body.get("label") or "").strip()[:80]
    raw_account_id = str(body.get("account_id") or "").strip() or None
    target_acc = None
    if raw_account_id:
        with ACCOUNT_POOL.cond:
            target_acc = store.get_account(raw_account_id)
            if not target_acc:
                raise HTTPException(404, "目标账号不存在")
            if raw_account_id in ACCOUNT_POOL.busy_accounts:
                raise HTTPException(409, "目标账号正在执行任务，请稍后再重新登录")
        if not label:
            label = str(target_acc.get("label") or "").strip()[:80]
    raw_groups = body.get("groups")
    if raw_groups is not None and not isinstance(raw_groups, (list, str)):
        raise HTTPException(400, "groups 必须是数组或逗号分隔字符串")
    if raw_groups is not None:
        groups = normalize_groups(raw_groups) if raw_groups else []
    elif target_acc is not None and isinstance(target_acc.get("groups"), list):
        groups = list(target_acc.get("groups") or [])
    else:
        groups = []
    proxy_cfg: dict | None = None
    proxy_label = ""
    inherited_proxy = False
    proxy_id = str(body.get("proxy_id") or "").strip()
    proxy_mode = str(body.get("proxy_mode") or "").strip().lower()
    if proxy_id:
        px_entry = store.get_proxy(proxy_id)
        if not px_entry or not px_entry.get("proxy"):
            raise HTTPException(404, "指定的代理不存在")
        if px_entry.get("enabled") is False:
            raise HTTPException(400, "指定的代理已禁用")
        proxy_cfg = dict(px_entry["proxy"])
        proxy_label = str(px_entry.get("name") or "")
    elif body.get("proxy"):
        try:
            px_obj = AccountProxy.model_validate(body["proxy"])
        except ValidationError as exc:
            raise HTTPException(400, f"代理配置无效: {exc.errors()[0].get('msg')}") from None
        proxy_cfg = px_obj.configuration()
    elif proxy_mode == "direct":
        proxy_cfg = None
    elif target_acc is not None and isinstance(target_acc.get("proxy"), dict) and target_acc["proxy"].get("server"):
        proxy_cfg = dict(target_acc["proxy"])
        inherited_proxy = True
        srv = str(proxy_cfg.get("server") or "")
        proxy_label = srv.split("://")[-1].split("@")[-1][:48]
    ttl_sec = _parse_strict_int(body.get("ttl_sec"), "ttl_sec", LOGIN_IMPORT_MANAGER.default_ttl_sec, min_val=60, max_val=900)
    try:
        sess = await asyncio.to_thread(
            LOGIN_IMPORT_MANAGER.create_session,
            label=label,
            proxy=proxy_cfg,
            proxy_label=proxy_label,
            groups=groups,
            account_id=raw_account_id,
            ttl_sec=ttl_sec,
        )
    except RuntimeError as exc:
        msg = str(exc)
        if "并发上限" in msg:
            raise HTTPException(429, msg) from None
        raise HTTPException(502, msg) from None
    except Exception as exc:
        raise HTTPException(502, f"启动网页登录会话失败: {type(exc).__name__}") from None
    import_path = f"/login-import/{sess.token}"
    base = _public_base()
    import_url = f"{base.rstrip('/')}{import_path}" if base else import_path
    _record_audit("login_session_created", f"label={label or 'auto'},proxy={bool(proxy_cfg)}", target=sess.id)
    return {
        "ok": True,
        "session": sess.public_info(),
        "token": sess.token,
        "import_path": import_path,
        "import_url": import_url,
        "target_account_id": raw_account_id,
        "inherited_proxy": inherited_proxy,
    }


@app.get("/admin/login-sessions")
def list_login_sessions(_=Depends(auth)):
    return {"sessions": LOGIN_IMPORT_MANAGER.list_sessions()}


@app.get("/admin/login-sessions/{sid}")
def get_login_session(sid: str, _=Depends(auth)):
    sess = LOGIN_IMPORT_MANAGER.get_by_id(sid)
    if not sess:
        raise HTTPException(404, "登录会话不存在")
    return {"ok": True, "session": sess.public_info()}


@app.delete("/admin/login-sessions/{sid}")
def cancel_login_session(sid: str, _=Depends(auth)):
    info = LOGIN_IMPORT_MANAGER.cancel_session(sid)
    if info is None:
        raise HTTPException(404, "登录会话不存在")
    _record_audit("login_session_cancelled", "手动取消网页登录会话", target=sid)
    return {"ok": True, "session": info}


@app.get("/login-import/{token}", response_class=HTMLResponse)
def login_import_page(token: str, request: Request):
    ip = _client_ip(request)
    _check_auth_fail_limit(ip)
    _enforce_ip_access(ip)
    sess = LOGIN_IMPORT_MANAGER.get_by_token(token)
    if not sess:
        _record_auth_fail(ip)
        return HTMLResponse(
            "<!doctype html><meta charset=utf-8><body style='background:#080c15;color:#edf1f9;font-family:system-ui;padding:40px'>"
            "<h2>登录导入链接无效或已失效</h2><p>请返回管理台重新生成导入链接。</p><a href='/admin' style='color:#60a5fa'>← 返回管理台</a></body>",
            status_code=404,
            headers={"Cache-Control": "no-store"},
        )
    if sess.status in ("expired", "cancelled", "error"):
        return HTMLResponse(
            _login_import_html(token, sess.public_info()),
            status_code=410,
            headers={"Cache-Control": "no-store"},
        )
    return HTMLResponse(
        _login_import_html(token, sess.public_info()),
        headers={"Cache-Control": "no-store"},
    )


def _norm_host_port(netloc: str, scheme: str) -> str:
    nl = str(netloc or "").strip().lower()
    if scheme == "https" and nl.endswith(":443"):
        return nl[:-4]
    if scheme == "http" and nl.endswith(":80"):
        return nl[:-3]
    return nl


def _ws_origin_allowed(websocket: WebSocket) -> bool:
    raw_origin = str(websocket.headers.get("origin") or "")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_origin):
        return False
    origin = raw_origin.strip()
    if not origin:
        return True
    if any(ch.isspace() for ch in origin):
        return False
    from urllib.parse import urlsplit
    try:
        po = urlsplit(origin)
    except ValueError:
        return False
    if po.scheme not in ("http", "https") or not po.netloc:
        return False
    host = str(websocket.headers.get("host") or "").strip().lower()
    if _norm_host_port(po.netloc, po.scheme) == _norm_host_port(host, po.scheme):
        return True
    if _origins and _origins != ["*"]:
        return origin.rstrip("/") in {o.rstrip("/") for o in _origins}
    return False


@app.websocket("/ws/login-import/{token}")
async def login_import_ws(websocket: WebSocket, token: str):
    ip = _client_ip_from_scope(websocket.scope)
    try:
        _check_auth_fail_limit(ip)
        _enforce_ip_access(ip)
    except HTTPException:
        await websocket.close(code=4403)
        return
    if not _ws_origin_allowed(websocket):
        await websocket.close(code=4403)
        return
    sess = LOGIN_IMPORT_MANAGER.get_by_token(token)
    if not sess:
        _record_auth_fail(ip)
        await websocket.close(code=4404)
        return
    if sess.status in ("expired", "cancelled", "error"):
        await websocket.close(code=4410)
        return

    await websocket.accept()
    if sess.status == "imported":
        await websocket.send_json({"type": "status", "session": sess.public_info()})
        await websocket.close(code=1000)
        return

    ws_id = sess.claim_ws_slot()
    loop = asyncio.get_running_loop()
    ev = asyncio.Event()
    sess.add_listener(loop, ev)
    sent_terminal = False

    async def _sender():
        nonlocal sent_terminal
        last_seq = 0
        last_status_sig = None
        while sess.is_active_ws(ws_id):
            ev.clear()
            info = sess.public_info()
            sig = (info["status"], info["current_url"], info["error"], bool(info["result"]))
            if sig != last_status_sig:
                last_status_sig = sig
                await websocket.send_json({"type": "status", "session": info})
                if info.get("status") in ("imported", "cancelled", "expired", "error"):
                    sent_terminal = True
            frame = sess.latest_frame()
            if frame and frame["seq"] > last_seq:
                last_seq = frame["seq"]
                await websocket.send_json({
                    "type": "frame",
                    "seq": frame["seq"],
                    "data": frame["data"],
                    "width": frame["width"],
                    "height": frame["height"],
                })
            if sess.is_terminal or not sess.is_active_ws(ws_id):
                break
            try:
                await asyncio.wait_for(ev.wait(), timeout=15.0)
            except asyncio.TimeoutError:
                pass

    async def _receiver():
        while sess.is_active_ws(ws_id) and not sess.is_terminal:
            raw = await websocket.receive_text()
            if len(raw) > MAX_WS_MSG_BYTES:
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            mtype = str(msg.get("type") or "")
            if mtype == "mouse":
                payload = {
                    "type": msg.get("action") or "",
                    "x": msg.get("x"),
                    "y": msg.get("y"),
                    "button": msg.get("button"),
                    "clickCount": msg.get("clickCount", 1),
                    "modifiers": msg.get("modifiers", 0),
                    "deltaX": msg.get("deltaX", 0),
                    "deltaY": msg.get("deltaY", 0),
                }
                await asyncio.to_thread(sess.dispatch_mouse, payload)
            elif mtype == "key":
                payload = {
                    "type": msg.get("action") or "",
                    "key": msg.get("key") or "",
                    "code": msg.get("code") or "",
                    "keyCode": msg.get("keyCode", 0),
                    "text": msg.get("text") or "",
                    "modifiers": msg.get("modifiers", 0),
                }
                await asyncio.to_thread(sess.dispatch_key, payload)
            elif mtype == "text":
                await asyncio.to_thread(sess.insert_text, str(msg.get("text") or ""))
            elif mtype == "action":
                await asyncio.to_thread(sess.perform_action, str(msg.get("action") or ""))

    send_task = asyncio.create_task(_sender())
    recv_task = asyncio.create_task(_receiver())
    try:
        done, pending = await asyncio.wait({send_task, recv_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            try:
                task.result()
            except (WebSocketDisconnect, asyncio.CancelledError):
                pass
        if sess.is_terminal:
            if not sent_terminal:
                try:
                    await websocket.send_json({"type": "status", "session": sess.public_info()})
                    sent_terminal = True
                except Exception:
                    pass
            try:
                await websocket.close(code=1000)
            except Exception:
                pass
        elif not sess.is_active_ws(ws_id):
            try:
                await websocket.close(code=4409)
            except Exception:
                pass
    except WebSocketDisconnect:
        pass
    finally:
        sess.remove_listener(loop, ev)
        for task in (send_task, recv_task):
            if not task.done():
                task.cancel()


@app.get("/portal", response_class=HTMLResponse)
def portal_page():
    return HTMLResponse(_portal_html(), headers={"Cache-Control": "no-store"})


_MCP_TOOLS = [
    {
        "name": "muse_chat",
        "description": "Send a text prompt to muse-spark via muse2api.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "User message"},
                "model": {"type": "string", "default": "muse-spark"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "muse_generate_image",
        "description": "Generate an image with muse-image / muse-image-2.0.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "model": {"type": "string", "default": "muse-image-2.0"},
                "size": {"type": "string", "default": "1:1"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "muse_generate_video",
        "description": "Submit an async video generation task with muse-video / muse-video-2.0.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "model": {"type": "string", "default": "muse-video-2.0"},
                "duration": {"type": "integer", "default": 5},
                "size": {"type": "string", "default": "16:9"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "muse_get_video_status",
        "description": "Check status and result URL of a video generation task.",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "muse_enhance_prompt",
        "description": "Enhance a short image or video prompt with muse-spark.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "kind": {"type": "string", "default": "image"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "muse_list_templates",
        "description": "List built-in and custom prompt templates.",
        "inputSchema": {
            "type": "object",
            "properties": {"kind": {"type": "string", "default": ""}},
        },
    },
    {
        "name": "muse_estimate",
        "description": "Dry-run credit cost, affordability, capacity, and timeout estimate.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "model": {"type": "string", "default": "muse-spark"},
                "n": {"type": "integer", "default": 1},
                "duration": {"type": "integer"},
            },
        },
    },
    {
        "name": "muse_list_tasks",
        "description": "List caller-scoped recent image or video tasks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "default": "video"},
                "limit": {"type": "integer", "default": 10},
                "status": {"type": "string", "default": ""},
            },
        },
    },
    {
        "name": "muse_extract_frame",
        "description": "Extract a frame (last, first, or at_sec) from a completed video task for chaining.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "mode": {"type": "string", "default": "last"},
                "at_sec": {"type": "number"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "muse_cancel_task",
        "description": "Cancel an active image or video generation task owned by the caller.",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "muse_render_template",
        "description": "Render a prompt template containing {{var}} or {{var|default}} placeholders.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "template_id": {"type": "string"},
                "variables": {"type": "object"},
            },
            "required": ["template_id"],
        },
    },
    {
        "name": "muse_batch_status",
        "description": "Check aggregated status and progress of a batch task submission.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "batch_id": {"type": "string"},
            },
            "required": ["batch_id"],
        },
    },
    {
        "name": "muse_list_batches",
        "description": "List recent caller-scoped batch task submissions and progress.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 10},
            },
        },
    },
]


@app.get("/mcp")
def mcp_discovery():
    return {
        "protocol": "mcp",
        "protocolVersion": "2024-11-05",
        "server": "muse2api",
        "version": _runtime_app_version(),
        "endpoint": "/mcp",
        "auth": "Bearer <API Key>",
        "tools": [t["name"] for t in _MCP_TOOLS],
    }


_MCP_TOOL_ENDPOINT_MAP = {
    "muse_chat": "chat",
    "muse_enhance_prompt": "chat",
    "muse_generate_image": "image",
    "muse_generate_video": "video",
    "muse_extract_frame": "video",
}


@app.post("/mcp")
async def mcp_endpoint(payload: Any = Body(...), principal: dict = Depends(api_auth_readonly)):
    if not isinstance(payload, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    req_id = payload.get("id")
    if "jsonrpc" in payload and payload.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: jsonrpc must be 2.0"}}
    if "id" in payload and (isinstance(req_id, bool) or (req_id is not None and not isinstance(req_id, (str, int)))):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: invalid id"}}
    raw_method = payload.get("method")
    method = raw_method.strip() if isinstance(raw_method, str) else ""

    def _ok(result: dict):
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _err(code: int, message: str):
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if not method:
        return _err(-32600, "Invalid Request: missing method")

    if "params" in payload and payload["params"] is not None and not isinstance(payload["params"], dict):
        return _err(-32602, "Invalid params: params must be an object")
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

    # JSON-RPC 2.0 / MCP notifications carry no id.
    if "id" not in payload and method != "initialize":
        return Response(status_code=202)

    if method == "initialize":
        return _ok({
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "muse2api", "version": _runtime_app_version()},
        })
    if method == "ping":
        return _ok({})
    if method == "tools/list":
        allowed_ep = (
            {str(e).strip().lower() for e in (principal.get("allowed_endpoints") or []) if str(e).strip()}
            if (isinstance(principal, dict) and not principal.get("is_master")) else set()
        )
        tools_out = [
            t for t in _MCP_TOOLS
            if not allowed_ep or t["name"] not in _MCP_TOOL_ENDPOINT_MAP or _MCP_TOOL_ENDPOINT_MAP[t["name"]] in allowed_ep
        ]
        return _ok({"tools": tools_out})
    def _mcp_str_arg(d: dict, key: str, field: str, default: str = "") -> str:
        if key not in d or d[key] is None:
            return default
        val = d[key]
        if not isinstance(val, str):
            raise HTTPException(400, f"{field} 必须是字符串")
        return val

    if method == "tools/call":
        name = str(params.get("name") or "")
        if "arguments" in params and params["arguments"] is not None and not isinstance(params["arguments"], dict):
            return _err(-32602, "Invalid params: arguments must be an object")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            if name == "muse_chat":
                chat_req = ChatRequest(
                    model=str(args.get("model") or "muse-spark"),
                    messages=[ChatMessage(role="user", content=_mcp_str_arg(args, "prompt", "prompt"))],
                    stream=False,
                )
                if not build_chat_prompt(chat_req.messages):
                    raise HTTPException(400, "prompt 不能为空")
                _enforce_endpoint_access(principal, "chat")
                _enforce_model_access(principal, chat_req.model, resolve_model(chat_req.model, default="muse-spark"))
                _enforce_subkey_quota(principal)
                res = await chat_completions(chat_req, principal=principal)
                choices = res.get("choices") if isinstance(res, dict) else None
                if not isinstance(choices, list) or not choices:
                    raise HTTPException(502, "对话接口返回空结果")
                txt = (choices[0].get("message") or {}).get("content") or ""
            elif name == "muse_generate_image":
                img_n = _parse_strict_int(args.get("n"), "n", 1, min_val=1, max_val=4) if args.get("n") is not None else 1
                img_req = ImageRequest(
                    prompt=_mcp_str_arg(args, "prompt", "prompt"),
                    model=str(args.get("model") or "muse-image-2.0"),
                    n=img_n,
                    size=str(args.get("size") or "1:1"),
                )
                if not (img_req.prompt or "").strip():
                    raise HTTPException(400, "prompt 不能为空")
                _enforce_endpoint_access(principal, "image")
                _enforce_model_access(principal, img_req.model, resolve_model(img_req.model, default="muse-image"))
                _enforce_subkey_quota(principal)
                res = await images_generations(img_req, principal=principal)
                txt = json.dumps(res, ensure_ascii=False)
            elif name == "muse_generate_video":
                raw_dur = args.get("duration")
                dur_val = _parse_strict_int(raw_dur, "duration", 5, min_val=1, max_val=60) if raw_dur is not None else 5
                vid_req = VideoRequest(
                    prompt=_mcp_str_arg(args, "prompt", "prompt"),
                    model=str(args.get("model") or "muse-video-2.0"),
                    duration=dur_val,
                    size=str(args.get("size") or "16:9"),
                )
                if not (vid_req.prompt or "").strip():
                    raise HTTPException(400, "prompt 不能为空")
                _enforce_endpoint_access(principal, "video")
                _enforce_model_access(principal, vid_req.model, resolve_model(vid_req.model, default="muse-video"))
                _enforce_subkey_quota(principal)
                res = await create_video(vid_req, principal=principal)
                txt = json.dumps(res, ensure_ascii=False)
            elif name == "muse_get_video_status":
                res = get_video(str(args.get("task_id") or ""), principal=principal)
                txt = json.dumps(res, ensure_ascii=False)
            elif name == "muse_enhance_prompt":
                enh_req = PromptEnhanceRequest(prompt=_mcp_str_arg(args, "prompt", "prompt"), kind=str(args.get("kind") or "image"))
                if not (enh_req.prompt or "").strip():
                    raise HTTPException(400, "prompt 不能为空")
                _enforce_endpoint_access(principal, "chat")
                _enforce_subkey_quota(principal)
                res = await enhance_prompt_endpoint(enh_req, principal=principal)
                txt = json.dumps(res, ensure_ascii=False)
            elif name == "muse_list_templates":
                res = {"templates": store.list_templates(kind=str(args.get("kind") or "") or None)}
                txt = json.dumps(res, ensure_ascii=False)
            elif name == "muse_render_template":
                tid = str(args.get("template_id") or "").strip()
                if not tid:
                    raise HTTPException(400, "template_id 不能为空")
                raw_vars = args.get("variables") if isinstance(args.get("variables"), dict) else {}
                res = render_v1_template(tid, TemplateRenderRequest(variables=raw_vars), principal=principal)
                txt = json.dumps(res, ensure_ascii=False)
            elif name == "muse_estimate":
                est_dur = _parse_strict_int(args.get("duration"), "duration", 5, min_val=1, max_val=60) if args.get("duration") is not None else None
                res = estimate_request(
                    EstimateRequest(model=str(args.get("model") or "muse-spark"),
                                    n=_parse_strict_int(args.get("n"), "n", 1, min_val=1, max_val=4),
                                    duration=est_dur),
                    principal=principal,
                )
                txt = json.dumps(res, ensure_ascii=False)
            elif name == "muse_list_tasks":
                t_kind = "image" if str(args.get("kind") or "video").strip().lower() == "image" else "video"
                res = {"data": _filter_tasks_for_principal(
                    t_kind, principal, limit=_parse_strict_int(args.get("limit"), "limit", 10, min_val=1, max_val=100), status=str(args.get("status") or ""),
                )}
                txt = json.dumps(res, ensure_ascii=False)
            elif name == "muse_extract_frame":
                tid = str(args.get("task_id") or "").strip()
                _enforce_endpoint_access(principal, "video")
                t_check = store.get_task(tid)
                if not t_check or (t_check.get("kind") and t_check.get("kind") != "video"):
                    raise HTTPException(404, "task 不存在")
                _check_task_key_access(principal, t_check)
                raw_mode = str(args.get("mode") or "last").strip().lower()
                if raw_mode not in ("first", "last", "at"):
                    raise HTTPException(400, "mode 仅支持 first / last / at")
                raw_at_sec = args.get("at_sec")
                if isinstance(raw_at_sec, bool):
                    raise HTTPException(400, "at_sec 不能是布尔值")
                if raw_at_sec is not None:
                    try:
                        if not math.isfinite(float(raw_at_sec)):
                            raise ValueError
                    except (TypeError, ValueError):
                        raise HTTPException(400, "at_sec 必须是有限数字") from None
                _enforce_subkey_quota(principal)
                res = await _extract_frame_for_task(
                    tid,
                    mode=raw_mode,
                    at_sec=raw_at_sec,
                    principal=principal,
                )
                txt = json.dumps(res, ensure_ascii=False)
            elif name == "muse_cancel_task":
                tid = str(args.get("task_id") or "").strip()
                t = store.get_task(tid)
                if not t:
                    raise HTTPException(404, "task 不存在")
                _check_task_key_access(principal, t)
                updated = _cancel_task(tid)
                res = {"ok": True, "id": tid, "status": updated.get("status", "cancelled")}
                txt = json.dumps(res, ensure_ascii=False)
            elif name == "muse_batch_status":
                bid = str(args.get("batch_id") or "").strip()
                if not bid:
                    raise HTTPException(400, "batch_id 不能为空")
                res = get_batch_tasks(bid, principal=principal)
                txt = json.dumps(res, ensure_ascii=False)
            elif name == "muse_list_batches":
                lim = _parse_strict_int(args.get("limit"), "limit", 10, min_val=1, max_val=50)
                res = list_batch_tasks(limit=lim, principal=principal)
                txt = json.dumps(res, ensure_ascii=False)
            else:
                return _err(-32601, f"Unknown tool: {name}")
            return _ok({"content": [{"type": "text", "text": str(txt)}]})
        except HTTPException as exc:
            return _ok({"isError": True, "content": [{"type": "text", "text": str(exc.detail)}]})
        except ValidationError as exc:
            first_err = exc.errors()[0] if exc.errors() else {}
            msg = str(first_err.get("msg") or "invalid arguments")
            return _ok({"isError": True, "content": [{"type": "text", "text": f"参数校验失败: {msg}"}]})
        except Exception as exc:  # noqa: BLE001
            return _ok({"isError": True, "content": [{"type": "text", "text": _redact_log_text(str(exc))[:300]}]})
    return _err(-32601, f"Method not found: {method}")


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})


@app.get("/admin/events")
async def admin_events_sse(request: Request, _=Depends(auth_readonly)):
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue(maxsize=50)
    with _EVENT_BUS_LOCK:
        if len(_EVENT_SUBSCRIBERS) >= 20:
            raise HTTPException(503, "事件订阅连接数已达上限")

    async def gen():
        with _EVENT_BUS_LOCK:
            if len(_EVENT_SUBSCRIBERS) >= 20:
                yield f"event: error\ndata: {json.dumps({'error': '事件订阅连接数已达上限'}, ensure_ascii=False)}\n\n"
                return
            _EVENT_SUBSCRIBERS.add((loop, q))
        try:
            hello = {
                "version": _runtime_app_version(),
                "active_tasks": store.active_task_count(),
                "uptime_sec": max(0, int(time.time() - _SERVER_STARTED_AT)),
            }
            yield f"event: hello\ndata: {json.dumps(hello, ensure_ascii=False)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield f"event: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            with _EVENT_BUS_LOCK:
                _EVENT_SUBSCRIBERS.discard((loop, q))

    return StreamingResponse(gen(), media_type="text/event-stream", headers=_SSE_HEADERS)


# ------------------------- 内置无限画布 (infinite-canvas) -------------------------
def _canvas_root() -> str:
    return getattr(CFG, "resolved_canvas_dir", os.path.join(BASE_DIR, "canvas"))


def _canvas_available() -> bool:
    return os.path.isfile(os.path.join(_canvas_root(), "index.html"))


def _safe_canvas_url(raw: str) -> str:
    from urllib.parse import urlsplit
    u = str(raw or "").strip()
    if not u or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in u):
        return ""
    try:
        p = urlsplit(u)
        port = p.port
    except ValueError:
        return ""
    if (p.scheme in ("http", "https") and p.hostname
            and p.username is None and p.password is None
            and (port is None or 1 <= port <= 65535)):
        return u
    return ""


def _safe_canvas_file(rel_path: str) -> str | None:
    rel = str(rel_path or "").strip()
    if not rel or "\x00" in rel or "\\" in rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        return None
    parts = [p for p in rel.split("/") if p != ""]
    if not parts or any(p in (".", "..") or ":" in p for p in parts):
        return None
    root = _canvas_root()
    root_real = os.path.realpath(root)
    candidate = os.path.join(root, *parts)
    if os.path.islink(candidate):
        return None
    cand_real = os.path.realpath(candidate)
    try:
        if os.path.commonpath([root_real, cand_real]) != root_real:
            return None
    except ValueError:
        return None
    if os.path.isfile(cand_real):
        return cand_real
    return None


def _canvas_index_response():
    idx = _safe_canvas_file("index.html")
    if idx:
        return FileResponse(
            idx,
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
        )
    ext = _safe_canvas_url(getattr(CFG, "canvas_url", ""))
    if ext:
        return RedirectResponse(ext, status_code=302)
    ver = _runtime_app_version()
    html = (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>无限画布未安装 · muse2api</title>"
        "<style>body{margin:0;min-height:100vh;display:grid;place-items:center;"
        "background:#0f172a;color:#e2e8f0;font-family:system-ui,sans-serif;padding:24px}"
        ".card{max-width:560px;background:#1e293b;border:1px solid #334155;border-radius:14px;padding:24px}"
        "code{background:#0f172a;padding:2px 6px;border-radius:6px;color:#93c5fd}"
        "a{color:#60a5fa;text-decoration:none}</style></head><body><div class='card'>"
        "<h2>无限画布静态产物未就绪</h2>"
        "<p>当前节点未检测到内置无限画布前端文件（<code>index.html</code>）。</p>"
        f"<p>• Docker 推荐使用内置版镜像：<code>ghcr.io/hetun925/muse2api:{ver}</code></p>"
        "<p>• 源码部署可设置环境变量 <code>MUSE2API_CANVAS_DIR</code> 指向 <code>infinite-canvas/apps/web/dist</code>，或设置 <code>MUSE2API_CANVAS_URL</code> 跳转至外部画布实例。</p>"
        "<p style='margin-top:18px'><a href='/admin'>← 返回 muse2api 管理台</a></p>"
        "</div></body></html>"
    )
    return HTMLResponse(html, status_code=503, headers={"Cache-Control": "no-store"})


def _canvas_static_response(rel_path: str, cache_control: str) -> Response:
    import mimetypes
    path = _safe_canvas_file(rel_path)
    if not path:
        raise HTTPException(404, "Canvas asset not found")
    mime, _ = mimetypes.guess_type(path)
    if path.endswith(".js"):
        mime = "application/javascript"
    elif path.endswith(".css"):
        mime = "text/css"
    elif path.endswith(".svg"):
        mime = "image/svg+xml"
    return FileResponse(
        path,
        media_type=mime or "application/octet-stream",
        headers={"Cache-Control": cache_control, "X-Content-Type-Options": "nosniff"},
    )


@app.get("/admin/canvas/info")
def admin_canvas_info(_=Depends(auth_readonly)):
    base = _public_base()
    ext = _safe_canvas_url(getattr(CFG, "canvas_url", ""))
    if _canvas_available():
        mode = "embedded"
        c_url = "/canvas"
    elif ext:
        mode = "external"
        c_url = ext
    else:
        mode = "unavailable"
        c_url = ""
    return {
        "available": mode != "unavailable",
        "mode": mode,
        "canvas_url": c_url,
        "base_url": f"{base}/v1" if base else "",
        "models": [_model_with_cost(m) for m in MODELS],
    }


_CANVAS_CONFIG_JS = r"""window.__RUNTIME_CONFIG__ = {
  ANALYTICS_GA4_ID: "",
  ANALYTICS_BAIDU_ID: "",
  MUSE2API_INTEGRATED: true
};
(function () {
  var FIXED_STORES = [
    "app_state", "projects_v1", "works", "device_preferences",
    "image_files", "image_previews", "media_files",
    "image_generation_logs", "video_generation_logs", "audio_generation_logs",
    "create_agent_records", "agent_chat", "prompt_cache",
    "workspace_config", "channels", "plugin_video_tasks",
    "local-forage-detect-blob-support"
  ];
  var ALL_MODELS = [
    { name: "muse-spark", capability: "text", scriptId: "openai-text" },
    { name: "muse-image-2.0", capability: "image", scriptId: "openai-image" },
    { name: "muse-image", capability: "image", scriptId: "openai-image" },
    { name: "muse-video-2.0", capability: "video", scriptId: "openai-multimodal-video" },
    { name: "muse-video", capability: "video", scriptId: "openai-video" }
  ];
  function lsGet(k) { try { return localStorage.getItem(k); } catch (_) { return null; } }
  function lsSet(k, v) { try { localStorage.setItem(k, v); } catch (_) {} }
  function syncChannel() {
    var bridge = null;
    try {
      var raw = lsGet("muse2api_canvas_bridge");
      if (raw) bridge = JSON.parse(raw);
    } catch (_) {}
    var savedRole = lsGet("muse2api_role") || "";
    var fallbackKey = (savedRole === "viewer" || (bridge && bridge.viewerBlocked)) ? "" : (lsGet("muse2api_key") || "");
    var apiKey = (bridge && !bridge.viewerBlocked && bridge.apiKey) || fallbackKey || "";
    var baseUrl = ((bridge && bridge.baseUrl) || (location.origin + "/v1")).replace(/\/+$/, "");
    var allowed = (bridge && Array.isArray(bridge.models) && bridge.models.length) ? bridge.models : null;
    if (!apiKey) return;
    var models = allowed ? ALL_MODELS.filter(function (m) { return allowed.indexOf(m.name) >= 0; }) : ALL_MODELS;
    if (!models.length) models = ALL_MODELS;
    var fp = baseUrl + "|" + apiKey + "|" + models.map(function (m) { return m.name; }).join(",");
    if (lsGet("muse2api_canvas_synced_fp") === fp) return;
    if (!window.indexedDB) return;
    function upsert(db) {
      if (!db.objectStoreNames.contains("channels")) { db.close(); return; }
      try {
        var tx = db.transaction(["channels"], "readwrite");
        var st = tx.objectStore("channels");
        var getReq = st.get("channels");
        getReq.onsuccess = function () {
          var list = Array.isArray(getReq.result) ? getReq.result.slice() : [];
          var group = {
            id: "muse2api-default",
            name: (bridge && bridge.keyName) ? String(bridge.keyName) : "muse2api",
            apiKey: apiKey,
            hasApiKey: true,
            models: models
          };
          var ch = { id: "muse2api", name: "muse2api (内置)", baseUrl: baseUrl, groups: [group] };
          var idx = -1;
          for (var i = 0; i < list.length; i++) {
            if (list[i] && list[i].id === "muse2api") { idx = i; break; }
          }
          if (idx >= 0) list[idx] = ch; else list.unshift(ch);
          st.put(list, "channels");
        };
        tx.oncomplete = function () {
          try { localStorage.setItem("muse2api_canvas_synced_fp", fp); } catch (_) {}
          db.close();
        };
        tx.onerror = function () { db.close(); };
      } catch (_) { db.close(); }
    }
    var req = indexedDB.open("infinite-canvas-v1");
    req.onupgradeneeded = function () {
      var db = req.result;
      for (var i = 0; i < FIXED_STORES.length; i++) {
        if (!db.objectStoreNames.contains(FIXED_STORES[i])) db.createObjectStore(FIXED_STORES[i]);
      }
    };
    req.onsuccess = function () {
      var db = req.result;
      if (!db.objectStoreNames.contains("channels")) {
        var nextVer = db.version + 1;
        db.close();
        var req2 = indexedDB.open("infinite-canvas-v1", nextVer);
        req2.onupgradeneeded = function () {
          var db2 = req2.result;
          for (var i = 0; i < FIXED_STORES.length; i++) {
            if (!db2.objectStoreNames.contains(FIXED_STORES[i])) db2.createObjectStore(FIXED_STORES[i]);
          }
        };
        req2.onsuccess = function () { upsert(req2.result); };
        return;
      }
      upsert(db);
    };
  }
  function mountAdminPill() {
    if (window.self !== window.top) return;
    if (document.getElementById("muse2apiBackPill")) return;
    var a = document.createElement("a");
    a.id = "muse2apiBackPill";
    a.href = "/admin";
    a.textContent = "⚡ muse2api 管理台";
    a.style.cssText = "position:fixed;left:14px;bottom:14px;z-index:9999;padding:6px 12px;border-radius:999px;background:rgba(15,23,42,.88);color:#e2e8f0;border:1px solid rgba(96,165,250,.55);font-size:12px;font-family:system-ui,sans-serif;text-decoration:none;backdrop-filter:blur(8px);box-shadow:0 4px 16px rgba(0,0,0,.3)";
    document.body.appendChild(a);
  }
  syncChannel();
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountAdminPill, { once: true });
  } else {
    mountAdminPill();
  }
})();
"""


@app.get("/config.js")
def canvas_runtime_config():
    return Response(
        _CANVAS_CONFIG_JS,
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/logo.svg")
def canvas_logo():
    return _canvas_static_response("logo.svg", "public, max-age=86400")


@app.get("/plugin-files-sw.js")
def canvas_plugin_sw():
    return _canvas_static_response("plugin-files-sw.js", "no-store")


# Exact SPA route must be registered before /assets/{file_path:path}.
@app.get("/assets")
@app.get("/canvas")
@app.get("/canvas/{subpath:path}")
@app.get("/create")
@app.get("/create/{subpath:path}")
@app.get("/prompts")
@app.get("/prompts/{subpath:path}")
@app.get("/extensions/{subpath:path}")
def canvas_spa_page(subpath: str = ""):
    return _canvas_index_response()


@app.get("/assets/{file_path:path}")
def canvas_assets(file_path: str):
    return _canvas_static_response(f"assets/{file_path}", "public, max-age=31536000, immutable")


@app.get("/icons/{file_path:path}")
def canvas_icons(file_path: str):
    return _canvas_static_response(f"icons/{file_path}", "public, max-age=86400")


@app.get("/agents/{file_path:path}")
def canvas_agents(file_path: str):
    return _canvas_static_response(f"agents/{file_path}", "public, max-age=86400")



# ------------------------- 账号自动保活与静默续期 -------------------------
KEEPALIVE_LOCK = asyncio.Lock()
KEEPALIVE_STATE = {
    "running": False,
    "last_run": None,
    "last_result": None,
    "next_run": None,
}


def _probe_account_sync(aid: str, check_quota: bool = False) -> dict:
    """Verify the upstream session through this account's saved route."""
    try:
        with _account_operation(aid) as acc:
            if not acc.get("cookies"):
                return {"ok": False, "id": aid, "label": acc.get("label", aid), "error": "账号无有效 cookie"}
            res = engine.renew_session_http(acc["cookies"], acc.get("cookies_exp"), wake_vm=True,
                                            **({"proxy": _account_proxy(acc)} if _account_proxy(acc) else {}))
            probe_ok = bool(res.get("ok"))
            store.update_account(
                aid,
                cookies=res["cookies"],
                cookies_exp=res["cookies_exp"],
                ok=probe_ok,
                synced_at=int(time.time()),
                **({"muse_uid": res["muse_uid"]} if res.get("muse_uid") else {}),
            )
            vm_state = res.get("vm_state") or "RUNNING"
            ot_note = "免密续签30天 · " if res.get("one_tap_renewed") else ""
            if probe_ok:
                store.touch_keepalive(aid, True, f"会话有效 · {ot_note}自动保活 (VM: {vm_state})")
                store.clear_circuit_breaker(aid)
            else:
                store.touch_keepalive(aid, False, f"保活未通过 (VM: {vm_state})")
                return {"ok": False, "id": aid, "label": acc.get("label", aid), "error": "会话检查未通过"}
            quota = acc.get("quota")
            if check_quota and GEN_LOCK.acquire(blocking=False):
                try:
                    engine.start()
                    quota = engine.quota(res["cookies"], res["cookies_exp"],
                                         account_id=aid)
                    if not quota.get("found"):
                        raise MuseGenerationError("额度面板未读到有效数据；旧缓存未覆盖")
                    quota["checked_at"] = int(time.time())
                    store.update_account(aid, quota=quota)
                except Exception as qe:  # noqa: BLE001
                    log.warning("读取账号 %s 额度失败: %s", aid, qe)
                finally:
                    GEN_LOCK.release()
            updated = store.get_account(aid) or {}
            updated_exp = updated.get("cookies_exp") or {}
            return {
                "ok": True,
                "id": aid,
                "label": acc.get("label", aid),
                "vm_id": res.get("vm_id"),
                "vm_state": vm_state,
                "wake_ok": res.get("wake_ok"),
                "one_tap_renewed": bool(res.get("one_tap_renewed")),
                "expires_at": updated.get("expires_at"),
                "sess_expires_at": updated_exp.get("hatch_sess"),
                "onetap_expires_at": updated_exp.get("__Host-hatch_one_tap"),
                "quota": quota,
            }
    except HTTPException as exc:
        return {"ok": False, "id": aid, "busy": exc.status_code == 409, "error": str(exc.detail)}
    except MuseAuthError as exc:
        if isinstance(getattr(exc, "cookies", None), dict) and exc.cookies:
            _persist_session_cookies(aid, exc.cookies, getattr(exc, "cookies_exp", None))
        store.touch_keepalive(aid, False, f"保活认证失败: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc)}
    except MuseSessionUnavailable as exc:
        _persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
        store.touch_keepalive(aid, None, f"保活未确认（保留账号状态）: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc), "cookies_rotated": exc.rotated}
    except Exception as exc:
        if isinstance(getattr(exc, "cookies", None), dict) and exc.cookies:
            _persist_session_cookies(aid, exc.cookies, getattr(exc, "cookies_exp", None))
        store.touch_keepalive(aid, None, f"保活未确认（保留账号状态）: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc)}


async def run_keepalive_all(force: bool = False) -> dict:
    """执行账号保活：force=True 时强制刷新所有启用账号，否则刷新临期/未检账号并保持 VM 热备。"""
    async with KEEPALIVE_LOCK:
        now = int(time.time())
        KEEPALIVE_STATE["running"] = True
        KEEPALIVE_STATE["last_run"] = now
        results = []
        skipped = []

        try:
            include_disabled = getattr(CFG, "keepalive_disabled_accounts", False)
            accounts = [a for a in store.list_accounts() if include_disabled or a.get("enabled", True)]
            for a in accounts:
                aid = a["id"]
                label = a.get("label", aid)
                exp_at = a.get("expires_at")
                last_ka = a.get("last_keepalive") or 0

                needs_run = (
                    force
                    or not last_ka
                    or bool(a.get("one_tap_due"))
                    or ((now - last_ka) > 6 * 3600 and
                        (not exp_at or exp_at - now < 36 * 3600 or
                         a.get("ok") is not True))
                )
                if not needs_run:
                    skipped.append({"id": aid, "label": label, "reason": "会话充足且近期已保活"})
                    continue

                log.info("【自动保活】正在为账号 %s (%s) 执行静默续期与 VM 唤醒...", label, aid)
                res = await asyncio.to_thread(_probe_account_sync, aid, False)
                results.append(res)
                log.info("【自动保活】账号 %s 执行结果: ok=%s expires_at=%s", label, res.get("ok"), res.get("expires_at"))
                await asyncio.sleep(0.5)

            summary = {
                "checked_at": now,
                "refreshed_count": len(results),
                "refreshed": results,
                "skipped_count": len(skipped),
                "skipped": skipped,
            }
            KEEPALIVE_STATE["last_result"] = summary
            mt_cfg = store.get_maintenance() if hasattr(store, "get_maintenance") else {}
            interval_min = max(5, min(1440, int(mt_cfg.get("keepalive_interval_min") or 15)))
            KEEPALIVE_STATE["interval_min"] = interval_min
            KEEPALIVE_STATE["next_run"] = now + interval_min * 60
            return summary
        finally:
            KEEPALIVE_STATE["running"] = False


def _warmup_browser_sync():
    """后台静默预热浏览器与首个可用账号的 WebSocket 隧道，使重启后首条请求也秒回。"""
    if getattr(engine, "current_acc_id", None) and engine.page is not None:
        return
    if not GEN_LOCK.acquire(blocking=False):
        return
    acc = None
    try:
        acc = ACCOUNT_POOL.acquire(rotate=False, timeout=0.1, record_use=False)
        log.info("【浏览器预热】正在后台预热账号 %s (%s) 的热备标签页...", acc.get("label"), acc["id"])
        _bind_account_proxy(acc)
        refreshed = _renew_and_persist(acc["id"], wake_vm=True, force=False) or acc
        engine.start()
        engine.ensure_page(refreshed["cookies"], refreshed.get("cookies_exp"), account_id=acc["id"])
        log.info("【浏览器预热】账号 %s (%s) 热备标签页与 WebSocket 已就绪", acc.get("label"), acc["id"])
    except Exception as exc:  # noqa: BLE001
        log.warning("【浏览器预热】预热异常: %s", exc)
    finally:
        # Warmup runs in a worker thread; do not retain its account reservation or page.
        engine.close_current_page()
        _clear_account_proxy()
        if acc:
            ACCOUNT_POOL.release(acc["id"])
        GEN_LOCK.release()


_STORAGE_CLEANUP_LOCK = threading.Lock()
_THUMB_CACHE_NAME = re.compile(r"([0-9a-f]{64})-[0-9a-f]+-[0-9a-f]+-[0-9a-f]+[.]jpg")


def _storage_entries(directory: str) -> tuple[list[tuple[str, os.stat_result]], int]:
    """List visible entries, excluding links and Windows junctions."""
    entries = []
    failures = 0
    try:
        with os.scandir(directory) as scan:
            for entry in scan:
                if entry.name.startswith("."):
                    continue
                try:
                    entry.name.encode("utf-8")
                    info = entry.stat(follow_symlinks=False)
                except (FileNotFoundError, UnicodeEncodeError):
                    continue  # The entry disappeared or is not representable in the API.
                except OSError:
                    failures += 1
                    continue
                if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0)
                        & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    continue
                entries.append((entry.path, info))
    except FileNotFoundError:
        pass
    except OSError:
        failures += 1
    return entries, failures


def _cleanup_storage_sync(*, preview: bool = False, include_media: bool = True) -> dict:
    """Preview or reclaim expired storage without touching active downloads."""
    def norm(path: str) -> str:
        return os.path.normcase(os.path.abspath(path))

    with _STORAGE_CLEANUP_LOCK:
        now = time.time()
        ttl = CFG.download_temp_ttl
        retention = CFG.media_retention_days
        active = {norm(path) for path in engine.active_download_dirs()}
        downloads, failures = _storage_entries(CFG.download_dir)
        candidates = {
            "temp": [(path, info) for path, info in downloads
                     if now - info.st_mtime > ttl and norm(path) not in active
                     and (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))],
            "media": [],
            "thumbs": [],
        }
        media, media_failures = _storage_entries(CFG.media_dir)
        failures += media_failures
        media_files = [(path, info) for path, info in media if stat.S_ISREG(info.st_mode)]
        fav_names = store.favorite_media_names()
        protected_favorites = 0
        if include_media and retention > 0:
            cutoff = now - retention * 86400
            for path, info in media_files:
                if info.st_mtime < cutoff:
                    if os.path.basename(path) in fav_names:
                        protected_favorites += 1
                    else:
                        candidates["media"].append((path, info))
        if not media_failures:
            # Incomplete media enumeration cannot establish that a thumbnail is orphaned.
            prefixes = {hashlib.sha256(os.path.basename(path).encode("utf-8")).hexdigest()
                        for path, _ in media_files}
            thumbnails, thumb_failures = _storage_entries(os.path.join(CFG.data_dir, "thumbnails"))
            failures += thumb_failures
            for path, info in thumbnails:
                match = _THUMB_CACHE_NAME.fullmatch(os.path.basename(path))
                if (match and match[1] not in prefixes and stat.S_ISREG(info.st_mode)
                        and now - info.st_mtime > 60):
                    candidates["thumbs"].append((path, info))

        if preview:
            out = {**{f"eligible_{key}": len(paths) for key, paths in candidates.items()},
                   "protected_favorites": protected_favorites,
                   "media_retention_days": retention, "download_temp_ttl": ttl,
                   "include_media": include_media, "failures": failures}
            if not media_failures and hasattr(store, "prune_orphan_media_meta"):
                preview_remaining = ({os.path.basename(p) for p, _ in media_files}
                                     - {os.path.basename(p) for p, _ in candidates["media"]})
                preview_orphan_meta = int(store.prune_orphan_media_meta(preview_remaining, dry_run=True) or 0)
                if preview_orphan_meta > 0:
                    out["orphan_meta"] = preview_orphan_meta
            return out

        removed = {key: 0 for key in candidates}
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        for key, paths in candidates.items():
            for path, original in paths:
                try:
                    if key == "media" and hasattr(store, "is_media_favorite"):
                        if store.is_media_favorite(os.path.basename(path)):
                            protected_favorites += 1
                            continue
                    # Do not remove an entry replaced or updated since scanning.
                    current = os.stat(path, follow_symlinks=False)
                    # Windows DirEntry.stat reports a zero inode; compare the metadata there.
                    if ((original.st_ino and not os.path.samestat(original, current))
                            or current.st_mode != original.st_mode
                            or current.st_size != original.st_size
                            or (reparse_flag and (getattr(current, "st_file_attributes", 0) & reparse_flag))
                            or current.st_mtime_ns != original.st_mtime_ns
                            or current.st_ctime_ns != original.st_ctime_ns):
                        continue
                    if stat.S_ISDIR(current.st_mode):
                        if norm(path) in {norm(p) for p in engine.active_download_dirs()}:
                            continue
                        shutil.rmtree(path)
                    else:
                        os.remove(path)
                    removed[key] += 1
                    if key == "media":
                        mname = os.path.basename(path)
                        _clear_media_thumbnail(mname)
                        cur_meta = store.get_media_meta(mname) if hasattr(store, "get_media_meta") else {}
                        if not str((cur_meta or {}).get("external_url") or "").strip():
                            if hasattr(store, "remove_media_meta"):
                                store.remove_media_meta(mname)
                except FileNotFoundError:
                    continue
                except OSError:
                    failures += 1
        orphan_meta = 0
        if not media_failures and hasattr(store, "prune_orphan_media_meta"):
            fresh_media, fresh_failures = _storage_entries(CFG.media_dir)
            if not fresh_failures:
                remaining_names = {os.path.basename(p) for p, info in fresh_media if stat.S_ISREG(info.st_mode)}
                orphan_meta = int(store.prune_orphan_media_meta(remaining_names, dry_run=False) or 0)
            else:
                failures += fresh_failures
        if any(removed.values()) or orphan_meta or failures:
            log.info("【存储回收】临时下载 %d 项，超期媒体 %d 项，孤立缩略图 %d 项，孤立元数据 %d 项，失败 %d 项",
                     removed["temp"], removed["media"], removed["thumbs"], orphan_meta, failures)
        out = {**{f"removed_{key}": count for key, count in removed.items()},
               "protected_favorites": protected_favorites, "failures": failures}
        if orphan_meta > 0:
            out["orphan_meta"] = orphan_meta
        return out


_EXPIRY_ALERTED: dict[str, str] = {}


async def _keepalive_loop():
    """后台常驻守护任务：按配置周期巡检保活并支持每日日报 Webhook 推送。"""
    log.info("【自动保活守护进程】已启动（已启用 One-Tap 30d/90d 自动免密续签与定时维护）")
    await asyncio.sleep(1)
    try:
        await asyncio.to_thread(_cleanup_storage_sync)
    except Exception:
        pass
    try:
        await asyncio.to_thread(_check_update_sync, True)
    except Exception:
        pass
    try:
        await asyncio.to_thread(_warmup_browser_sync)
    except Exception as e:  # noqa: BLE001
        log.warning("【浏览器预热】异常: %s", e)
    tick = 0
    while True:
        tick += 1
        mt = store.get_maintenance()
        interval_min = max(5, min(1440, int(mt.get("keepalive_interval_min") or 15)))
        KEEPALIVE_STATE["interval_min"] = interval_min
        if tick % 4 == 0:
            try:
                await asyncio.to_thread(_cleanup_storage_sync)
            except Exception:
                pass
        try:
            await asyncio.to_thread(_check_update_sync, True)
        except Exception:
            pass
        try:
            await run_keepalive_all(force=False)
        except Exception as e:  # noqa: BLE001
            log.error("【自动保活守护进程】轮询异常: %s", e)
        try:
            mt = store.get_maintenance() if hasattr(store, "get_maintenance") else {}
            if mt.get("auto_disable_expired"):
                dis = await asyncio.to_thread(_disable_expired_accounts_sync)
                if dis.get("disabled"):
                    _record_audit("account_disable_expired", f"auto disabled={dis['disabled']}")
            lt = time.localtime()
            today = time.strftime("%Y-%m-%d", lt)
            raw_h = mt.get("daily_digest_hour")
            trigger_hour = int(raw_h) if raw_h is not None and str(raw_h).strip() != "" else 9
            if (mt.get("daily_quota_refresh")
                    and lt.tm_hour >= trigger_hour
                    and mt.get("last_quota_refresh_date") != today):
                for acc in store.list_accounts():
                    if acc.get("enabled", True) and acc.get("ok") is not False:
                        try:
                            await asyncio.to_thread(_probe_account_sync, acc["id"], True)
                            await asyncio.sleep(1.0)
                        except Exception:
                            pass
                store.save_maintenance({"last_quota_refresh_date": today})
            if (mt.get("daily_digest_enabled")
                    and lt.tm_hour >= trigger_hour
                    and mt.get("last_digest_date") != today):
                await asyncio.to_thread(_run_daily_digest_sync)
            now_s = int(time.time())
            for acc in store.list_accounts():
                exp_at = acc.get("expires_at")
                aid = acc["id"]
                if (acc.get("enabled", True) and exp_at and 0 < exp_at - now_s < 24 * 3600
                        and not acc.get("one_tap_ready") and _EXPIRY_ALERTED.get(aid) != today):
                    if len(_EXPIRY_ALERTED) > 500:
                        for old_aid in [k for k, d in _EXPIRY_ALERTED.items() if d != today]:
                            _EXPIRY_ALERTED.pop(old_aid, None)
                    _EXPIRY_ALERTED[aid] = today
                    hrs = max(1, int((exp_at - now_s) // 3600))
                    _emit_webhook("account_expiring", {
                        "account": aid, "label": acc.get("label") or aid,
                        "message": f"账号 {acc.get('label') or aid} 预计 {hrs} 小时后到期，且无 One-Tap 自动续签，请及时更新 Cookie。",
                    })
        except Exception as e:  # noqa: BLE001
            log.warning("【每日维护/日报】执行异常: %s", type(e).__name__)
        KEEPALIVE_STATE["next_run"] = int(time.time()) + interval_min * 60
        await asyncio.sleep(interval_min * 60)


@app.post("/admin/accounts/keepalive")
async def trigger_keepalive_all(force: bool = True, _=Depends(auth)):
    """管理员手动触发一次全账号保活续期。"""
    if KEEPALIVE_STATE["running"]:
        return {"status": "busy", "message": "保活任务正在执行中，请稍候"}
    return await run_keepalive_all(force=force)


@app.post("/admin/accounts/{aid}/keepalive")
async def trigger_keepalive_single(aid: str, _=Depends(auth)):
    """手动针对单个账号执行保活续期。"""
    return await asyncio.to_thread(_probe_account_sync, aid, False)


@app.get("/admin/keepalive/status")
def get_keepalive_status(_=Depends(auth_readonly)):
    """获取保活守护协程状态。"""
    return KEEPALIVE_STATE


# ------------------------- 仓库实时更新检测、通知与一键在线升级 -------------------------
REPO_SLUG = os.environ.get("MUSE2API_REPOSITORY", "hetun925/muse2api")
if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", REPO_SLUG):
    raise ValueError("Invalid MUSE2API_REPOSITORY")
REPO_REF = os.environ.get("MUSE2API_REPO_REF", "main")
REPO_URL = f"https://github.com/{REPO_SLUG}"
MANAGED_DEPLOYMENT = os.environ.get("MUSE2API_MANAGED_DEPLOYMENT", "0") == "1"
TRACKED_REPO_PATHS = [
    "app.py", "engine.py", "store.py", "cdp.py", "config.py", "proxy.py",
    "login_import.py",
    "generation_timing.py", "thumbnails.py", "GENERATION_QUEUE.md", "VERSION_REPORTING.md",
    "admin.html", "README.md", "version.json", "requirements.txt",
    "Dockerfile", "docker-compose.yml", ".env.example", ".gitignore",
    "LICENSE", "extension", "deploy", "tools", "web",
]
_UPDATE_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


def _read_env_key(key: str) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    path = os.path.join(CFG.base_dir, ".env")
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f.read().splitlines():
                s = ln.strip()
                if s.startswith(key + "="):
                    return s.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


def _github_update_transport(token: str = "") -> tuple[str, str, int]:
    """Return (mirror_prefix, http_proxy, timeout_sec) scoped strictly to the GitHub updater."""
    raw_prefix = (
        _read_env_key("MUSE2API_GITHUB_PROXY_PREFIX")
        or _read_env_key("GITHUB_PROXY_PREFIX")
    ).strip()
    prefix = raw_prefix.rstrip("/") if raw_prefix.startswith(("http://", "https://")) else ""
    allow_token = (
        _read_env_key("MUSE2API_GITHUB_PROXY_ALLOW_TOKEN") == "1"
        or _read_env_key("GITHUB_PROXY_ALLOW_TOKEN") == "1"
    )
    if prefix and token and not allow_token:
        # Never forward GITHUB_TOKEN or private repo URLs to third-party public mirrors by default.
        prefix = ""
    update_proxy = (
        _read_env_key("MUSE2API_GITHUB_UPDATE_PROXY")
        or _read_env_key("GITHUB_UPDATE_PROXY")
    ).strip()
    try:
        timeout = max(4, int(_read_env_key("MUSE2API_GITHUB_TIMEOUT") or "12"))
    except ValueError:
        timeout = 12
    return prefix, update_proxy, timeout


def _github_update_get(url: str, *, token: str = "", timeout: int | None = None,
                       headers: dict | None = None, params: dict | None = None,
                       stream: bool = False):
    """Fetch a GitHub update URL with optional updater-only proxy or mirror prefix (with direct fallback)."""
    import requests
    prefix, update_proxy, default_timeout = _github_update_transport(token=token)
    req_timeout = timeout if timeout is not None else default_timeout
    base_kw: dict[str, Any] = {"timeout": req_timeout}
    if params is not None:
        base_kw["params"] = params
    if stream:
        base_kw["stream"] = True

    def _do_with_proxy(target_url: str, kw: dict[str, Any]):
        if update_proxy and update_proxy.lower().startswith(("socks5://", "socks5h://")):
            from proxy import HTTPProxyRelay, request_proxy_context, split_proxy_url
            p_cfg = split_proxy_url({"server": update_proxy})
            if kw.get("stream"):
                relay = HTTPProxyRelay(p_cfg)
                try:
                    merged_kw = {**kw, "proxies": {"http": relay.url, "https": relay.url}}
                    resp = requests.get(target_url, **merged_kw)
                except Exception:
                    relay.close()
                    raise
                orig_close = getattr(resp, "close", None)

                def _chained_close():
                    try:
                        if callable(orig_close):
                            orig_close()
                    finally:
                        relay.close()

                try:
                    resp.close = _chained_close
                except Exception:
                    _chained_close()
                    raise
                return resp
            with request_proxy_context(p_cfg) as p_kw:
                merged_kw = {**kw, **p_kw}
                return requests.get(target_url, **merged_kw)
        if update_proxy:
            kw = {**kw, "proxies": {"http": update_proxy, "https": update_proxy}}
        return requests.get(target_url, **kw)

    if prefix:
        mirror_headers = dict(headers or {})
        if not (
            _read_env_key("MUSE2API_GITHUB_PROXY_ALLOW_TOKEN") == "1"
            or _read_env_key("GITHUB_PROXY_ALLOW_TOKEN") == "1"
        ):
            mirror_headers.pop("Authorization", None)
        mirror_kw = dict(base_kw)
        if mirror_headers:
            mirror_kw["headers"] = mirror_headers
        try:
            resp = _do_with_proxy(f"{prefix}/{url}", mirror_kw)
            if getattr(resp, "status_code", 200) < 400:
                return resp
            _close_response(resp)
        except Exception:
            pass
    direct_kw = dict(base_kw)
    if headers is not None:
        direct_kw["headers"] = headers
    return _do_with_proxy(url, direct_kw)


def _read_local_version() -> dict:
    p = os.path.join(BASE_DIR, "version.json")
    try:
        with open(p, encoding="utf-8") as f:
            obj = json.load(f)
            if isinstance(obj, dict):
                return obj
    except Exception:
        pass
    return {"version": _runtime_app_version(), "highlights": []}


def _version_key(value: str) -> tuple:
    s = str(value or "").strip()
    if s.lower().startswith("v") and len(s) > 1 and s[1].isdigit():
        s = s[1:]
    m = re.match(r"^(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$", s)
    if not m:
        parts = re.findall(r"\d+", s)
        if not parts:
            return ()
        core = tuple(int(p) for p in parts[:4])
        core = core + (0,) * (4 - len(core))
        return (*core, 1, ())
    core = tuple(int(p) for p in m.group(1).split(".")[:4])
    core = core + (0,) * (4 - len(core))
    pre_raw = m.group(2)
    if not pre_raw:
        return (*core, 1, ())
    pre_parts = tuple(
        (0, int(tok), "") if tok.isdigit() else (1, 0, tok.lower())
        for tok in pre_raw.split(".") if tok
    )
    return (*core, 0, pre_parts)


def _installed_sha_file() -> str:
    return os.path.join(CFG.data_dir, ".installed_sha")


def _local_installed_sha_file() -> str:
    return os.path.join(BASE_DIR, ".installed_sha")


_GIT_TOKEN_VAR: contextvars.ContextVar[str] = contextvars.ContextVar("muse2api_git_token", default="")


def _git(args: list[str], timeout: int = 30, token: str | None = None):
    import subprocess
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    eff_token = _GIT_TOKEN_VAR.get() if token is None else token
    if eff_token:
        env["MUSE2API_GIT_TOKEN"] = eff_token
    else:
        env.pop("MUSE2API_GIT_TOKEN", None)
    askpass_path = None
    if env.get("MUSE2API_GIT_TOKEN"):
        import sys
        py_fd, askpass_py = tempfile.mkstemp(prefix="m2a-askpass-", suffix=".py")
        with os.fdopen(py_fd, "w", encoding="utf-8") as handle:
            handle.write(
                "import os, sys\n"
                "prompt = sys.argv[1] if len(sys.argv) > 1 else ''\n"
                "token = os.environ.get('MUSE2API_GIT_TOKEN', '')\n"
                "print('x-access-token' if 'Username' in prompt else token)\n"
            )
        if os.name == "nt":
            wrap_fd, askpass_path = tempfile.mkstemp(prefix="m2a-askpass-", suffix=".cmd")
            with os.fdopen(wrap_fd, "w", encoding="utf-8") as handle:
                handle.write(f'@echo off\r\n"{sys.executable}" "{askpass_py}" %*\r\n')
        else:
            import shlex
            wrap_fd, askpass_path = tempfile.mkstemp(prefix="m2a-askpass-", suffix=".sh")
            with os.fdopen(wrap_fd, "w", encoding="utf-8") as handle:
                handle.write(
                    f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(askpass_py)} \"$@\"\n"
                )
            os.chmod(askpass_path, 0o700)
        env["GIT_ASKPASS"] = askpass_path
    else:
        askpass_py = None
    # Windows 下服务由 pythonw.exe 运行，Git 子进程也必须显式隐藏窗口，
    # 否则后台检查提交状态时会短暂弹出黑色终端窗口。
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        return subprocess.run(
            ["git", "-c", f"safe.directory={BASE_DIR}", *args],
            cwd=BASE_DIR,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            creationflags=creationflags,
        )
    finally:
        for _tmp in (askpass_path, askpass_py):
            if _tmp:
                try:
                    os.unlink(_tmp)
                except OSError:
                    pass


def _ensure_git_repo(token: str = ""):
    """确保 BASE_DIR 已初始化为绑定当前目标仓库的 Git 仓库（不把 Token 写入 remote URL）。"""
    git_dir = os.path.join(BASE_DIR, ".git")
    remote_url = f"{REPO_URL}.git"
    if not os.path.isdir(git_dir):
        _git(["init", "-b", "main"])
        _git(["remote", "add", "origin", remote_url])
    else:
        _git(["remote", "set-url", "origin", remote_url])
    _git(["config", "user.name", "muse2api-updater"])
    _git(["config", "user.email", "muse2api-updater@localhost"])


@contextmanager
def _git_auth(token: str = ""):
    tok = _GIT_TOKEN_VAR.set(str(token or ""))
    try:
        yield
    finally:
        _GIT_TOKEN_VAR.reset(tok)


def _check_update_sync(force: bool = False, _auto_upgrade: bool = False) -> dict:
    """A check is read-only. Report installed files and remote state separately."""
    now = time.time()
    if not force and _UPDATE_CACHE["data"] and now - _UPDATE_CACHE["ts"] < 90:
        return _UPDATE_CACHE["data"]
    from urllib.parse import quote
    local = _read_local_version()
    local_version = str(local.get("version") or "unknown")
    local_sha = ""
    local_sha_path = _local_installed_sha_file()
    if os.path.isfile(local_sha_path):
        try:
            with open(local_sha_path, encoding="utf-8") as f:
                local_sha = f.read().strip()
        except OSError:
            local_sha = ""
    if not local_sha:
        local_sha = os.environ.get("MUSE2API_BUILD_SHA", "").strip()
    has_git = os.path.exists(os.path.join(BASE_DIR, ".git"))
    if not local_sha and has_git:
        result = _git(["rev-parse", "HEAD"])
        if result.returncode == 0:
            local_sha = result.stdout.strip()
    if not local_sha and os.path.isfile(_installed_sha_file()):
        with open(_installed_sha_file()) as f:
            local_sha = f.read().strip()
    local_sha = local_sha[:7]
    local_dirty = False
    if has_git:
        changed = _git(["status", "--porcelain", "--", *TRACKED_REPO_PATHS])
        local_dirty = changed.returncode == 0 and bool(changed.stdout.strip())
    remote_version, remote_sha, remote_commit, remote_msg, remote_time = "", "", "", "", ""
    commits, highlights, highlights_en, errors = [], [], [], []
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "muse2api-updater"}
    token = _read_env_key("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = _github_update_get(
            f"https://api.github.com/repos/{REPO_SLUG}/commits",
            token=token, params={"sha": REPO_REF, "per_page": 5}, headers=headers)
        try:
            response.raise_for_status()
            raw_commits = response.json()
        finally:
            _close_response(response)
        remote_commit = raw_commits[0]["sha"] if raw_commits else ""
        for commit in raw_commits:
            info = commit.get("commit") or {}
            commits.append({"sha": commit["sha"][:7], "message": info.get("message", "").split("\n")[0],
                            "date": (info.get("committer") or {}).get("date", ""),
                            "url": commit.get("html_url") or REPO_URL})
        if commits:
            remote_sha, remote_msg, remote_time = (commits[0][k] for k in ("sha", "message", "date"))
    except Exception:
        errors.append("远端提交读取失败")
    # Pin release notes and version to the same commit as the reported remote SHA.
    remote = None
    ref_for_version = remote_commit or REPO_REF
    try:
        response = _github_update_get(
            f"https://raw.githubusercontent.com/{REPO_SLUG}/{quote(ref_for_version, safe='')}/version.json",
            token=token)
        try:
            response.raise_for_status()
            parsed = response.json()
        finally:
            _close_response(response)
        if isinstance(parsed, dict) and parsed.get("version"):
            remote = parsed
    except Exception:
        remote = None
    if remote is None:
        try:
            api_headers = {**headers, "Accept": "application/vnd.github.raw+json"}
            response = _github_update_get(
                f"https://api.github.com/repos/{REPO_SLUG}/contents/version.json",
                token=token, params={"ref": ref_for_version}, headers=api_headers)
            try:
                response.raise_for_status()
                parsed = response.json()
            finally:
                _close_response(response)
            if isinstance(parsed, dict) and "content" in parsed and "version" not in parsed:
                raw_b64 = str(parsed.get("content") or "").replace("\n", "")
                parsed = json.loads(base64.b64decode(raw_b64).decode("utf-8"))
            if isinstance(parsed, dict) and parsed.get("version"):
                remote = parsed
        except Exception:
            remote = None
    if isinstance(remote, dict):
        remote_version = str(remote.get("version") or "")
        highlights = list(remote.get("highlights") or [])
        highlights_en = list(remote.get("highlights_en") or [])
    else:
        errors.append("远端版本文件读取失败")
    local_key, remote_key = _version_key(local_version), _version_key(remote_version)
    sha_changed = bool(local_sha and remote_sha and local_sha != remote_sha)
    if local_key and remote_key:
        if local_key < remote_key:
            has_update = True
        elif local_key > remote_key:
            has_update = False
        else:
            has_update = sha_changed and not MANAGED_DEPLOYMENT
    else:
        has_update = bool(sha_changed or (remote_version and local_version != remote_version))
    verified = bool((local_sha or (local_version and local_version != "unknown"))
                    and remote_sha and remote_version)
    data = {"repo_url": REPO_URL, "repo_ref": REPO_REF, "has_git": has_git,
            "local_version": local_version, "local_sha": local_sha,
            "remote_version": remote_version, "remote_sha": remote_sha, "remote_commit": remote_commit,
            "remote_msg": remote_msg, "remote_time": remote_time,
            "has_update": has_update, "up_to_date": (not has_update and not local_dirty) if verified else None,
            "local_dirty": local_dirty,
            "check_error": "; ".join(errors), "managed_deployment": MANAGED_DEPLOYMENT,
            "highlights": highlights, "highlights_en": highlights_en,
            "recent_commits": commits, "checked_at": int(now)}
    _UPDATE_CACHE.update(ts=now, data=data)
    return data


_GIT_OP_LOCK = threading.Lock()


def _upgrade_from_github_sync() -> dict:
    """Explicit upgrades pin one verified remote commit and preserve deployment data."""
    if not _GIT_OP_LOCK.acquire(blocking=False):
        raise HTTPException(409, "已有更新或推送操作正在进行，请稍后重试")
    try:
        return _upgrade_from_github_sync_locked()
    finally:
        _GIT_OP_LOCK.release()


def _upgrade_from_github_sync_locked() -> dict:
    if MANAGED_DEPLOYMENT:
        raise HTTPException(409, "此实例通过镜像部署，请从配置的仓库分支构建并更新容器")
    if GEN_LOCK.locked() or store.has_active_tasks():
        raise HTTPException(409, "仍有任务排队或运行，请等待任务完成后更新")
    import tarfile
    check = _check_update_sync(force=True, _auto_upgrade=False)
    target = check.get("remote_commit", "")
    if not re.fullmatch(r"[0-9a-f]{40}", target):
        raise HTTPException(502, "无法确认远端目标提交，未执行更新")
    local_key = _version_key(str(check.get("local_version") or ""))
    remote_key = _version_key(str(check.get("remote_version") or ""))
    if local_key and remote_key and remote_key < local_key:
        raise HTTPException(409, f"远端版本 {check.get('remote_version')} 低于当前版本 {check.get('local_version')}，已阻止降级覆盖")
    token = _read_env_key("GITHUB_TOKEN")
    prefix, update_proxy, _ = _github_update_transport(token=token)
    upgraded_via = ""
    try:
        _ensure_git_repo(token)
        fetch_opts: list[str] = []
        if update_proxy:
            fetch_opts.extend(["-c", f"http.proxy={update_proxy}", "-c", f"https.proxy={update_proxy}"])
        if prefix:
            fetch_opts.extend(["-c", f"url.{prefix}/https://github.com/.insteadOf=https://github.com/"])
        with _git_auth(token):
            fetch_res = _git([*fetch_opts, "fetch", "origin", REPO_REF], timeout=45)
            if fetch_res.returncode != 0 and prefix:
                direct_opts = (["-c", f"http.proxy={update_proxy}", "-c", f"https.proxy={update_proxy}"]
                               if update_proxy else [])
                fetch_res = _git([*direct_opts, "fetch", "origin", REPO_REF], timeout=45)
        fetch_res.check_returncode()
        for command in (["checkout", "-f", target, "--", *TRACKED_REPO_PATHS],
                        ["reset", "--mixed", target]):
            result = _git(command, timeout=45)
            result.check_returncode()
        upgraded_via = "git"
    except Exception as exc:
        log.warning("Git 更新未完成，尝试固定提交归档 (%s)", type(exc).__name__)
    if not upgraded_via:
        max_tar_bytes = 50 * 1024 * 1024
        response = None
        last_status = None
        try:
            cand = _github_update_get(
                f"https://codeload.github.com/{REPO_SLUG}/tar.gz/{target}",
                token=token, timeout=60, stream=True)
            if cand.status_code == 200:
                response = cand
            else:
                last_status = cand.status_code
                _close_response(cand)
        except Exception:
            response = None
        if response is None:
            api_headers = {"Accept": "application/vnd.github+json", "User-Agent": "muse2api-updater"}
            if token:
                api_headers["Authorization"] = f"Bearer {token}"
            try:
                cand = _github_update_get(
                    f"https://api.github.com/repos/{REPO_SLUG}/tarball/{target}",
                    token=token, timeout=60, headers=api_headers, stream=True)
                if cand.status_code == 200:
                    response = cand
                else:
                    last_status = cand.status_code
                    _close_response(cand)
            except Exception as exc:
                raise HTTPException(502, f"下载更新包失败: {type(exc).__name__}") from None
        if response is None:
            raise HTTPException(502, f"下载更新包失败 (HTTP {last_status or 502})")
        tar_buf = io.BytesIO()
        try:
            if hasattr(response, "iter_content"):
                total = 0
                for chunk in response.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_tar_bytes:
                        raise HTTPException(502, "更新包体积超过安全上限 (50 MiB)")
                    tar_buf.write(chunk)
            else:
                raw_content = response.content
                if len(raw_content) > max_tar_bytes:
                    raise HTTPException(502, "更新包体积超过安全上限 (50 MiB)")
                tar_buf.write(raw_content)
        finally:
            _close_response(response)
        tar_buf.seek(0)
        max_file_bytes = 25 * 1024 * 1024
        max_total_uncompressed = 200 * 1024 * 1024
        extracted_total = 0
        base_real = os.path.realpath(BASE_DIR)
        stage_dir = tempfile.mkdtemp(prefix=".upgrade-stage-", dir=BASE_DIR)
        staged_files: list[tuple[str, str]] = []
        staged_dirs: list[str] = []
        try:
            with tarfile.open(fileobj=tar_buf, mode="r:gz") as archive:
                for member in archive.getmembers():
                    parts = member.name.split("/", 1)
                    if len(parts) < 2 or not parts[1]:
                        continue
                    raw_rel = parts[1]
                    if "\x00" in raw_rel:
                        raise HTTPException(502, "更新包包含非法路径字符")
                    rel = raw_rel.replace("\\", "/")
                    rel_segs = rel.split("/")
                    rel_low = rel.lower()
                    if (rel.startswith("/") or re.match(r"^[A-Za-z]:", rel)
                            or any(":" in seg or seg in ("", ".", "..") for seg in rel_segs)
                            or ".." in rel_segs
                            or rel_low == ".env"
                            or (rel_low.startswith(".env.") and rel_low != ".env.example")
                            or rel_low == "data" or rel_low.startswith("data/")
                            or rel_low == ".git" or rel_low.startswith(".git/")):
                        continue
                    if member.issym() or member.islnk():
                        continue
                    # Reject symlinks anywhere along the destination path under BASE_DIR.
                    cur_check = BASE_DIR
                    symlink_hit = False
                    for seg in rel_segs:
                        cur_check = os.path.join(cur_check, seg)
                        if os.path.islink(cur_check):
                            symlink_hit = True
                            break
                    if symlink_hit:
                        continue
                    dst_path = os.path.join(BASE_DIR, *rel_segs)
                    dst_real = os.path.realpath(dst_path)
                    if os.path.commonpath([base_real, dst_real]) != base_real:
                        continue
                    dst_rel_real = os.path.relpath(dst_real, base_real).replace("\\", "/").lower()
                    if (dst_rel_real == ".env"
                            or (dst_rel_real.startswith(".env.") and dst_rel_real != ".env.example")
                            or dst_rel_real == "data" or dst_rel_real.startswith("data/")
                            or dst_rel_real == ".git" or dst_rel_real.startswith(".git/")):
                        continue
                    stage_path = os.path.join(stage_dir, *rel_segs)
                    if member.isdir():
                        os.makedirs(stage_path, exist_ok=True)
                        staged_dirs.append(dst_path)
                    elif member.isfile():
                        if member.size > max_file_bytes:
                            raise HTTPException(502, "更新包内单文件超过安全上限 (25 MiB)")
                        os.makedirs(os.path.dirname(stage_path), exist_ok=True)
                        with archive.extractfile(member) as source, open(stage_path, "wb") as out:
                            written = 0
                            while True:
                                chunk = source.read(65536)
                                if not chunk:
                                    break
                                written += len(chunk)
                                extracted_total += len(chunk)
                                if written > max_file_bytes:
                                    raise HTTPException(502, "更新包内单文件超过安全上限 (25 MiB)")
                                if extracted_total > max_total_uncompressed:
                                    raise HTTPException(502, "更新包解压体积超过安全上限 (200 MiB)")
                                out.write(chunk)
                        staged_files.append((stage_path, dst_path))
            for dst_d in staged_dirs:
                os.makedirs(dst_d, exist_ok=True)
            for src_f, dst_f in staged_files:
                os.makedirs(os.path.dirname(dst_f), exist_ok=True)
                os.replace(src_f, dst_f)
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)
        upgraded_via = "tarball"
    # Record what was installed, never a newer remote HEAD observed after the download.
    with open(_installed_sha_file(), "w") as f:
        f.write(target)
    try:
        with open(_local_installed_sha_file(), "w", encoding="utf-8") as f:
            f.write(target)
    except OSError:
        pass
    _UPDATE_CACHE["ts"] = 0.0
    status = _check_update_sync(force=True, _auto_upgrade=False)
    status["local_sha"] = target[:7]
    status["has_update"] = bool(status.get("remote_sha") and status["remote_sha"] != target[:7])
    status["up_to_date"] = not status["has_update"] if status.get("remote_sha") else None
    return {"ok": True, "via": upgraded_via, "installed_sha": target,
            "message": f"已安装版本 {_read_local_version().get('version')} ({target[:7]})", "status": status}


@app.get("/admin/update/check")
@app.get("/admin/repo/status")
async def admin_check_update(force: bool = False, _=Depends(auth_readonly)):
    """供所有已部署节点实时检测 GitHub 官方仓库是否有新版本更新。"""
    return await asyncio.to_thread(_check_update_sync, force)


@app.post("/admin/update/upgrade")
@app.post("/admin/repo/pull")
async def admin_upgrade_now(payload: dict = Body(default={}), _=Depends(auth)):
    """一键从 GitHub 官方仓库拉取最新更新并自动平滑重启服务。"""
    res = await asyncio.to_thread(_upgrade_from_github_sync)
    _record_audit("online_upgrade", str(res.get("message") or ""), target=str(res.get("installed_sha") or "")[:7])
    restart = payload.get("restart", True) if isinstance(payload, dict) else True
    if restart:
        def _delayed_restart():
            time.sleep(0.5)
            try:
                store.flush_analytics()
            except Exception:
                pass
            try:
                store.flush_api_keys()
            except Exception:
                pass
            try:
                engine.stop()
            except Exception:
                pass
            os._exit(0)
        threading.Thread(target=_delayed_restart, daemon=True).start()
    return res


@app.post("/admin/repo/push")
async def admin_repo_push(payload: dict = Body(default={}), _=Depends(auth)):
    """维护者专用：将当前节点核心代码推送到 GitHub 仓库（自动过滤 .env 与 data 目录）。"""
    msg = (payload.get("message") or "").strip() or f"chore: sync update ({time.strftime('%Y-%m-%d %H:%M:%S')})"
    if "\x00" in msg:
        raise HTTPException(400, "提交信息不能包含空字符")
    new_token = (payload.get("github_token") or "").strip()
    if new_token:
        if any(ch in new_token for ch in ("\r", "\n", "\x00")):
            raise HTTPException(400, "GitHub Token 不能包含换行符或空字符")
        await asyncio.to_thread(_persist_env, "GITHUB_TOKEN", new_token)
        os.environ["GITHUB_TOKEN"] = new_token
    token = new_token or _read_env_key("GITHUB_TOKEN")

    def _safe_git_err(raw: str) -> str:
        s = str(raw or "").strip()
        if token:
            s = s.replace(token, "***")
        return _redact_log_text(s)[:300]

    def _do_push():
        with _GIT_OP_LOCK:
            _ensure_git_repo(token)
            existing_paths = [p for p in TRACKED_REPO_PATHS if os.path.exists(os.path.join(BASE_DIR, p))]
            _git(["add", "--", *existing_paths])
            st = _git(["status", "--porcelain", "--", *existing_paths])
            committed = False
            if st.stdout.strip():
                with _git_auth(token):
                    c_res = _git(["commit", "-m", msg])
                if c_res.returncode != 0:
                    err_c = _safe_git_err(c_res.stderr or c_res.stdout or "")
                    raise HTTPException(500, f"Git commit 失败: {err_c}")
                committed = True
            with _git_auth(token):
                p_res = _git(["push", "origin", f"HEAD:{REPO_REF}"], timeout=60)
            if p_res.returncode != 0:
                err = _safe_git_err(p_res.stderr or p_res.stdout or "")
                raise HTTPException(500, f"Git push 失败: {err}")
            _UPDATE_CACHE["ts"] = 0.0
            status = _check_update_sync(force=True)
        return {
            "ok": True,
            "committed": committed,
            "message": "已成功提交并推送到 GitHub 仓库",
            "status": status,
        }

    return await asyncio.to_thread(_do_push)


_BACKGROUND_TASKS: set = set()


@app.on_event("startup")
async def _startup():
    for task in list(store.tasks.values()):
        if task.get("kind") in ("image", "video") and task.get("status") in ("queued", "processing"):
            store.update_task(task["id"], status="failed", error="服务重启中断了任务，请重新提交")
    if _seed_overload_from_tasks(store.list_tasks(200)):
        log.warning("【并行生成】最近的任务遇到过 muse.ai 过载，视频将先按并行模式生成")
    _init_api_key()
    task = asyncio.create_task(_keepalive_loop(), name="muse2api-keepalive")
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


@app.on_event("shutdown")
async def _shutdown():
    tasks = list(_BACKGROUND_TASKS)
    for task in tasks:
        task.cancel()
    if tasks:
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        except Exception:
            pass
    _BACKGROUND_TASKS.clear()
    try:
        store.flush_analytics()
    except Exception:
        pass
    try:
        store.flush_api_keys()
    except Exception:
        pass
    try:
        LOGIN_IMPORT_MANAGER.close_all()
    except Exception:
        pass
    engine.stop()
