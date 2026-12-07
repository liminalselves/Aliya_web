from pathlib import Path, PurePosixPath
from flask import Flask, Response, request, jsonify, send_from_directory, abort, has_request_context, redirect
from flask_cors import CORS
import threading
import asyncio
import base64
import copy
from collections import deque
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import sys
import tempfile
import time
import uuid
import requests
from requests.adapters import HTTPAdapter
import websockets
import logging
from urllib.parse import urlparse

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

#Misskey 配置
# 实例源解析优先级：环境变量 ALIYA_MSK_ORIGIN → 本仓库入口脚本的第一个参数
def _msk_origin_from_argv():
    raw = os.environ.get("ALIYA_MSK_ORIGIN", "").strip().rstrip("/")
    if not raw and len(sys.argv) > 1:
        arg = sys.argv[1].strip().rstrip("/")
        own_launch = (
            not arg.startswith("-")
            and os.path.basename(sys.argv[0] or "") in {"misskey_server.py", "misskey__agent_server.py"}
        )
        if "://" in arg or own_launch:
            raw = arg
    if not raw:
        raw = "https://misskey.liminalselves.top"
    if "://" not in raw:
        # 本地实例补 http，其余按 https 处理
        scheme = "http" if raw.startswith(("localhost", "127.0.0.1", "[::1]")) else "https"
        raw = scheme + "://" + raw
    host = urlparse(raw).hostname or ""
    labels = host.split(".")
    host_ok = (
        host in ("localhost", "::1")
        or host.endswith(".localhost")
        or re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", host) is not None
        or (
            len(labels) >= 2
            and all(
                label and label[0] != "-" and label[-1] != "-"
                and all(ch.isalnum() or ch == "-" for ch in label)
                for label in labels
            )
        )
    )
    if not host_ok:
        raise SystemExit(
            f"MSK 实例源不合法：{raw!r}。"
            "请检查环境变量 ALIYA_MSK_ORIGIN 或启动参数（gunicorn 部署请勿用命令行传实例源）。"
        )
    return raw

MSK_ORIGIN = _msk_origin_from_argv()
_msk_parsed = urlparse(MSK_ORIGIN)
try:
    socket.getaddrinfo(_msk_parsed.hostname or "", None)
except socket.gaierror:
    logging.warning(
        "MSK 实例源主机 %s 当前无法解析，请检查 ALIYA_MSK_ORIGIN 或启动参数；"
        "服务继续启动，但上游请求会失败。",
        _msk_parsed.hostname,
    )
MSK_HOST = _msk_parsed.netloc
MSK_WS_ORIGIN = ("wss" if _msk_parsed.scheme == "https" else "ws") + "://" + MSK_HOST
# 非官方域名（如本地开发实例）上不存在 Aliya 角色：会话不按角色过滤（显示全部），
# 也不做标准文风强制订阅/回写。
IS_OFFICIAL_MSK = MSK_ORIGIN.rstrip("/") == "https://misskey.liminalselves.top"
logging.info("MSK 实例源：%s（%s）", MSK_ORIGIN, "官方" if IS_OFFICIAL_MSK else "非官方，会话列表不过滤角色")
msk_token = None  # 由前端通过 /api/set_token 设置

# 每个 token 维护独立当前会话，避免多个浏览器或账号互相覆盖。
_session_state = {}
_session_state_lock = threading.Lock()
SESSION_STATE_TTL = 6 * 60 * 60
CHARACTER_ID = "akqruskge8w6003j"
AGENT_IMAGE_MODEL_ID = "aob0wkxmi3"
IMG_SIZE = "landscape"
IMG_ARTIST_PRESET_ID = "default-anime"
IMG_STEPS = 28
IMG_SCALE = 5
IMG_CFG_RESCALE = 0
IMG_SAMPLER = "k_euler_ancestral"
IMG_NOISE_SCHEDULE = "karras"
DIALOGUE_STYLE_ID = "apje9a173e1v0bux"
MAX_REQUEST_BYTES = 16 * 1024 * 1024
MAX_MESSAGE_CHARS = 16000
METADATA_CACHE_MAX_ENTRIES = 256
TIMELINE_POLL_CACHE_TTL = 25
EMOJI_CACHE_TTL = 3600
# 角色表情库可被创作者编辑，TTL 取短一些（60s）保证失效 key 及时反映
STICKER_CONTEXT_CACHE_TTL = 60


def _env_flag(name, default=False):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name, default, minimum=0):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw.strip()))
    except ValueError:
        return default


# 鉴权与传输安全配置
TOKEN_VALIDATION_CACHE_TTL = _env_int("ALIYA_TOKEN_VALIDATION_TTL", 15, minimum=0)
SESSION_COOKIE_NAME = "aliya_session"
SESSION_COOKIE_TTL = _env_int("ALIYA_SESSION_COOKIE_TTL", 24 * 60 * 60, minimum=60)
REQUIRE_SESSION_COOKIE = _env_flag("ALIYA_REQUIRE_SESSION_COOKIE", default=True)
ALLOW_INSECURE_DIRECT = _env_flag("ALIYA_ALLOW_INSECURE_DIRECT", default=False)
API_RATE_LIMIT_WINDOW_SECONDS = _env_int("ALIYA_RATE_LIMIT_WINDOW_SECONDS", 60, minimum=1)
AUTH_RATE_LIMIT_MAX = _env_int("ALIYA_AUTH_RATE_LIMIT_MAX", 30, minimum=1)
CONVERSATION_READ_RATE_LIMIT_MAX = _env_int("ALIYA_READ_RATE_LIMIT_MAX", 60, minimum=1)

# 已知泄露凭证（安全通告 #275/#391/#413）的 SHA-256 指纹，默认吊销；
# 可通过环境变量 ALIYA_REVOKED_TOKEN_HASHES（逗号分隔的 SHA-256 十六进制摘要）追加吊销。
_DEFAULT_REVOKED_TOKEN_HASHES = frozenset({
    "7ffde64aea3974d19dd99946f744ea80250aef8a19fd391ec281ef7ea99c10d5",
})
_REVOKED_TOKEN_HASHES = frozenset(
    set(_DEFAULT_REVOKED_TOKEN_HASHES)
    | {
        item.strip().lower()
        for item in os.environ.get("ALIYA_REVOKED_TOKEN_HASHES", "").split(",")
        if item.strip()
    }
)
_DENIED_USER_IDS = frozenset(
    item.strip()
    for item in os.environ.get("ALIYA_DENIED_USER_IDS", "").split(",")
    if item.strip()
)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES
LOCAL_CORS_ORIGINS = [
    "http://127.0.0.1:4000",
    "http://localhost:4000",
    "http://[::1]:4000",
]
CORS(app, resources={r"/api/*": {"origins": LOCAL_CORS_ORIGINS}}, supports_credentials=True)

FRONTEND_ROOT = Path(__file__).resolve().parent
TEMPLATES_ROOT = FRONTEND_ROOT / "templates"
STATIC_DIRS = {"audio", "css", "img", "js"}
CACHEABLE_STATIC_DIRS = {"audio", "img"}
SHORT_CACHE_STATIC_DIRS = {"css", "js"}
LEGACY_ENTRY_PATHS = {"index.html", "index-p.html", "index-m.html"}
UI_TEMPLATES = {
    "desktop": "desktop.html",
    "mobile": "mobile.html",
}
_TABLET_UA_RE = re.compile(r"\b(?:ipad|tablet|playbook|silk)\b", re.IGNORECASE)
_MOBILE_UA_RE = re.compile(
    r"\b(?:iphone|ipod|windows phone|iemobile|blackberry|bb10|opera mini|opera mobi|webos|phone|mobi|mobile)\b",
    re.IGNORECASE,
)

_metadata_cache = {}
_metadata_cache_inflight = {}
_metadata_cache_lock = threading.Lock()


@app.errorhandler(413)
def request_too_large(_error):
    return jsonify({"error": "请求体过大"}), 413


@app.after_request
def add_response_headers(response):
    path = request.path or "/"
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        f"script-src 'self' {MSK_ORIGIN}; "
        "style-src 'self' 'unsafe-inline'; "
        f"img-src 'self' data: blob: https: {MSK_ORIGIN}; "
        "media-src 'self'; "
        f"frame-src {MSK_ORIGIN}; "
        f"connect-src 'self' {MSK_ORIGIN} {MSK_WS_ORIGIN}; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'self'; form-action 'self'",
    )

    if _is_https_request():
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

    if response.status_code >= 400:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    elif path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    else:
        clean_path = path.lstrip("/")
        first_part = clean_path.split("/", 1)[0] if clean_path else ""
        if not clean_path or clean_path in LEGACY_ENTRY_PATHS:
            response.headers["Cache-Control"] = "no-cache, max-age=0, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        elif clean_path == "js/config.js":
            # 开发时会被频繁临时修改（切换 msk 实例），不允许缓存。
            response.headers["Cache-Control"] = "no-cache, max-age=0, must-revalidate"
        elif first_part in CACHEABLE_STATIC_DIRS:
            response.headers["Cache-Control"] = "public, max-age=86400"
        elif first_part in SHORT_CACHE_STATIC_DIRS:
            response.headers["Cache-Control"] = "public, max-age=300, must-revalidate"

    return response


class StyleEnforcementError(RuntimeError):
    pass


class TokenAuthError(PermissionError):
    def __init__(self, message, status_code=401):
        super().__init__(message)
        self.status_code = status_code


class TokenValidationUnavailableError(RuntimeError):
    pass


def _normalize_ip(addr):
    text = str(addr or "").strip()
    if text.lower().startswith("::ffff:") and "." in text:
        text = text[7:]
    return text


def _is_loopback_ip(addr):
    normalized = _normalize_ip(addr)
    if not normalized:
        return False
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return normalized in {"localhost"}


_TRUSTED_PROXIES = frozenset(
    _normalize_ip(item)
    for item in os.environ.get("ALIYA_TRUSTED_PROXIES", "127.0.0.1,::1,8.134.134.231").split(",")
    if _normalize_ip(item)
)


def _direct_remote_ip():
    return _normalize_ip(request.environ.get("REMOTE_ADDR", ""))


def _is_from_trusted_proxy():
    direct = _direct_remote_ip()
    return _is_loopback_ip(direct) or direct in _TRUSTED_PROXIES


def _client_ip():
    direct = _direct_remote_ip()
    if not _is_from_trusted_proxy():
        return direct
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        return _normalize_ip(xff.split(",")[-1])
    return direct


def _forwarded_proto():
    if not _is_from_trusted_proxy():
        return ""
    xfp = request.headers.get("X-Forwarded-Proto", "")
    if not xfp:
        return ""
    return xfp.split(",")[-1].strip().lower()


def _is_https_request():
    if request.is_secure:
        return True
    return _forwarded_proto() == "https"


@app.before_request
def _enforce_secure_transport():
    """阻止公网明文 HTTP 直连绕过 HTTPS 反向代理传输凭据。"""
    if ALLOW_INSECURE_DIRECT:
        return None
    direct = _direct_remote_ip()
    path = request.path or "/"
    if _is_from_trusted_proxy():
        proto = _forwarded_proto()
        # 代理明确标记为非 HTTPS 且客户端非本机回环时，禁止明文访问 API。
        if proto and proto != "https" and not _is_loopback_ip(_client_ip()) and path.startswith("/api/"):
            logging.warning("拒绝经由代理的明文 HTTP API 请求: client=%s path=%s proto=%s", _client_ip(), path, proto)
            return jsonify({"error": "禁止通过明文 HTTP 访问接口，请使用 HTTPS"}), 403
        return None
    if not request.is_secure:
        logging.warning("拒绝非加密直连请求: remote=%s path=%s", direct or "-", path)
        if path.startswith("/api/"):
            return jsonify({"error": "禁止通过明文 HTTP 直连访问，请通过 HTTPS 入口访问"}), 403
        return Response("Forbidden: direct cleartext HTTP access is disabled.\n", status=403, mimetype="text/plain; charset=utf-8")
    return None


def _load_or_create_session_secret():
    env_secret = os.environ.get("ALIYA_SESSION_SECRET", "").strip()
    if env_secret:
        return env_secret.encode("utf-8")
    root_hash = hashlib.sha256(str(FRONTEND_ROOT).encode("utf-8")).hexdigest()[:12]
    key_path = Path(tempfile.gettempdir()) / f"aliya_web_session_{root_hash}.key"
    try:
        try:
            fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, secrets.token_hex(32).encode("ascii"))
            finally:
                os.close(fd)
        except FileExistsError:
            pass
        raw = key_path.read_text(encoding="ascii").strip()
        if len(raw) >= 32:
            return raw.encode("ascii")
    except OSError as exc:
        logging.warning("无法读写共享会话签名密钥文件，回退到进程内随机密钥: %s", exc)
    return secrets.token_bytes(32)


_SESSION_SECRET = _load_or_create_session_secret()
_api_rate_limit_buckets = {}
_api_rate_limit_lock = threading.Lock()
_API_RATE_LIMIT_MAX_KEYS = 4096


def _b64url_encode(raw_bytes):
    return base64.urlsafe_b64encode(raw_bytes).rstrip(b"=").decode("ascii")


def _b64url_decode(text):
    if not isinstance(text, str) or not text:
        return None
    padding = "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode((text + padding).encode("ascii"))
    except Exception:
        return None


def _sign_session_cookie(user_id, token):
    now = int(time.time())
    payload = {
        "uid": str(user_id),
        "tfp": _token_fingerprint(token)[:32],
        "iat": now,
        "exp": now + SESSION_COOKIE_TTL,
        "sid": secrets.token_hex(8),
    }
    encoded = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = _b64url_encode(hmac.new(_SESSION_SECRET, encoded.encode("ascii"), hashlib.sha256).digest())
    return f"{encoded}.{sig}"


def _verify_session_cookie(cookie_value):
    if not isinstance(cookie_value, str) or "." not in cookie_value:
        return None
    parts = cookie_value.split(".", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    encoded, provided_sig = parts
    expected_sig = _b64url_encode(hmac.new(_SESSION_SECRET, encoded.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(provided_sig, expected_sig):
        return None
    raw = _b64url_decode(encoded)
    if not raw:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    try:
        exp = int(payload.get("exp", 0))
    except (TypeError, ValueError):
        return None
    if exp <= int(time.time()):
        return None
    if not isinstance(payload.get("uid"), str) or not payload["uid"]:
        return None
    if not isinstance(payload.get("tfp"), str) or not payload["tfp"]:
        return None
    return payload


def _attach_session_cookie(response, user_id, token):
    response.set_cookie(
        SESSION_COOKIE_NAME,
        _sign_session_cookie(user_id, token),
        max_age=SESSION_COOKIE_TTL,
        httponly=True,
        samesite="Lax",
        secure=_is_https_request(),
        path="/api",
    )
    return response


def _clear_session_cookie(response):
    response.delete_cookie(SESSION_COOKIE_NAME, path="/api", samesite="Lax")
    return response


def _check_api_rate_limit(bucket, key, limit, window_seconds=API_RATE_LIMIT_WINDOW_SECONDS):
    now = time.monotonic()
    cutoff = now - float(window_seconds)
    full_key = (bucket, str(key))
    with _api_rate_limit_lock:
        if len(_api_rate_limit_buckets) >= _API_RATE_LIMIT_MAX_KEYS:
            stale = [
                k for k, dq in _api_rate_limit_buckets.items()
                if not dq or dq[-1] <= cutoff
            ]
            for k in stale:
                _api_rate_limit_buckets.pop(k, None)
            if len(_api_rate_limit_buckets) >= _API_RATE_LIMIT_MAX_KEYS:
                _api_rate_limit_buckets.clear()
        dq = _api_rate_limit_buckets.get(full_key)
        if dq is None:
            dq = deque()
            _api_rate_limit_buckets[full_key] = dq
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= limit:
            retry_after = max(1, int(dq[0] + float(window_seconds) - now) + 1)
            return False, retry_after
        dq.append(now)
        return True, 0


def _rate_limit_error_response(retry_after):
    resp = jsonify({"error": "请求过于频繁，请稍后再试"})
    resp.status_code = 429
    resp.headers["Retry-After"] = str(retry_after)
    return resp


def _misskey_headers(extra=None):
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json, text/plain, */*",
        "Origin": f"{MSK_ORIGIN}",
    }
    if has_request_context():
        ip = _client_ip()
        if ip:
            headers["X-Forwarded-For"] = ip
    if extra:
        headers.update(extra)
    return headers


def _build_http_session():
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=4, pool_maxsize=32, max_retries=0)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


# Flask 的线程模型是每个请求一个新线程，线程级 Session 无法复用连接；
# 共享一个进程级连接池，避免每次代理请求都重新做 TCP/TLS 握手。
_http_session = _build_http_session()


def _http_post(url, **kwargs):
    return _http_session.post(url, **kwargs)


def _token_fingerprint(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _metadata_cache_key(namespace, token=None):
    owner = _token_fingerprint(token) if token else "global"
    return namespace, owner


def _cleanup_metadata_cache_locked(now=None):
    now = time.monotonic() if now is None else now
    expired = [key for key, item in _metadata_cache.items() if item["expires_at"] <= now]
    for key in expired:
        _metadata_cache.pop(key, None)
    while len(_metadata_cache) > METADATA_CACHE_MAX_ENTRIES:
        oldest_key = min(_metadata_cache, key=lambda key: _metadata_cache[key]["stored_at"])
        _metadata_cache.pop(oldest_key, None)


def _cached_metadata(namespace, token, ttl, loader):
    """Return an isolated cache copy and collapse concurrent misses for one key."""
    key = _metadata_cache_key(namespace, token)
    while True:
        now = time.monotonic()
        with _metadata_cache_lock:
            _cleanup_metadata_cache_locked(now)
            item = _metadata_cache.get(key)
            if item and item["expires_at"] > now:
                return copy.deepcopy(item["value"])
            event = _metadata_cache_inflight.get(key)
            if event is None:
                event = threading.Event()
                _metadata_cache_inflight[key] = event
                is_loader = True
            else:
                is_loader = False

        if is_loader:
            break
        event.wait(timeout=35)

    try:
        value = loader()
        now = time.monotonic()
        with _metadata_cache_lock:
            _cleanup_metadata_cache_locked(now)
            if key not in _metadata_cache and len(_metadata_cache) >= METADATA_CACHE_MAX_ENTRIES:
                oldest_key = min(_metadata_cache, key=lambda cache_key: _metadata_cache[cache_key]["stored_at"])
                _metadata_cache.pop(oldest_key, None)
            _metadata_cache[key] = {
                "value": copy.deepcopy(value),
                "stored_at": now,
                "expires_at": now + max(1, float(ttl)),
            }
        return copy.deepcopy(value)
    finally:
        with _metadata_cache_lock:
            completed = _metadata_cache_inflight.pop(key, None)
            if completed:
                completed.set()


def _invalidate_metadata(namespace, token=None):
    with _metadata_cache_lock:
        _metadata_cache.pop(_metadata_cache_key(namespace, token), None)


def _cleanup_session_state_locked(now=None):
    now = now or time.time()
    expired = [
        key for key, item in _session_state.items()
        if now - float(item.get("updated_at", 0)) > SESSION_STATE_TTL
    ]
    for key in expired:
        _session_state.pop(key, None)


def _get_cached_session_id(token, user_id=None):
    now = time.time()
    key = _token_fingerprint(token)
    with _session_state_lock:
        _cleanup_session_state_locked(now)
        item = _session_state.get(key)
        if not item:
            return None
        cached_uid = item.get("user_id")
        if user_id and cached_uid and cached_uid != user_id:
            return None
        item["updated_at"] = now
        return item.get("session_id")


def _set_cached_session_id(token, session_id, user_id=None):
    if not session_id:
        return
    with _session_state_lock:
        _cleanup_session_state_locked()
        _session_state[_token_fingerprint(token)] = {
            "session_id": session_id,
            "user_id": str(user_id) if user_id else None,
            "updated_at": time.time(),
        }


def _clear_cached_session_id(token, session_id=None):
    key = _token_fingerprint(token)
    with _session_state_lock:
        item = _session_state.get(key)
        if item and (session_id is None or item.get("session_id") == session_id):
            _session_state.pop(key, None)


# 每个 token 的会话解析锁：串行化同一账号的会话解析，避免并发首请求重复创建会话。
_token_op_locks = {}
_token_op_locks_guard = threading.Lock()
# 每个 token 同时只允许一个 /api/chat 在途，避免并发请求堆满上游 120s 长连接。
_chat_inflight = set()
_chat_inflight_guard = threading.Lock()
_TOKEN_OP_LOCKS_CAP = 2048


def _token_op_lock(token):
    key = _token_fingerprint(token)
    with _token_op_locks_guard:
        lock = _token_op_locks.get(key)
        if lock is None:
            if len(_token_op_locks) >= _TOKEN_OP_LOCKS_CAP:
                _token_op_locks.clear()
            lock = threading.Lock()
            _token_op_locks[key] = lock
        return lock


def _chat_try_enter(token):
    """尝试进入 chat 临界区；同一 token 已有请求在途时返回 False。"""
    key = _token_fingerprint(token)
    with _chat_inflight_guard:
        if key in _chat_inflight:
            return False
        _chat_inflight.add(key)
        return True


def _chat_exit(token):
    key = _token_fingerprint(token)
    with _chat_inflight_guard:
        _chat_inflight.discard(key)


def _create_session_data(token):
    if IS_OFFICIAL_MSK:
        _ensure_required_style_subscription({"styleId": DIALOGUE_STYLE_ID}, token)
    url = f"{MSK_ORIGIN}/api/agents/sessions/create"
    payload = {
        "characterId": CHARACTER_ID,
        "dialogueStyleId": DIALOGUE_STYLE_ID,
        "i": token,
        "sessionKind": "community",
    }
    resp = _http_post(url, json=payload, headers=_misskey_headers(), timeout=30)
    resp.raise_for_status()
    data = resp.json()
    session_id = data.get("id")
    if not session_id:
        raise ValueError(f"响应中缺少会话 id: {data}")
    return data


def _list_mine_data(token):
    url = f"{MSK_ORIGIN}/api/agents/sessions/list-mine"
    resp = _http_post(url, json={"i": token}, headers=_misskey_headers(), timeout=30)
    resp.raise_for_status()
    return resp.json()


def _list_usable_styles_data(token):
    url = f"{MSK_ORIGIN}/api/agents/styles/list-usable"
    resp = _http_post(url, json={"i": token}, headers=_misskey_headers(), timeout=30)
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, list) else []


def _usable_style_ids(token):
    return {
        item.get("id")
        for item in _list_usable_styles_data(token)
        if isinstance(item, dict) and item.get("id")
    }


def _show_session_data(token, session_id):
    url = f"{MSK_ORIGIN}/api/agents/sessions/show"
    payload = {"i": token, "sessionId": session_id}
    resp = _http_post(url, json=payload, headers=_misskey_headers(), timeout=30)
    resp.raise_for_status()
    return resp.json()

def _session_character_id(session):
    if not isinstance(session, dict):
        return None
    for key in ("characterId", "agentCharacterId"):
        value = session.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for key in ("character", "agentCharacter"):
        value = session.get(key)
        if isinstance(value, dict):
            character_id = value.get("id")
            if isinstance(character_id, str) and character_id.strip():
                return character_id.strip()
    return None


def _session_owner_id(session):
    if not isinstance(session, dict):
        return None
    owner_id = session.get("userId")
    if isinstance(owner_id, str) and owner_id.strip():
        return owner_id.strip()
    user_obj = session.get("user")
    if isinstance(user_obj, dict):
        uid = user_obj.get("id")
        if isinstance(uid, str) and uid.strip():
            return uid.strip()
    return None


def _check_session_ownership(session, user_id=None):
    if not user_id:
        return
    owner_id = _session_owner_id(session)
    if owner_id and owner_id != str(user_id):
        raise PermissionError("无权访问该会话")


def _is_aliya_session(session, allowed_character_ids=None):
    # 非官方域名不存在 Aliya 角色，任何会话都允许操作。
    if not IS_OFFICIAL_MSK:
        return True
    character_id = _session_character_id(session)
    if allowed_character_ids is None:
        allowed_character_ids = {CHARACTER_ID}
    return character_id in allowed_character_ids


def _resolve_aliya_character_ids(sessions):
    """只允许固定 Aliya characterId，绝不根据可编辑名称推断角色。"""
    return {CHARACTER_ID}


def _ensure_session_id(token, create_if_missing=True, user_id=None):
    """确保当前 token 对应账号有一个 Aliya 会话（按 token 串行，避免并发重复创建）。"""
    with _token_op_lock(token):
        return _ensure_session_locked(token, create_if_missing, user_id=user_id)[0]


def _ensure_session(token, user_id=None):
    """同 _ensure_session_id，但在已经拿到会话详情时一并返回，省去调用方再请求一次 sessions/show。"""
    with _token_op_lock(token):
        return _ensure_session_locked(token, True, user_id=user_id)


def _ensure_session_locked(token, create_if_missing=True, user_id=None):
    """返回 (session_id, session_data)；session_data 仅在本次已请求过 sessions/show 时非空。"""
    cached_session_id = _get_cached_session_id(token, user_id=user_id)

    if cached_session_id:
        try:
            current_session = _show_session_data(token, cached_session_id)
            _check_session_ownership(current_session, user_id)
            if _is_aliya_session(current_session):
                _ensure_required_session_style(token, cached_session_id, current_session)
                return cached_session_id, current_session
            logging.info(
                f"当前会话角色不匹配，准备重新选择 Aliya 会话: "
                f"{cached_session_id} characterId={_session_character_id(current_session)}"
            )
            _clear_cached_session_id(token, cached_session_id)
        except PermissionError:
            _clear_cached_session_id(token, cached_session_id)
            raise
        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status in (401,):
                _invalidate_token_auth(token)
                raise
            if status not in (400, 403, 404):
                raise
            logging.info(f"当前会话不可用，准备重新选择会话: {cached_session_id}")
            _clear_cached_session_id(token, cached_session_id)

    sessions = _list_mine_data(token)
    allowed_ids = _resolve_aliya_character_ids(sessions)
    aliya_sessions = [s for s in sessions if _is_aliya_session(s, allowed_ids)] if isinstance(sessions, list) else []
    if aliya_sessions:
        session_id = aliya_sessions[0].get("id")
        if session_id:
            _check_session_ownership(aliya_sessions[0], user_id)
            _ensure_required_session_style(token, session_id, aliya_sessions[0])
            _set_cached_session_id(token, session_id, user_id=user_id)
            logging.info(f">>> 已自动切换到 Aliya 会话: {session_id}")
            return session_id, None

    if create_if_missing:
        data = _create_session_data(token)
        session_id = data["id"]
        _set_cached_session_id(token, session_id, user_id=user_id)
        logging.info(f">>> 已自动创建会话: {session_id}")
        return session_id, None

    return None, None


def _safe_frontend_path(filename):
    normalized = filename.replace("\\", "/")
    parts = PurePosixPath(normalized).parts
    if not parts or normalized.startswith("/") or "\x00" in normalized:
        abort(404)
    if any(part in ("", ".", "..") for part in parts):
        abort(404)
    return normalized, parts


def _is_valid_token_format(token):
    if not isinstance(token, str) or not token or len(token) > 2048:
        return False
    return not any(ord(ch) < 32 or ord(ch) == 127 for ch in token)


def _is_token_revoked(token):
    return _token_fingerprint(token).lower() in _REVOKED_TOKEN_HASHES


def _invalidate_token_auth(token):
    if not token:
        return
    _invalidate_metadata("token_auth", token)
    _clear_cached_session_id(token)


def _token_from_request(data=None, allow_header=True):
    if data is None:
        data = request.get_json(silent=True) or {}
    token = _token_from_json(data)
    if token:
        return token
    if allow_header:
        token = str(request.headers.get("X-Aliya-Token", "") or "").strip()
        if _is_valid_token_format(token):
            return token
    return ""


def _token_from_json(data):
    if not isinstance(data, dict):
        return ""
    raw_token = data.get("token")
    if not isinstance(raw_token, str):
        return ""
    token = raw_token.strip()
    return token if _is_valid_token_format(token) else ""


def _verify_token_active(token, force_refresh=False):
    """主动向 Misskey /api/i 校验 token 有效性，并检查吊销清单与账号状态。"""
    if not _is_valid_token_format(token):
        raise TokenAuthError("缺少鉴权 token", 401)
    if _is_token_revoked(token):
        _invalidate_token_auth(token)
        raise TokenAuthError("该 token 已被吊销，请更换新的 Misskey token", 401)

    def _loader():
        try:
            body = _validate_misskey_token(token)
        except requests.exceptions.RequestException as exc:
            raise TokenValidationUnavailableError(str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise TokenAuthError("token 验证响应无效", 502) from exc
        if body is None:
            _invalidate_token_auth(token)
            raise TokenAuthError("token 无效或已过期", 401)
        user_id = body.get("id")
        if not isinstance(user_id, str) or not user_id.strip():
            _invalidate_token_auth(token)
            raise TokenAuthError("token 无效或已过期", 401)
        user_id = user_id.strip()
        if body.get("isSuspended") is True or user_id in _DENIED_USER_IDS:
            _invalidate_token_auth(token)
            raise TokenAuthError("当前账号已被限制访问", 403)
        return {
            "id": user_id,
            "username": body.get("username"),
            "name": body.get("name"),
        }

    if force_refresh or TOKEN_VALIDATION_CACHE_TTL <= 0:
        user = _loader()
        if TOKEN_VALIDATION_CACHE_TTL > 0:
            key = _metadata_cache_key("token_auth", token)
            now = time.monotonic()
            with _metadata_cache_lock:
                _cleanup_metadata_cache_locked(now)
                _metadata_cache[key] = {
                    "value": copy.deepcopy(user),
                    "stored_at": now,
                    "expires_at": now + float(TOKEN_VALIDATION_CACHE_TTL),
                }
        return user

    return _cached_metadata("token_auth", token, TOKEN_VALIDATION_CACHE_TTL, _loader)


def _authenticate_request(data=None, allow_header=False):
    """统一鉴权：校验 token 格式、吊销清单、上游 /api/i 有效性以及签名会话 Cookie 绑定。"""
    token = _token_from_request(data, allow_header=allow_header)
    client_ip = _client_ip() or "-"
    path = request.path or "/"
    if not token:
        logging.warning("鉴权失败(缺少 token): ip=%s path=%s", client_ip, path)
        return None, None, (jsonify({"error": "缺少鉴权 token"}), 401)

    token_fp_short = _token_fingerprint(token)[:12]
    try:
        user = _verify_token_active(token, force_refresh=False)
    except TokenAuthError as exc:
        logging.warning(
            "鉴权失败(token 校验未通过): ip=%s path=%s fp=%s status=%s reason=%s",
            client_ip, path, token_fp_short, exc.status_code, exc,
        )
        return None, None, (jsonify({"error": str(exc)}), exc.status_code)
    except TokenValidationUnavailableError as exc:
        logging.error("鉴权失败(无法连接上游校验): ip=%s path=%s fp=%s err=%s", client_ip, path, token_fp_short, exc)
        return None, None, (jsonify({"error": "暂时无法验证 token"}), 502)

    if REQUIRE_SESSION_COOKIE:
        cookie_payload = _verify_session_cookie(request.cookies.get(SESSION_COOKIE_NAME))
        expected_tfp = _token_fingerprint(token)[:32]
        if (
            cookie_payload is None
            or cookie_payload.get("uid") != user["id"]
            or not hmac.compare_digest(cookie_payload.get("tfp", ""), expected_tfp)
        ):
            logging.warning(
                "鉴权失败(缺少或无效的会话绑定 Cookie): ip=%s path=%s uid=%s fp=%s",
                client_ip, path, user["id"], token_fp_short,
            )
            return None, None, (jsonify({"error": "会话未激活或已过期，请重新验证 token"}), 401)

    return token, user, None


def _audit_conversation_read(endpoint, user, token, session_id, message_count):
    logging.info(
        "[AUDIT] conversation_read endpoint=%s ip=%s uid=%s fp=%s session_id=%s messages=%s",
        endpoint,
        _client_ip() or "-",
        user.get("id") if isinstance(user, dict) else "-",
        _token_fingerprint(token)[:12] if token else "-",
        session_id or "-",
        message_count,
    )


def _string_from_json(data, key, max_len=None):
    if not isinstance(data, dict):
        return ""
    value = data.get(key)
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if max_len is not None and len(value) > max_len:
        return ""
    return value


def _is_mobile_user_agent(user_agent, ch_mobile=None):
    """根据浏览器 Client Hints（Sec-CH-UA-Mobile）与 User-Agent 判断是否为移动端。"""
    if isinstance(ch_mobile, str) and ch_mobile.strip() == "?1":
        return True
    ua = str(user_agent or "")
    if not ua:
        return False
    if _TABLET_UA_RE.search(ua):
        return False
    return _MOBILE_UA_RE.search(ua) is not None


def _select_ui_variant():
    """选择根路径 UI 形态：支持 ?view= / ?ui= 调试覆盖，默认按浏览器 UA 自动选择。"""
    forced = (request.args.get("view") or request.args.get("ui") or "").strip().lower()
    if forced in {"pc", "desktop"}:
        return "desktop"
    if forced in {"m", "mobile"}:
        return "mobile"
    if _is_mobile_user_agent(
        request.headers.get("User-Agent", ""),
        request.headers.get("Sec-CH-UA-Mobile", ""),
    ):
        return "mobile"
    return "desktop"


@app.route("/", methods=["GET"])
def index():
    variant = _select_ui_variant()
    response = send_from_directory(TEMPLATES_ROOT, UI_TEMPLATES[variant])
    response.headers["Vary"] = "User-Agent, Sec-CH-UA-Mobile"
    response.headers["Accept-CH"] = "Sec-CH-UA-Mobile"
    return response


@app.route("/js/config.js", methods=["GET"])
def frontend_config_script():
    # 由启动参数决定 msk 源并注入前端，替代静态 config.js（单一权威来源）。
    body = "window.ALIYA_MSK_ORIGIN = %s;\n" % json.dumps(MSK_ORIGIN)
    return Response(body, mimetype="application/javascript; charset=utf-8")


@app.route("/<path:filename>", methods=["GET"])
def frontend_file(filename):
    filename, parts = _safe_frontend_path(filename)
    if filename in LEGACY_ENTRY_PATHS:
        qs = request.query_string.decode("utf-8", errors="ignore")
        target = f"/?{qs}" if qs else "/"
        return redirect(target, code=301)
    first_part = parts[0]
    if filename == "favicon.ico":
        return send_from_directory(FRONTEND_ROOT, filename)
    if first_part in STATIC_DIRS and len(parts) > 1:
        return send_from_directory(FRONTEND_ROOT / first_part, "/".join(parts[1:]))
    abort(404)

#消息存储
_RATE_LIMIT_HINT_TEXT = "刚刚聊的有点累了，休息一下马上恢复～"
_RATE_LIMIT_LOCKOUT_SECONDS = 30
_RATE_LIMIT_HINT_COOLDOWN_SECONDS = 60
_rate_limit_state = {}  # (namespace, token) -> {"locked_until": float, "last_hint_at": float}
_rate_limit_lock = threading.Lock()


def _is_rate_limit_response(response):
    """检测 MSK 响应是否为速率限制。"""
    if response is None or response.status_code != 429:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    error = body.get("error")
    if isinstance(error, dict):
        return error.get("code") == "RATE_LIMIT_EXCEEDED" or error.get("kind") == "client"
    return False


def _is_rate_limit_locked(namespace, token):
    """是否仍处在限流锁定期内；锁内不再调用"""
    now = time.monotonic()
    key = (namespace, _token_fingerprint(token))
    with _rate_limit_lock:
        state = _rate_limit_state.get(key)
        return bool(state and state["locked_until"] > now)


def _record_rate_limit(namespace, token):
    """被 MSK 限流后调用：刷新锁状态，并返回一条提示消息（None 表示不该再注入）。"""
    now = time.monotonic()
    key = (namespace, _token_fingerprint(token))
    with _rate_limit_lock:
        _cleanup_rate_limit_locked(now)
        state = _rate_limit_state.get(key)
        if state and state["locked_until"] > now:
            # 已在锁内：按冷却决定是否再提示，避免刷屏。
            if now - state["last_hint_at"] < _RATE_LIMIT_HINT_COOLDOWN_SECONDS:
                return None
            state["last_hint_at"] = now
            return _rate_limit_hint_message(namespace)
        _rate_limit_state[key] = {
            "locked_until": now + _RATE_LIMIT_LOCKOUT_SECONDS,
            "last_hint_at": now,
        }
        return _rate_limit_hint_message(namespace)


def _rate_limit_hint_message(namespace):
    """构造提示消息"""
    return {
        "id": f"rate_limit_hint:{namespace}:{int(time.time() * 1000)}",
        "role": "assistant",
        "content": _RATE_LIMIT_HINT_TEXT,
        "createdAt": None,
        "file": None,
        "imageRecognitionStatus": None,
        "imageRecognitionDescription": None,
        "proactiveScheduleActionTypes": [],
        "proactiveScheduleControlFailed": False,
        "_rate_limit_hint": True,
    }


def _cleanup_rate_limit_locked(now):
    expired = [key for key, state in _rate_limit_state.items() if state["locked_until"] <= now]
    for key in expired:
        _rate_limit_state.pop(key, None)


messages_store = deque(maxlen=200)
_msg_id_counter = 0
_lock = threading.Lock()

def _message_owner_key(token):
    return _token_fingerprint(token) if token else None


def _add_message(role, content, msk_msg_id=None, token=None, metadata=None, session_id=None):
    """线程安全地添加消息到存储"""
    global _msg_id_counter
    owner = _message_owner_key(token)
    with _lock:
        _msg_id_counter += 1
        msg = {
            "id": _msg_id_counter,
            "role": role,
            "content": content,
            "msk_msg_id": msk_msg_id, # 存储Misskey的消息ID供前端调图使用
            "timestamp": time.time(),
            "owner": owner,
            "session_id": session_id,
        }
        if isinstance(metadata, dict):
            msg.update(metadata)
        messages_store.append(msg)
    return msg


def _messages_for_token(token):
    owner = _message_owner_key(token)
    return [m for m in messages_store if m.get("owner") == owner]


def _public_message(message):
    return {k: v for k, v in message.items() if k != "owner"}

#Flask API
@app.route("/api/messages", methods=["GET"])
def get_messages():
    """返回所有历史消息"""
    token, user, auth_err = _authenticate_request(allow_header=True)
    if auth_err:
        return auth_err
    allowed, retry_after = _check_api_rate_limit(
        "conversation_read",
        f"{_client_ip()}:{_token_fingerprint(token)[:16]}",
        CONVERSATION_READ_RATE_LIMIT_MAX,
    )
    if not allowed:
        logging.warning("触发对话读取限流: endpoint=/api/messages ip=%s uid=%s", _client_ip(), user["id"])
        return _rate_limit_error_response(retry_after)
    with _lock:
        msgs = [_public_message(m) for m in _messages_for_token(token)]
    _audit_conversation_read("/api/messages", user, token, None, len(msgs))
    return jsonify({"messages": msgs})

@app.route("/api/emojis", methods=["GET"])
def get_emojis():
    """实例自定义表情目录（公开数据，无需鉴权），供渲染器解析 :name: 短码。"""
    def _load():
        data = _misskey_api_post(None, "emojis", {}, timeout=15)
        emojis = data.get("emojis") if isinstance(data, dict) else None
        if not isinstance(emojis, list):
            raise ValueError("emojis 响应格式异常")
        mapping = {}
        for e in emojis:
            if isinstance(e, dict):
                name = e.get("name")
                url = e.get("url") or e.get("publicUrl") or e.get("originalUrl")
                if name and url:
                    mapping[name] = url
        return mapping

    try:
        mapping = _cached_metadata("emojis", None, EMOJI_CACHE_TTL, _load)
    except Exception as e:
        logging.warning("获取表情目录失败：%s", e)
        return jsonify({"error": "获取表情目录失败"}), 502
    return jsonify({"emojiMap": mapping})


def _sticker_file_entry(file_info):
    """从 DriveFile pack 中提取贴纸渲染所需字段；动图须用原图保留动画。"""
    if not isinstance(file_info, dict):
        return None
    url = file_info.get("url")
    if not url:
        return None
    return {
        "url": url,
        "thumbnailUrl": file_info.get("thumbnailUrl"),
        "type": file_info.get("type"),
    }


@app.route("/api/sticker_context", methods=["POST"])
def get_sticker_context():
    """表情包渲染上下文：实例开关（/api/meta）+ 当前会话角色表情包 key→文件映射。"""
    data = request.get_json(silent=True) or {}
    token, user, auth_err = _authenticate_request(data, allow_header=False)
    if auth_err:
        return auth_err
    try:
        session_id = _current_or_requested_session_id(data, token, user_id=user["id"], create_if_missing=False)
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        if status in (401, 403):
            _invalidate_token_auth(token)
        return jsonify({"error": f"获取会话失败: {status}"}), status
    except Exception as e:
        logging.error(f"表情包上下文解析会话失败: {e}")
        return jsonify({"error": f"解析会话失败: {e}"}), 500

    if not session_id:
        return jsonify({"enabled": False, "stickers": {}})

    def _load():
        try:
            meta = _cached_metadata("agent_models", None, 300, _load_meta_json)
        except Exception as e:
            logging.warning(f"获取 meta 失败，表情包开关按关闭处理: {e}")
            meta = {}
        session = _show_session_data(token, session_id)
        _check_session_ownership(session, user["id"])
        stickers = {}
        raw_stickers = session.get("characterStickers") if isinstance(session, dict) else None
        for item in (raw_stickers or []):
            if not isinstance(item, dict):
                continue
            entry = _sticker_file_entry(item.get("file"))
            key = item.get("key")
            if key and entry:
                stickers[str(key)] = entry
        return {
            "enabled": isinstance(meta, dict) and meta.get("agentStickerEnabled") is True,
            "stickers": stickers,
        }

    try:
        context = _cached_metadata(f"sticker_ctx:{session_id}", token, STICKER_CONTEXT_CACHE_TTL, _load)
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        if status in (401, 403):
            _invalidate_token_auth(token)
        logging.error(f"获取表情包上下文失败 {status}")
        return jsonify({"error": f"获取表情包上下文失败: {status}"}), status
    except requests.exceptions.RequestException as e:
        logging.error(f"获取表情包上下文请求异常: {e}")
        return jsonify({"error": str(e)}), 500
    return jsonify(context)

@app.route("/api/poll", methods=["POST"])
def poll():
    """轮询 MSK 权威时间线快照，用于同步主动消息、编辑与回溯删除。"""
    data = request.get_json(silent=True) or {}
    token, user, auth_err = _authenticate_request(data, allow_header=False)
    if auth_err:
        return auth_err
    allowed, retry_after = _check_api_rate_limit(
        "conversation_read",
        f"{_client_ip()}:{_token_fingerprint(token)[:16]}",
        CONVERSATION_READ_RATE_LIMIT_MAX,
    )
    if not allowed:
        logging.warning("触发对话读取限流: endpoint=/api/poll ip=%s uid=%s", _client_ip(), user["id"])
        return _rate_limit_error_response(retry_after)

    try:
        session_id = _current_or_requested_session_id(data, token, user_id=user["id"], create_if_missing=False)
        if not session_id:
            _audit_conversation_read("/api/poll", user, token, None, 0)
            return jsonify({
                "messages": [],
                "session_id": None,
                "snapshot": True,
            })
        namespace = _timeline_cache_namespace(session_id)
        # 锁定期内直接返回兜底，避免在已限流的状态下继续打 MSK。
        if _is_rate_limit_locked(namespace, token):
            return jsonify({
                "messages": [],
                "session_id": session_id,
                "snapshot": True,
                "rate_limited": True,
            })
        try:
            messages = _cached_metadata(
                namespace,
                token,
                TIMELINE_POLL_CACHE_TTL,
                lambda: _timeline_messages_data(token, session_id, limit=30),
            )
        except requests.exceptions.HTTPError as e:
            if _is_rate_limit_response(getattr(e, "response", None)):
                hint = _record_rate_limit(namespace, token)
                logging.warning(f"轮询被 MSK 限流，已锁定 {namespace} {_RATE_LIMIT_LOCKOUT_SECONDS}s")
                return jsonify({
                    "messages": [hint] if hint else [],
                    "session_id": session_id,
                    "snapshot": True,
                    "rate_limited": True,
                })
            raise
        _audit_conversation_read("/api/poll", user, token, session_id, len(messages))
        return jsonify({
            "messages": messages,
            "session_id": session_id,
            "snapshot": True,
        })
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        if status in (401, 403):
            _invalidate_token_auth(token)
        detail = e.response.text if e.response is not None else str(e)
        logging.error(f"轮询消息时间线失败 {status}: {detail}")
        return jsonify({"error": f"轮询消息时间线失败: {status}", "detail": detail}), status
    except requests.exceptions.RequestException as e:
        logging.error(f"轮询消息时间线请求异常: {e}")
        return jsonify({"error": str(e)}), 500
    except (KeyError, TypeError, ValueError) as e:
        logging.error(f"解析轮询消息时间线失败: {e}")
        return jsonify({"error": f"数据解析失败: {str(e)}"}), 500

@app.route("/api/chat", methods=["POST"])
def chat():
    """cosmos和aliya的双向奔赴"""
    data = request.get_json(silent=True) or {}
    token, user, auth_err = _authenticate_request(data, allow_header=False)
    if auth_err:
        return auth_err
    raw_message = data.get("message") if isinstance(data, dict) else None
    if not isinstance(raw_message, str):
        return jsonify({"error": "消息必须是字符串"}), 400
    player_msg = raw_message.strip()
    file_id = _string_from_json(data, "file_id", 128)
    if not player_msg and not file_id:
        return jsonify({"error": "消息不能为空"}), 400
    if len(player_msg) > MAX_MESSAGE_CHARS:
        return jsonify({"error": f"消息不能超过 {MAX_MESSAGE_CHARS} 字符"}), 400

    if not _chat_try_enter(token):
        return jsonify({"error": "上一条消息仍在处理中，请稍候再试"}), 429
    try:
        try:
            session_id = _current_or_requested_session_id(data, token, user_id=user["id"])
        except PermissionError as e:
            return jsonify({"status": "error", "reply": str(e)}), 403
        except Exception as e:
            logging.error(f"发送消息前解析会话失败: {e}")
            return jsonify({"status": "error", "reply": f"准备会话失败: {e}"}), 500
        # client_request_id 透传给 Misskey 作幂等键，防止网络重试导致同一条消息发两次。
        client_request_id = _string_from_json(data, "client_request_id", 64)
        _set_cached_session_id(token, session_id, user_id=user["id"])
        _add_message("player", player_msg or "[图片消息]", token=token, metadata={"file_id": file_id} if file_id else None, session_id=session_id)
        result = _send_to_misskey(player_msg, token, file_id=file_id, session_id=session_id, client_request_id=client_request_id)

        if isinstance(result, dict) and result.get("banned"):
            if result.get("code") == "AGENT_CHARACTER_MODERATION_BANNED":
                warning = "该角色已被管理员停用，无法继续对话。"
            else:
                warning = "该会话因违规已被封禁，无法继续发送消息。请遵守平台守则否则将面临严重处罚。如有疑问请联系管理员。"
            return jsonify({
                "status": "error",
                "reply": warning,
                "session_banned": True,
            })
        if isinstance(result, dict) and result.get("audit_blocked"):
            category = result.get("auditCategory")
            reason = result.get("auditReason")
            detail = reason or category
            warning = f"消息被内容审核拦截{('：' + detail) if detail else ''}。该消息不会保留，也不会产生回复，请遵守平台规则。"
            return jsonify({
                "status": "error",
                "reply": warning,
                "audit_blocked": True,
                "audit_category": category,
                "audit_reason": reason,
            })
        if isinstance(result, dict) and result.get("aborted"):
            return jsonify({"status": "aborted", "client_request_id": client_request_id})
        if isinstance(result, dict) and result.get("failure"):
            failure = result["failure"]
            if failure.get("code") == "AGENTS_LLM_ABORTED":
                return jsonify({"status": "aborted", "client_request_id": client_request_id})
            return jsonify({
                "status": "error",
                "reply": failure.get("title") or "请求失败",
                "failure": failure,
            })
        if isinstance(result, dict) and result.get("error"):
            return jsonify({
                "status": "error",
                "reply": result["error"],
            }), 500
        elif isinstance(result, dict):
            return jsonify({
                "status": "success",
                "reply": "消息已发送并收到回复",
                "assistant_message": result["text"],
                "assistant_message_id": result.get("messageId"),
                "user_message_id": result.get("userMessageId"),
                "client_request_id": result.get("client_request_id"),
                "image_recognition_status": result.get("imageRecognitionStatus"),
                "image_recognition_description": result.get("imageRecognitionDescription"),
                "proactive_schedule_action_types": result.get("proactiveScheduleActionTypes", []),
                "proactive_schedule_control_failed": result.get("proactiveScheduleControlFailed", False),
            })
        elif result is True:
            return jsonify({
                "status": "success",
                "reply": "消息已发送，等待Aliya回复..."
            })
        else:
            return jsonify({
                "status": "error",
                "reply": "与 Misskey 的连接中断，消息可能已送达。Aliya 回复后会自动显示，请勿重复发送。",
                "maybe_delivered": True,
            }), 500
    finally:
        _chat_exit(token)

#会话管理
@app.route("/api/conversation", methods=["POST"])
def conversation():
    """会话管理：支持 create 和 update 操作"""
    data = request.get_json(silent=True) or {}
    token, user, auth_err = _authenticate_request(data, allow_header=False)
    if auth_err:
        return auth_err
    user_id = user["id"]
    action = _string_from_json(data, "action", 64).lower()

    if action == "create":
        return _create_session(token, user_id=user_id)
    elif action == "update":
        return _update_session(data, token, user_id=user_id)
    elif action == "list_usable":
        return list_usable(token)
    elif action == "get_config":
        return get_config(token, user_id=user_id)
    elif action == "list_mine":
        return list_mine(token)
    elif action == "switch_session":
        return switch_session(data, token, user_id=user_id)
    elif action == "timeline":
        return timeline(data, token, user=user)
    elif action == "image_models":
        return list_image_models(token)
    elif action == "image_presets":
        return list_image_presets(token)
    elif action == "model_success_rates":
        return model_success_rates(token)
    elif action == "agent_models":
        return list_agent_models(token)
    elif action == "credit_balance":
        return credit_balance(token)
    elif action == "vision_models":
        return list_vision_models(token)
    elif action == "proactive_schedules":
        return list_proactive_schedules(data, token, user_id=user_id)
    elif action == "set_proactive_status":
        return set_proactive_schedule_status(data, token, user_id=user_id)
    elif action == "delete_proactive_schedule":
        return delete_proactive_schedule(data, token, user_id=user_id)
    elif action == "update_segmented":
        return update_segmented_output(data, token, user_id=user_id)
    elif action == "rename_session":
        return rename_session(data, token, user_id=user_id)
    elif action == "delete_session":
        return delete_session(data, token, user_id=user_id)
    elif action == "public_list":
        return public_list(token)
    elif action == "subscribe_style":
        return subscribe_style(data, token)
    elif action == "rule_list":
        return list_session_rules(data, token, user_id=user_id)
    elif action == "rollback":
        return rollback_message(data, token, user_id=user_id)
    elif action == "edit_message":
        return edit_message(data, token, user_id=user_id)
    elif action == "delete_message":
        return delete_message(data, token, user_id=user_id)
    else:
        return jsonify({"error": "不支持的操作，请使用 create 或 update"}), 400

def _misskey_api_post(token, endpoint, payload=None, timeout=30):
    body = dict(payload or {})
    # token 为空表示匿名调用（如公开的 emojis 端点），不注入 i 字段。
    if token:
        body["i"] = token
    url = f"{MSK_ORIGIN}/api/{endpoint}"
    resp = _http_post(url, json=body, headers=_misskey_headers(), timeout=timeout)
    resp.raise_for_status()
    return resp.json()

def _build_image_settings(data):
    """从前端请求数据构建图片生成配置，未传的字段使用默认值"""
    return {
        "size": data.get("img_size", IMG_SIZE),
        "artistPresetId": data.get("img_artist_preset_id", IMG_ARTIST_PRESET_ID),
        "steps": data.get("img_steps", IMG_STEPS),
        "scale": data.get("img_scale", IMG_SCALE),
        "cfgRescale": data.get("img_cfg_rescale", IMG_CFG_RESCALE),
        "sampler": data.get("img_sampler", IMG_SAMPLER),
        "noiseSchedule": data.get("img_noise_schedule", IMG_NOISE_SCHEDULE),
        "dialogueStyleId": data.get("dialogue_style_id", DIALOGUE_STYLE_ID),
    }

def _image_model_id_from_data(data):
    if "agent_image_model_id" not in data:
        return AGENT_IMAGE_MODEL_ID
    model_id = data.get("agent_image_model_id")
    if model_id is None:
        return None
    if not isinstance(model_id, str):
        raise ValueError("agent_image_model_id 必须是字符串或 null")
    model_id = model_id.strip()
    return model_id or None

def _agent_model_id_from_data(data):
    model_id = data.get("agent_model_id")
    if model_id is None:
        return None
    if not isinstance(model_id, str):
        raise ValueError("agent_model_id 必须是字符串或 null")
    model_id = model_id.strip()
    return model_id or None

def _bool_from_data(data, key):
    value = data.get(key)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)

def _current_or_requested_session_id(data, token, user_id=None, create_if_missing=True):
    session_id = _string_from_json(data, "session_id", 128)
    if not session_id:
        return _ensure_session_id(token, create_if_missing=create_if_missing, user_id=user_id)

    # 时间线轮询会反复携带当前会话；命中缓存时不要再次请求 sessions/show。
    if session_id == _get_cached_session_id(token, user_id=user_id):
        return session_id

    session = _show_session_data(token, session_id)
    _check_session_ownership(session, user_id)
    if not _is_aliya_session(session):
        raise PermissionError("只能操作 Aliya 角色的会话")
    _ensure_required_session_style(token, session_id, session)
    _set_cached_session_id(token, session_id, user_id=user_id)
    return session_id

def _create_session(token, user_id=None):
    """向 Misskey 创建新会话"""
    try:
        resp_json = _create_session_data(token)
        session_id = resp_json["id"]
        _set_cached_session_id(token, session_id, user_id=user_id)
        logging.info(f">>> 会话创建成功，会话 id: {session_id}")
        return jsonify({"status": "success", "data": resp_json, "session_id": session_id})
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        detail = e.response.text if e.response is not None else str(e)
        logging.error(f"会话创建失败 {status}: {detail}")
        return jsonify({"error": f"创建会话失败: {status}", "detail": detail}), status
    except Exception as e:
        logging.error(f"创建会话异常: {e}")
        return jsonify({"error": str(e)}), 500

def _update_session(data, token, user_id=None):
    """向 Misskey 更新会话"""
    try:
        if "dialogueStyleId" in data:
            style_id = data.get("dialogueStyleId") or DIALOGUE_STYLE_ID
            _ensure_required_style_subscription({"dialogueStyleId": style_id}, token)
        session_id = _current_or_requested_session_id(data, token, user_id=user_id)
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except Exception as e:
        logging.error(f"准备更新会话前获取会话失败: {e}")
        return jsonify({"error": str(e)}), 500
    url = f"{MSK_ORIGIN}/api/agents/sessions/update"
    payload = {
        "i": token,
        "sessionId": session_id,
    }
    if "dialogueStyleId" in data:
        payload["dialogueStyleId"] = data.get("dialogueStyleId") or DIALOGUE_STYLE_ID
    if "agent_image_model_id" in data:
        payload["agentImageModelId"] = _image_model_id_from_data(data)
    if "img_size" in data or "img_artist_preset_id" in data:
        payload["agentImageSettings"] = _build_image_settings(data)
    if "agent_model_id" in data:
        payload["agentModelId"] = _agent_model_id_from_data(data)
    if "segmented_output_enabled" in data:
        payload["segmentedOutputEnabled"] = _bool_from_data(data, "segmented_output_enabled")
    if "agent_vision_model_id" in data:
        payload["agentVisionModelId"] = _string_from_json(data, "agent_vision_model_id", 128) or None
    for local_key, upstream_key in (
        ("time_awareness_enabled", "timeAwarenessEnabled"),
        ("random_proactive_enabled", "randomProactiveEnabled"),
        ("scheduled_proactive_enabled", "scheduledProactiveEnabled"),
    ):
        if local_key in data:
            payload[upstream_key] = _bool_from_data(data, local_key)
    if "rule_overrides" in data:
        raw_overrides = data.get("rule_overrides")
        if isinstance(raw_overrides, dict):
            payload["ruleOverrides"] = {
                str(rule_id): bool(enabled)
                for rule_id, enabled in raw_overrides.items()
                if isinstance(enabled, bool)
            }
        else:
            payload["ruleOverrides"] = {}
    headers = _misskey_headers()
    try:
        resp = _http_post(url, json=payload, headers=headers, timeout=30)
        if resp.status_code in (200, 201):
            logging.info(">>> 会话更新成功")
            return jsonify({"status": "success", "data": resp.json()})
        else:
            logging.error(f"会话更新失败 {resp.status_code}: {resp.text}")
            return jsonify({"error": f"更新会话失败: {resp.status_code}"}), resp.status_code
    except Exception as e:
        logging.error(f"更新会话异常: {e}")
        return jsonify({"error": str(e)}), 500

def list_image_models(token):
    try:
        data = _cached_metadata(
            "image_models",
            token,
            300,
            lambda: _misskey_api_post(token, "agents/images/models/list"),
        )
        return jsonify(data if isinstance(data, list) else []), 200
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        detail = e.response.text if e.response is not None else str(e)
        logging.error(f"获取生图模型失败 {status}: {detail}")
        return jsonify({"error": f"获取生图模型失败: {status}", "detail": detail}), status
    except requests.exceptions.RequestException as e:
        logging.error(f"获取生图模型请求异常: {e}")
        return jsonify({"error": str(e)}), 500

def list_image_presets(token):
    try:
        data = _cached_metadata(
            "image_presets",
            token,
            300,
            lambda: _misskey_api_post(token, "agents/images/presets/list"),
        )
        return jsonify(data if isinstance(data, list) else []), 200
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        detail = e.response.text if e.response is not None else str(e)
        logging.error(f"获取画师串失败 {status}: {detail}")
        return jsonify({"error": f"获取画师串失败: {status}", "detail": detail}), status
    except requests.exceptions.RequestException as e:
        logging.error(f"获取画师串请求异常: {e}")
        return jsonify({"error": str(e)}), 500

def model_success_rates(token):
    try:
        data = _cached_metadata(
            "model_success_rates",
            token,
            30,
            lambda: _misskey_api_post(
                token,
                "agents/models/success-rates",
                {"windowMs": 60 * 60 * 1000},
            ),
        )
        return jsonify(data if isinstance(data, dict) else {"windowMs": 60 * 60 * 1000, "rates": []}), 200
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        if status in (401, 403):
            _invalidate_token_auth(token)
            return jsonify({"error": "token 无效或已过期"}), status
        detail = e.response.text if e.response is not None else str(e)
        logging.warning(f"获取模型成功率失败 {status}: {detail}")
        return jsonify({"windowMs": 60 * 60 * 1000, "rates": []}), 200
    except requests.exceptions.RequestException as e:
        logging.warning(f"获取模型成功率请求异常: {e}")
        return jsonify({"windowMs": 60 * 60 * 1000, "rates": []}), 200

def _load_meta_json():
    url = f"{MSK_ORIGIN}/api/meta"
    resp = _http_post(url, json={"detail": False}, headers=_misskey_headers(), timeout=30)
    resp.raise_for_status()
    return resp.json()


def list_agent_models(token):
    try:
        data = _cached_metadata("agent_models", None, 300, _load_meta_json)
        models = data.get("agentModels") if isinstance(data, dict) else []
        default_model_id = data.get("agentDefaultModelId") if isinstance(data, dict) else None
        return jsonify({
            "agentModels": models if isinstance(models, list) else [],
            "agentDefaultModelId": default_model_id,
            "agentLlmConfigured": bool(data.get("agentLlmConfigured")) if isinstance(data, dict) else False,
        }), 200
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        detail = e.response.text if e.response is not None else str(e)
        logging.error(f"获取对话模型失败 {status}: {detail}")
        return jsonify({"error": f"获取对话模型失败: {status}", "detail": detail}), status
    except requests.exceptions.RequestException as e:
        logging.error(f"获取对话模型请求异常: {e}")
        return jsonify({"error": str(e)}), 500

def list_vision_models(token):
    try:
        data = _cached_metadata(
            "vision_models",
            token,
            300,
            lambda: _misskey_api_post(token, "agents/vision-models/list"),
        )
        return jsonify(data if isinstance(data, dict) else {"models": [], "defaultModelId": None}), 200
    except requests.exceptions.RequestException as e:
        logging.error(f"获取图片识别模型失败: {e}")
        return jsonify({"error": str(e)}), 500

def _proactive_schedule_api(token, action, payload=None):
    return _misskey_api_post(token, f"agents/proactive-schedules/{action}", payload or {})

def list_session_rules(data, token, user_id=None):
    """获取当前会话的角色规则元数据列表（不含规则内容）。"""
    try:
        session_id = _proactive_session_id(data, token, user_id=user_id)
        result = _misskey_api_post(token, "agents/sessions/rule-list", {"sessionId": session_id})
        return jsonify(result if isinstance(result, list) else []), 200
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except requests.exceptions.RequestException as e:
        logging.error(f"获取会话规则失败: {e}")
        return jsonify({"error": str(e)}), 500

def _proactive_session_id(data, token, user_id=None):
    return _current_or_requested_session_id(data, token, user_id=user_id)

def list_proactive_schedules(data, token, user_id=None):
    try:
        session_id = _proactive_session_id(data, token, user_id=user_id)
        return jsonify(_proactive_schedule_api(token, "list", {"sessionId": session_id})), 200
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except requests.exceptions.RequestException as e:
        return jsonify({"error": str(e)}), 500

def set_proactive_schedule_status(data, token, user_id=None):
    try:
        session_id = _proactive_session_id(data, token, user_id=user_id)
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    schedule_id = _string_from_json(data, "schedule_id", 128)
    status = _string_from_json(data, "status", 16)
    if not schedule_id or status not in {"active", "paused"}:
        return jsonify({"error": "需要 schedule_id 和 status(active/paused) 参数"}), 400
    try:
        result = _proactive_schedule_api(token, "set-status", {
            "sessionId": session_id,
            "scheduleId": schedule_id,
            "status": status,
        })
        return jsonify(result), 200
    except requests.exceptions.RequestException as e:
        return jsonify({"error": str(e)}), 500

def delete_proactive_schedule(data, token, user_id=None):
    try:
        session_id = _proactive_session_id(data, token, user_id=user_id)
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    schedule_id = _string_from_json(data, "schedule_id", 128)
    if not schedule_id:
        return jsonify({"error": "缺少 schedule_id 参数"}), 400
    try:
        result = _proactive_schedule_api(token, "delete", {"sessionId": session_id, "scheduleId": schedule_id})
        return jsonify(result), 200
    except requests.exceptions.RequestException as e:
        return jsonify({"error": str(e)}), 500

def credit_balance(token):
    try:
        data = _cached_metadata(
            "credit_balance",
            token,
            10,
            lambda: _misskey_api_post(token, "agents/credit-balance"),
        )
        return jsonify(data if isinstance(data, dict) else {"creditBalance": None}), 200
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        if status in (401, 403):
            _invalidate_token_auth(token)
            return jsonify({"error": "token 无效或已过期"}), status
        detail = e.response.text if e.response is not None else str(e)
        logging.warning(f"获取智能体余额失败 {status}: {detail}")
        return jsonify({"creditBalance": None}), 200
    except requests.exceptions.RequestException as e:
        logging.warning(f"获取智能体余额请求异常: {e}")
        return jsonify({"creditBalance": None}), 200

def update_segmented_output(data, token, user_id=None):
    try:
        session_id = _current_or_requested_session_id(data, token, user_id=user_id)
        enabled = _bool_from_data(data, "enabled")
        result = _misskey_api_post(token, "agents/sessions/update", {
            "sessionId": session_id,
            "segmentedOutputEnabled": enabled,
        })
        return jsonify({"status": "success", "data": result}), 200
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        detail = e.response.text if e.response is not None else str(e)
        logging.error(f"更新分段输出失败 {status}: {detail}")
        return jsonify({"error": f"更新分段输出失败: {status}", "detail": detail}), status
    except Exception as e:
        logging.error(f"更新分段输出异常: {e}")
        return jsonify({"error": str(e)}), 500

def rename_session(data, token, user_id=None):
    try:
        session_id = _current_or_requested_session_id(data, token, user_id=user_id)
        name = _string_from_json(data, "name")
        if not name:
            return jsonify({"error": "会话名称不能为空"}), 400
        if len(name) > 256:
            return jsonify({"error": "会话名称不能超过 256 字符"}), 400

        result = _misskey_api_post(token, "agents/sessions/update", {
            "sessionId": session_id,
            "name": name,
        })
        return jsonify({"status": "success", "data": result}), 200
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        detail = e.response.text if e.response is not None else str(e)
        logging.error(f"重命名会话失败 {status}: {detail}")
        return jsonify({"error": f"重命名会话失败: {status}", "detail": detail}), status
    except Exception as e:
        logging.error(f"重命名会话异常: {e}")
        return jsonify({"error": str(e)}), 500

def delete_session(data, token, user_id=None):
    try:
        session_id = _current_or_requested_session_id(data, token, user_id=user_id)
        result = _misskey_api_post(token, "agents/sessions/delete", {"sessionId": session_id})
        _clear_cached_session_id(token, session_id)
        return jsonify({"status": "success", "data": result}), 200
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        detail = e.response.text if e.response is not None else str(e)
        logging.error(f"删除会话失败 {status}: {detail}")
        return jsonify({"error": f"删除会话失败: {status}", "detail": detail}), status
    except Exception as e:
        logging.error(f"删除会话异常: {e}")
        return jsonify({"error": str(e)}), 500

def _message_action(data, token, endpoint, label, extra=None, user_id=None):
    """消息级操作（回溯/编辑/删除）的统一代理：成功后让时间线缓存失效。"""
    try:
        session_id = _current_or_requested_session_id(data, token, user_id=user_id)
        payload = {"sessionId": session_id}
        payload.update(extra or {})
        result = _misskey_api_post(token, endpoint, payload)
        _invalidate_metadata(_timeline_cache_namespace(session_id), token)
        return jsonify({"status": "success", "data": result}), 200
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        failure = _misskey_error_payload(e.response)
        logging.error(f"{label}失败 {status}: {e.response.text[:200] if e.response is not None else e}")
        message = failure.get("title") if failure and failure.get("code") in _MSK_ERROR_TITLES else None
        if not message and failure and failure.get("message"):
            message = failure["message"]
        return jsonify({"error": f"{label}失败：{message or status}", "failure": failure}), status
    except Exception as e:
        logging.error(f"{label}异常: {e}")
        return jsonify({"error": f"{label}失败：{e}"}), 500


def rollback_message(data, token, user_id=None):
    message_id = _string_from_json(data, "message_id", 64)
    if not message_id:
        return jsonify({"error": "缺少 message_id"}), 400
    return _message_action(data, token, "agents/messages/rollback", "回溯消息", {"messageId": message_id}, user_id=user_id)


def edit_message(data, token, user_id=None):
    message_id = _string_from_json(data, "message_id", 64)
    content = data.get("content")
    if not message_id or not isinstance(content, str):
        return jsonify({"error": "缺少 message_id 或 content"}), 400
    if len(content) > 16000:
        return jsonify({"error": "消息不能超过 16000 字符"}), 400
    return _message_action(data, token, "agents/messages/update", "编辑消息", {"messageId": message_id, "content": content}, user_id=user_id)


def delete_message(data, token, user_id=None):
    message_id = _string_from_json(data, "message_id", 64)
    if not message_id:
        return jsonify({"error": "缺少 message_id"}), 400
    return _message_action(data, token, "agents/messages/delete", "删除消息", {"messageId": message_id}, user_id=user_id)


def list_usable(token):
    """获取可用文风列表"""
    url = f"{MSK_ORIGIN}/api/agents/styles/list-usable"
    payload = {"i": token}
    try:
        resp = _http_post(url, json=payload, headers=_misskey_headers(), timeout=30)
        resp.raise_for_status()
        data = resp.json()
        
        styles_list = []
        for item in data:
            styles_list.append({
                "id": item.get("id"),
                "name": item.get("name")
            })
        return jsonify(styles_list), 200
    except requests.exceptions.RequestException as e:
        logging.error(f"获取文风请求异常: {e}")
        return jsonify({"error": str(e)}), 500
    except (KeyError, ValueError) as e:
        logging.error(f"解析文风数据异常: {e}")
        return jsonify({"error": f"数据解析失败: {str(e)}"}), 500
    
def _ensure_required_style_subscription(data, token):
    style_id = data.get("dialogueStyleId") or DIALOGUE_STYLE_ID
    
    usable_ids = _usable_style_ids(token)
    if style_id in usable_ids:
        logging.debug(f">>> 选择的文风已在可用文风列表中: {style_id}")
        return {"success": True, "alreadyUsable": True}

    url = f"{MSK_ORIGIN}/api/agents/styles/subscribe"
    payload = {"i": token, "styleId": style_id}
    resp = _http_post(url, json=payload, headers=_misskey_headers(), timeout=30)
    resp.raise_for_status()
    result = resp.json()

    usable_ids_after = _usable_style_ids(token)
    if style_id not in usable_ids_after:
        raise StyleEnforcementError(
            "选择的文风不在可用文风列表中，且自动添加后仍不可用："
            f"styleId={style_id}"
        )

    logging.info(f">>> 已将选择的文风加入可用文风列表: {style_id}")
    return result

def subscribe_style(data, token):
    """添加文风到可用列表中"""
    style_id = data.get("dialogueStyleId") or data.get("styleId") or DIALOGUE_STYLE_ID
    url=f"{MSK_ORIGIN}/api/agents/styles/subscribe"
    payload = {"i": token, "styleId": style_id}
    resp = _http_post(url, json=payload, headers=_misskey_headers(), timeout=30)
    resp.raise_for_status()
    return jsonify(resp.json()), 200


def _ensure_required_session_style(token, session_id, session_data=None):
    # 非官方域名上标准文风不一定存在，跳过强制回写。
    if not IS_OFFICIAL_MSK:
        return
    if session_data is None:
        session_data = _show_session_data(token, session_id)

    current_style_id = session_data.get("dialogueStyleId")
    
    #改了一下判断逻辑，现在只有空值才会切换
    if current_style_id:
        logging.debug(f">>> 文风已选择: {session_id} dialogueStyleId={current_style_id}")
        return

    logging.info(
        f">>> 当前会话文风为空，准备设置为标准文风特殊版: "
        f"{session_id} target={DIALOGUE_STYLE_ID}"
    )
    
    _ensure_required_style_subscription({"dialogueStyleId": DIALOGUE_STYLE_ID}, token)
    url = f"{MSK_ORIGIN}/api/agents/sessions/update"
    payload = {"i": token, "sessionId": session_id, "dialogueStyleId": DIALOGUE_STYLE_ID}
    resp = _http_post(url, json=payload, headers=_misskey_headers(), timeout=30)
    resp.raise_for_status()
    
    verified = _show_session_data(token, session_id)
    actual_style_id = verified.get("dialogueStyleId")
    if actual_style_id != DIALOGUE_STYLE_ID:
        raise StyleEnforcementError(
            "强制标准文风特殊版失败："
            f"目标 dialogueStyleId={DIALOGUE_STYLE_ID}，实际 dialogueStyleId={actual_style_id}"
        )
    logging.info(f">>> 已强制会话使用标准文风特殊版: {session_id} dialogueStyleId={DIALOGUE_STYLE_ID}")

def public_list(token):
    """获取广场文风列表"""
    url = f"{MSK_ORIGIN}/api/agents/styles/public-list"
    payload = {"i": token}
    try:
        resp = _http_post(url, json=payload, headers=_misskey_headers(), timeout=30)
        resp.raise_for_status()
        data = resp.json()
        
        styles_list = []
        for item in data:
            styles_list.append({
                "id": item.get("id"),
                "name": item.get("name"),
                "summary": item.get("summary")
            })

        # 兜底逻辑：若用户可用文风列表为空，自动订阅默认文风并启用
        # （若用户已启用或选择了其他文风，则不做任何覆盖）
        try:
            usable_ids = _usable_style_ids(token)
            if not usable_ids:
                logging.info(">>> 用户可用文风列表为空，自动订阅默认文风")
                _ensure_required_style_subscription({"dialogueStyleId": DIALOGUE_STYLE_ID}, token)
                # 通过会话确保流程自动启用默认文风（仅在会话文风为空时生效）
                _ensure_session_id(token, create_if_missing=False)
        except Exception as fallback_err:
            logging.warning(f"文风兜底逻辑执行失败（不影响列表返回）: {fallback_err}")

        return jsonify(styles_list), 200
    except requests.exceptions.RequestException as e:
        logging.error(f"获取广场文风列表请求异常: {e}")
        return jsonify({"error": str(e)}), 500
def list_mine(token):
    """获取 Aliya 角色的会话列表"""
    try:
        data = _list_mine_data(token)
        allowed_ids = _resolve_aliya_character_ids(data)

        sessions_list = []
        for item in data:
            if not _is_aliya_session(item, allowed_ids):
                continue
            sessions_list.append({
                "id": item.get("id"),
                "name": item.get("name"),
                "msg": item.get("lastMessagePreview"),
                "characterId": _session_character_id(item),
                "characterName": item.get("characterName"),
            })
        return jsonify(sessions_list), 200
    except requests.exceptions.RequestException as e:
        logging.error(f"获取会话列表请求异常: {e}")
        return jsonify({"error": str(e)}), 500
    except (KeyError, ValueError) as e:
        logging.error(f"解析会话列表数据异常: {e}")
        return jsonify({"error": f"数据解析失败: {str(e)}"}), 500
    
def _timeline_cache_namespace(session_id):
    return f"timeline:{session_id}"


def _timeline_messages_data(token, session_id, limit=30, until_id=None, since_id=None):
    """从 MSK 获取指定会话的权威消息快照。"""
    payload = {
        "limit": limit,
        "sessionId": session_id,
    }
    if until_id:
        payload["untilId"] = until_id
    if since_id:
        payload["sinceId"] = since_id

    data = _misskey_api_post(token, "agents/messages/timeline", payload)
    if not isinstance(data, list):
        raise ValueError("时间线响应不是消息数组")

    messages_list = []
    for item in data:
        if not isinstance(item, dict) or item.get("isInternal") is True:
            continue
        messages_list.append({
            "id": item.get("id"),
            "role": item.get("role"),
            "content": item.get("content"),
            "createdAt": item.get("createdAt"),
            "file": item.get("file"),
            "imageRecognitionStatus": item.get("imageRecognitionStatus"),
            "imageRecognitionDescription": item.get("imageRecognitionDescription"),
            "proactiveScheduleActionTypes": item.get("proactiveScheduleActionTypes", []),
            "proactiveScheduleControlFailed": item.get("proactiveScheduleControlFailed", False),
        })
    return messages_list


def timeline(data, token, user=None):
    """获取消息时间线；页面刷新直接读取 MSK，不使用轮询缓存。"""
    allowed, retry_after = _check_api_rate_limit(
        "conversation_read",
        f"{_client_ip()}:{_token_fingerprint(token)[:16]}",
        CONVERSATION_READ_RATE_LIMIT_MAX,
    )
    if not allowed:
        logging.warning("触发对话读取限流: endpoint=/api/conversation:timeline ip=%s", _client_ip())
        return _rate_limit_error_response(retry_after)
    timeline_type = data.get("type")
    if timeline_type == "new":
        until_id = None
    elif timeline_type == "old":
        until_id = data.get("last_id")
    else:
        return jsonify({"error": "不支持的 timeline type"}), 400

    user_id = user.get("id") if isinstance(user, dict) else None
    try:
        session_id = _current_or_requested_session_id(data, token, user_id=user_id, create_if_missing=False)
        if not session_id:
            _audit_conversation_read("/api/conversation:timeline", user, token, None, 0)
            return jsonify([]), 200
        namespace = _timeline_cache_namespace(session_id)
        # 锁定期内直接返回空数组，避免在已限流的状态下继续打 MSK。
        if _is_rate_limit_locked(namespace, token):
            return jsonify([]), 200
        try:
            messages_list = _timeline_messages_data(token, session_id, limit=30, until_id=until_id)
        except requests.exceptions.HTTPError as e:
            if _is_rate_limit_response(getattr(e, "response", None)):
                _record_rate_limit(namespace, token)
                logging.warning(f"时间线请求被 MSK 限流，已锁定 {namespace} {_RATE_LIMIT_LOCKOUT_SECONDS}s")
                return jsonify([]), 200
            raise
        if timeline_type == "new":
            # 防止页面刷新取得新快照后，被轮询缓存中的旧快照覆盖。
            _invalidate_metadata(_timeline_cache_namespace(session_id), token)
        _audit_conversation_read("/api/conversation:timeline", user, token, session_id, len(messages_list))
        return jsonify(messages_list), 200
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        if status in (401, 403):
            _invalidate_token_auth(token)
        detail = e.response.text if e.response is not None else str(e)
        logging.error(f"获取消息时间线失败 {status}: {detail}")
        return jsonify({"error": f"获取消息时间线失败: {status}", "detail": detail}), status
    except requests.exceptions.RequestException as e:
        logging.error(f"获取消息时间线请求异常: {e}")
        return jsonify({"error": str(e)}), 500
    except (KeyError, TypeError, ValueError) as e:
        logging.error(f"解析消息时间线数据异常: {e}")
        return jsonify({"error": f"数据解析失败: {str(e)}"}), 500

def switch_session(data, token, user_id=None):
    """切换当前 token 的 Aliya 会话。"""
    session_id = _string_from_json(data, "session_id", 128)
    if not session_id:
        return jsonify({"error": "缺少 session_id 参数"}), 400
    try:
        session = _show_session_data(token, session_id)
        _check_session_ownership(session, user_id)
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        if status in (401, 403):
            _invalidate_token_auth(token)
        detail = e.response.text if e.response is not None else str(e)
        logging.error(f"切换会话校验失败 {status}: {detail}")
        return jsonify({"error": f"切换会话校验失败: {status}", "detail": detail}), status
    except requests.exceptions.RequestException as e:
        logging.error(f"切换会话校验请求异常: {e}")
        return jsonify({"error": str(e)}), 500

    if not _is_aliya_session(session):
        logging.warning(
            f"拒绝切换到非 Aliya 会话: {session_id} "
            f"characterId={_session_character_id(session)}"
        )
        return jsonify({"error": "只能切换 Aliya 角色的会话"}), 403

    try:
        _ensure_required_session_style(token, session_id, session)
    except StyleEnforcementError as e:
        logging.error(f"切换会话时强制文风失败: {e}")
        return jsonify({"error": str(e)}), 500
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        detail = e.response.text if e.response is not None else str(e)
        logging.error(f"切换会话时强制文风失败 {status}: {detail}")
        return jsonify({"error": f"强制文风失败: {status}", "detail": detail}), status
    except requests.exceptions.RequestException as e:
        logging.error(f"切换会话时强制文风请求异常: {e}")
        return jsonify({"error": str(e)}), 500

    _set_cached_session_id(token, session_id, user_id=user_id)
    logging.info(f">>> 已切换会话: {session_id}")
    return jsonify({"status": "success", "session_id": session_id})

def get_config(token, user_id=None):
    try:
        session_id, data = _ensure_session(token, user_id=user_id)
        if data is None:
            data = _show_session_data(token, session_id)
            _check_session_ownership(data, user_id)
        return jsonify(data), 200
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        if status in (401, 403):
            _invalidate_token_auth(token)
        detail = e.response.text if e.response is not None else str(e)
        logging.error(f"获取会话配置失败 {status}: {detail}")
        return jsonify({"error": f"获取会话配置失败: {status}", "detail": detail}), status
    except requests.exceptions.RequestException as e:
        logging.error(f"获取会话配置请求异常: {e}")
        return jsonify({"error": str(e)}), 500
    except Exception as e:
        logging.error(f"获取会话配置异常: {e}")
        return jsonify({"error": str(e)}), 500

#Misskey通信
def _verify_message_delivered(token, session_id, text, attempts=4, interval=4):
    """网关异常后验证消息是否实际送达 Misskey（轮询时间线确认）。"""
    for _ in range(attempts):
        time.sleep(interval)
        try:
            messages = _timeline_messages_data(token, session_id, limit=5)
            for msg in messages:
                if msg.get("role") != "user":
                    continue
                content = (msg.get("content") or "").strip()
                if text and content == text.strip():
                    return True
                if not text and msg.get("file"):
                    return True
        except Exception as e:
            logging.warning(f"验证消息送达状态失败: {e}")
    return False


_MSK_ERROR_TITLES = {
    "AGENTS_LLM_FAILED": "模型调用失败",
    "AGENTS_LLM_TIMEOUT": "模型响应超时",
    "AGENTS_LLM_UNSAFE_URL": "模型地址未通过安全校验",
    "AGENTS_MODEL_NOT_CONFIGURED": "当前会话还没有配置模型",
    "AGENTS_MODEL_UNAVAILABLE": "所选模型已不可用，请在 Operation → 模型 中重新选择",
    "AGENTS_CONTEXT_BUDGET_EXCEEDED": "系统提示与本次输入超出上下文预算",
    "AGENT_INSUFFICIENT_CREDIT": "余额不足，无法完成本次调用",
    "AGENT_REPLY_PENDING": "上一条回复仍在生成中",
    "AGENT_DIALOGUE_STYLE_REQUIRED": "请先在 Operation → 文风 中选择文风",
    "STYLE_NOT_AVAILABLE": "会话使用的文风已下架，请重新选择文风",
    "AGENT_REGEX_FILTER_TIMEOUT": "角色正则过滤超时",
    "RATE_LIMIT_EXCEEDED": "请求过于频繁，请稍后再试",
}
# 配置类错误重试无意义，前端不显示「重试」。
_MSK_ERROR_NOT_RETRYABLE = {
    "AGENTS_LLM_UNSAFE_URL",
    "AGENTS_MODEL_NOT_CONFIGURED",
    "AGENTS_MODEL_UNAVAILABLE",
    "AGENT_DIALOGUE_STYLE_REQUIRED",
    "STYLE_NOT_AVAILABLE",
    "AGENT_INSUFFICIENT_CREDIT",
}


def _misskey_error_payload(resp):
    """把 MSK API 错误响应整理为前端可展示的结构；无法解析时返回 None。"""
    if resp is None:
        return None
    try:
        body = resp.json()
    except ValueError:
        return None
    err = body.get("error") if isinstance(body, dict) else None
    if not isinstance(err, dict):
        return None
    code = err.get("code") if isinstance(err.get("code"), str) else None
    info = err.get("info") if isinstance(err.get("info"), dict) else {}
    attempts = []
    for raw in info.get("attempts") or []:
        if isinstance(raw, dict) and isinstance(raw.get("code"), str):
            attempts.append({
                "index": raw.get("index"),
                "code": raw.get("code"),
                "reason": raw.get("reason") if isinstance(raw.get("reason"), str) else None,
                "status": raw.get("status") if isinstance(raw.get("status"), int) else None,
                "detail": raw.get("detail") if isinstance(raw.get("detail"), str) else None,
            })
    return {
        "code": code,
        "title": _MSK_ERROR_TITLES.get(code) or "请求失败",
        "message": err.get("message") if isinstance(err.get("message"), str) else None,
        "reason": info.get("reason") if isinstance(info.get("reason"), str) else None,
        "status": info.get("status") if isinstance(info.get("status"), int) else resp.status_code,
        "detail": info.get("detail") if isinstance(info.get("detail"), str) else None,
        "attempts": attempts,
        "retryable": code not in _MSK_ERROR_NOT_RETRYABLE,
    }


def _send_to_misskey(text, token, file_id=None, session_id=None, client_request_id=None):
    """通过 Misskey HTTP API 发送消息，并直接解析同步返回的response"""
    try:
        if not session_id:
            session_id = _ensure_session_id(token)
    except StyleEnforcementError as e:
        logging.error(f"发送消息前强制文风失败: {e}")
        return {"error": str(e)}
    except Exception as e:
        logging.error(f"发送消息前获取会话失败: {e}")
        return {"error": f"发送消息前准备会话失败: {e}"}
    url = f"{MSK_ORIGIN}/api/agents/messages/send"
    payload = {
        "i": token,
        "sessionId": session_id,
        "text": text or "",
        "clientRequestId": client_request_id or str(uuid.uuid4())
    }
    if file_id:
        payload["fileId"] = file_id
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Origin": f"{MSK_ORIGIN}",
        "Referer": f"{MSK_ORIGIN}/chat/agent/{session_id}"
    }
    if has_request_context():
        ip = _client_ip()
        if ip:
            headers["X-Forwarded-For"] = ip
    try:
        resp = _http_post(url, json=payload, headers=headers, timeout=120)
        if resp.status_code in (200, 201):
            _invalidate_metadata("credit_balance", token)
            _invalidate_metadata(_timeline_cache_namespace(session_id), token)
            logging.info(">>> 消息已成功发送到 Misskey")
            try:
                data = resp.json()
                # 审核拦截：Misskey 已删除该条用户消息且不产生回复，
                # auditCategory/auditReason 非空时向前端返回封禁警告。
                audit_category = data.get("auditCategory")
                audit_reason = data.get("auditReason")
                if audit_category is not None or audit_reason is not None:
                    logging.warning(f"消息被审核拦截: category={audit_category}, reason={audit_reason}")
                    _invalidate_metadata(_timeline_cache_namespace(session_id), token)
                    return {"audit_blocked": True, "auditCategory": audit_category, "auditReason": audit_reason}
                # 用户在生成途中调用 abort：MSK 已回滚用户消息，不产生回复。
                if data.get("aborted") is True:
                    logging.info(">>> 本次生成已被用户中断")
                    return {"aborted": True}
                assistant_text = data.get("assistantText")
                assistant_msg_id = data.get("assistantMessageId") # 提取消息 ID
                metadata = {
                    "image_recognition_status": data.get("userImageRecognitionStatus"),
                    "image_recognition_description": data.get("userImageRecognitionDescription"),
                    "proactive_schedule_action_types": data.get("proactiveScheduleActionTypes", []),
                    "proactive_schedule_control_failed": data.get("proactiveScheduleControlFailed", False),
                }
                user_msg_id = data.get("userMessageId")
                if assistant_text:
                    logging.info("<<< 已收到 Misskey 同步回复")
                    _add_message("aliya", assistant_text, msk_msg_id=assistant_msg_id, token=token, metadata=metadata, session_id=session_id)
                    return {"text": assistant_text, "messageId": assistant_msg_id, "userMessageId": user_msg_id, "client_request_id": client_request_id, **metadata}
                else:
                    logging.warning("API 返回成功，但未找到 assistantText 字段")
                    return {"text": "", "messageId": assistant_msg_id, "userMessageId": user_msg_id, "client_request_id": client_request_id, **metadata}
            except ValueError:
                logging.error("API 返回的不是有效的 JSON 格式")
                return True
        elif resp.status_code == 204:
            _invalidate_metadata("credit_balance", token)
            _invalidate_metadata(_timeline_cache_namespace(session_id), token)
            logging.info(">>> 消息已发送")
            return True
        else:
            if resp.status_code == 401:
                _invalidate_token_auth(token)
            # 403 封禁：会话或角色被管理员停用，给出明确提示而不是笼统的网络错误。
            if resp.status_code == 403:
                try:
                    err_code = (resp.json().get("error") or {}).get("code")
                except ValueError:
                    err_code = None
                if err_code in ("AGENT_SESSION_MODERATION_BANNED", "AGENT_CHARACTER_MODERATION_BANNED"):
                    logging.warning(f"消息发送被拒：{err_code}")
                    return {"banned": True, "code": err_code}
            # 网关类错误（502/503/504）：消息通常已送达应用层，仅回执被网关吞掉
            if resp.status_code in (502, 503, 504):
                logging.warning(
                    f"Misskey 网关错误 {resp.status_code}"
                    f"（消息大概率已送达，回执丢失）"
                )
                _invalidate_metadata(_timeline_cache_namespace(session_id), token)
                _invalidate_metadata("credit_balance", token)
                if resp.status_code == 504:
                    # 504 = 网关等待上游超时，请求必然已到达应用层，直接信任送达
                    logging.info(">>> 504 网关超时，消息已确认送达，等待轮询获取回复")
                    return True
                # 502/503 可能是上游完全不可用，需验证实际送达状态
                logging.info(">>> 检测到网关错误，开始验证消息是否实际送达...")
                if _verify_message_delivered(token, session_id, text or ""):
                    logging.info(">>> 消息已确认送达 Misskey（网关回执丢失），等待轮询获取回复")
                    return True
                logging.error(">>> 消息送达验证失败，判定为发送失败")
                return False
            # 其余状态码（模型调用失败、余额不足、回复生成中等）：MSK 已撤销本条用户消息，
            # 把结构化错误交给前端展示，并允许用户重试。
            logging.error(f"Misskey API 返回异常 {resp.status_code}: {resp.text[:200]}")
            failure = _misskey_error_payload(resp)
            if failure:
                return {"failure": failure}
            return False
    except requests.exceptions.Timeout:
        logging.error("发送到 Misskey 超时")
        return False
    except Exception as e:
        logging.error(f"发送到 Misskey 失败: {e}")
        return False

_ws_thread = None
_ws_loop = None
_ws_connection = None
_ws_state_lock = threading.Lock()


def _current_ws_token():
    with _ws_state_lock:
        return msk_token

async def _listen_misskey():
    """在单一事件循环中监听当前 token，并在 token 变化时重连。"""
    global _ws_connection
    while True:
        token = _current_ws_token()
        if not token:
            await asyncio.sleep(2)
            continue
        ws_url = f"{MSK_WS_ORIGIN}/streaming?i={token}"
        connection = None
        try:
            async with websockets.connect(ws_url, open_timeout=15, close_timeout=5) as ws:
                connection = ws
                with _ws_state_lock:
                    _ws_connection = ws
                logging.info("Misskey WebSocket 已连接")
                await ws.send(json.dumps({
                    "type": "connect",
                    "body": {"channel": "main", "id": "msk_main"},
                }))
                async for message in ws:
                    if token != _current_ws_token():
                        break
                    try:
                        data = json.loads(message)
                    except ValueError:
                        continue
                    if not isinstance(data, dict) or data.get("type") != "channel":
                        continue
                    body = data.get("body", {})
                    if body.get("type") == "notification":
                        notification = body.get("body", {})
                        if notification.get("type") == "agentProactiveMessage":
                            session_id = notification.get("sessionId")
                            if isinstance(session_id, str) and session_id:
                                _invalidate_metadata(_timeline_cache_namespace(session_id), token)
                                logging.info(f"<<< 收到主动消息通知，会话时间线已标记刷新: {session_id}")
                        continue
                    if body.get("type") != "newChatMessage":
                        continue
                    msg = body.get("body", {})
                    text = msg.get("text") or ""
                    if text:
                        is_dup = False
                        owner = _message_owner_key(token)
                        with _lock:
                            for m in list(messages_store)[-10:][::-1]:
                                if m.get("owner") == owner and m["role"] == "aliya" and m["content"] == text:
                                    is_dup = True
                                    break

                        if not is_dup:
                            logging.info("<<< 已收到 Misskey WebSocket 回复")
                            # 不能在事件循环里做同步网络请求（会阻塞整个监听），只读本地缓存的当前会话。
                            ws_session_id = _get_cached_session_id(token)
                            _add_message("aliya", text, token=token, session_id=ws_session_id)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if token == _current_ws_token():
                logging.error(f"Misskey WS 异常: {e}，2秒后重连")
                await asyncio.sleep(2)
        finally:
            with _ws_state_lock:
                if _ws_connection is connection:
                    _ws_connection = None


def _run_misskey_listener():
    global _ws_loop, _ws_thread
    loop = asyncio.new_event_loop()
    with _ws_state_lock:
        _ws_loop = loop
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_listen_misskey())
    finally:
        loop.close()
        with _ws_state_lock:
            if _ws_loop is loop:
                _ws_loop = None
            if _ws_thread is threading.current_thread():
                _ws_thread = None


def restart_misskey_listener():
    """关闭旧 token 的连接；监听线程会使用最新 token 自动重连。"""
    global _ws_thread
    with _ws_state_lock:
        loop = _ws_loop
        connection = _ws_connection
        thread = _ws_thread

    if loop and loop.is_running() and connection is not None:
        asyncio.run_coroutine_threadsafe(connection.close(), loop)

    if thread and thread.is_alive():
        return

    with _ws_state_lock:
        if _ws_thread and _ws_thread.is_alive():
            return
        _ws_thread = threading.Thread(
            target=_run_misskey_listener,
            name="misskey-listener",
            daemon=True,
        )
        _ws_thread.start()
    logging.info("Misskey 监听线程已启动")


def _activate_misskey_token(token):
    global msk_token
    with _ws_state_lock:
        old_token = msk_token
        msk_token = token
    if old_token != token:
        restart_misskey_listener()


def _validate_misskey_token(token):
    resp = _http_post(
        f"{MSK_ORIGIN}/api/i",
        json={"i": token},
        headers=_misskey_headers(),
        timeout=15,
    )
    if resp.status_code != 200:
        return None
    body = resp.json()
    return body if isinstance(body, dict) else None

@app.route("/api/upload_image", methods=["POST"])
def upload_image():
    """把浏览器图片上传到 Misskey Drive，返回可用于 agents/messages/send 的 fileId。"""
    token, _user, auth_err = _authenticate_request(allow_header=True)
    if auth_err:
        return auth_err
    uploaded = request.files.get("file")
    if uploaded is None or not uploaded.filename:
        return jsonify({"error": "请选择图片文件"}), 400
    if not (uploaded.mimetype or "").lower().startswith("image/"):
        return jsonify({"error": "只支持图片文件"}), 400
    try:
        resp = _http_post(
            f"{MSK_ORIGIN}/api/drive/files/create",
            data={"i": token},
            files={"file": (uploaded.filename, uploaded.stream, uploaded.mimetype)},
            headers={
                "User-Agent": "Aliya Web/1.0",
                "Accept": "application/json, text/plain, */*",
                "Origin": f"{MSK_ORIGIN}",
                **({"X-Forwarded-For": _client_ip()} if has_request_context() and _client_ip() else {}),
            },
            timeout=60,
        )
        resp.raise_for_status()
        body = resp.json()
        file_id = body.get("id") if isinstance(body, dict) else None
        if not file_id:
            return jsonify({"error": "Misskey 上传响应缺少文件 ID"}), 502
        return jsonify({"id": file_id, "file": body}), 200
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 502
        if status in (401, 403):
            _invalidate_token_auth(token)
            return jsonify({"error": "token 无效或已过期"}), status
        detail = e.response.text if e.response is not None else str(e)
        logging.error(f"上传图片到 Misskey 失败: {detail}")
        return jsonify({"error": "上传图片失败", "detail": detail}), 502
    except requests.exceptions.RequestException as e:
        detail = e.response.text if e.response is not None else str(e)
        logging.error(f"上传图片到 Misskey 失败: {detail}")
        return jsonify({"error": "上传图片失败", "detail": detail}), 502
    except (TypeError, ValueError) as e:
        return jsonify({"error": f"解析图片上传响应失败: {e}"}), 502


def _maybe_clear_matching_session_cookie(response, token):
    cookie_payload = _verify_session_cookie(request.cookies.get(SESSION_COOKIE_NAME))
    if cookie_payload and token and hmac.compare_digest(cookie_payload.get("tfp", ""), _token_fingerprint(token)[:32]):
        _clear_session_cookie(response)
    return response


@app.route("/api/set_token", methods=["POST"])
def set_token():
    """兼容旧客户端：验证并激活 token。"""
    allowed, retry_after = _check_api_rate_limit("auth", _client_ip() or "unknown", AUTH_RATE_LIMIT_MAX)
    if not allowed:
        logging.warning("触发鉴权接口限流: endpoint=/api/set_token ip=%s", _client_ip())
        return _rate_limit_error_response(retry_after)
    data = request.get_json(silent=True) or {}
    token = _token_from_json(data)
    if not token:
        return jsonify({"error": "token 不能为空"}), 400
    try:
        user = _verify_token_active(token, force_refresh=True)
        _activate_misskey_token(token)
        logging.info(">>> 鉴权 token 已验证并激活: uid=%s fp=%s ip=%s", user["id"], _token_fingerprint(token)[:12], _client_ip())
        resp = jsonify({"status": "success"})
        return _attach_session_cookie(resp, user["id"], token)
    except TokenAuthError as exc:
        logging.warning("激活 token 失败: ip=%s fp=%s status=%s reason=%s", _client_ip(), _token_fingerprint(token)[:12], exc.status_code, exc)
        resp = jsonify({"error": str(exc)})
        resp.status_code = exc.status_code
        return _maybe_clear_matching_session_cookie(resp, token)
    except TokenValidationUnavailableError as e:
        logging.error(f"激活 token 时验证请求失败: {e}")
        return jsonify({"error": "暂时无法验证 token"}), 502

@app.route("/api/validate_token", methods=["POST"])
def validate_token():
    """验证并激活 Misskey token。"""
    allowed, retry_after = _check_api_rate_limit("auth", _client_ip() or "unknown", AUTH_RATE_LIMIT_MAX)
    if not allowed:
        logging.warning("触发鉴权接口限流: endpoint=/api/validate_token ip=%s", _client_ip())
        return _rate_limit_error_response(retry_after)
    data = request.get_json(silent=True) or {}
    token = _token_from_json(data)
    if not token:
        return jsonify({"ok": False, "error": "token 不能为空"}), 400
    try:
        user = _verify_token_active(token, force_refresh=True)
        _activate_misskey_token(token)
        resp = jsonify({
            "ok": True,
            "user": {
                "id": user.get("id"),
                "username": user.get("username"),
                "name": user.get("name"),
            }
        })
        return _attach_session_cookie(resp, user["id"], token)
    except TokenAuthError as exc:
        logging.warning("验证 token 未通过: ip=%s fp=%s status=%s reason=%s", _client_ip(), _token_fingerprint(token)[:12], exc.status_code, exc)
        resp = jsonify({"ok": False, "error": str(exc)})
        resp.status_code = exc.status_code
        return _maybe_clear_matching_session_cookie(resp, token)
    except TokenValidationUnavailableError as e:
        logging.error(f"验证 token 失败: {e}")
        return jsonify({"ok": False, "error": "暂时无法验证 token"}), 502

@app.route("/api/miauth_check", methods=["POST"])
def miauth_check():
    """用 MiAuth session 换取 Misskey token。"""
    allowed, retry_after = _check_api_rate_limit("auth", _client_ip() or "unknown", AUTH_RATE_LIMIT_MAX)
    if not allowed:
        logging.warning("触发鉴权接口限流: endpoint=/api/miauth_check ip=%s", _client_ip())
        return _rate_limit_error_response(retry_after)
    data = request.get_json(silent=True) or {}
    session_id = str(data.get("session_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9-]{1,128}", session_id):
        return jsonify({"ok": False, "error": "session_id 无效"}), 400
    try:
        resp = _http_post(
            f"{MSK_ORIGIN}/api/miauth/{session_id}/check",
            json={},
            timeout=15,
        )
        body = resp.json() if resp.content else {}
        if isinstance(body, dict) and isinstance(body.get("token"), str) and _is_token_revoked(body["token"]):
            return jsonify({"ok": False, "error": "该 token 已被吊销，请重新授权"}), 401
        return jsonify(body), resp.status_code
    except Exception as e:
        logging.error(f"MiAuth check 失败: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


if __name__ == "__main__":
    logging.info("服务启动，等待前端设置 token...")
    host = os.environ.get("ALIYA_HOST", "127.0.0.1")
    port = int(os.environ.get("ALIYA_PORT", "4000"))
    debug = os.environ.get("ALIYA_DEBUG", "").strip().lower() in {"1", "true", "yes", "on"}
    app.run(host=host, port=port, debug=debug, use_reloader=False)
