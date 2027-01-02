"""账号池与任务存储（JSON 落盘，原子写）。"""
from __future__ import annotations

import copy
import datetime as _dt
import json
import logging
import math
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import uuid

from proxy import public_proxy

_LOG = logging.getLogger("muse2api")
_LOCK = threading.RLock()
_ACTIVE_TASK_STATUSES = frozenset({"queued", "processing", "pending", "running"})


class ActiveTaskError(Exception):
    """An active task must not be deleted from the task store."""


# 登录会话存在性检查；可用性仍须经上游认证（与 engine 一致）
# hatch_vml 是可选工作区令牌，缺失不能据此拒绝会话导入
ESSENTIAL_COOKIES = ("hatch_sess",)
ONE_TAP_COOKIE = "__Host-hatch_one_tap"
DEVICE_COOKIE = "hatch_native_auth_device"

# 登录态瞬时握手 cookie（仅在 /api/auth/native/* 10 分钟窗口内使用，落盘保存会残留负有效期垃圾）
EPHEMERAL_AUTH_COOKIES = frozenset({
    "hatch_native_auth_csrf",
    "hatch_native_auth_state",
    "hatch_native_auth_temp",
    "hatch_native_auth_save_login",
    "hatch_native_auth_provider_sso",
    "hatch_native_auth_provider_disclosure",
    "hatch_native_auth_provider_completion",
    "oauth_csrf_token",
    "hatch_post_login_oauth_url",
})

# One-Tap 静默免密续签提前量：
#   - hatch_sess 寿命 30 天（/api/session 仅续签 48h hatch_vml，不延长 hatch_sess），剩 <15 天提前续签
#   - hatch_native_auth_device 寿命 30 天，剩 <15 天提前续签
#   - __Host-hatch_one_tap 寿命 90 天，剩 <30 天提前续签
SESS_RENEW_THRESHOLD = 15 * 86400
DEVICE_RENEW_THRESHOLD = 15 * 86400
ONETAP_RENEW_THRESHOLD = 30 * 86400


def _const_eq(a: str, b: str) -> bool:
    return secrets.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


def _safe_int(v, default: int = 0, *, min_val: int | None = None,
              max_val: int | None = None) -> int:
    if isinstance(v, bool) or v is None:
        return default
    try:
        fv = float(v)
        if not math.isfinite(fv):
            return default
        iv = int(fv)
    except (TypeError, ValueError, OverflowError):
        return default
    if min_val is not None:
        iv = max(min_val, iv)
    if max_val is not None:
        iv = min(max_val, iv)
    return iv


def _reject_nonfinite(tok: str):
    raise ValueError(f"Non-finite JSON constant: {tok}")


def _is_pos(v) -> bool:
    return _safe_int(v, 0) > 0


def normalize_groups(raw) -> list[str]:
    """Normalize account/key group tags (lowercase, trimmed, deduplicated, max 20 tags)."""
    if raw is None:
        return []
    if isinstance(raw, str):
        items = re.split(r"[,，;；\s]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        items = [str(x) for x in raw]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        tag = str(item or "").strip().lower()[:32]
        if not tag or tag in seen:
            continue
        seen.add(tag)
        out.append(tag)
        if len(out) >= 20:
            break
    return out


def clean_auth_cookies(cookies: dict | None,
                       cookies_exp: dict | None = None) -> tuple[dict, dict]:
    """清理瞬时认证握手 cookie 与无效过期时间戳，保留有效业务及免密续签凭据。"""
    ck_src = cookies if isinstance(cookies, dict) else {}
    ce_src = cookies_exp if isinstance(cookies_exp, dict) else {}
    ck = {k: v for k, v in ck_src.items()
          if v and k not in EPHEMERAL_AUTH_COOKIES}
    ce = {k: _safe_int(v, 0) for k, v in ce_src.items()
          if _is_pos(v) and k not in EPHEMERAL_AUTH_COOKIES}
    return ck, ce


def needs_one_tap_renewal(cookies: dict | None,
                          cookies_exp: dict | None = None,
                          now: float | None = None) -> bool:
    """判断账号是否具备 __Host-hatch_one_tap 且已进入静默免密续签窗口。"""
    ck = cookies or {}
    if not ck.get(ONE_TAP_COOKIE):
        return False
    ce = cookies_exp or {}
    now_ts = int(time.time() if now is None else now)
    ot_exp = ce.get(ONE_TAP_COOKIE)
    if _is_pos(ot_exp) and int(ot_exp) <= now_ts:
        return False
    if not ck.get("hatch_sess"):
        return True
    sess_exp = ce.get("hatch_sess")
    if _is_pos(sess_exp) and (int(sess_exp) - now_ts) < SESS_RENEW_THRESHOLD:
        return True
    dev_exp = ce.get(DEVICE_COOKIE)
    if ck.get(DEVICE_COOKIE) and _is_pos(dev_exp) and (int(dev_exp) - now_ts) < DEVICE_RENEW_THRESHOLD:
        return True
    if _is_pos(ot_exp) and (int(ot_exp) - now_ts) < ONETAP_RENEW_THRESHOLD:
        return True
    return False


# hatch_vml 固定约 2 天（由 /api/session 续签），hatch_sess 固定 30 天（由 One-Tap 免密续签）。
# 账号实际可用截止时间取决于两者中较早到期的一条，避免 hatch_sess 临期时仍虚报「剩 48 小时」。
VML_TTL = 2 * 86400


def min_expiry(cookies_exp: dict | None) -> int | None:
    """核心 cookie 里最早过期的那个（通用兜底，不区分哪条决定寿命）。"""
    if not isinstance(cookies_exp, dict) or not cookies_exp:
        return None
    vals = []
    for name in ESSENTIAL_COOKIES:
        v = _safe_int(cookies_exp.get(name), 0)
        if v > 0:
            vals.append(v)
    if not vals:
        for v in cookies_exp.values():
            iv = _safe_int(v, 0)
            if iv > 0:
                vals.append(iv)
    return min(vals) if vals else None


def account_expiry(cookies_exp: dict | None,
                   base_ts: int | None = None) -> int | None:
    """账号实际失效时间。

    优先级：
      1) hatch_vml 的真实 expires（最准）；
      2) 拿不到就用 base_ts(导入/同步时刻) + VML_TTL 估算 —— 因为寿命就是 2 天；
      3) 都没有再退回核心 cookie 最早过期。
    """
    ce = cookies_exp if isinstance(cookies_exp, dict) else {}
    vml = _safe_int(ce.get("hatch_vml"), 0)
    sess = _safe_int(ce.get("hatch_sess"), 0)
    bt = _safe_int(base_ts, 0)
    if vml > 0:
        exp = vml
    elif bt > 0:
        exp = bt + VML_TTL
    else:
        exp = min_expiry(ce)
    if sess > 0:
        exp = min(exp, sess) if exp is not None else sess
    return exp


def _read(path: str, default):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            value = json.load(f, parse_constant=_reject_nonfinite)
        if isinstance(default, dict) and not isinstance(value, dict):
            raise ValueError("expected JSON object")
        if isinstance(default, list) and not isinstance(value, list):
            raise ValueError("expected JSON array")
        return value
    except (OSError, ValueError) as exc:
        try:
            backup = f"{path}.corrupt-{int(time.time())}"
            shutil.copy2(path, backup)
            _LOG.error("存储文件 %s 损坏（%s），已备份到 %s 并回退空数据", path, type(exc).__name__, backup)
        except OSError:
            _LOG.error("存储文件 %s 损坏且备份失败（%s）", path, type(exc).__name__)
        return default


def _write(path: str, obj):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d)
    f_obj = None
    try:
        f_obj = os.fdopen(fd, "w", encoding="utf-8")
        with f_obj:
            json.dump(obj, f_obj, ensure_ascii=False, indent=1, allow_nan=False)
            f_obj.flush()
            os.fsync(f_obj.fileno())
        if os.name != "nt":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        for _attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if os.name != "nt" or _attempt == 4:
                    raise
                time.sleep(0.02 * (_attempt + 1))
    except Exception:
        if f_obj is None:
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


_TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)(?:\|([^}]*))?\s*\}\}")


def extract_template_vars(prompt: str) -> list[dict]:
    """Extract unique {{var}} / {{var|default}} placeholders in order."""
    seen: set[str] = set()
    out: list[dict] = []
    for m in _TEMPLATE_VAR_RE.finditer(str(prompt or "")):
        name = m.group(1)
        if name in seen:
            continue
        seen.add(name)
        has_default = m.group(2) is not None
        default_val = m.group(2).strip() if has_default else ""
        out.append({"name": name, "default": default_val, "required": not has_default})
    return out


def render_template_prompt(prompt: str, variables: dict | None = None) -> tuple[str, list[str]]:
    """Substitute {{var}} / {{var|default}} placeholders; return (rendered, missing_names)."""
    vals = variables if isinstance(variables, dict) else {}
    missing: list[str] = []
    seen_missing: set[str] = set()

    def _sub(match: re.Match) -> str:
        name = match.group(1)
        has_default = match.group(2) is not None
        default_val = match.group(2).strip() if has_default else ""
        if name in vals and vals[name] is not None and str(vals[name]).strip() != "":
            return str(vals[name])
        if has_default:
            return default_val
        if name not in seen_missing:
            seen_missing.add(name)
            missing.append(name)
        return match.group(0)

    rendered = _TEMPLATE_VAR_RE.sub(_sub, str(prompt or ""))
    return rendered, missing


def _percentile(samples: list[int], pct: float) -> int:
    if not samples:
        return 0
    s = sorted(samples)
    if len(s) == 1:
        return int(s[0])
    rank = (pct / 100.0) * (len(s) - 1)
    lo = int(rank)
    hi = min(len(s) - 1, lo + 1)
    frac = rank - lo
    return int(round(s[lo] + (s[hi] - s[lo]) * frac))


_DEFAULT_TEMPLATES: tuple[dict, ...] = (
    {
        "id": "tpl_builtin_chat_review",
        "name": "代码审查专家",
        "kind": "chat",
        "prompt": "请从安全性、边界条件、性能与可读性四个维度审查下面的代码，并给出可直接替换的最小修改建议：",
        "model": "muse-spark",
        "size": "",
        "duration": None,
        "tags": ["coding", "review"],
        "builtin": True,
    },
    {
        "id": "tpl_builtin_chat_translate",
        "name": "中英技术润色",
        "kind": "chat",
        "prompt": "请将以下内容准确翻译并润色为地道、简洁的英文技术文档风格，保留所有代码标识与专有名词：",
        "model": "muse-spark",
        "size": "",
        "duration": None,
        "tags": ["writing", "translate"],
        "builtin": True,
    },
    {
        "id": "tpl_builtin_img_product",
        "name": "极简电商主图",
        "kind": "image",
        "prompt": "极简北欧风商业摄影，柔和自然侧逆光，浅米灰微水泥台面，超高质感景深，干净留白构图，无多余文字水印，8K 产品级细节",
        "model": "muse-image-2.0",
        "size": "1:1",
        "duration": None,
        "tags": ["commercial", "product"],
        "builtin": True,
    },
    {
        "id": "tpl_builtin_img_poster",
        "name": "赛博朋克海报",
        "kind": "image",
        "prompt": "赛博朋克雨夜霓虹都市街道，湿润沥青路面反射青紫光影，电影级广角构图，强对比体积雾，超精细科幻质感海报",
        "model": "muse-image-2.0",
        "size": "3:4",
        "duration": None,
        "tags": ["poster", "cyberpunk"],
        "builtin": True,
    },
    {
        "id": "tpl_builtin_vid_cinematic",
        "name": "电影感推进镜头",
        "kind": "video",
        "prompt": "黄金时刻柔和逆光，缓慢平稳的电影级 dolly-in 推进运镜，微风吹动发丝与衣角，自然环境光影流动，搭配轻柔写实环境音",
        "model": "muse-video-2.0",
        "size": "16:9",
        "duration": 5,
        "tags": ["cinematic", "camera"],
        "builtin": True,
    },
    {
        "id": "tpl_builtin_vid_loop",
        "name": "产品微动展示",
        "kind": "video",
        "prompt": "暗调摄影棚环绕慢速运镜展示产品质感，细微金属高光扫过表面，浅景深虚化背景，节奏平稳适合社媒展示",
        "model": "muse-video-2.0",
        "size": "9:16",
        "duration": 5,
        "tags": ["product", "shorts"],
        "builtin": True,
    },
)


class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self._last_task_disk_write = 0.0
        raw_accs = _read(cfg.accounts_file, [])
        self.accounts: list[dict] = [a for a in raw_accs if isinstance(a, dict) and a.get("id")]
        for a in self.accounts:
            ck, ce = clean_auth_cookies(a.get("cookies"), a.get("cookies_exp"))
            a["cookies"] = ck
            a["cookies_exp"] = ce
            if _is_pos(ce.get("hatch_vml")) or _is_pos(ce.get("hatch_sess")):
                a["expires_at"] = account_expiry(
                    ce, a.get("expiry_anchor") or a.get("created_at"))
        raw_tasks = _read(cfg.tasks_file, {})
        self.tasks: dict[str, dict] = {
            str(k): v for k, v in raw_tasks.items() if isinstance(v, dict)
        }
        self._api_keys_file = getattr(
            cfg, "api_keys_file",
            os.path.join(os.path.dirname(cfg.accounts_file), "api_keys.json"),
        )
        raw_ak = _read(self._api_keys_file, [])
        self.api_keys: list[dict] = [k for k in raw_ak if isinstance(k, dict) and k.get("id")]
        self._last_apikey_disk_write = 0.0
        self._apikey_dirty = False
        self._webhook_file = getattr(
            cfg, "webhook_file",
            os.path.join(os.path.dirname(cfg.accounts_file), "webhook.json"),
        )
        raw_wh = _read(self._webhook_file, {})
        self.webhook: dict = raw_wh if isinstance(raw_wh, dict) else {}
        base_data = os.path.dirname(cfg.accounts_file)
        self._proxies_file = getattr(cfg, "proxies_file", os.path.join(base_data, "proxies.json"))
        raw_px = _read(self._proxies_file, [])
        self.proxies: list[dict] = [p for p in raw_px if isinstance(p, dict) and p.get("id")]
        self._analytics_file = getattr(cfg, "analytics_file", os.path.join(base_data, "analytics.json"))
        raw_an = _read(self._analytics_file, {"daily": {}, "hourly": {}})
        self.analytics: dict = raw_an if isinstance(raw_an, dict) else {"daily": {}, "hourly": {}}
        if not isinstance(self.analytics.get("daily"), dict):
            self.analytics["daily"] = {}
        if not isinstance(self.analytics.get("hourly"), dict):
            self.analytics["hourly"] = {}
        self._last_analytics_disk_write = 0.0
        self._analytics_dirty = False
        self._media_meta_file = getattr(cfg, "media_meta_file", os.path.join(base_data, "media_meta.json"))
        raw_mm = _read(self._media_meta_file, {})
        self.media_meta: dict[str, dict] = {
            str(k): v for k, v in raw_mm.items() if isinstance(v, dict)
        }
        self._maintenance_file = getattr(cfg, "maintenance_file", os.path.join(base_data, "maintenance.json"))
        raw_mt = _read(self._maintenance_file, {})
        self.maintenance: dict = raw_mt if isinstance(raw_mt, dict) else {}
        self._s3_file = getattr(cfg, "s3_file", os.path.join(base_data, "s3.json"))
        raw_s3 = _read(self._s3_file, {})
        self.s3: dict = raw_s3 if isinstance(raw_s3, dict) else {}
        self._nodes_file = getattr(cfg, "nodes_file", os.path.join(base_data, "nodes.json"))
        raw_nd = _read(self._nodes_file, [])
        self.nodes: list[dict] = [n for n in raw_nd if isinstance(n, dict) and n.get("id")]
        self._templates_file = getattr(cfg, "templates_file", os.path.join(base_data, "templates.json"))
        raw_tpl = _read(self._templates_file, [])
        self.templates: list[dict] = [t for t in raw_tpl if isinstance(t, dict) and t.get("id")]
        self._model_aliases_file = getattr(cfg, "model_aliases_file", os.path.join(base_data, "model_aliases.json"))
        raw_ma = _read(self._model_aliases_file, {})
        self.model_aliases: dict[str, str] = (
            {str(k).strip().lower(): str(v).strip().lower() for k, v in raw_ma.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(raw_ma, dict) else {}
        )
        self.seed_video_history_from_tasks()

    # ---------- 账号 ----------
    def add_account(self, cookies: dict, label: str = "",
                    cookies_exp: dict | None = None,
                    proxy: dict | None = None,
                    groups: list[str] | str | None = None,
                    priority: int = 0,
                    preferred_kinds: list[str] | None = None,
                    muse_uid: str | None = None) -> dict:
        with _LOCK:
            aid = uuid.uuid4().hex[:12]
            ck, exp = clean_auth_cookies(cookies, cookies_exp)
            now = int(time.time())
            pref = [str(x).strip().lower() for x in (preferred_kinds or []) if str(x).strip().lower() in ("chat", "image", "video")]
            acc = {"id": aid, "label": label or aid, "cookies": ck,
                   "cookies_exp": exp, "expires_at": account_expiry(exp, now),
                   "expiry_anchor": None,
                   "groups": normalize_groups(groups),
                   "priority": _safe_int(priority, 0, min_val=-10, max_val=100),
                   "preferred_kinds": list(dict.fromkeys(pref)),
                   "muse_uid": str(muse_uid or "").strip()[:64],
                   "enabled": True, "created_at": now,
                   "last_used": None, "last_keepalive": None, "use_count": 0,
                   "ok": None, "note": "", "synced_at": None}
            if proxy is not None:
                acc["proxy"] = copy.deepcopy(proxy)
            self.accounts.append(acc)
            _write(self.cfg.accounts_file, self.accounts)
            return acc

    @staticmethod
    def public_account(account: dict) -> dict:
        item = {k: copy.deepcopy(v) for k, v in account.items() if k not in ("cookies", "proxy")}
        item["proxy"] = public_proxy(account.get("proxy"))
        item["cookie_count"] = len(account.get("cookies", {}))
        item["groups"] = list(account.get("groups") or [])
        return item

    def account_ids_for_groups(self, groups: list[str] | set[str]) -> set[str]:
        target = set(normalize_groups(list(groups)))
        if not target:
            return set()
        with _LOCK:
            return {
                a["id"] for a in self.accounts
                if target.intersection(normalize_groups(a.get("groups")))
            }

    def list_accounts(self) -> list[dict]:
        with _LOCK:
            now = int(time.time())
            out = []
            for a in self.accounts:
                item = self.public_account(a)
                ck = a.get("cookies") if isinstance(a.get("cookies"), dict) else {}
                ce = a.get("cookies_exp") if isinstance(a.get("cookies_exp"), dict) else {}
                if _is_pos(ce.get("hatch_vml")) or _is_pos(ce.get("hatch_sess")):
                    item["expires_at"] = account_expiry(
                        ce, a.get("expiry_anchor") or a.get("created_at"))
                item["vml_expires_at"] = _safe_int(ce.get("hatch_vml"), 0) or None
                item["sess_expires_at"] = _safe_int(ce.get("hatch_sess"), 0) or None
                item["onetap_expires_at"] = _safe_int(ce.get(ONE_TAP_COOKIE), 0) or None
                item["device_expires_at"] = _safe_int(ce.get(DEVICE_COOKIE), 0) or None
                ot_exp = _safe_int(ce.get(ONE_TAP_COOKIE), 0)
                item["one_tap_ready"] = bool(ck.get(ONE_TAP_COOKIE)) and (
                    ot_exp <= 0 or ot_exp > now
                )
                item["one_tap_due"] = needs_one_tap_renewal(ck, ce, now)
                item["cookie_count"] = len(ck)
                item["essential_ok"] = all(ck.get(n) for n in ESSENTIAL_COOKIES)
                # 有效期是 hatch_vml 的实测 expires，还是按「2 天寿命」推算的
                item["expires_estimated"] = not _is_pos(ce.get("hatch_vml"))
                vts = self._prune_video_ts(a, now)
                v_until = _safe_int(a.get("video_cooldown_until"), 0)
                item["video_24h_count"] = len(vts)
                item["video_next_slot_at"] = (min(vts) + 86400) if vts else None
                item["video_cooldown_until"] = v_until if v_until > now else None
                item["video_cooldown_left"] = max(0, v_until - now)
                item["video_cooldown_reason"] = (a.get("video_cooldown_reason") or "") if v_until > now else ""
                c_until = _safe_int(a.get("circuit_open_until"), 0)
                item["health_score"] = self.account_health_score(a, now)
                item["consecutive_failures"] = _safe_int(a.get("consecutive_failures"), 0)
                item["circuit_open_until"] = c_until if c_until > now else None
                item["circuit_open_left"] = max(0, c_until - now)
                item["circuit_reason"] = (a.get("circuit_reason") or "") if c_until > now else ""
                item["avg_latency_ms"] = _safe_int(a.get("avg_latency_ms"), 0)
                ev_raw = a.get("health_events")
                item["health_events"] = copy.deepcopy(ev_raw[-10:]) if isinstance(ev_raw, list) else []
                item["priority"] = _safe_int(a.get("priority"), 0)
                pk_raw = a.get("preferred_kinds")
                item["preferred_kinds"] = list(pk_raw) if isinstance(pk_raw, list) else []
                item["has_muse_uid"] = bool(a.get("muse_uid"))
                out.append(item)
            return out

    def delete_account(self, aid: str) -> bool:
        with _LOCK:
            n = len(self.accounts)
            self.accounts = [a for a in self.accounts if a["id"] != aid]
            changed = len(self.accounts) != n
            if changed:
                _write(self.cfg.accounts_file, self.accounts)
            return changed

    VIDEO_WINDOW_SEC = 86400
    CIRCUIT_BREAKER_THRESHOLD = 3
    CIRCUIT_BREAKER_COOLDOWN_SEC = 600
    VIDEO_WEEKLY_COOLDOWN_SEC = 7 * 86400  # 命中过去/最近 7 天视频额度上限时冷却 7 天
    VIDEO_REGION_COOLDOWN_SEC = 12 * 3600  # 命中账号/出口地区不支持视频生成时冷却 12 小时（改代理自动解除）
    VIDEO_QUOTA_MIN_COOLDOWN = 1800      # 至少冷却 30 分钟
    VIDEO_QUOTA_MAX_COOLDOWN = 6 * 3600  # 普通 24h 额度单次最长冷却 6 小时后自动复探
    VIDEO_QUOTA_BUFFER_SEC = 300         # 超过 24h 最旧记录再多留 5 分钟缓冲
    VIDEO_TIMEOUT_SHORT_COOLDOWN = 1200  # 新号偶发超时冷却 20 分钟
    VIDEO_TIMEOUT_HIGH_USAGE = 25        # 24h 已跑 >=25 条再超时视为大概率额度满

    _WEEKLY_QUOTA_RE = re.compile(
        r"(?:过去|最近|近|滚动)?\s*7\s*天|一周|本周|每周|"
        r"(?:past|last|rolling)\s*7\s*days?|\b7[\s-]*days?\b|\bweekly\b",
        re.I,
    )
    _QUOTA_TEXT_RE = re.compile(
        r"额度已达|达(?:到)?[^。！？!?\n]{0,16}上限|额度[^。！？!?\n]{0,12}(?:耗尽|用完|用尽|上限|已满|不足)|"
        r"限额|耗尽|用完|budget_exhausted|limit\s*(?:reached|已用完|用完)|quota\s*(?:exhausted|exceeded|reached)",
        re.I,
    )

    @classmethod
    def is_weekly_video_quota_reason(cls, reason: str) -> bool:
        return bool(reason and cls._WEEKLY_QUOTA_RE.search(reason))

    _REGION_VIDEO_RE = re.compile(
        r"(?:国家|(?:所在|当前)[^。！？!?\n]{0,8}地区)[^。！？!?\n]{0,28}(?:不支持|不提供|不可用|暂不支持|未开放|无法使用)|"
        r"返回(?:了)?地区限制|地区(?:受限|限制)|"
        r"\b(?:country|region)\b[^.\n]{0,48}\b(?:not\s+(?:supported|available)|unavailable|unsupported|restricted)\b|"
        r"\b(?:not\s+(?:supported|available)|unavailable)\s+in\s+(?:your\s+|this\s+)?(?:country|region)\b",
        re.I,
    )

    @classmethod
    def is_region_video_reason(cls, reason: str) -> bool:
        return bool(reason and cls._REGION_VIDEO_RE.search(reason))

    @staticmethod
    def format_cooldown_wake(until: int, now: int | None = None) -> str:
        cur = int(now if now is not None else time.time())
        fmt = "%m-%d %H:%M" if (until - cur) >= 20 * 3600 else "%H:%M"
        return time.strftime(fmt, time.localtime(until))

    @classmethod
    def _prune_video_ts(cls, acc: dict, now: float | None = None) -> list[int]:
        cur = int(now if now is not None else time.time())
        cutoff = cur - cls.VIDEO_WINDOW_SEC
        raw = acc.get("video_timestamps") or []
        cleaned = []
        if isinstance(raw, list):
            for x in raw:
                if isinstance(x, bool) or not isinstance(x, (int, float)):
                    continue
                if not math.isfinite(x):
                    continue
                iv = int(x)
                if iv > cutoff:
                    cleaned.append(iv)
        return sorted(cleaned)

    @staticmethod
    def _weekly_reset_ts(acc: dict) -> int:
        """Parse the account quota snapshot's weekly reset date to a timestamp."""
        quota = acc.get("quota")
        if not isinstance(quota, dict):
            return 0
        text = str(quota.get("weekly_reset") or "").strip()
        if not text:
            return 0
        text = text.rstrip(".")
        now_dt = _dt.datetime.now()
        m_cn = re.search(r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日?", text)
        if m_cn:
            month_i, day_i = int(m_cn.group(2)), int(m_cn.group(3))
            if m_cn.group(1):
                try:
                    parsed = _dt.datetime(int(m_cn.group(1)), month_i, day_i)
                except ValueError:
                    return 0
            else:
                try:
                    parsed = _dt.datetime(2024, month_i, day_i)
                except ValueError:
                    return 0
                try:
                    parsed = parsed.replace(year=now_dt.year)
                except ValueError:
                    yr = now_dt.year + 1
                    while not (yr % 4 == 0 and (yr % 100 != 0 or yr % 400 == 0)):
                        yr += 1
                    parsed = parsed.replace(year=yr)
                if (now_dt - parsed).days > 1:
                    yr = now_dt.year + 1
                    try:
                        parsed = parsed.replace(year=yr)
                    except ValueError:
                        while not (yr % 4 == 0 and (yr % 100 != 0 or yr % 400 == 0)):
                            yr += 1
                        parsed = parsed.replace(year=yr)
            if parsed.date() == now_dt.date() and parsed <= now_dt:
                parsed = parsed.replace(hour=23, minute=59, second=59)
            return int(parsed.timestamp())
        fmts = ("%b %d, %Y", "%B %d, %Y", "%b %d", "%B %d",
                "%Y-%m-%d", "%Y/%m/%d", "%m-%d", "%m/%d")
        for fmt in fmts:
            try:
                if "%Y" not in fmt:
                    parsed = _dt.datetime.strptime(f"2024 {text}", f"%Y {fmt}")
                else:
                    parsed = _dt.datetime.strptime(text, fmt)
            except ValueError:
                continue
            if "%Y" not in fmt:
                try:
                    parsed = parsed.replace(year=now_dt.year)
                except ValueError:
                    # Leap-day label in a non-leap year: use next leap year.
                    yr = now_dt.year + 1
                    while not (yr % 4 == 0 and (yr % 100 != 0 or yr % 400 == 0)):
                        yr += 1
                    parsed = parsed.replace(year=yr)
                if (now_dt - parsed).days > 1:
                    yr = now_dt.year + 1
                    try:
                        parsed = parsed.replace(year=yr)
                    except ValueError:
                        while not (yr % 4 == 0 and (yr % 100 != 0 or yr % 400 == 0)):
                            yr += 1
                        parsed = parsed.replace(year=yr)
            if parsed.date() == now_dt.date() and parsed <= now_dt:
                parsed = parsed.replace(hour=23, minute=59, second=59)
            return int(parsed.timestamp())
        return 0

    def is_video_cooling(self, acc: dict, now: float | None = None) -> bool:
        cur = now if now is not None else time.time()
        return (acc.get("video_cooldown_until") or 0) > cur

    def earliest_video_cooldown(self, exclude_ids: set[str] | None = None,
                                allowed_ids: set[str] | list[str] | None = None) -> int | None:
        with _LOCK:
            now = int(time.time())
            excl = set(exclude_ids or [])
            allowed = set(allowed_ids) if allowed_ids is not None else None
            live = [a for a in self.accounts
                    if a.get("enabled", True) and a.get("cookies")
                    and a.get("ok") is not False and a["id"] not in excl
                    and (allowed is None or a["id"] in allowed)]
            if not live:
                return None
            if any(_safe_int(a.get("video_cooldown_until"), 0, min_val=0) <= now for a in live):
                return 0
            return min(_safe_int(a.get("video_cooldown_until"), 0, min_val=0) for a in live)

    def has_non_cooling_video_account(self, exclude_ids: set[str] | None = None,
                                      allowed_ids: set[str] | list[str] | None = None) -> bool:
        with _LOCK:
            now = time.time()
            excl = set(exclude_ids or [])
            allowed = set(allowed_ids) if allowed_ids is not None else None
            return any(
                a.get("enabled", True) and a.get("cookies")
                and a.get("ok") is not False
                and a["id"] not in excl
                and (allowed is None or a["id"] in allowed)
                and _safe_int(a.get("video_cooldown_until"), 0, min_val=0) <= now
                for a in self.accounts
            )

    def record_video_success(self, aid: str) -> int:
        with _LOCK:
            now = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    vts = self._prune_video_ts(a, now)
                    vts.append(now)
                    a["video_timestamps"] = vts
                    a["video_cooldown_until"] = 0
                    a["video_cooldown_reason"] = ""
                    a["video_quota_streak"] = 0
                    a["video_timeout_streak"] = 0
                    break
            _write(self.cfg.accounts_file, self.accounts)
            return now

    def mark_video_cooldown(self, aid: str, reason: str, mode: str = "quota") -> int:
        with _LOCK:
            now = int(time.time())
            until = now + self.VIDEO_QUOTA_MIN_COOLDOWN
            for a in self.accounts:
                if a["id"] != aid:
                    continue
                vts = self._prune_video_ts(a, now)
                a["video_timestamps"] = vts
                rolling_wake = (min(vts) + self.VIDEO_WINDOW_SEC + self.VIDEO_QUOTA_BUFFER_SEC) if vts else 0

                is_weekly = (mode == "weekly") or (mode == "quota" and self.is_weekly_video_quota_reason(reason))
                if mode == "region":
                    until = now + self.VIDEO_REGION_COOLDOWN_SEC
                elif is_weekly:
                    streak = _safe_int(a.get("video_quota_streak"), 0, min_val=0) + 1
                    a["video_quota_streak"] = streak
                    reset_ts = self._weekly_reset_ts(a)
                    if reset_ts and reset_ts > now:
                        until = max(now + self.VIDEO_QUOTA_MIN_COOLDOWN,
                                    min(reset_ts, now + self.VIDEO_WEEKLY_COOLDOWN_SEC))
                    else:
                        until = now + self.VIDEO_WEEKLY_COOLDOWN_SEC
                elif mode == "quota":
                    streak = _safe_int(a.get("video_quota_streak"), 0, min_val=0) + 1
                    a["video_quota_streak"] = streak
                    esc = (3600, 7200, 14400, 21600)[min(streak - 1, 3)]
                    if streak == 1 and rolling_wake > now:
                        until = max(now + self.VIDEO_QUOTA_MIN_COOLDOWN,
                                    min(rolling_wake, now + self.VIDEO_QUOTA_MAX_COOLDOWN))
                    else:
                        cand = max(now + esc, rolling_wake) if rolling_wake > now else (now + esc)
                        until = min(cand, now + self.VIDEO_QUOTA_MAX_COOLDOWN)
                else:
                    t_streak = _safe_int(a.get("video_timeout_streak"), 0, min_val=0) + 1
                    a["video_timeout_streak"] = t_streak
                    if len(vts) >= self.VIDEO_TIMEOUT_HIGH_USAGE or t_streak >= 2:
                        if rolling_wake > now:
                            until = max(now + 3600, min(rolling_wake, now + self.VIDEO_QUOTA_MAX_COOLDOWN))
                        else:
                            until = now + (3600 if t_streak == 1 else 7200)
                    else:
                        until = now + self.VIDEO_TIMEOUT_SHORT_COOLDOWN

                a["video_cooldown_until"] = int(until)
                a["video_cooldown_reason"] = (reason or "")[:200]
                wake_str = self.format_cooldown_wake(int(until), now)
                if mode == "region":
                    tag = "地区受限冷却"
                elif is_weekly:
                    tag = "7天额度冷却"
                elif mode == "quota":
                    tag = "额度冷却"
                else:
                    tag = "超时冷却"
                a["ok"] = True
                a["note"] = f"⏳ 视频{tag}至 {wake_str}（24h已出 {len(vts)} 条）: {(reason or '')[:140]}"
                a["checked_at"] = now
                break
            _write(self.cfg.accounts_file, self.accounts)
            return int(until)

    def clear_all_video_cooldowns(self) -> int:
        """Clear active video cooldowns across all accounts; returns number cleared."""
        with _LOCK:
            now = int(time.time())
            cleared = 0
            for a in self.accounts:
                if _safe_int(a.get("video_cooldown_until"), 0, min_val=0) > now:
                    a["video_cooldown_until"] = 0
                    a["video_cooldown_reason"] = ""
                    a["video_quota_streak"] = 0
                    a["video_timeout_streak"] = 0
                    a["video_cooldown_cleared_at"] = now
                    if (a.get("note") or "").startswith("⏳ 视频"):
                        a["note"] = "已手动解除视频冷却"
                    cleared += 1
            if cleared:
                _write(self.cfg.accounts_file, self.accounts)
            return cleared

    def clear_video_cooldown(self, aid: str) -> bool:
        with _LOCK:
            now = int(time.time())
            changed = False
            for a in self.accounts:
                if a["id"] == aid:
                    a["video_cooldown_until"] = 0
                    a["video_cooldown_reason"] = ""
                    a["video_quota_streak"] = 0
                    a["video_timeout_streak"] = 0
                    a["video_cooldown_cleared_at"] = now
                    if (a.get("note") or "").startswith("⏳ 视频"):
                        a["note"] = "已手动解除视频冷却"
                    changed = True
                    break
            if changed:
                _write(self.cfg.accounts_file, self.accounts)
            return changed

    def seed_video_history_from_tasks(self):
        """启动时从历史 tasks.json 自动回填各账号滚动 24h 视频次数与冷却状态。"""
        with _LOCK:
            now = int(time.time())
            cutoff = now - self.VIDEO_WINDOW_SEC
            by_acc_ok: dict[str, list[tuple[int, int]]] = {}
            by_acc_latest: dict[str, dict] = {}
            tasks_iter = self.tasks.values() if isinstance(self.tasks, dict) else (self.tasks or [])
            for t in tasks_iter:
                if not isinstance(t, dict) or t.get("kind") != "video":
                    continue
                aid = t.get("account")
                if not aid:
                    continue
                created = int(t.get("created_at") or 0)
                ts = int(t.get("video_completed_at") or t.get("updated_at") or created)
                st = t.get("status")
                if st == "completed" and ts > cutoff:
                    by_acc_ok.setdefault(aid, []).append((ts, created))
                if st not in ("completed", "failed"):
                    continue
                err_s = str(t.get("error") or "")
                if st == "failed" and any(ign in err_s for ign in ("服务重启中断", "已取消", "另一路并行生成已先出片")):
                    continue
                prev = by_acc_latest.get(aid)
                if prev is None or ts > int(prev.get("video_completed_at") or prev.get("updated_at") or prev.get("created_at") or 0):
                    by_acc_latest[aid] = t

            changed = False
            for a in self.accounts:
                aid = a["id"]
                existing = self._prune_video_ts(a, now)
                # Match each success once. Older versions also seeded created_at.
                # Preserve unrelated events and distinct jobs finishing the same second.
                successes = sorted(by_acc_ok.get(aid, []))
                merged = [end for end, _ in successes]
                unmatched = list(existing)
                for end in merged:
                    if end in unmatched:
                        unmatched.remove(end)
                    else:
                        # Pre-1.6.18 completion was recorded just before updated_at.
                        near = next((v for v in reversed(unmatched) if end - 5 <= v < end), None)
                        if near is not None:
                            unmatched.remove(near)
                for end, start in successes:
                    if start < end - 5 and start in unmatched and start not in merged:
                        unmatched.remove(start)
                merged = sorted(merged + unmatched)
                if merged != (a.get("video_timestamps") or []):
                    a["video_timestamps"] = merged
                    changed = True

                cleared_at = int(a.get("video_cooldown_cleared_at") or 0)
                cur_until = int(a.get("video_cooldown_until") or 0)

                latest = by_acc_latest.get(aid)
                if latest and latest.get("status") == "failed":
                    fts = int(latest.get("updated_at") or latest.get("created_at") or 0)
                    err_txt = str(latest.get("error") or "")
                    weekly = err_txt.startswith("视频周额度已耗尽")
                    is_quota = weekly or (bool(self._QUOTA_TEXT_RE.search(err_txt)) and "已恢复" not in err_txt)
                    is_weekly = weekly or (is_quota and self.is_weekly_video_quota_reason(err_txt))
                    is_hi_timeout = ("等待生成超时" in err_txt and len(merged) >= self.VIDEO_TIMEOUT_HIGH_USAGE)
                    if is_weekly and now - fts <= self.VIDEO_WEEKLY_COOLDOWN_SEC and fts > cleared_at:
                        already_served = (fts <= cur_until <= now)
                        reset_ts = self._weekly_reset_ts(a)
                        reset_passed = bool(reset_ts and fts < reset_ts <= now)
                        if not already_served and not reset_passed:
                            until = fts + self.VIDEO_WEEKLY_COOLDOWN_SEC
                            if reset_ts and reset_ts > now:
                                until = max(now + self.VIDEO_QUOTA_MIN_COOLDOWN, min(reset_ts, until))
                            if until > now and (cur_until < fts or (cur_until > now and cur_until < until - 60)):
                                a["video_cooldown_until"] = int(until)
                                a["video_cooldown_reason"] = err_txt[:200]
                                a["video_quota_streak"] = max(1, _safe_int(a.get("video_quota_streak"), 0))
                                wake_str = self.format_cooldown_wake(int(until), now)
                                a["note"] = f"⏳ 视频7天额度冷却至 {wake_str}（24h已出 {len(merged)} 条）: {err_txt[:130]}"
                                cur_until = int(until)
                                changed = True
                    elif now - fts <= 6 * 3600 and fts > cleared_at and cur_until < fts:
                        if is_quota or is_hi_timeout:
                            rolling_wake = (min(merged) + self.VIDEO_WINDOW_SEC + self.VIDEO_QUOTA_BUFFER_SEC) if merged else 0
                            until = max(fts + self.VIDEO_QUOTA_MIN_COOLDOWN,
                                        min(rolling_wake, fts + self.VIDEO_QUOTA_MAX_COOLDOWN)) if rolling_wake > now else (fts + 2 * 3600)
                            if until > now:
                                a["video_cooldown_until"] = int(until)
                                a["video_cooldown_reason"] = err_txt[:200]
                                a["video_quota_streak"] = max(1, _safe_int(a.get("video_quota_streak"), 0))
                                wake_str = self.format_cooldown_wake(int(until), now)
                                a["note"] = f"⏳ 视频额度冷却至 {wake_str}（24h已出 {len(merged)} 条）: {err_txt[:130]}"
                                cur_until = int(until)
                                changed = True

                # 若账号自身已记录 7 天限额冷却原因（例如任务内换号成功未落入 tasks.json 失败项），
                # 且旧版本只给了 <=6h 冷却，则升级补足至 7 天。
                saved_reason = str(a.get("video_cooldown_reason") or "")
                checked_at = _safe_int(a.get("checked_at"), 0)
                if (saved_reason and self.is_weekly_video_quota_reason(saved_reason)
                        and self._QUOTA_TEXT_RE.search(saved_reason)
                        and checked_at > cleared_at and now - checked_at <= self.VIDEO_WEEKLY_COOLDOWN_SEC):
                    # 若在 checked_at 之后有成功视频，说明额度已恢复，不重复冷却
                    newest_ok = max(merged) if merged else 0
                    already_served_chk = (checked_at <= cur_until <= now)
                    reset_ts = self._weekly_reset_ts(a)
                    reset_passed_chk = bool(reset_ts and checked_at < reset_ts <= now)
                    if newest_ok <= checked_at and not already_served_chk and not reset_passed_chk:
                        until = checked_at + self.VIDEO_WEEKLY_COOLDOWN_SEC
                        if reset_ts and reset_ts > now:
                            until = max(now + self.VIDEO_QUOTA_MIN_COOLDOWN, min(reset_ts, until))
                        if until > now and (cur_until < checked_at or (cur_until > now and cur_until < until - 60)):
                            a["video_cooldown_until"] = int(until)
                            a["video_quota_streak"] = max(1, _safe_int(a.get("video_quota_streak"), 0))
                            wake_str = self.format_cooldown_wake(int(until), now)
                            a["note"] = f"⏳ 视频7天额度冷却至 {wake_str}（24h已出 {len(merged)} 条）: {saved_reason[:130]}"
                            changed = True
            if changed:
                _write(self.cfg.accounts_file, self.accounts)

    @staticmethod
    def _account_proxy_key(acc: dict) -> str:
        pr = acc.get("proxy")
        if isinstance(pr, dict):
            srv = str(pr.get("server") or pr.get("url") or "").strip().lower()
            return srv or "__direct__"
        if isinstance(pr, str) and pr.strip():
            return pr.strip().lower()
        return "__direct__"

    @staticmethod
    def account_health_score(acc: dict, now: float | None = None) -> int:
        cur = now if now is not None else time.time()
        raw_hist = acc.get("health_history") or []
        valid = [
            1 if (x if isinstance(x, bool) else _safe_int(x, 0)) else 0
            for x in (raw_hist[-10:] if isinstance(raw_hist, list) else [])
            if isinstance(x, (int, float, bool)) and (isinstance(x, bool) or math.isfinite(x))
        ]
        score = int(round((sum(valid) / len(valid)) * 100)) if valid else 100
        if _safe_int(acc.get("circuit_open_until"), 0) > cur:
            score = max(0, score - 30)
        if acc.get("ok") is False:
            score = min(score, 20)
        return max(0, min(100, score))

    def record_account_outcome(self, aid: str, ok: bool, latency_ms: int | None = None,
                               reason: str = "") -> dict | None:
        with _LOCK:
            now = int(time.time())
            for a in self.accounts:
                if a["id"] != aid:
                    continue
                raw_hist = a.get("health_history") or []
                hist = [
                    1 if (x if isinstance(x, bool) else _safe_int(x, 0)) else 0
                    for x in (raw_hist if isinstance(raw_hist, list) else [])
                    if isinstance(x, (int, float, bool)) and (isinstance(x, bool) or math.isfinite(x))
                ]
                hist.append(1 if ok else 0)
                a["health_history"] = hist[-10:]
                lat_safe = _safe_int(latency_ms, 0, min_val=0)
                evs = list(a.get("health_events") or [])
                evs.append({
                    "ts": now,
                    "ok": bool(ok),
                    "latency_ms": lat_safe,
                    "reason": ("" if ok else str(reason or ""))[:140],
                })
                a["health_events"] = evs[-10:]
                if lat_safe > 0:
                    prev_lat = float(_safe_int(a.get("avg_latency_ms"), 0, min_val=0))
                    a["avg_latency_ms"] = int(round(lat_safe if prev_lat <= 0 else (prev_lat * 0.7 + lat_safe * 0.3)))
                if ok:
                    a["consecutive_failures"] = 0
                    a["circuit_open_until"] = 0
                    a["circuit_reason"] = ""
                else:
                    cf = _safe_int(a.get("consecutive_failures"), 0, min_val=0) + 1
                    a["consecutive_failures"] = cf
                    if cf >= self.CIRCUIT_BREAKER_THRESHOLD:
                        a["circuit_open_until"] = now + self.CIRCUIT_BREAKER_COOLDOWN_SEC
                        a["circuit_reason"] = (reason or "连续失败触发熔断")[:160]
                _write(self.cfg.accounts_file, self.accounts)
                return copy.deepcopy(a)
            return None

    def clear_circuit_breaker(self, aid: str) -> bool:
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    a["consecutive_failures"] = 0
                    a["circuit_open_until"] = 0
                    a["circuit_reason"] = ""
                    _write(self.cfg.accounts_file, self.accounts)
                    return True
            return False

    def clear_all_circuit_breakers(self) -> int:
        with _LOCK:
            now = int(time.time())
            cleared = 0
            for a in self.accounts:
                if _safe_int(a.get("circuit_open_until"), 0, min_val=0) > now or _safe_int(a.get("consecutive_failures"), 0, min_val=0) > 0:
                    if _safe_int(a.get("circuit_open_until"), 0, min_val=0) > now:
                        cleared += 1
                    a["consecutive_failures"] = 0
                    a["circuit_open_until"] = 0
                    a["circuit_reason"] = ""
            _write(self.cfg.accounts_file, self.accounts)
            return cleared

    def pick_account(self, preferred_id: str | None = None, rotate: bool = True,
                     force_rotate: bool = False, exclude_id: str | None = None,
                     exclude_ids: set[str] | list[str] | None = None,
                     avoid_proxies: set[str] | list[str] | None = None,
                     record_use: bool = True, kind: str | None = None,
                     allowed_ids: set[str] | list[str] | None = None) -> dict | None:
        """选择可用账号：视频任务自动跳过处于 24h 额度冷却的账号，并优先按 24h 已出片数最少均摊负载。
        exclude_ids: 需要排除的账号 ID 集合（例如正在被其他并发线程占用或本次已尝试失败的账号）。
        allowed_ids: 可选的账号白名单集合（用于多 API Key 绑定指定账号）。"""
        with _LOCK:
            now = time.time()
            allowed = set(allowed_ids) if allowed_ids is not None else None
            live = [a for a in self.accounts
                    if a.get("enabled", True) and a.get("cookies")
                    and (allowed is None or a["id"] in allowed)]
            if not live:
                return None
            blocked = set(exclude_ids or [])
            if exclude_id:
                blocked.add(exclude_id)
            if blocked:
                available = [a for a in live if a["id"] not in blocked]
                if available:
                    live = available
                elif exclude_ids is not None:
                    return None
                elif len(live) > 1:
                    live = [a for a in live if a["id"] != exclude_id] or live

            is_video = (kind == "video")
            if is_video:
                ready = [a for a in live if a.get("ok") is not False and (a.get("video_cooldown_until") or 0) <= now]
                if not ready:
                    return None
                candidates = ready
            else:
                if preferred_id and not rotate and not force_rotate:
                    for a in live:
                        if a["id"] == preferred_id and a.get("ok") is not False and (a.get("circuit_open_until") or 0) <= now:
                            self._sticky_id = preferred_id
                            self._sticky_count = 1
                            if record_use:
                                a["last_used"] = now
                                a["use_count"] = a.get("use_count", 0) + 1
                                _write(self.cfg.accounts_file, self.accounts)
                            return copy.deepcopy(a)
                healthy = [a for a in live if a.get("ok") is not False]
                candidates = healthy if healthy else live

            avoid_p = set(avoid_proxies or ())
            non_circuit = [a for a in candidates if (a.get("circuit_open_until") or 0) <= now]
            if non_circuit:
                candidates = non_circuit
            else:
                candidates.sort(key=lambda a: (a.get("circuit_open_until") or 0))
                acc = candidates[0]
                self._sticky_id = acc["id"]
                self._sticky_count = 1
                if record_use:
                    acc["last_used"] = now
                    acc["use_count"] = acc.get("use_count", 0) + 1
                    _write(self.cfg.accounts_file, self.accounts)
                return copy.deepcopy(acc)

            def _kind_penalty(a: dict) -> int:
                pref = a.get("preferred_kinds") or []
                if not pref or not kind:
                    return 0
                return 0 if kind in pref else 1

            if is_video:
                candidates.sort(key=lambda a: (
                    1 if (avoid_p and self._account_proxy_key(a) in avoid_p) else 0,
                    _kind_penalty(a),
                    0 if self.account_health_score(a, now) >= 60 else 1,
                    -_safe_int(a.get("priority"), 0, min_val=-10, max_val=100),
                    a.get("last_used") or 0.0,
                    len(self._prune_video_ts(a, now)),
                    _safe_int(a.get("use_count"), 0, min_val=0),
                ))
            else:
                candidates.sort(key=lambda a: (
                    1 if (avoid_p and self._account_proxy_key(a) in avoid_p) else 0,
                    _kind_penalty(a),
                    0 if self.account_health_score(a, now) >= 60 else 1,
                    -_safe_int(a.get("priority"), 0, min_val=-10, max_val=100),
                    a.get("last_used") or 0.0,
                    _safe_int(a.get("use_count"), 0, min_val=0),
                ))

            acc = candidates[0]
            self._sticky_id = acc["id"]
            self._sticky_count = 1
            if record_use:
                acc["last_used"] = now
                acc["use_count"] = acc.get("use_count", 0) + 1
                _write(self.cfg.accounts_file, self.accounts)
            return copy.deepcopy(acc)

    def touch_keepalive(self, aid: str, ok: bool | None = True, note: str = ""):
        """ok=None 仅记录未确认的检测；保留上次账号状态、成功保活时间和有效期。"""
        with _LOCK:
            now_ts = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    if ok is not None:
                        a["ok"] = ok
                    if ok is True:
                        a["last_keepalive"] = now_ts
                        # ponytail: 只信实际 Cookie 到期时间或原导入锚点，不凭检测成功虚推 48h。
                        a["expires_at"] = account_expiry(
                            a.get("cookies_exp"), a.get("expiry_anchor") or a.get("created_at"))
                    if note:
                        a["note"] = note[:300]
                    a["checked_at"] = now_ts
            _write(self.cfg.accounts_file, self.accounts)

    def mark(self, aid: str, ok: bool, note: str = ""):
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    a["ok"] = ok
                    a["note"] = note[:300]
                    a["checked_at"] = int(time.time())
            _write(self.cfg.accounts_file, self.accounts)

    def get_account(self, aid: str) -> dict | None:
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    return copy.deepcopy(a)
            return None

    def update_account(self, aid: str, **kw) -> dict | None:
        """更新标签 / 启用状态 / cookies / 有效期等；值为 None 的字段跳过。

        传了 cookies_exp 会自动重算 expires_at，不用调用方自己算。
        估算锚点 expiry_anchor 的维护规则（避免有效期被反复虚推）：
          - 读到了 hatch_vml 的真实 expires  -> 清空锚点，直接用真值；
          - 读不到且锚点为空                -> 把锚点钉在当下（只钉一次）；
          - 补入全新会话 cookie（重登）      -> 调用方显式传 expiry_anchor=now 重置。
        """
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    if "cookies" in kw and kw["cookies"] is not None:
                        kw["cookies"], _ = clean_auth_cookies(kw["cookies"], None)
                    if "cookies_exp" in kw and kw["cookies_exp"] is not None:
                        _, kw["cookies_exp"] = clean_auth_cookies(None, kw["cookies_exp"])
                    if "groups" in kw and kw["groups"] is not None:
                        kw["groups"] = normalize_groups(kw["groups"])
                    if "priority" in kw and kw["priority"] is not None:
                        kw["priority"] = _safe_int(kw["priority"], int(a.get("priority") or 0), min_val=-10, max_val=100)
                    if "preferred_kinds" in kw and kw["preferred_kinds"] is not None:
                        pref = [str(x).strip().lower() for x in kw["preferred_kinds"]
                                if str(x).strip().lower() in ("chat", "image", "video")]
                        kw["preferred_kinds"] = list(dict.fromkeys(pref))
                    if "muse_uid" in kw:
                        uid_norm = str(kw.pop("muse_uid") or "").strip()[:64]
                        if uid_norm:
                            a["muse_uid"] = uid_norm
                    for k, v in kw.items():
                        if v is not None or k == "ok":
                            a[k] = copy.deepcopy(v)
                    if "cookies_exp" in kw and kw["cookies_exp"] is not None:
                        ce = a["cookies_exp"]
                        if _is_pos(ce.get("hatch_vml")):
                            a["expiry_anchor"] = None
                        elif not a.get("expiry_anchor"):
                            a["expiry_anchor"] = int(time.time())
                        a["expires_at"] = account_expiry(
                            ce, a.get("expiry_anchor") or a.get("created_at"))
                    _write(self.cfg.accounts_file, self.accounts)
                    return copy.deepcopy(a)
        return None

    def find_matching_account(self, *, muse_uid: str = "", hatch_sess: str = "",
                              exclude_id: str | None = None) -> dict | None:
        """Find an existing account matching the same Muse identity hash or session cookie."""
        uid = str(muse_uid or "").strip()
        sv = str(hatch_sess or "").strip()
        with _LOCK:
            if uid:
                for a in self.accounts:
                    if a.get("id") == exclude_id:
                        continue
                    if str(a.get("muse_uid") or "").strip() == uid:
                        return copy.deepcopy(a)
            if sv:
                for a in self.accounts:
                    if a.get("id") == exclude_id:
                        continue
                    ck = a.get("cookies") if isinstance(a.get("cookies"), dict) else {}
                    if str(ck.get("hatch_sess") or "").strip() == sv:
                        return copy.deepcopy(a)
            return None

    def snapshot_accounts(self) -> list[dict]:
        """Thread-safe deep snapshot of accounts list."""
        with _LOCK:
            return [copy.deepcopy(a) for a in self.accounts]

    def stats(self) -> dict:
        with _LOCK:
            now = int(time.time())
            total = len(self.accounts)
            enabled = sum(1 for a in self.accounts if a.get("enabled", True))
            bad = sum(1 for a in self.accounts
                      if a.get("enabled", True) and a.get("ok") is False)
            healthy = sum(1 for a in self.accounts
                          if a.get("enabled", True) and a.get("ok") is True)
            expiring = sum(1 for a in self.accounts
                           if a.get("enabled", True)
                           and a.get("expires_at")
                           and now < a["expires_at"] < now + 3 * 86400)
            expired = sum(1 for a in self.accounts
                          if a.get("enabled", True)
                          and a.get("expires_at") and a["expires_at"] <= now)
            return {"total": total, "enabled": enabled, "disabled": total - enabled,
                    "healthy": healthy, "error": bad,
                    "expiring": expiring, "expired": expired}

    # ---------- 任务 ----------
    def create_task(self, kind: str, prompt: str) -> dict:
        with _LOCK:
            tid = "task_" + uuid.uuid4().hex[:20]
            t = {"id": tid, "object": "task", "kind": kind, "prompt": prompt,
                 "status": "queued", "created_at": int(time.time()),
                 "updated_at": int(time.time()), "result": None, "error": None}
            self.tasks[tid] = t
            max_tasks = int(getattr(self.cfg, "max_tasks", 2000) or 0)
            if max_tasks > 0 and len(self.tasks) > max_tasks:
                terminal = sorted(
                    ((k, item) for k, item in self.tasks.items()
                     if item.get("status") not in _ACTIVE_TASK_STATUSES),
                    key=lambda kv: kv[1].get("created_at") or 0,
                )
                overflow = len(self.tasks) - max_tasks
                for old_k, _old_v in terminal[:overflow]:
                    self.tasks.pop(old_k, None)
            _write(self.cfg.tasks_file, self.tasks)
            self._last_task_disk_write = time.monotonic()
            return copy.deepcopy(t)

    def active_task_count(self) -> int:
        with _LOCK:
            return sum(1 for t in self.tasks.values() if t.get("status") in _ACTIVE_TASK_STATUSES)

    def snapshot_tasks(self) -> list[dict]:
        with _LOCK:
            return [copy.deepcopy(t) for t in self.tasks.values()]

    def active_tasks_for_key(self, kid: str) -> int:
        if not kid:
            return 0
        with _LOCK:
            return sum(
                1 for t in self.tasks.values()
                if t.get("api_key_id") == kid and t.get("status") in _ACTIVE_TASK_STATUSES
            )

    def update_task(self, tid: str, **kw):
        with _LOCK:
            t = self.tasks.get(tid)
            if not t:
                return None
            old_progress = t.get("progress") or 0
            t.update(copy.deepcopy(kw))
            t["updated_at"] = int(time.time())
            progress_only = bool(kw) and set(kw.keys()) <= {"progress", "queue_elapsed"}
            now_mono = time.monotonic()
            new_progress = t.get("progress") or 0
            should_flush = (
                not progress_only
                or abs(float(new_progress) - float(old_progress)) >= 10
                or (now_mono - self._last_task_disk_write) >= 3.0
            )
            if should_flush:
                _write(self.cfg.tasks_file, self.tasks)
                self._last_task_disk_write = now_mono
            return copy.deepcopy(t)

    def update_task_if_active(self, tid: str, **kw) -> dict | None:
        """Atomically update a task only if it is not already in a terminal state."""
        with _LOCK:
            t = self.tasks.get(tid)
            if not t:
                return None
            st = str(t.get("status") or "").lower()
            if st in ("completed", "failed", "cancelled"):
                return None
            old_progress = t.get("progress") or 0
            t.update(copy.deepcopy(kw))
            t["updated_at"] = int(time.time())
            progress_only = bool(kw) and set(kw.keys()) <= {"progress", "queue_elapsed"}
            now_mono = time.monotonic()
            new_progress = t.get("progress") or 0
            should_flush = (
                not progress_only
                or abs(float(new_progress) - float(old_progress)) >= 10
                or (now_mono - self._last_task_disk_write) >= 3.0
            )
            if should_flush:
                _write(self.cfg.tasks_file, self.tasks)
                self._last_task_disk_write = now_mono
            return copy.deepcopy(t)

    def has_active_tasks(self) -> bool:
        with _LOCK:
            return any(t.get("status") in _ACTIVE_TASK_STATUSES for t in self.tasks.values())

    def task_count(self) -> int:
        with _LOCK:
            return len(self.tasks)

    def get_task(self, tid: str) -> dict | None:
        with _LOCK:
            t = self.tasks.get(tid)
            return copy.deepcopy(t) if t is not None else None

    def list_tasks(self, limit: int = 50) -> list[dict]:
        lim = _safe_int(limit, 50, min_val=0)
        with _LOCK:
            items = sorted(self.tasks.values(),
                           key=lambda t: t.get("created_at") or 0, reverse=True)
            return [copy.deepcopy(t) for t in items[:lim]]

    def delete_task(self, tid: str) -> bool:
        with _LOCK:
            task = self.tasks.get(tid)
            if task is None:
                return False
            if task.get("status") in _ACTIVE_TASK_STATUSES:
                raise ActiveTaskError(tid)
            del self.tasks[tid]
            _write(self.cfg.tasks_file, self.tasks)
            return True

    def clear_tasks(self, keep: int = 0, only_failed: bool = False) -> int:
        with _LOCK:
            if only_failed:
                removed = sum(1 for t in self.tasks.values() if t.get("status") == "failed")
                if removed:
                    self.tasks = {k: v for k, v in self.tasks.items() if v.get("status") != "failed"}
                    _write(self.cfg.tasks_file, self.tasks)
                return removed
            active_ids = {
                tid for tid, t in self.tasks.items()
                if t.get("status") in _ACTIVE_TASK_STATUSES
            }
            terminal = sorted(
                ((tid, t) for tid, t in self.tasks.items()
                 if t.get("status") not in _ACTIVE_TASK_STATUSES),
                key=lambda kv: kv[1].get("created_at") or 0, reverse=True)
            keep_n = _safe_int(keep, 0, min_val=0)
            keep_ids = active_ids | {tid for tid, _t in terminal[:keep_n]}
            removed = len(self.tasks) - len(keep_ids)
            if removed > 0:
                self.tasks = {k: v for k, v in self.tasks.items() if k in keep_ids}
                _write(self.cfg.tasks_file, self.tasks)
            return max(0, removed)

    # ---------- 多 API Key 与权限管理 ----------
    def list_api_keys(self) -> list[dict]:
        with _LOCK:
            return [copy.deepcopy(k) for k in self.api_keys]

    def get_api_key(self, kid: str) -> dict | None:
        with _LOCK:
            for k in self.api_keys:
                if k.get("id") == kid:
                    return copy.deepcopy(k)
            return None

    def find_api_key_by_secret(self, token: str) -> dict | None:
        if not token:
            return None
        with _LOCK:
            matched = None
            for k in self.api_keys:
                secret = str(k.get("key") or "")
                if secret and _const_eq(token, secret):
                    matched = copy.deepcopy(k)
            return matched

    def add_api_key(self, name: str, key: str,
                    allowed_accounts: list[str] | None = None,
                    allowed_groups: list[str] | str | None = None,
                    allowed_models: list[str] | None = None,
                    enabled: bool = True, note: str = "",
                    rpm_limit: int = 0, daily_limit: int = 0,
                    expires_at: int | None = None,
                    max_concurrency: int = 0,
                    monthly_limit: int = 0,
                    total_limit: int = 0,
                    allowed_endpoints: list[str] | None = None,
                    allowed_ips: list[str] | None = None,
                    credit_limit: int = 0,
                    default_callback_url: str = "") -> dict:
        with _LOCK:
            now = int(time.time())
            item = {
                "id": "key_" + uuid.uuid4().hex[:12],
                "name": str(name or "").strip()[:80] or "未命名密钥",
                "key": str(key).strip(),
                "enabled": bool(enabled),
                "allowed_accounts": list(dict.fromkeys(str(x).strip() for x in (allowed_accounts or []) if str(x).strip())),
                "allowed_groups": normalize_groups(allowed_groups),
                "allowed_models": list(dict.fromkeys(str(x).strip() for x in (allowed_models or []) if str(x).strip())),
                "allowed_endpoints": list(dict.fromkeys(str(x).strip().lower() for x in (allowed_endpoints or []) if str(x).strip().lower() in ("chat", "image", "video"))),
                "allowed_ips": list(dict.fromkeys(str(x).strip() for x in (allowed_ips or []) if str(x).strip())),
                "rpm_limit": _safe_int(rpm_limit, 0, min_val=0),
                "daily_limit": _safe_int(daily_limit, 0, min_val=0),
                "monthly_limit": _safe_int(monthly_limit, 0, min_val=0),
                "total_limit": _safe_int(total_limit, 0, min_val=0),
                "max_concurrency": _safe_int(max_concurrency, 0, min_val=0),
                "credit_limit": _safe_int(credit_limit, 0, min_val=0),
                "credits_used": 0,
                "default_callback_url": str(default_callback_url or "").strip()[:500],
                "expires_at": (_safe_int(expires_at, 0, min_val=0) or None) if expires_at is not None else None,
                "daily_date": "",
                "daily_count": 0,
                "monthly_ym": "",
                "monthly_count": 0,
                "note": str(note or "").strip()[:300],
                "created_at": now,
                "updated_at": now,
                "last_used": None,
                "use_count": 0,
            }
            self.api_keys.append(item)
            _write(self._api_keys_file, self.api_keys)
            return copy.deepcopy(item)

    def update_api_key(self, kid: str, **kw) -> dict | None:
        with _LOCK:
            for k in self.api_keys:
                if k.get("id") != kid:
                    continue
                if "name" in kw and kw["name"] is not None:
                    k["name"] = str(kw["name"]).strip()[:80] or k.get("name", "未命名密钥")
                if "key" in kw and kw["key"] is not None:
                    new_key = str(kw["key"]).strip()
                    if new_key:
                        k["key"] = new_key
                if "enabled" in kw and kw["enabled"] is not None:
                    k["enabled"] = bool(kw["enabled"])
                if "allowed_accounts" in kw and kw["allowed_accounts"] is not None:
                    k["allowed_accounts"] = list(dict.fromkeys(
                        str(x).strip() for x in kw["allowed_accounts"] if str(x).strip()
                    ))
                if "allowed_groups" in kw and kw["allowed_groups"] is not None:
                    k["allowed_groups"] = normalize_groups(kw["allowed_groups"])
                if "allowed_models" in kw and kw["allowed_models"] is not None:
                    k["allowed_models"] = list(dict.fromkeys(
                        str(x).strip() for x in kw["allowed_models"] if str(x).strip()
                    ))
                if "allowed_endpoints" in kw and kw["allowed_endpoints"] is not None:
                    k["allowed_endpoints"] = list(dict.fromkeys(
                        str(x).strip().lower() for x in kw["allowed_endpoints"]
                        if str(x).strip().lower() in ("chat", "image", "video")
                    ))
                if "allowed_ips" in kw and kw["allowed_ips"] is not None:
                    k["allowed_ips"] = list(dict.fromkeys(
                        str(x).strip() for x in kw["allowed_ips"] if str(x).strip()
                    ))
                if "rpm_limit" in kw and kw["rpm_limit"] is not None:
                    k["rpm_limit"] = _safe_int(kw["rpm_limit"], int(k.get("rpm_limit") or 0), min_val=0)
                if "daily_limit" in kw and kw["daily_limit"] is not None:
                    k["daily_limit"] = _safe_int(kw["daily_limit"], int(k.get("daily_limit") or 0), min_val=0)
                if "monthly_limit" in kw and kw["monthly_limit"] is not None:
                    k["monthly_limit"] = _safe_int(kw["monthly_limit"], int(k.get("monthly_limit") or 0), min_val=0)
                if "total_limit" in kw and kw["total_limit"] is not None:
                    k["total_limit"] = _safe_int(kw["total_limit"], int(k.get("total_limit") or 0), min_val=0)
                if "max_concurrency" in kw and kw["max_concurrency"] is not None:
                    k["max_concurrency"] = _safe_int(kw["max_concurrency"], int(k.get("max_concurrency") or 0), min_val=0)
                if "credit_limit" in kw and kw["credit_limit"] is not None:
                    k["credit_limit"] = _safe_int(kw["credit_limit"], int(k.get("credit_limit") or 0), min_val=0)
                if "default_callback_url" in kw and kw["default_callback_url"] is not None:
                    k["default_callback_url"] = str(kw["default_callback_url"] or "").strip()[:500]
                if "expires_at" in kw:
                    val = kw["expires_at"]
                    ev = _safe_int(val, 0, min_val=0) if val is not None else 0
                    k["expires_at"] = ev if ev > 0 else None
                if "note" in kw and kw["note"] is not None:
                    k["note"] = str(kw["note"]).strip()[:300]
                k["updated_at"] = int(time.time())
                _write(self._api_keys_file, self.api_keys)
                return copy.deepcopy(k)
            return None

    def delete_api_key(self, kid: str) -> bool:
        with _LOCK:
            n = len(self.api_keys)
            self.api_keys = [k for k in self.api_keys if k.get("id") != kid]
            if len(self.api_keys) != n:
                _write(self._api_keys_file, self.api_keys)
                return True
            return False

    def reset_api_key_daily(self, kid: str, *, reset_monthly: bool = False,
                            reset_total: bool = False, reset_credits: bool = False) -> dict | None:
        with _LOCK:
            now = int(time.time())
            today = time.strftime("%Y-%m-%d", time.localtime(now))
            ym = time.strftime("%Y-%m", time.localtime(now))
            for k in self.api_keys:
                if k.get("id") == kid:
                    k["daily_date"] = today
                    k["daily_count"] = 0
                    if reset_monthly:
                        k["monthly_ym"] = ym
                        k["monthly_count"] = 0
                    if reset_total:
                        k["use_count"] = 0
                    if reset_credits:
                        k["credits_used"] = 0
                    k["updated_at"] = now
                    _write(self._api_keys_file, self.api_keys)
                    return copy.deepcopy(k)
            return None

    def topup_api_key_credits(self, kid: str, add_credits: int = 0,
                              extend_days: int = 0) -> dict | None:
        add_c = _safe_int(add_credits, 0, min_val=0)
        ext_d = _safe_int(extend_days, 0, min_val=0)
        with _LOCK:
            now = int(time.time())
            for k in self.api_keys:
                if k.get("id") == kid:
                    if add_c > 0:
                        k["credit_limit"] = int(k.get("credit_limit") or 0) + add_c
                    if ext_d > 0:
                        base_ts = max(now, int(k.get("expires_at") or 0))
                        k["expires_at"] = base_ts + ext_d * 86400
                    k["updated_at"] = now
                    _write(self._api_keys_file, self.api_keys)
                    return copy.deepcopy(k)
            return None

    def consume_api_key_credits(self, kid: str, cost: int) -> tuple[bool, str]:
        if isinstance(cost, bool):
            return False, "积分消耗参数无效"
        try:
            cost_f = float(0 if cost is None else cost)
            if not math.isfinite(cost_f) or cost_f < 0:
                return False, "积分消耗参数无效"
            cost_val = int(cost_f)
        except (TypeError, ValueError, OverflowError):
            return False, "积分消耗参数无效"
        with _LOCK:
            for k in self.api_keys:
                if k.get("id") != kid:
                    continue
                if cost_val <= 0:
                    return True, ""
                lim = _safe_int(k.get("credit_limit"), 0, min_val=0)
                used = _safe_int(k.get("credits_used"), 0, min_val=0)
                if lim > 0 and used + cost_val > lim:
                    return False, f"当前 API Key 积分不足（已用 {used}/{lim}，本次需 {cost_val} 积分）"
                k["credits_used"] = used + cost_val
                _write(self._api_keys_file, self.api_keys)
                return True, ""
            return False, "API Key 不存在或已被删除"

    def refund_api_key_credits(self, kid: str, cost: int) -> bool:
        cost_val = _safe_int(cost, 0, min_val=0)
        if not kid or cost_val <= 0:
            return False
        with _LOCK:
            for k in self.api_keys:
                if k.get("id") != kid:
                    continue
                used = _safe_int(k.get("credits_used"), 0, min_val=0)
                k["credits_used"] = max(0, used - cost_val)
                _write(self._api_keys_file, self.api_keys)
                return True
            return False

    def mark_task_credits_refunded(self, tid: str) -> tuple[str | None, int]:
        """Atomically refund upfront credits charged on a task exactly once."""
        with _LOCK:
            t = self.tasks.get(tid)
            if not isinstance(t, dict):
                return None, 0
            cost = _safe_int(t.get("credits_charged"), 0, min_val=0)
            kid = str(t.get("api_key_id") or "")
            if cost <= 0 or not kid or t.get("credits_refunded"):
                return None, 0
            t["credits_refunded"] = True
            t["updated_at"] = int(time.time())
            _write(self.cfg.tasks_file, self.tasks)
            refunded = False
            for k in self.api_keys:
                if k.get("id") == kid:
                    used = _safe_int(k.get("credits_used"), 0, min_val=0)
                    k["credits_used"] = max(0, used - cost)
                    _write(self._api_keys_file, self.api_keys)
                    refunded = True
                    break
            return (kid, cost) if refunded else (None, 0)

    def flush_api_keys(self) -> None:
        with _LOCK:
            if self._apikey_dirty:
                _write(self._api_keys_file, self.api_keys)
                self._last_apikey_disk_write = time.monotonic()
                self._apikey_dirty = False

    def consume_api_key_quota(self, kid: str) -> tuple[bool, str]:
        """Atomically enforce daily/monthly/total limits and increment usage counters."""
        with _LOCK:
            now = int(time.time())
            lt = time.localtime(now)
            today = time.strftime("%Y-%m-%d", lt)
            ym = time.strftime("%Y-%m", lt)
            now_mono = time.monotonic()
            for k in self.api_keys:
                if k.get("id") != kid:
                    continue
                if k.get("daily_date") != today:
                    k["daily_date"] = today
                    k["daily_count"] = 0
                if k.get("monthly_ym") != ym:
                    k["monthly_ym"] = ym
                    k["monthly_count"] = 0
                d_lim = _safe_int(k.get("daily_limit"), 0, min_val=0)
                if d_lim > 0 and _safe_int(k.get("daily_count"), 0, min_val=0) >= d_lim:
                    _write(self._api_keys_file, self.api_keys)
                    self._last_apikey_disk_write = now_mono
                    self._apikey_dirty = False
                    return False, f"当前 API Key 今日调用次数已达上限 ({d_lim}/天)"
                m_lim = _safe_int(k.get("monthly_limit"), 0, min_val=0)
                if m_lim > 0 and _safe_int(k.get("monthly_count"), 0, min_val=0) >= m_lim:
                    _write(self._api_keys_file, self.api_keys)
                    self._last_apikey_disk_write = now_mono
                    self._apikey_dirty = False
                    return False, f"当前 API Key 本月调用次数已达上限 ({m_lim}/月)"
                t_lim = _safe_int(k.get("total_limit"), 0, min_val=0)
                if t_lim > 0 and _safe_int(k.get("use_count"), 0, min_val=0) >= t_lim:
                    _write(self._api_keys_file, self.api_keys)
                    self._last_apikey_disk_write = now_mono
                    self._apikey_dirty = False
                    return False, f"当前 API Key 总调用次数已达上限 ({t_lim} 次)"
                first = k.get("last_used") is None
                k["last_used"] = now
                k["use_count"] = _safe_int(k.get("use_count"), 0, min_val=0) + 1
                k["daily_count"] = _safe_int(k.get("daily_count"), 0, min_val=0) + 1
                k["monthly_count"] = _safe_int(k.get("monthly_count"), 0, min_val=0) + 1
                self._apikey_dirty = True
                hit_limit = (
                    (d_lim > 0 and k["daily_count"] >= d_lim)
                    or (m_lim > 0 and k["monthly_count"] >= m_lim)
                    or (t_lim > 0 and k["use_count"] >= t_lim)
                )
                if first or hit_limit or self._last_apikey_disk_write == 0.0 or (now_mono - self._last_apikey_disk_write) >= 5.0:
                    _write(self._api_keys_file, self.api_keys)
                    self._last_apikey_disk_write = now_mono
                    self._apikey_dirty = False
                return True, ""
            return False, "API Key 不存在或已被删除"

    def touch_api_key(self, kid: str, enforce_daily: bool = True) -> tuple[bool, int]:
        """Record one API key call and enforce optional daily_limit.
        Returns (allowed, daily_limit)."""
        with _LOCK:
            now = int(time.time())
            lt = time.localtime(now)
            today = time.strftime("%Y-%m-%d", lt)
            ym = time.strftime("%Y-%m", lt)
            now_mono = time.monotonic()
            for k in self.api_keys:
                if k.get("id") == kid:
                    if k.get("daily_date") != today:
                        k["daily_date"] = today
                        k["daily_count"] = 0
                    if k.get("monthly_ym") != ym:
                        k["monthly_ym"] = ym
                        k["monthly_count"] = 0
                    limit = _safe_int(k.get("daily_limit"), 0, min_val=0)
                    if enforce_daily and limit > 0 and _safe_int(k.get("daily_count"), 0, min_val=0) >= limit:
                        return False, limit
                    first = k.get("last_used") is None
                    k["last_used"] = now
                    k["use_count"] = _safe_int(k.get("use_count"), 0, min_val=0) + 1
                    k["daily_count"] = _safe_int(k.get("daily_count"), 0, min_val=0) + 1
                    k["monthly_count"] = _safe_int(k.get("monthly_count"), 0, min_val=0) + 1
                    self._apikey_dirty = True
                    if first or self._last_apikey_disk_write == 0.0 or (now_mono - self._last_apikey_disk_write) >= 5.0:
                        _write(self._api_keys_file, self.api_keys)
                        self._last_apikey_disk_write = now_mono
                        self._apikey_dirty = False
                    return True, limit
            return False, 0

    # ---------- Webhook 通知配置 ----------
    def get_webhook(self) -> dict:
        with _LOCK:
            return copy.deepcopy(self.webhook)

    def save_webhook(self, cfg_dict: dict) -> dict:
        with _LOCK:
            self.webhook = copy.deepcopy(cfg_dict or {})
            _write(self._webhook_file, self.webhook)
            return copy.deepcopy(self.webhook)

    # ---------- 代理池管理 ----------
    @staticmethod
    def public_proxy_item(item: dict) -> dict:
        px = public_proxy(item.get("proxy"))
        return {
            "id": item.get("id"),
            "name": item.get("name") or item.get("id"),
            "proxy": px,
            "tags": list(item.get("tags") or []),
            "enabled": bool(item.get("enabled", True)),
            "status": copy.deepcopy(item.get("status") or {}),
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
        }

    def list_proxies(self) -> list[dict]:
        with _LOCK:
            return [self.public_proxy_item(p) for p in self.proxies]

    def list_raw_proxies(self) -> list[dict]:
        """Thread-safe snapshot of proxy pool entries including raw proxy config."""
        with _LOCK:
            return [copy.deepcopy(p) for p in self.proxies]

    def get_proxy(self, pid: str) -> dict | None:
        with _LOCK:
            for p in self.proxies:
                if p.get("id") == pid:
                    return copy.deepcopy(p)
            return None

    def add_proxy(self, name: str, proxy_cfg: dict, tags: list[str] | str | None = None,
                  enabled: bool = True) -> dict:
        with _LOCK:
            now = int(time.time())
            pid = "px_" + uuid.uuid4().hex[:10]
            item = {
                "id": pid,
                "name": str(name or "").strip()[:80] or pid,
                "proxy": dict(proxy_cfg or {}),
                "tags": normalize_groups(tags),
                "enabled": bool(enabled),
                "status": {},
                "created_at": now,
                "updated_at": now,
            }
            self.proxies.append(item)
            _write(self._proxies_file, self.proxies)
            return self.public_proxy_item(item)

    def update_proxy(self, pid: str, **kw) -> dict | None:
        with _LOCK:
            for p in self.proxies:
                if p.get("id") != pid:
                    continue
                prev_enabled = bool(p.get("enabled", True))
                proxy_changed = False
                if "name" in kw and kw["name"] is not None:
                    p["name"] = str(kw["name"]).strip()[:80] or p.get("name", pid)
                if "proxy" in kw and kw["proxy"] is not None:
                    new_px = dict(kw["proxy"])
                    if new_px != (p.get("proxy") or {}):
                        proxy_changed = True
                    p["proxy"] = new_px
                if "tags" in kw and kw["tags"] is not None:
                    p["tags"] = normalize_groups(kw["tags"])
                if "enabled" in kw and kw["enabled"] is not None:
                    p["enabled"] = bool(kw["enabled"])
                if proxy_changed:
                    p["status"] = {}
                elif kw.get("enabled") is True and not prev_enabled:
                    st = dict(p.get("status") or {}) if isinstance(p.get("status"), dict) else {}
                    st["fail_streak"] = 0
                    st.pop("auto_disabled", None)
                    st["ok"] = None
                    p["status"] = st
                p["updated_at"] = int(time.time())
                _write(self._proxies_file, self.proxies)
                return self.public_proxy_item(p)
            return None

    def update_proxy_test(self, pid: str, result: dict) -> dict | None:
        with _LOCK:
            mt = self.get_maintenance()
            threshold = _safe_int(mt.get("proxy_auto_disable_threshold"), 0, min_val=0)
            for p in self.proxies:
                if p.get("id") != pid:
                    continue
                res = dict(result or {})
                if res.get("ok") is True:
                    res["fail_streak"] = 0
                elif res.get("ok") is False:
                    prev_streak = _safe_int((p.get("status") or {}).get("fail_streak"), 0, min_val=0)
                    streak = prev_streak + 1
                    res["fail_streak"] = streak
                    if threshold > 0 and streak >= threshold and p.get("enabled", True):
                        p["enabled"] = False
                        res["auto_disabled"] = True
                p["status"] = res
                p["updated_at"] = int(time.time())
                _write(self._proxies_file, self.proxies)
                return self.public_proxy_item(p)
            return None

    def delete_proxy(self, pid: str) -> bool:
        with _LOCK:
            n = len(self.proxies)
            self.proxies = [p for p in self.proxies if p.get("id") != pid]
            if len(self.proxies) != n:
                _write(self._proxies_file, self.proxies)
                return True
            return False

    # ---------- 用量统计 ----------
    def record_usage_event(self, kind: str, model: str, key_id: str | None,
                           account_id: str | None, ok: bool, latency_ms: int = 0,
                           error_category: str = "") -> None:
        with _LOCK:
            now = int(time.time())
            lt = time.localtime(now)
            day = time.strftime("%Y-%m-%d", lt)
            hour = time.strftime("%Y-%m-%d %H", lt)
            daily = self.analytics.setdefault("daily", {})
            d_rec = daily.setdefault(day, {
                "calls": 0, "ok": 0, "fail": 0,
                "latency_ms_sum": 0, "latency_count": 0,
                "latency_samples": [], "fail_by_reason": {},
                "by_model": {}, "by_key": {}, "by_account": {}, "by_kind": {},
            })
            d_rec["calls"] = int(d_rec.get("calls") or 0) + 1
            if ok:
                d_rec["ok"] = int(d_rec.get("ok") or 0) + 1
            else:
                d_rec["fail"] = int(d_rec.get("fail") or 0) + 1
                reason_key = str(error_category or "other").strip().lower()[:40] or "other"
                fbr = d_rec.setdefault("fail_by_reason", {})
                if reason_key not in fbr and len(fbr) >= 100:
                    reason_key = "other"
                fbr[reason_key] = int(fbr.get(reason_key) or 0) + 1
            lat = _safe_int(latency_ms, 0, min_val=0)
            if lat > 0:
                d_rec["latency_ms_sum"] = int(d_rec.get("latency_ms_sum") or 0) + lat
                d_rec["latency_count"] = int(d_rec.get("latency_count") or 0) + 1
                samples = d_rec.setdefault("latency_samples", [])
                samples.append(lat)
                if len(samples) > 200:
                    del samples[:-200]

            def _bump(bucket_name: str, item_key: str, *, keep_samples: bool = False,
                      cap: int = 0, extra_kind: str = ""):
                bucket = d_rec.setdefault(bucket_name, {})
                if cap > 0 and item_key not in bucket and len(bucket) >= cap:
                    item_key = "other"
                row = bucket.setdefault(item_key, {"calls": 0, "ok": 0, "fail": 0, "latency_ms_sum": 0, "latency_count": 0})
                row["calls"] = int(row.get("calls") or 0) + 1
                row["ok" if ok else "fail"] = int(row.get("ok" if ok else "fail") or 0) + 1
                if extra_kind:
                    bk = row.setdefault("by_kind", {})
                    if isinstance(bk, dict):
                        bk[extra_kind] = int(bk.get(extra_kind) or 0) + 1
                if lat > 0:
                    row["latency_ms_sum"] = int(row.get("latency_ms_sum") or 0) + lat
                    row["latency_count"] = int(row.get("latency_count") or 0) + 1
                    if keep_samples:
                        rs = row.setdefault("latency_samples", [])
                        rs.append(lat)
                        if len(rs) > 200:
                            del rs[:-200]

            clean_kind = str(kind or "unknown").strip().lower()[:40] or "unknown"
            clean_model = str(model or "unknown").strip()[:80] or "unknown"
            _bump("by_kind", clean_kind, keep_samples=True)
            _bump("by_model", clean_model, keep_samples=True, cap=100)
            _bump("by_key", str(key_id or "master"), cap=500, extra_kind=clean_kind)
            if account_id:
                _bump("by_account", str(account_id), cap=500)

            hourly = self.analytics.setdefault("hourly", {})
            h_rec = hourly.setdefault(hour, {"calls": 0, "ok": 0, "fail": 0})
            h_rec["calls"] = int(h_rec.get("calls") or 0) + 1
            h_rec["ok" if ok else "fail"] = int(h_rec.get("ok" if ok else "fail") or 0) + 1

            # Prune daily to last 30 days and hourly to last 48 hours
            if len(daily) > 30:
                for old_d in sorted(daily.keys())[:-30]:
                    daily.pop(old_d, None)
            if len(hourly) > 48:
                for old_h in sorted(hourly.keys())[:-48]:
                    hourly.pop(old_h, None)

            self._analytics_dirty = True
            now_mono = time.monotonic()
            if self._last_analytics_disk_write == 0.0 or (now_mono - self._last_analytics_disk_write) >= 10.0:
                _write(self._analytics_file, self.analytics)
                self._last_analytics_disk_write = now_mono
                self._analytics_dirty = False

    def flush_analytics(self) -> None:
        with _LOCK:
            if self._analytics_dirty:
                _write(self._analytics_file, self.analytics)
                self._last_analytics_disk_write = time.monotonic()
                self._analytics_dirty = False

    def get_analytics(self, days: int = 7) -> dict:
        days = _safe_int(days, 7, min_val=1, max_val=30)
        with _LOCK:
            now = int(time.time())
            daily = self.analytics.get("daily") or {}
            hourly = self.analytics.get("hourly") or {}
            day_keys = [
                time.strftime("%Y-%m-%d", time.localtime(now - i * 86400))
                for i in range(days - 1, -1, -1)
            ]
            hour_keys = [
                time.strftime("%Y-%m-%d %H", time.localtime(now - i * 3600))
                for i in range(23, -1, -1)
            ]
            totals = {"calls": 0, "ok": 0, "fail": 0, "latency_ms_sum": 0, "latency_count": 0}
            total_samples: list[int] = []
            failure_reasons: dict[str, int] = {}
            by_model: dict[str, dict] = {}
            by_key: dict[str, dict] = {}
            by_account: dict[str, dict] = {}
            by_kind: dict[str, dict] = {}
            daily_series = []

            def _merge(dst: dict[str, dict], src: dict | None, *, keep_samples: bool = False):
                if not isinstance(src, dict):
                    return
                for k, v in src.items():
                    if not isinstance(v, dict):
                        continue
                    row = dst.setdefault(k, {
                        "calls": 0, "ok": 0, "fail": 0,
                        "latency_ms_sum": 0, "latency_count": 0,
                        "latency_samples": [],
                    })
                    for fld in ("calls", "ok", "fail", "latency_ms_sum", "latency_count"):
                        row[fld] += _safe_int(v.get(fld), 0, min_val=0)
                    if keep_samples and isinstance(v.get("latency_samples"), list):
                        row["latency_samples"].extend(
                            int(x) for x in v["latency_samples"]
                            if not isinstance(x, bool) and isinstance(x, (int, float)) and math.isfinite(x) and x > 0
                        )
                        if len(row["latency_samples"]) > 600:
                            del row["latency_samples"][:-600]

            for dk in day_keys:
                rec = daily.get(dk)
                if not isinstance(rec, dict):
                    rec = {}
                c = _safe_int(rec.get("calls"), 0, min_val=0)
                o = _safe_int(rec.get("ok"), 0, min_val=0)
                f = _safe_int(rec.get("fail"), 0, min_val=0)
                ls = _safe_int(rec.get("latency_ms_sum"), 0, min_val=0)
                lc = _safe_int(rec.get("latency_count"), 0, min_val=0)
                totals["calls"] += c
                totals["ok"] += o
                totals["fail"] += f
                totals["latency_ms_sum"] += ls
                totals["latency_count"] += lc
                if isinstance(rec.get("latency_samples"), list):
                    total_samples.extend(
                        int(x) for x in rec["latency_samples"]
                        if not isinstance(x, bool) and isinstance(x, (int, float)) and math.isfinite(x) and x > 0
                    )
                fbr = rec.get("fail_by_reason")
                if isinstance(fbr, dict):
                    for rk, rv in fbr.items():
                        failure_reasons[str(rk)] = failure_reasons.get(str(rk), 0) + _safe_int(rv, 0, min_val=0)
                daily_series.append({
                    "date": dk,
                    "calls": c,
                    "ok": o,
                    "fail": f,
                    "avg_latency_ms": int(round(ls / lc)) if lc > 0 else 0,
                })
                _merge(by_model, rec.get("by_model"), keep_samples=True)
                _merge(by_key, rec.get("by_key"))
                _merge(by_account, rec.get("by_account"))
                _merge(by_kind, rec.get("by_kind"), keep_samples=True)

            hourly_24h = []
            for hk in hour_keys:
                rec = hourly.get(hk)
                if not isinstance(rec, dict):
                    rec = {}
                hourly_24h.append({
                    "hour": hk[-2:],
                    "label": hk,
                    "calls": _safe_int(rec.get("calls"), 0, min_val=0),
                    "ok": _safe_int(rec.get("ok"), 0, min_val=0),
                    "fail": _safe_int(rec.get("fail"), 0, min_val=0),
                })

            key_names = {"master": "主密钥"}
            for k in self.api_keys:
                key_names[str(k.get("id"))] = str(k.get("name") or k.get("id"))
            acc_names = {str(a.get("id")): str(a.get("label") or a.get("id")) for a in self.accounts}

            def _fmt_rows(bucket: dict[str, dict], names: dict[str, str] | None = None, *, with_pct: bool = False):
                out = []
                for k, v in bucket.items():
                    c = v["calls"]
                    row = {
                        "id": k,
                        "name": (names or {}).get(k, k),
                        "calls": c,
                        "ok": v["ok"],
                        "fail": v["fail"],
                        "success_rate": round((v["ok"] / c) * 100, 1) if c > 0 else 0.0,
                        "avg_latency_ms": int(round(v["latency_ms_sum"] / v["latency_count"])) if v["latency_count"] > 0 else 0,
                    }
                    if with_pct:
                        smp = v.get("latency_samples") or []
                        row["p50_ms"] = _percentile(smp, 50)
                        row["p95_ms"] = _percentile(smp, 95)
                        row["p99_ms"] = _percentile(smp, 99)
                    out.append(row)
                out.sort(key=lambda r: (-r["calls"], r["id"]))
                return out

            tot_c = totals["calls"]
            sorted_reasons = dict(sorted(failure_reasons.items(), key=lambda kv: (-kv[1], kv[0])))
            return {
                "days": days,
                "totals": {
                    "calls": tot_c,
                    "ok": totals["ok"],
                    "fail": totals["fail"],
                    "success_rate": round((totals["ok"] / tot_c) * 100, 1) if tot_c > 0 else 0.0,
                    "avg_latency_ms": int(round(totals["latency_ms_sum"] / totals["latency_count"])) if totals["latency_count"] > 0 else 0,
                    "p50_ms": _percentile(total_samples, 50),
                    "p95_ms": _percentile(total_samples, 95),
                    "p99_ms": _percentile(total_samples, 99),
                },
                "failure_reasons": sorted_reasons,
                "daily_series": daily_series,
                "hourly_24h": hourly_24h,
                "by_model": _fmt_rows(by_model, with_pct=True),
                "by_key": _fmt_rows(by_key, key_names),
                "by_account": _fmt_rows(by_account, acc_names),
                "by_kind": {
                    k: {
                        "calls": v["calls"],
                        "ok": v["ok"],
                        "fail": v["fail"],
                        "p50_ms": _percentile(v.get("latency_samples") or [], 50),
                        "p95_ms": _percentile(v.get("latency_samples") or [], 95),
                        "p99_ms": _percentile(v.get("latency_samples") or [], 99),
                    }
                    for k, v in by_kind.items()
                },
            }

    def get_daily_for_key(self, key_id: str, days: int = 7) -> dict[str, dict]:
        """Return per-day analytics rows scoped to a single API key id (or 'master')."""
        safe_days = _safe_int(days, 7, min_val=1, max_val=30)
        scope = str(key_id or "master")
        with _LOCK:
            now = int(time.time())
            daily = self.analytics.get("daily") or {}
            out: dict[str, dict] = {}
            for i in range(safe_days - 1, -1, -1):
                dk = time.strftime("%Y-%m-%d", time.localtime(now - i * 86400))
                rec = daily.get(dk)
                if not isinstance(rec, dict):
                    rec = {}
                by_key = rec.get("by_key")
                if not isinstance(by_key, dict):
                    by_key = {}
                row = by_key.get(scope)
                if not isinstance(row, dict):
                    row = {}
                raw_bk = row.get("by_kind")
                safe_bk = (
                    {str(bk_k): _safe_int(bk_v, 0, min_val=0) for bk_k, bk_v in raw_bk.items()}
                    if isinstance(raw_bk, dict) else {}
                )
                out[dk] = {
                    "calls": _safe_int(row.get("calls"), 0, min_val=0),
                    "ok": _safe_int(row.get("ok"), 0, min_val=0),
                    "fail": _safe_int(row.get("fail"), 0, min_val=0),
                    "by_kind": safe_bk,
                }
            return out

    # ---------- 定时维护配置 ----------
    def get_maintenance(self) -> dict:
        defaults = {
            "keepalive_interval_min": 15,
            "daily_digest_enabled": False,
            "daily_digest_hour": 9,
            "daily_quota_refresh": False,
            "auto_disable_expired": False,
            "proxy_auto_disable_threshold": 0,
            "chat_cache_ttl": 0,
            "last_digest_date": "",
            "last_quota_refresh_date": "",
            "credit_weights": {"chat": 1, "image": 5, "video": 20},
        }
        with _LOCK:
            merged = copy.deepcopy(defaults)
            if isinstance(self.maintenance, dict):
                merged.update(self.maintenance)
            merged["keepalive_interval_min"] = _safe_int(merged.get("keepalive_interval_min"), 15, min_val=5, max_val=1440)
            merged["daily_digest_hour"] = _safe_int(merged.get("daily_digest_hour"), 9, min_val=0, max_val=23)
            merged["chat_cache_ttl"] = _safe_int(merged.get("chat_cache_ttl"), 0, min_val=0, max_val=86400)
            merged["proxy_auto_disable_threshold"] = _safe_int(merged.get("proxy_auto_disable_threshold"), 0, min_val=0, max_val=100)
            merged["auto_disable_expired"] = bool(merged.get("auto_disable_expired", False))
            cw = dict(defaults["credit_weights"])
            if isinstance(merged.get("credit_weights"), dict):
                for ck in ("chat", "image", "video"):
                    if ck in merged["credit_weights"]:
                        cw[ck] = _safe_int(merged["credit_weights"][ck], cw[ck], min_val=0, max_val=10000)
            merged["credit_weights"] = cw
            return copy.deepcopy(merged)

    def save_maintenance(self, cfg_dict: dict) -> dict:
        with _LOCK:
            cur = self.get_maintenance()
            if "keepalive_interval_min" in cfg_dict and not isinstance(cfg_dict["keepalive_interval_min"], bool):
                try:
                    cur["keepalive_interval_min"] = max(5, min(1440, int(cfg_dict["keepalive_interval_min"])))
                except (TypeError, ValueError, OverflowError):
                    pass
            if "daily_digest_enabled" in cfg_dict:
                cur["daily_digest_enabled"] = bool(cfg_dict["daily_digest_enabled"])
            if "daily_digest_hour" in cfg_dict and not isinstance(cfg_dict["daily_digest_hour"], bool):
                try:
                    cur["daily_digest_hour"] = max(0, min(23, int(cfg_dict["daily_digest_hour"])))
                except (TypeError, ValueError, OverflowError):
                    pass
            if "daily_quota_refresh" in cfg_dict:
                cur["daily_quota_refresh"] = bool(cfg_dict["daily_quota_refresh"])
            if "auto_disable_expired" in cfg_dict:
                cur["auto_disable_expired"] = bool(cfg_dict["auto_disable_expired"])
            if "proxy_auto_disable_threshold" in cfg_dict and not isinstance(cfg_dict["proxy_auto_disable_threshold"], bool):
                try:
                    cur["proxy_auto_disable_threshold"] = max(0, min(100, int(cfg_dict["proxy_auto_disable_threshold"])))
                except (TypeError, ValueError, OverflowError):
                    pass
            if "chat_cache_ttl" in cfg_dict and not isinstance(cfg_dict["chat_cache_ttl"], bool):
                try:
                    cur["chat_cache_ttl"] = max(0, min(86400, int(cfg_dict["chat_cache_ttl"])))
                except (TypeError, ValueError, OverflowError):
                    pass
            if "last_digest_date" in cfg_dict and isinstance(cfg_dict["last_digest_date"], str):
                cur["last_digest_date"] = cfg_dict["last_digest_date"][:20]
            if "last_quota_refresh_date" in cfg_dict and isinstance(cfg_dict["last_quota_refresh_date"], str):
                cur["last_quota_refresh_date"] = cfg_dict["last_quota_refresh_date"][:20]
            if isinstance(cfg_dict.get("credit_weights"), dict):
                cw = dict(cur.get("credit_weights") or {"chat": 1, "image": 5, "video": 20})
                for ck in ("chat", "image", "video"):
                    if ck in cfg_dict["credit_weights"]:
                        cw[ck] = _safe_int(cfg_dict["credit_weights"][ck], cw[ck], min_val=0, max_val=10000)
                cur["credit_weights"] = cw
            self.maintenance = cur
            _write(self._maintenance_file, self.maintenance)
            return copy.deepcopy(cur)

    # ---------- 媒体收藏元数据 ----------
    @staticmethod
    def _has_media_info(rec: dict) -> bool:
        return any(rec.get(k) for k in ("prompt", "model", "task_id", "external_url", "tags"))

    def is_media_favorite(self, name: str) -> bool:
        with _LOCK:
            rec = self.media_meta.get(name)
            return bool(isinstance(rec, dict) and rec.get("favorite"))

    def favorite_media_names(self) -> set[str]:
        with _LOCK:
            return {
                name for name, rec in self.media_meta.items()
                if isinstance(rec, dict) and rec.get("favorite")
            }

    def get_media_meta(self, name: str) -> dict:
        with _LOCK:
            rec = self.media_meta.get(name)
            return copy.deepcopy(rec) if isinstance(rec, dict) else {}

    def set_media_info(self, name: str, *, prompt: str = "", model: str = "",
                       account: str = "", elapsed: float | None = None,
                       task_id: str | None = None, external_url: str = "",
                       tags: list[str] | None = None) -> dict:
        with _LOCK:
            rec = copy.deepcopy(self.media_meta.get(name)) if isinstance(self.media_meta.get(name), dict) else {}
            if prompt:
                rec["prompt"] = str(prompt)[:500]
            if model:
                rec["model"] = str(model)[:80]
            if account:
                rec["account"] = str(account)[:64]
            if elapsed is not None and not isinstance(elapsed, bool) and isinstance(elapsed, (int, float)) and math.isfinite(elapsed) and elapsed > 0:
                rec["elapsed"] = round(float(elapsed), 2)
            if task_id:
                rec["task_id"] = str(task_id)[:64]
            if external_url:
                rec["external_url"] = str(external_url).strip()[:1000]
            if tags is not None:
                rec["tags"] = normalize_groups(tags)
            rec["updated_at"] = int(time.time())
            self.media_meta[name] = rec
            _write(self._media_meta_file, self.media_meta)
            return copy.deepcopy(rec)

    def set_media_favorite(self, name: str, favorite: bool) -> dict:
        with _LOCK:
            rec = copy.deepcopy(self.media_meta.get(name) or {})
            rec["favorite"] = bool(favorite)
            rec["updated_at"] = int(time.time())
            if rec["favorite"] or self._has_media_info(rec):
                self.media_meta[name] = rec
            else:
                self.media_meta.pop(name, None)
            _write(self._media_meta_file, self.media_meta)
            return {"name": name, "favorite": bool(favorite)}

    def set_media_favorites_batch(self, names: list[str], favorite: bool) -> int:
        fav = bool(favorite)
        updated = 0
        now = int(time.time())
        with _LOCK:
            for name in names:
                if not name:
                    continue
                rec = dict(self.media_meta.get(name) or {})
                rec["favorite"] = fav
                rec["updated_at"] = now
                if fav or self._has_media_info(rec):
                    self.media_meta[name] = rec
                else:
                    self.media_meta.pop(name, None)
                updated += 1
            if updated:
                _write(self._media_meta_file, self.media_meta)
        return updated

    def set_media_tags(self, names: list[str], tags: list[str] | str, mode: str = "set") -> int:
        norm = normalize_groups(tags)
        op = str(mode or "set").strip().lower()
        if op not in ("set", "add", "remove"):
            raise ValueError("mode 仅支持 set / add / remove")
        updated = 0
        now = int(time.time())
        with _LOCK:
            for name in names:
                if not name:
                    continue
                rec = dict(self.media_meta.get(name) or {})
                cur_tags = normalize_groups(rec.get("tags"))
                if op == "set":
                    new_tags = list(norm)
                elif op == "add":
                    new_tags = normalize_groups(cur_tags + norm)
                else:
                    drop = set(norm)
                    new_tags = [t for t in cur_tags if t not in drop]
                if new_tags:
                    rec["tags"] = new_tags
                else:
                    rec.pop("tags", None)
                rec["updated_at"] = now
                if rec.get("favorite") or self._has_media_info(rec):
                    self.media_meta[name] = rec
                else:
                    self.media_meta.pop(name, None)
                updated += 1
            if updated:
                _write(self._media_meta_file, self.media_meta)
        return updated

    def all_media_meta(self) -> dict[str, dict]:
        with _LOCK:
            return {k: dict(v) for k, v in self.media_meta.items() if isinstance(v, dict)}

    def prune_orphan_media_meta(self, existing_names: set[str], *, dry_run: bool = False) -> int:
        with _LOCK:
            stale = []
            for k, v in self.media_meta.items():
                if k in existing_names:
                    continue
                if isinstance(v, dict) and str(v.get("external_url") or "").strip():
                    continue
                stale.append(k)
            if not dry_run and stale:
                for k in stale:
                    self.media_meta.pop(k, None)
                _write(self._media_meta_file, self.media_meta)
            return len(stale)

    def remove_media_meta(self, name: str) -> None:
        with _LOCK:
            if name in self.media_meta:
                self.media_meta.pop(name, None)
                _write(self._media_meta_file, self.media_meta)

    # ---------- 配置备份与恢复 ----------
    def export_backup(self, include_secrets: bool = False,
                      queue_settings: dict | None = None) -> dict:
        with _LOCK:
            if include_secrets:
                accs = [copy.deepcopy(a) for a in self.accounts]
                keys = [copy.deepcopy(k) for k in self.api_keys]
                proxies = [copy.deepcopy(p) for p in self.proxies]
                wh = copy.deepcopy(self.webhook)
            else:
                accs = [self.public_account(a) for a in self.accounts]
                keys = [{k: copy.deepcopy(v) for k, v in item.items() if k != "key"} for item in self.api_keys]
                proxies = [self.public_proxy_item(p) for p in self.proxies]
                wh = {k: copy.deepcopy(v) for k, v in self.webhook.items() if k != "secret"}
            return {
                "format": "muse2api-backup-v1",
                "exported_at": int(time.time()),
                "include_secrets": bool(include_secrets),
                "accounts": accs,
                "api_keys": keys,
                "proxies": proxies,
                "webhook": wh,
                "maintenance": self.get_maintenance(),
                "media_meta": {k: copy.deepcopy(v) for k, v in self.media_meta.items() if isinstance(v, dict)},
                "queue_settings": copy.deepcopy(queue_settings or {}),
                "s3": (copy.deepcopy(self.s3) if include_secrets else self.public_s3()),
                "nodes": ([copy.deepcopy(n) for n in self.nodes] if include_secrets else self.list_nodes()),
                "templates": [copy.deepcopy(t) for t in self.templates],
                "model_aliases": self.get_model_aliases(),
            }

    @staticmethod
    def _validate_strict_nonneg_int(val, field_name: str, *, min_val: int = 0,
                                    max_val: int | None = None) -> int:
        if isinstance(val, bool):
            raise ValueError(f"{field_name} 必须是非负整数")
        try:
            fv = float(val)
            if not math.isfinite(fv) or fv < min_val:
                raise ValueError
            iv = int(fv)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{field_name} 必须是非负整数") from None
        if max_val is not None:
            iv = min(max_val, iv)
        return iv

    def import_backup(self, bundle: dict, mode: str = "merge") -> dict:
        if not isinstance(bundle, dict) or bundle.get("format") not in ("muse2api-backup-v1", None):
            raise ValueError("不支持的备份文件格式")
        if mode not in ("merge", "replace"):
            raise ValueError("mode 仅支持 merge 或 replace")
        if mode == "replace" and bundle.get("include_secrets") is not True:
            raise ValueError("覆盖模式 (replace) 仅接受含完整凭据的备份 (include_secrets=true)，请改用合并模式 (merge) 或导出完整备份")
        counts = {"accounts": 0, "api_keys": 0, "proxies": 0, "webhook": 0, "maintenance": 0, "media_meta": 0, "templates": 0, "s3": 0, "nodes": 0, "model_aliases": 0}
        with _LOCK:
            # --- Stage & pre-validate ALL sections before mutating any state or disk ---
            staged_api_keys: list[dict] | None = None
            if isinstance(bundle.get("api_keys"), list):
                raw_ak_list = bundle["api_keys"]
                incoming_keys = [k for k in raw_ak_list if isinstance(k, dict) and k.get("id")]
                if mode == "replace":
                    if len(incoming_keys) != len(raw_ak_list) or any(not isinstance(k.get("key"), str) or not k.get("key").strip() for k in incoming_keys):
                        raise ValueError("覆盖模式 (replace) 中存在无效的 api_keys 条目（缺少 id 或有效 key）")
                staged_api_keys = []
                seen_k_ids: set[str] = set()
                for k in incoming_keys:
                    kid_s = str(k["id"]).strip()
                    if not kid_s or kid_s in seen_k_ids:
                        if mode == "replace":
                            raise ValueError(f"api_keys 存在重复或无效的 id: {kid_s}")
                        continue
                    seen_k_ids.add(kid_s)
                    item = copy.deepcopy(k)
                    item["id"] = kid_s
                    if isinstance(item.get("key"), str):
                        item["key"] = item["key"].strip()
                    for lf in ("allowed_accounts", "allowed_groups", "allowed_models", "allowed_endpoints", "allowed_ips"):
                        if lf in item and item[lf] is not None:
                            if not isinstance(item[lf], list):
                                raise ValueError(f"api_keys.{lf} 必须是列表")
                            item[lf] = [str(x).strip() for x in item[lf] if str(x).strip()]
                    for cf in ("credits_used", "use_count", "daily_count", "monthly_count",
                               "rpm_limit", "daily_limit", "monthly_limit", "total_limit",
                               "credit_limit", "max_concurrency"):
                        if cf in item and item[cf] is not None:
                            item[cf] = self._validate_strict_nonneg_int(item[cf], f"api_keys.{cf}")
                    if "expires_at" in item and item["expires_at"] is not None:
                        ev = self._validate_strict_nonneg_int(item["expires_at"], "api_keys.expires_at")
                        item["expires_at"] = ev if ev > 0 else None
                    staged_api_keys.append(item)

            staged_accounts: list[dict] | None = None
            if isinstance(bundle.get("accounts"), list):
                staged_accounts = []
                seen_a_ids: set[str] = set()
                for a in bundle["accounts"]:
                    if not isinstance(a, dict) or not a.get("id"):
                        continue
                    aid_s = str(a["id"]).strip()
                    if not aid_s or aid_s in seen_a_ids:
                        continue
                    seen_a_ids.add(aid_s)
                    item = copy.deepcopy(a)
                    item["id"] = aid_s
                    for df in ("cookies", "cookies_exp", "quota"):
                        if df in item and item[df] is not None and not isinstance(item[df], dict):
                            raise ValueError(f"accounts.{df} 必须是对象")
                    if "proxy" in item and item["proxy"] is not None and not isinstance(item["proxy"], dict):
                        raise ValueError("accounts.proxy 必须是对象")
                    for lf in ("video_timestamps", "health_history", "health_events"):
                        if lf in item and item[lf] is not None and not isinstance(item[lf], list):
                            raise ValueError(f"accounts.{lf} 必须是列表")
                    for nf in ("video_cooldown_until", "circuit_open_until", "consecutive_failures",
                               "avg_latency_ms", "use_count", "last_used", "created_at", "expiry_anchor"):
                        if nf in item and item[nf] is not None:
                            iv = _safe_int(item[nf], 0, min_val=0)
                            item[nf] = None if (nf in ("last_used", "expiry_anchor") and iv == 0 and item[nf] is None) else iv
                    if "preferred_kinds" in item and item["preferred_kinds"] is not None:
                        if isinstance(item["preferred_kinds"], list):
                            item["preferred_kinds"] = list(dict.fromkeys(
                                str(x).strip().lower() for x in item["preferred_kinds"]
                                if str(x).strip().lower() in ("chat", "image", "video")
                            ))
                        else:
                            item["preferred_kinds"] = []
                    staged_accounts.append(item)

            staged_proxies: list[dict] | None = None
            if isinstance(bundle.get("proxies"), list):
                staged_proxies = []
                seen_p_ids: set[str] = set()
                for p in bundle["proxies"]:
                    if not isinstance(p, dict) or not p.get("id"):
                        continue
                    pid_s = str(p["id"]).strip()
                    if not pid_s or pid_s in seen_p_ids:
                        continue
                    seen_p_ids.add(pid_s)
                    item = copy.deepcopy(p)
                    item["id"] = pid_s
                    if "status" in item and item["status"] is not None and not isinstance(item["status"], dict):
                        item["status"] = {}
                    if "tags" in item and item["tags"] is not None:
                        item["tags"] = normalize_groups(item["tags"]) if isinstance(item["tags"], (list, str)) else []
                    if "proxy" in item and item["proxy"] is not None and not isinstance(item["proxy"], dict):
                        raise ValueError("proxies.proxy 必须是对象")
                    if isinstance(item.get("proxy"), dict):
                        item["proxy"].pop("has_password", None)
                    staged_proxies.append(item)

            staged_templates: list[dict] | None = None
            if isinstance(bundle.get("templates"), list):
                def _clean_tpl(t):
                    if not isinstance(t, dict) or not t.get("id") or t.get("builtin"):
                        return None
                    tid = str(t.get("id")).strip()[:80]
                    if tid.startswith("tpl_builtin_"):
                        return None
                    kind = str(t.get("kind") or "").strip().lower()
                    name = str(t.get("name") or "").strip()[:80]
                    prompt = str(t.get("prompt") or "").strip()[:4000]
                    if not tid or kind not in ("chat", "image", "video") or not name or not prompt:
                        return None
                    dur = t.get("duration")
                    if isinstance(dur, bool) or dur in (None, ""):
                        dur_val = None
                    else:
                        di = _safe_int(dur, 0)
                        dur_val = max(4, min(30, di)) if di > 0 else None
                    return {
                        **copy.deepcopy(t),
                        "id": tid,
                        "kind": kind,
                        "name": name,
                        "prompt": prompt,
                        "model": str(t.get("model") or "").strip()[:80],
                        "size": str(t.get("size") or "").strip()[:40],
                        "duration": dur_val,
                        "tags": normalize_groups(t.get("tags")) if isinstance(t.get("tags"), (list, str)) else [],
                        "builtin": False,
                    }
                seen_t_ids: set[str] = set()
                staged_templates = []
                for t in bundle["templates"]:
                    ct = _clean_tpl(t)
                    if ct is not None and ct["id"] not in seen_t_ids:
                        seen_t_ids.add(ct["id"])
                        staged_templates.append(ct)

            staged_nodes: list[dict] | None = None
            if isinstance(bundle.get("nodes"), list):
                staged_nodes = []
                seen_n_ids: set[str] = set()
                for n in bundle["nodes"]:
                    if not isinstance(n, dict) or not n.get("id") or not n.get("base_url"):
                        continue
                    nid_s = str(n["id"]).strip()
                    if not nid_s or nid_s in seen_n_ids:
                        continue
                    seen_n_ids.add(nid_s)
                    item = copy.deepcopy(n)
                    item["id"] = nid_s
                    item.pop("has_api_key", None)
                    item.pop("masked_key", None)
                    item["base_url"] = str(item.get("base_url") or "").strip().rstrip("/")
                    if "status" in item and item["status"] is not None and not isinstance(item["status"], dict):
                        item["status"] = {}
                    item["weight"] = _safe_int(item.get("weight", 1), 1, min_val=1, max_val=100)
                    staged_nodes.append(item)

            # --- Apply validated sections ---
            if staged_accounts is not None:
                if mode == "replace":
                    new_accs = []
                    for item in staged_accounts:
                        ck, ce = clean_auth_cookies(item.get("cookies"), item.get("cookies_exp"))
                        item["cookies"] = ck
                        item["cookies_exp"] = ce
                        item["expires_at"] = account_expiry(ce, item.get("expiry_anchor") or item.get("created_at"))
                        item["groups"] = normalize_groups(item.get("groups"))
                        if isinstance(item.get("proxy"), dict) and item["proxy"].get("server"):
                            item["proxy"] = dict(item["proxy"])
                            item["proxy"].pop("has_password", None)
                        else:
                            item["proxy"] = {}
                        item["priority"] = _safe_int(item.get("priority", 0), 0, min_val=-10, max_val=100)
                        new_accs.append(item)
                    self.accounts = new_accs
                    counts["accounts"] = len(new_accs)
                else:
                    by_id = {a.get("id"): a for a in self.accounts}
                    for a in staged_accounts:
                        aid = a["id"]
                        if aid in by_id:
                            target = by_id[aid]
                            for k in ("label", "enabled", "note"):
                                if k in a:
                                    target[k] = a[k]
                            if "priority" in a:
                                target["priority"] = _safe_int(a["priority"], 0, min_val=-10, max_val=100)
                            if "preferred_kinds" in a and isinstance(a["preferred_kinds"], list):
                                target["preferred_kinds"] = list(a["preferred_kinds"])
                            if "groups" in a:
                                target["groups"] = normalize_groups(a.get("groups"))
                            if a.get("cookies"):
                                ck, ce = clean_auth_cookies(a.get("cookies"), a.get("cookies_exp") or target.get("cookies_exp"))
                                target["cookies"] = ck
                                target["cookies_exp"] = ce
                                target["expires_at"] = account_expiry(ce, a.get("expiry_anchor") or target.get("expiry_anchor") or target.get("created_at"))
                            if isinstance(a.get("proxy"), dict) and a["proxy"].get("server"):
                                px = dict(a["proxy"])
                                if not px.get("password") and isinstance(target.get("proxy"), dict) and target["proxy"].get("server") == px.get("server"):
                                    if target["proxy"].get("password"):
                                        px["password"] = target["proxy"]["password"]
                                px.pop("has_password", None)
                                target["proxy"] = px
                            counts["accounts"] += 1
                        elif a.get("cookies"):
                            item = copy.deepcopy(a)
                            ck, ce = clean_auth_cookies(item.get("cookies"), item.get("cookies_exp"))
                            if not ck:
                                continue
                            item["cookies"] = ck
                            item["cookies_exp"] = ce
                            item["expires_at"] = account_expiry(ce, item.get("expiry_anchor") or item.get("created_at"))
                            item["groups"] = normalize_groups(item.get("groups"))
                            if isinstance(item.get("proxy"), dict) and item["proxy"].get("server"):
                                item["proxy"] = dict(item["proxy"])
                                item["proxy"].pop("has_password", None)
                            else:
                                item["proxy"] = {}
                            item["priority"] = _safe_int(item.get("priority", 0), 0, min_val=-10, max_val=100)
                            self.accounts.append(item)
                            by_id[aid] = item
                            counts["accounts"] += 1
                _write(self.cfg.accounts_file, self.accounts)

            if staged_api_keys is not None:
                if mode == "replace":
                    self.api_keys = staged_api_keys
                    counts["api_keys"] = len(staged_api_keys)
                else:
                    by_id = {k.get("id"): k for k in self.api_keys}
                    for k in staged_api_keys:
                        kid = k["id"]
                        if kid in by_id:
                            target = by_id[kid]
                            for fld in ("name", "enabled", "allowed_accounts", "allowed_groups", "allowed_models",
                                        "allowed_endpoints", "allowed_ips", "rpm_limit", "daily_limit",
                                        "monthly_limit", "total_limit", "credit_limit", "max_concurrency",
                                        "expires_at", "note", "default_callback_url"):
                                if fld in k:
                                    target[fld] = copy.deepcopy(k[fld])
                            if k.get("key"):
                                target["key"] = k["key"]
                            counts["api_keys"] += 1
                        elif k.get("key"):
                            self.api_keys.append(k)
                            by_id[kid] = k
                            counts["api_keys"] += 1
                _write(self._api_keys_file, self.api_keys)

            if staged_proxies is not None:
                if mode == "replace":
                    self.proxies = staged_proxies
                    counts["proxies"] = len(staged_proxies)
                else:
                    by_id = {p.get("id"): p for p in self.proxies}
                    for item in staged_proxies:
                        pid = item["id"]
                        if isinstance(item.get("proxy"), dict):
                            px = dict(item["proxy"])
                            if pid in by_id and not px.get("password") and isinstance(by_id[pid].get("proxy"), dict):
                                old_px = by_id[pid]["proxy"]
                                if old_px.get("server") == px.get("server") and old_px.get("password"):
                                    px["password"] = old_px["password"]
                            item["proxy"] = px
                        if pid in by_id:
                            by_id[pid].update(item)
                        else:
                            self.proxies.append(item)
                            by_id[pid] = item
                        counts["proxies"] += 1
                _write(self._proxies_file, self.proxies)

            if "webhook" in bundle and isinstance(bundle.get("webhook"), dict):
                if mode == "replace":
                    incoming_wh = copy.deepcopy(bundle["webhook"])
                    incoming_wh.pop("has_secret", None)
                    self.webhook = incoming_wh
                    _write(self._webhook_file, self.webhook)
                    counts["webhook"] = 1 if incoming_wh else 0
                elif bundle["webhook"]:
                    incoming_wh = copy.deepcopy(bundle["webhook"])
                    incoming_wh.pop("has_secret", None)
                    wh = copy.deepcopy(self.webhook or {})
                    old_secret = wh.get("secret")
                    wh.update(incoming_wh)
                    if not incoming_wh.get("secret") and old_secret:
                        wh["secret"] = old_secret
                    wh.pop("has_secret", None)
                    self.webhook = wh
                    _write(self._webhook_file, self.webhook)
                    counts["webhook"] = 1

            if "maintenance" in bundle and isinstance(bundle.get("maintenance"), dict):
                if mode == "replace":
                    self.maintenance = {}
                    if bundle["maintenance"]:
                        self.save_maintenance(bundle["maintenance"])
                        counts["maintenance"] = 1
                    else:
                        _write(self._maintenance_file, self.maintenance)
                elif bundle["maintenance"]:
                    self.save_maintenance(bundle["maintenance"])
                    counts["maintenance"] = 1

            if isinstance(bundle.get("media_meta"), dict):
                def _clean_meta(v):
                    if not isinstance(v, dict):
                        return None
                    item = copy.deepcopy(v)
                    if "tags" in item:
                        raw_tags = item["tags"]
                        item["tags"] = normalize_groups(raw_tags) if isinstance(raw_tags, (list, str)) else []
                    for sf, lim in (("prompt", 4000), ("model", 80), ("account", 80), ("task_id", 80)):
                        if sf in item and item[sf] is not None:
                            item[sf] = str(item[sf]).strip()[:lim]
                    if "favorite" in item:
                        item["favorite"] = bool(item["favorite"])
                    if not (item.get("favorite") or self._has_media_info(item)):
                        return None
                    return item
                if mode == "replace":
                    new_mm = {}
                    for k, v in bundle["media_meta"].items():
                        if not isinstance(k, str):
                            continue
                        ks = k.strip()
                        if not ks or len(ks) > 255:
                            continue
                        cm = _clean_meta(v)
                        if cm is not None:
                            new_mm[ks] = cm
                    self.media_meta = new_mm
                else:
                    for k, v in bundle["media_meta"].items():
                        if not isinstance(k, str):
                            continue
                        ks = k.strip()
                        if not ks or len(ks) > 255:
                            continue
                        cm = _clean_meta(v)
                        if cm is not None:
                            merged = copy.deepcopy(self.media_meta.get(ks)) if isinstance(self.media_meta.get(ks), dict) else {}
                            merged.update(cm)
                            self.media_meta[ks] = merged
                _write(self._media_meta_file, self.media_meta)
                counts["media_meta"] = len(self.media_meta)

            if staged_templates is not None:
                if mode == "replace":
                    self.templates = staged_templates[:200]
                    counts["templates"] = len(self.templates)
                else:
                    by_id = {t.get("id"): t for t in self.templates}
                    t_cnt = 0
                    for item in staged_templates:
                        tid = item["id"]
                        if tid in by_id:
                            by_id[tid].update(item)
                            t_cnt += 1
                        elif len(self.templates) < 200:
                            self.templates.append(item)
                            by_id[tid] = item
                            t_cnt += 1
                    counts["templates"] = t_cnt
                _write(self._templates_file, self.templates)

            if "s3" in bundle and isinstance(bundle.get("s3"), dict):
                if mode == "replace":
                    self.s3 = {}
                    if bundle["s3"]:
                        s3_in = copy.deepcopy(bundle["s3"])
                        s3_in.pop("has_secret_key", None)
                        if not str(s3_in.get("secret_key") or "").strip():
                            s3_in["clear_secret"] = True
                        self.save_s3(s3_in)
                        counts["s3"] = 1
                    else:
                        _write(self._s3_file, self.s3)
                elif bundle["s3"]:
                    s3_in = copy.deepcopy(bundle["s3"])
                    s3_in.pop("has_secret_key", None)
                    if not s3_in.get("secret_key") and self.s3.get("secret_key"):
                        s3_in["secret_key"] = self.s3["secret_key"]
                    self.save_s3(s3_in)
                    counts["s3"] = 1

            if staged_nodes is not None:
                if mode == "replace":
                    self.nodes = [n for n in staged_nodes if n.get("api_key")]
                    counts["nodes"] = len(self.nodes)
                else:
                    by_id = {n.get("id"): n for n in self.nodes}
                    for item in staged_nodes:
                        nid = item["id"]
                        if nid in by_id:
                            if not item.get("api_key") and by_id[nid].get("api_key"):
                                item["api_key"] = by_id[nid]["api_key"]
                            by_id[nid].update(item)
                        elif item.get("api_key"):
                            self.nodes.append(item)
                            by_id[nid] = item
                        else:
                            continue
                        counts["nodes"] += 1
                _write(self._nodes_file, self.nodes)
            if isinstance(bundle.get("model_aliases"), dict):
                validated_ma = self._validate_model_aliases(bundle["model_aliases"])
                if mode == "replace":
                    self.model_aliases = validated_ma
                else:
                    merged_ma = self.get_model_aliases()
                    merged_ma.update(validated_ma)
                    self.model_aliases = self._validate_model_aliases(merged_ma)
                _write(self._model_aliases_file, self.model_aliases)
                counts["model_aliases"] = len(validated_ma)
        return counts

    # ---------- 自定义模型别名路由 ----------
    CANONICAL_MODEL_TARGETS = ("muse-spark", "muse-image", "muse-image-2.0", "muse-video", "muse-video-2.0")
    _MODEL_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9._:/-]{0,79}$")

    @classmethod
    def _validate_model_aliases(cls, aliases: dict) -> dict[str, str]:
        if not isinstance(aliases, dict):
            raise ValueError("model_aliases 必须是对象")
        if len(aliases) > 100:
            raise ValueError("自定义模型别名最多支持 100 条")
        canonical = set(cls.CANONICAL_MODEL_TARGETS)
        clean: dict[str, str] = {}
        for raw_k, raw_v in aliases.items():
            if not isinstance(raw_k, str) or not isinstance(raw_v, str):
                raise ValueError("模型别名和目标模型名必须是字符串")
            k = raw_k.strip().lower()
            v = raw_v.strip().lower()
            if not k or not cls._MODEL_ALIAS_RE.match(k):
                raise ValueError(f"模型别名格式无效：{raw_k!r}")
            if k in canonical:
                raise ValueError(f"不能覆盖内置标准模型 ID：{k}")
            if v not in canonical:
                raise ValueError(f"目标模型无效：{raw_v!r}（仅支持 {', '.join(cls.CANONICAL_MODEL_TARGETS)}）")
            clean[k] = v
        return clean

    def get_model_aliases(self) -> dict[str, str]:
        with _LOCK:
            out: dict[str, str] = {}
            canonical = set(self.CANONICAL_MODEL_TARGETS)
            if isinstance(self.model_aliases, dict):
                for raw_k, raw_v in self.model_aliases.items():
                    if not isinstance(raw_k, str) or not isinstance(raw_v, str):
                        continue
                    k, v = raw_k.strip().lower(), raw_v.strip().lower()
                    if k and k not in canonical and self._MODEL_ALIAS_RE.match(k) and v in canonical:
                        out[k] = v
            return out

    def save_model_aliases(self, aliases: dict) -> dict[str, str]:
        clean = self._validate_model_aliases(aliases)
        with _LOCK:
            self.model_aliases = dict(clean)
            _write(self._model_aliases_file, self.model_aliases)
            return dict(self.model_aliases)

    # ---------- 对象存储 S3 / R2 / MinIO ----------
    def get_s3(self) -> dict:
        defaults = {
            "enabled": False,
            "endpoint_url": "",
            "region": "auto",
            "bucket": "",
            "access_key": "",
            "secret_key": "",
            "prefix": "muse2api/",
            "public_url_base": "",
            "delete_local": False,
        }
        with _LOCK:
            merged = copy.deepcopy(defaults)
            if isinstance(self.s3, dict):
                merged.update(self.s3)
            return merged

    def public_s3(self) -> dict:
        cfg = self.get_s3()
        has_secret = bool(cfg.pop("secret_key", ""))
        cfg["has_secret_key"] = has_secret
        return cfg

    def save_s3(self, cfg_dict: dict) -> dict:
        with _LOCK:
            cur = self.get_s3()
            for k in ("endpoint_url", "region", "bucket", "access_key", "prefix", "public_url_base"):
                if k in cfg_dict and cfg_dict[k] is not None:
                    cur[k] = str(cfg_dict[k]).strip()[:300]
            if "enabled" in cfg_dict:
                cur["enabled"] = bool(cfg_dict["enabled"])
            if "delete_local" in cfg_dict:
                cur["delete_local"] = bool(cfg_dict["delete_local"])
            if cfg_dict.get("clear_secret"):
                cur["secret_key"] = ""
            elif "secret_key" in cfg_dict and str(cfg_dict.get("secret_key") or "").strip():
                cur["secret_key"] = str(cfg_dict["secret_key"]).strip()[:300]
            self.s3 = cur
            _write(self._s3_file, self.s3)
            return self.public_s3()

    # ---------- 多节点集群联邦 ----------
    @staticmethod
    def public_node(node: dict) -> dict:
        raw = str(node.get("api_key") or "")
        masked = (raw[:6] + "••••" + raw[-4:]) if len(raw) > 10 else ("••••" if raw else "")
        return {
            "id": node.get("id"),
            "name": node.get("name") or node.get("id"),
            "base_url": str(node.get("base_url") or ""),
            "masked_key": masked,
            "has_api_key": bool(raw),
            "enabled": bool(node.get("enabled", True)),
            "weight": _safe_int(node.get("weight"), 1, min_val=1, max_val=100),
            "status": copy.deepcopy(node.get("status") or {}),
            "created_at": node.get("created_at"),
            "updated_at": node.get("updated_at"),
        }

    def list_nodes(self) -> list[dict]:
        with _LOCK:
            return [self.public_node(n) for n in self.nodes]

    def get_node(self, nid: str) -> dict | None:
        with _LOCK:
            for n in self.nodes:
                if n.get("id") == nid:
                    return copy.deepcopy(n)
            return None

    def add_node(self, name: str, base_url: str, api_key: str,
                 weight: int = 1, enabled: bool = True) -> dict:
        with _LOCK:
            now = int(time.time())
            nid = "nd_" + uuid.uuid4().hex[:10]
            item = {
                "id": nid,
                "name": str(name or "").strip()[:80] or nid,
                "base_url": str(base_url).strip().rstrip("/"),
                "api_key": str(api_key or "").strip(),
                "weight": _safe_int(weight, 1, min_val=1, max_val=100),
                "enabled": bool(enabled),
                "status": {},
                "created_at": now,
                "updated_at": now,
            }
            self.nodes.append(item)
            _write(self._nodes_file, self.nodes)
            return self.public_node(item)

    def update_node(self, nid: str, **kw) -> dict | None:
        with _LOCK:
            for n in self.nodes:
                if n.get("id") != nid:
                    continue
                if "name" in kw and kw["name"] is not None:
                    n["name"] = str(kw["name"]).strip()[:80] or n.get("name", nid)
                if "base_url" in kw and kw["base_url"] is not None:
                    n["base_url"] = str(kw["base_url"]).strip().rstrip("/")
                if "api_key" in kw and kw["api_key"] is not None and str(kw["api_key"]).strip():
                    n["api_key"] = str(kw["api_key"]).strip()
                if "weight" in kw and kw["weight"] is not None:
                    n["weight"] = _safe_int(kw["weight"], 1, min_val=1, max_val=100)
                if "enabled" in kw and kw["enabled"] is not None:
                    n["enabled"] = bool(kw["enabled"])
                n["updated_at"] = int(time.time())
                _write(self._nodes_file, self.nodes)
                return self.public_node(n)
            return None

    def update_node_status(self, nid: str, status: dict) -> dict | None:
        with _LOCK:
            for n in self.nodes:
                if n.get("id") != nid:
                    continue
                n["status"] = dict(status or {})
                n["updated_at"] = int(time.time())
                _write(self._nodes_file, self.nodes)
                return self.public_node(n)
            return None

    def delete_node(self, nid: str) -> bool:
        with _LOCK:
            n = len(self.nodes)
            self.nodes = [x for x in self.nodes if x.get("id") != nid]
            if len(self.nodes) != n:
                _write(self._nodes_file, self.nodes)
                return True
            return False

    # ---------- 提示词模板库 ----------
    def get_template(self, tid: str) -> dict | None:
        tid_s = str(tid or "").strip()
        if not tid_s:
            return None
        with _LOCK:
            for t in self.templates:
                if isinstance(t, dict) and t.get("id") == tid_s:
                    row = dict(t)
                    row["builtin"] = False
                    row["tags"] = list(t.get("tags") or [])
                    row["variables"] = extract_template_vars(row.get("prompt") or "")
                    return row
            for bt in _DEFAULT_TEMPLATES:
                if bt.get("id") == tid_s:
                    row = dict(bt)
                    row["tags"] = list(bt.get("tags") or [])
                    row["variables"] = extract_template_vars(row.get("prompt") or "")
                    return row
        return None

    def list_templates(self, kind: str | None = None, include_builtin: bool = True) -> list[dict]:
        k_filter = str(kind or "").strip().lower()
        if k_filter not in ("", "chat", "image", "video"):
            k_filter = ""
        with _LOCK:
            items: list[dict] = []
            for t in self.templates:
                if not isinstance(t, dict):
                    continue
                if k_filter and str(t.get("kind") or "").lower() != k_filter:
                    continue
                row = dict(t)
                row["builtin"] = False
                row["tags"] = list(t.get("tags") or [])
                row["variables"] = extract_template_vars(row.get("prompt") or "")
                items.append(row)
            if include_builtin:
                for bt in _DEFAULT_TEMPLATES:
                    if k_filter and bt["kind"] != k_filter:
                        continue
                    row = dict(bt)
                    row["tags"] = list(bt.get("tags") or [])
                    row["variables"] = extract_template_vars(row.get("prompt") or "")
                    items.append(row)
            return items

    def add_template(self, name: str, kind: str, prompt: str, *,
                     model: str = "", size: str = "",
                     duration: int | None = None,
                     tags: list[str] | str | None = None) -> dict:
        clean_kind = str(kind or "").strip().lower()
        if clean_kind not in ("chat", "image", "video"):
            raise ValueError("kind 仅支持 chat / image / video")
        clean_name = str(name or "").strip()[:80]
        clean_prompt = str(prompt or "").strip()[:2000]
        if not clean_name:
            raise ValueError("模板名称不能为空")
        if not clean_prompt:
            raise ValueError("模板提示词不能为空")
        dur_val: int | None = None
        if duration is not None and not isinstance(duration, bool) and str(duration).strip() != "":
            dv = _safe_int(duration, 0, min_val=0)
            dur_val = max(4, min(30, dv)) if dv > 0 else None
        with _LOCK:
            if len(self.templates) >= 200:
                raise ValueError("自定义模板数量已达上限 (200)")
            now = int(time.time())
            tid = "tpl_" + uuid.uuid4().hex[:10]
            item = {
                "id": tid,
                "name": clean_name,
                "kind": clean_kind,
                "prompt": clean_prompt,
                "model": str(model or "").strip()[:80],
                "size": str(size or "").strip()[:20],
                "duration": dur_val,
                "tags": normalize_groups(tags),
                "builtin": False,
                "created_at": now,
                "updated_at": now,
            }
            self.templates.insert(0, item)
            _write(self._templates_file, self.templates)
            return {**item, "tags": list(item.get("tags") or []), "variables": extract_template_vars(item.get("prompt") or "")}

    def update_template(self, tid: str, **kw) -> dict | None:
        with _LOCK:
            for t in self.templates:
                if t.get("id") != tid:
                    continue
                if "name" in kw and kw["name"] is not None:
                    nm = str(kw["name"]).strip()[:80]
                    if not nm:
                        raise ValueError("模板名称不能为空")
                    t["name"] = nm
                if "kind" in kw and kw["kind"] is not None:
                    kd = str(kw["kind"]).strip().lower()
                    if kd not in ("chat", "image", "video"):
                        raise ValueError("kind 仅支持 chat / image / video")
                    t["kind"] = kd
                if "prompt" in kw and kw["prompt"] is not None:
                    pm = str(kw["prompt"]).strip()[:2000]
                    if not pm:
                        raise ValueError("模板提示词不能为空")
                    t["prompt"] = pm
                if "model" in kw and kw["model"] is not None:
                    t["model"] = str(kw["model"]).strip()[:80]
                if "size" in kw and kw["size"] is not None:
                    t["size"] = str(kw["size"]).strip()[:20]
                if "duration" in kw:
                    raw_d = kw["duration"]
                    if raw_d is None or isinstance(raw_d, bool) or str(raw_d).strip() == "":
                        t["duration"] = None
                    else:
                        dv = _safe_int(raw_d, 0, min_val=0)
                        t["duration"] = max(4, min(30, dv)) if dv > 0 else None
                if "tags" in kw and kw["tags"] is not None:
                    t["tags"] = normalize_groups(kw["tags"])
                t["updated_at"] = int(time.time())
                _write(self._templates_file, self.templates)
                return {**t, "tags": list(t.get("tags") or []), "variables": extract_template_vars(t.get("prompt") or "")}
            return None

    def delete_template(self, tid: str) -> bool:
        with _LOCK:
            n = len(self.templates)
            self.templates = [t for t in self.templates if t.get("id") != tid]
            if len(self.templates) != n:
                _write(self._templates_file, self.templates)
                return True
            return False

    def replace_custom_templates(self, items: list[dict]) -> int:
        """Atomically replace custom templates while leaving built-in templates untouched."""
        with _LOCK:
            now = int(time.time())
            cleaned: list[dict] = []
            seen_ids: set[str] = set()
            for raw in items[:200]:
                if not isinstance(raw, dict):
                    continue
                kind = str(raw.get("kind") or "").strip().lower()
                name = str(raw.get("name") or "").strip()[:80]
                prompt = str(raw.get("prompt") or "").strip()[:4000]
                if kind not in ("chat", "image", "video") or not name or not prompt:
                    continue
                dur = raw.get("duration")
                if isinstance(dur, bool) or dur in (None, ""):
                    dur_val = None
                else:
                    di = _safe_int(dur, 0)
                    dur_val = max(4, min(30, di)) if di > 0 else None
                tid = str(raw.get("id") or "").strip()[:80]
                if not tid or tid.startswith("tpl_builtin_") or tid in seen_ids:
                    tid = "tpl_" + uuid.uuid4().hex[:10]
                seen_ids.add(tid)
                cleaned.append({
                    "id": tid,
                    "name": name,
                    "kind": kind,
                    "prompt": prompt,
                    "model": str(raw.get("model") or "").strip()[:80],
                    "size": str(raw.get("size") or "").strip()[:20],
                    "duration": dur_val,
                    "tags": normalize_groups(raw.get("tags")) if isinstance(raw.get("tags"), (list, str)) else [],
                    "builtin": False,
                    "created_at": _safe_int(raw.get("created_at"), now, min_val=1),
                    "updated_at": now,
                })
            self.templates = cleaned
            _write(self._templates_file, self.templates)
            return len(self.templates)
