"""core.py - shared tools (file 1 of 3): errors, input checks, rate limits, the Firebase
connection, the login-token check, and the Guard that wraps every request."""
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import date

log = logging.getLogger("farmlink")

JSON_MAX = 16 * 1024                 # JSON bodies: 16 KB
UPLOAD_MAX = 4 * 1024 * 1024         # image upload: 4 MB (Vercel allows about 4.5 MB)
UPLOAD_PATH = "/api/uploads/image"
IP_LIMIT = (120, 60)                 # best-effort: 120 requests / 60 s per IP


class ApiError(Exception):
    def __init__(self, status, message, headers=None):
        self.status, self.message, self.headers = status, message, headers or {}


# ======================= Firebase connection =======================
class Store:
    """Thin wrapper over the Firebase Realtime Database (Admin SDK). Any Firebase failure
    becomes a clean 503. Tests swap this for a fake."""

    def _run(self, fn):
        try:
            return fn()
        except ApiError:
            raise
        except Exception:
            log.exception("Firebase error")
            raise ApiError(503, "The database is temporarily unavailable. Please try again.")

    @staticmethod
    def _ref(path=""):
        from firebase_admin import db
        return db.reference("/" + path)

    def get(self, path):
        return self._run(lambda: self._ref(path).get())

    def set(self, path, value):
        return self._run(lambda: self._ref(path).set(value))

    def update(self, changes):            # many paths at once, all-or-nothing; None deletes
        return self._run(lambda: self._ref().update(changes))

    def delete(self, path):
        return self._run(lambda: self._ref(path).delete())

    def new_key(self, path):
        return self._run(lambda: self._ref(path).push().key)

    def incr(self, path):                 # atomic counter
        return int(self._run(lambda: self._ref(path).transaction(lambda cur: (cur or 0) + 1)))

    def recent(self, path, child, n):
        return self._run(lambda: self._ref(path).order_by_child(child).limit_to_last(n).get()) or {}

    def where(self, path, child, value):
        return self._run(lambda: self._ref(path).order_by_child(child).equal_to(value).get()) or {}


_store = None
_lock = threading.Lock()


def _connect():
    import firebase_admin
    from firebase_admin import credentials
    if firebase_admin._apps:
        return
    raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT")            # Vercel: the whole JSON
    path = os.environ.get("FIREBASE_SERVICE_ACCOUNT_FILE")      # local: path to the file
    try:
        if raw:
            cred = credentials.Certificate(json.loads(raw))
        elif path:
            cred = credentials.Certificate(path)
        else:
            raise RuntimeError("FIREBASE_SERVICE_ACCOUNT is not set")
        firebase_admin.initialize_app(cred, {"databaseURL": os.environ["FIREBASE_DATABASE_URL"]})
    except Exception:
        log.exception("Firebase setup failed")
        raise ApiError(503, "The server is not configured yet.")


def get_store():
    global _store
    if _store is None:
        with _lock:
            if _store is None:
                _connect()
                _store = Store()
    return _store


def verify_token(header):
    if not header or not header.startswith("Bearer "):
        raise ApiError(401, "Please log in to continue.")
    token = header[7:]
    if not token or " " in token or len(token) > 4096:
        raise ApiError(401, "Please log in to continue.")
    get_store()
    from firebase_admin import auth
    try:
        d = auth.verify_id_token(token, check_revoked=True)
    except auth.CertificateFetchError:
        raise ApiError(503, "Login check is temporarily unavailable. Please try again.")
    except Exception:
        raise ApiError(401, "Your login has expired. Please log in again.")
    email = d.get("email") or ""
    return {"uid": d["uid"], "email": email,
            "name": d.get("name") or (email.split("@")[0] if email else "") or "FarmLink Member"}


# ======================= input checks =======================
_INVISIBLE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")
_ID = re.compile(r"[A-Za-z0-9_-]+")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def text(data, key, max_len, required=False, label=None):
    label = label or key.replace("_", " ").capitalize()
    v = data.get(key)
    if v is None or v == "":
        if required:
            raise ApiError(400, f"{label} is required.")
        return ""
    if not isinstance(v, str):
        raise ApiError(400, f"{label} must be text.")
    v = _INVISIBLE.sub("", v).strip()
    if required and not v:
        raise ApiError(400, f"{label} is required.")
    if len(v) > max_len:
        raise ApiError(400, f"{label} is too long (max {max_len} characters).")
    return v


def ident(value, label="id", max_len=128):
    if not isinstance(value, str) or not value or len(value) > max_len or not _ID.fullmatch(value):
        raise ApiError(400, f"Invalid {label}.")
    return value


def choice(data, key, allowed, default=None, label=None):
    v = data.get(key, default)
    if v not in allowed:
        raise ApiError(400, f"{label or key.capitalize()} must be one of: {', '.join(allowed)}.")
    return v


def price(data, key="price"):
    v = data.get(key)
    try:
        if isinstance(v, bool):
            raise ValueError
        n = float(v)
    except (TypeError, ValueError):
        raise ApiError(400, "Price must be a number.")
    if not math.isfinite(n) or n <= 0 or n > 10_000_000:
        raise ApiError(400, "Price must be between 1 and 10,000,000.")
    return int(n) if n == int(n) else round(n, 2)


def integer(data, key, lo, hi, label):
    v = data.get(key)
    if isinstance(v, bool) or not (isinstance(v, int) or (isinstance(v, str) and v.isdigit())):
        raise ApiError(400, f"{label} must be a whole number.")
    n = int(v)
    if not lo <= n <= hi:
        raise ApiError(400, f"{label} must be between {lo} and {hi}.")
    return n


def future_date(data, key, label):
    v = data.get(key)
    if not isinstance(v, str) or not _DATE.fullmatch(v):
        raise ApiError(400, f"{label} must look like YYYY-MM-DD.")
    try:
        d = date.fromisoformat(v)
    except ValueError:
        raise ApiError(400, f"{label} is not a real date.")
    if d < date.today():
        raise ApiError(400, f"{label} cannot be in the past.")
    return v


def https_url(data, key):
    v = text(data, key, 500)
    if v and not v.startswith("https://"):
        raise ApiError(400, "Image link must start with https://")
    return v


def validate_image(raw, content_type):
    if not raw:
        raise ApiError(400, "The image file is empty.")
    if len(raw) > UPLOAD_MAX:
        raise ApiError(413, "Image is too large (max 4 MB).")
    ok = (raw.startswith(b"\xff\xd8\xff") or raw.startswith(b"\x89PNG\r\n\x1a\n")
          or raw.startswith(b"GIF8") or (raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"))
    if not ok or not (content_type or "").startswith("image/"):
        raise ApiError(400, "Only JPG, PNG, GIF or WEBP images are allowed.")


# ======================= rate limit (stored in the database, so it works on Vercel) =======
def rate_limit(store, uid, bucket, limit, window):
    slot = int(time.time() // window)
    n = store.incr(f"rate_limits/{uid}/{bucket}/{slot}")
    if n == 1:
        store.delete(f"rate_limits/{uid}/{bucket}/{slot - 1}")   # tidy the old window
    if n > limit:
        retry = int(window - time.time() % window) + 1
        raise ApiError(429, "Too many requests. Please wait a moment and try again.",
                       {"Retry-After": str(retry)})


# ======================= Guard (wraps every request) =======================
SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"no-store"),
    (b"strict-transport-security", b"max-age=63072000; includeSubDomains"),
    (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'"),
]
_SEC_NAMES = {k for k, _ in SECURITY_HEADERS}


class _TooLarge(Exception):
    pass


class Guard:
    """Size limit (also for chunked bodies), content-type check, per-IP throttle,
    security headers, and crashes turned into a generic error with a reference id."""

    def __init__(self, app):
        self.app = app
        self.hits = defaultdict(deque)
        self.lock = threading.Lock()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = False

        async def safe_send(msg):
            nonlocal started
            if msg["type"] == "http.response.start":
                started = True
                kept = [h for h in msg.get("headers", []) if h[0].lower() not in _SEC_NAMES]
                msg = {**msg, "headers": kept + SECURITY_HEADERS}
            await send(msg)

        try:
            await self._guard(scope, receive, safe_send)
        except _TooLarge:
            if not started:
                await self._reply(safe_send, 413, "Request is too large.")
        except ApiError as e:
            if not started:
                await self._reply(safe_send, e.status, e.message, e.headers)
        except Exception:
            ref = uuid.uuid4().hex[:8]
            log.exception("Unhandled error [%s]", ref)
            if not started:
                await self._reply(safe_send, 500, f"Something went wrong. Reference: {ref}")

    async def _guard(self, scope, receive, send):
        method, path = scope["method"], scope["path"]
        h = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        if method == "OPTIONS":
            return await self.app(scope, receive, send)
        self._throttle(h, scope)
        is_upload = path == UPLOAD_PATH
        limit = UPLOAD_MAX + 4096 if is_upload else JSON_MAX
        if method in ("POST", "PUT", "PATCH"):
            need = "multipart/form-data" if is_upload else "application/json"
            if not h.get("content-type", "").lower().startswith(need):
                raise ApiError(415, "Unsupported content type.")
        try:
            declared = int(h.get("content-length") or 0)
        except ValueError:
            raise ApiError(400, "Invalid request.")
        if declared > limit:
            raise _TooLarge()
        received = 0

        async def counted():
            nonlocal received
            msg = await receive()
            if msg["type"] == "http.request":
                received += len(msg.get("body", b""))
                if received > limit:
                    raise _TooLarge()
            return msg

        await self.app(scope, counted, send)

    def _throttle(self, h, scope):
        fwd = h.get("x-forwarded-for", "")
        ip = fwd.split(",")[0].strip() if fwd else (scope.get("client") or ("unknown",))[0]
        limit, window = IP_LIMIT
        now = time.monotonic()
        with self.lock:
            q = self.hits[ip]
            while q and now - q[0] > window:
                q.popleft()
            if len(q) >= limit:
                raise ApiError(429, "Too many requests. Please wait a moment and try again.",
                               {"Retry-After": str(int(window - (now - q[0])) + 1)})
            q.append(now)
            if len(self.hits) > 5000:
                for k in [k for k, v in self.hits.items() if not v or now - v[-1] > window]:
                    del self.hits[k]

    @staticmethod
    async def _reply(send, status, message, headers=None):
        body = json.dumps({"detail": message}).encode()
        hdrs = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
        hdrs += [(k.lower().encode(), str(v).encode()) for k, v in (headers or {}).items()]
        await send({"type": "http.response.start", "status": status, "headers": hdrs})
        await send({"type": "http.response.body", "body": body})

