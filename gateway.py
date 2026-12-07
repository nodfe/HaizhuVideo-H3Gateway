"""SiftQ MiniMax-H3 trial -> OpenAI-compatible API gateway.

Wraps the anonymous trial endpoint of siftq.com (reverse-engineered from the
/minimax-h3/try SPA bundle) behind an OpenAI-style API:

  POST /v1/videos              create an image-to-video task (Sora-style)
  GET  /v1/videos/{id}         poll task status
  GET  /v1/videos/{id}/content download the resulting MP4
  POST /v1/chat/completions    compatibility shim: image in -> video URL out
  GET  /v1/models              model list
  GET  /v1/trial/usage         rotator/quota debug info

Quota bypass: the upstream trial quota is keyed on the X-Forwarded-For header
(first hop) plus a client-minted mmtrial_<uuid> client id. Both are fully
attacker-controlled, so every request mints a fresh identity (2 free
generations per forged IP per day) and retries with a new identity on 429.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import html
import json
import os
import random
import re
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.datastructures import UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles

# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------

def _load_dotenv(path: Path) -> None:
    """Minimal .env loader (no python-dotenv dependency)."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


_load_dotenv(Path(__file__).with_name(".env"))

# Vercel sets VERCEL=1 in every serverless runtime. The platform's filesystem
# is read-only apart from /tmp (ephemeral, per warm instance), and detached
# asyncio tasks freeze once the response is sent — so on Vercel durable state
# lives in KV and polling is driven by read requests instead of a loop.
ON_VERCEL = os.environ.get("VERCEL", "").strip() == "1"
_RUNTIME_BASE = (Path(os.environ.get("TMPDIR", "/tmp")) / "h3") if ON_VERCEL else Path(__file__).parent

UPSTREAM = "https://siftq.com"
TRIAL_BASE = f"{UPSTREAM}/api/minimax-trial"
# The plain /video-generation endpoint ignores `prompt` and always applies a
# fixed showcase choreography (that's where the canned dance clip came from).
# /showcase/video-generation honors the caller's prompt; showcase_id is just a
# required reference — the explicit prompt overrides its choreography.
SHOWCASE_ID = os.environ.get("GATEWAY_SHOWCASE_ID", "case-mtqzygu8")  # "Effortless Motion"
DEFAULT_PROMPT = os.environ.get(
    "GATEWAY_DEFAULT_PROMPT",
    "Animate the scene in the image with natural, faithful motion. "
    "Keep the subject and setting consistent with the input image.",
)
REFERER = "https://siftq.com/minimax-h3/try/zh"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
DB_PATH = Path(os.environ.get("GATEWAY_DB") or (_RUNTIME_BASE / "gateway.db"))
# Upstream reaps trial tasks after ~1-2 days ("Trial task was not found or has
# expired"), so finished MP4s are cached locally at success time and /content
# serves the cached copy first — a succeeded task's video can't evaporate.
# On Vercel this is a best-effort /tmp cache; missing files fall back to
# upstream, which keeps results for 1-2 days.
VIDEOS_DIR = Path(os.environ.get("GATEWAY_VIDEOS_DIR") or (_RUNTIME_BASE / "videos"))
# Input images are kept so a task killed upstream ("The video could not be
# started" — the fleet flaps) can be resubmitted transparently. On Vercel the
# durable copy lives in KV; this directory is a same-instance scratch space.
UPLOADS_DIR = Path(os.environ.get("GATEWAY_UPLOADS_DIR") or (_RUNTIME_BASE / "uploads"))
MAX_TASK_RESUBMITS = int(os.environ.get("GATEWAY_TASK_RESUBMITS", "8"))
GATEWAY_API_KEY = os.environ.get("GATEWAY_API_KEY", "").strip()
GATEWAY_ALLOW_OPEN_ACCESS = os.environ.get(
    "GATEWAY_ALLOW_OPEN_ACCESS", ""
).strip().lower() in {"1", "true", "yes", "on"}
if not GATEWAY_API_KEY and not GATEWAY_ALLOW_OPEN_ACCESS:
    raise RuntimeError(
        "GATEWAY_API_KEY is required. Set it in the environment or .env; "
        "for intentional unauthenticated local development only, set "
        "GATEWAY_ALLOW_OPEN_ACCESS=true."
    )
# Secure by default for HTTPS deployments. Set false only for plain-HTTP local
# development; never derive this from an untrusted X-Forwarded-Proto header.
GATEWAY_COOKIE_SECURE = os.environ.get(
    "GATEWAY_COOKIE_SECURE", "true"
).strip().lower() not in {"0", "false", "no", "off"}
MAX_CONCURRENT = int(os.environ.get("GATEWAY_MAX_CONCURRENT", "4"))  # upstream hard cap is 5
# Quota is keyed on the forged XFF IP (2 uses/day per IP) and identities are
# minted freely, so "quota exhausted" just means "mint another identity".
# Bound the retry loop by wall-clock time instead of a fixed attempt count.
# On Vercel a single invocation cannot outlive the function timeout (60s on
# Hobby); identity rotation normally succeeds on the first couple of attempts,
# so the serverless default bounds the retry loop well inside that budget.
SUBMIT_TIMEOUT = float(
    os.environ.get("GATEWAY_SUBMIT_TIMEOUT", "45" if ON_VERCEL else "900")
)
POLL_INTERVAL = float(os.environ.get("GATEWAY_POLL_INTERVAL", "3"))
# chat-completion wait_seconds is likewise clipped so a blocking wait cannot
# exceed the function timeout; 0 means "no extra cap" (the local default).
WAIT_CAP = float(os.environ.get("GATEWAY_WAIT_CAP", "50" if ON_VERCEL else "0"))
IMAGE_MAX_BYTES = int(os.environ.get("GATEWAY_IMAGE_MAX_BYTES", str(20 * 1024 * 1024)))
PROXY_LIST = [p.strip() for p in os.environ.get("PROXY_LIST", "").split(",") if p.strip()]

# ---- Vercel KV (Upstash Redis REST) ---------------------------------------
# Two integrations expose the same Upstash REST API: the first-party Vercel
# KV integration injects KV_REST_API_*, the Upstash marketplace integration
# injects UPSTASH_REDIS_REST_*. Accept either pair.
KV_REST_URL = (
    os.environ.get("KV_REST_API_URL")
    or os.environ.get("UPSTASH_REDIS_REST_URL", "")
).rstrip("/")
KV_REST_TOKEN = (
    os.environ.get("KV_REST_API_TOKEN")
    or os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
)
KV_TASK_PREFIX = "h3:task:"
KV_IMAGE_PREFIX = "h3:upload:"
# Match the upstream's ~1-2 day task retention so the KV dataset self-cleans.
KV_TTL_SECONDS = int(os.environ.get("GATEWAY_KV_TTL", str(2 * 24 * 3600)))

RATIO_ALIASES = {
    "9:16": "9:16", "16:9": "16:9", "1:1": "1:1", "4:3": "4:3", "3:4": "3:4",
    "21:9": "21:9", "9:21": "9:16",
    "720x1280": "9:16", "1080x1920": "9:16", "768x1024": "3:4",
    "1280x720": "16:9", "1920x1080": "16:9", "1024x576": "16:9",
    "1024x1024": "1:1", "512x512": "1:1", "1024x768": "4:3",
}
DURATION_ALIASES = {4: 6, 5: 6, 6: 6, 7: 6, 8: 10, 9: 10, 10: 10, 11: 10, 12: 10,
                    13: 15, 14: 15, 15: 15, 16: 15, 20: 15}


# --------------------------------------------------------------------------
# identity rotation
# --------------------------------------------------------------------------

def random_public_ip() -> str:
    """Random routable IPv4, skipping reserved/private space."""
    while True:
        a = random.randint(1, 223)
        if a in (10, 127):
            continue
        b = random.randint(0, 255)
        if a == 172 and 16 <= b <= 31:
            continue
        if a == 192 and b in (0, 168):
            continue
        if a == 169 and b == 254:
            continue
        if a == 100 and 64 <= b <= 127:
            continue
        if a == 198 and b in (18, 19, 51):
            continue
        if a == 203 and b == 0:
            continue
        return f"{a}.{b}.{random.randint(0, 255)}.{random.randint(1, 254)}"


@dataclass
class Identity:
    client_id: str      # X-MiniMax-Trial-Client header + client_id form field
    visitor_id: str     # visitorId form field
    forged_ip: str      # X-Forwarded-For header (quota key on the server)
    uses_left: int = 2  # anonymous_daily_limit per forged IP

    def headers(self) -> dict[str, str]:
        h = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Referer": REFERER,
            "X-MiniMax-Trial-Client": self.client_id,
        }
        if not PROXY_LIST:  # with a real proxy the egress IP is the quota key
            h["X-Forwarded-For"] = self.forged_ip
        return h


@dataclass
class Rotator:
    """Mints fresh trial identities; each forged IP is worth 2 generations/day."""

    proxies: list[str] = field(default_factory=list)
    _pool: list[Identity] = field(default_factory=list)
    minted: int = 0
    exhausted: int = 0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def mint(self) -> Identity:
        tag = str(uuid.uuid4())
        ident = Identity(
            client_id=f"mmtrial_{tag}",
            visitor_id=f"mmguest_{str(uuid.uuid4())}",
            forged_ip=random_public_ip(),
        )
        self.minted += 1
        return ident

    async def acquire(self) -> Identity:
        async with self._lock:
            while self._pool:
                ident = self._pool.pop()
                if ident.uses_left > 0:
                    return ident
                self.exhausted += 1
            return self.mint()

    async def report(self, ident: Identity, consumed: bool) -> None:
        async with self._lock:
            if consumed:
                ident.uses_left -= 1
            if ident.uses_left > 0:
                self._pool.append(ident)
            else:
                self.exhausted += 1

    def pick_proxy(self) -> str | None:
        return random.choice(self.proxies) if self.proxies else None

    def stats(self) -> dict[str, Any]:
        return {
            "identities_minted": self.minted,
            "identities_exhausted": self.exhausted,
            "pool_ready": len(self._pool),
            "proxy_mode": bool(self.proxies),
        }


ROTATOR = Rotator(proxies=PROXY_LIST)
SUBMIT_GATE = asyncio.Semaphore(MAX_CONCURRENT)


# --------------------------------------------------------------------------
# upstream client
# --------------------------------------------------------------------------

class UpstreamError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


def _client(proxy: str | None) -> httpx.AsyncClient:
    kwargs: dict[str, Any] = {"timeout": httpx.Timeout(60, connect=15), "follow_redirects": False}
    if proxy:
        kwargs["proxy"] = proxy
    return httpx.AsyncClient(**kwargs)


def sniff_image_mime(data: bytes) -> str:
    """Actual bytes decide the part content-type — upstream chokes on a
    mislabeled file (e.g. PNG bytes sent as image/jpeg -> origin 502)."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF":
        return "image/webp"
    return "application/octet-stream"


async def upstream_submit(
    image_bytes: bytes, filename: str, ratio: str, duration: int,
    prompt: str | None = None,
) -> dict[str, Any]:
    """POST /api/minimax-trial/showcase/video-generation.

    Retry policy: 429 -> burn the spent identity and mint another (unlimited
    rotation, bounded by SUBMIT_TIMEOUT); 5xx -> backoff (upstream queue
    saturation is transient); other 4xx -> fail fast with the upstream error.
    """
    mime = sniff_image_mime(image_bytes)
    last: UpstreamError | None = None
    deadline = time.monotonic() + SUBMIT_TIMEOUT
    attempt = 0
    auth_fails = 0
    while time.monotonic() < deadline:
        attempt += 1
        ident = await ROTATOR.acquire()
        proxy = ROTATOR.pick_proxy()
        form = {
            "visitorId": ident.visitor_id,
            "channelCode": "direct",
            "sourceHost": "siftq.com",
            "showcase_id": SHOWCASE_ID,
            "ratio": ratio,
            "duration": str(duration),
            "client_id": ident.client_id,
            "prompt": prompt or DEFAULT_PROMPT,
        }
        try:
            async with _client(proxy) as client:
                resp = await client.post(
                    f"{TRIAL_BASE}/showcase/video-generation",
                    headers={**ident.headers(), "Idempotency-Key": f"mmtrial_{uuid.uuid4()}"},
                    data=form,
                    files={"image": (filename, image_bytes, mime)},
                )
            payload = resp.json() if resp.content and "json" in resp.headers.get("content-type", "") else {}
            err_type = payload.get("error", {}).get("type", "")
            if resp.status_code == 429 or err_type == "rate_limit_error":
                # forged IP is spent upstream — burn it and mint another
                ident.uses_left = 0
                await ROTATOR.report(ident, consumed=False)
                last = UpstreamError(429, "rate_limit_error", payload.get("error", {}).get("message", ""))
                print(f"[submit] attempt {attempt}: {last} — rotating", flush=True)
                await asyncio.sleep(random.uniform(0.4, 1.2))
                continue
            if resp.status_code in (401, 403) or err_type == "login_required":
                # upstream occasionally gates an identity/IP with login_required —
                # it's scoped, not global: rotating the identity usually passes.
                auth_fails += 1
                ident.uses_left = 0
                await ROTATOR.report(ident, consumed=False)
                last = UpstreamError(resp.status_code, err_type or "auth_error", payload.get("error", {}).get("message", ""))
                print(f"[submit] attempt {attempt}: {last} — rotating", flush=True)
                if auth_fails >= 6:
                    break  # every fresh identity rejected — policy change, not luck
                await asyncio.sleep(random.uniform(0.4, 1.2))
                continue
            auth_fails = 0
            if resp.status_code == 200:
                remaining = payload.get("remaining", payload.get("remaining_count"))
                if isinstance(remaining, int) and not isinstance(remaining, bool):
                    ident.uses_left = max(0, remaining)  # trust the upstream counter
                    await ROTATOR.report(ident, consumed=False)
                else:
                    await ROTATOR.report(ident, consumed=True)
                return {"identity": ident, "task": payload}
            last = UpstreamError(resp.status_code, "upstream_error", resp.text[:300])
            await ROTATOR.report(ident, consumed=False)
            print(f"[submit] attempt {attempt}: {last}", flush=True)
            if 400 <= resp.status_code < 500:
                break  # not retryable — upstream rejected the request itself
            await asyncio.sleep(min(2.0 * attempt, 8))  # 5xx: back off
        except (httpx.HTTPError, json.JSONDecodeError) as exc:
            last = UpstreamError(0, "network_error", str(exc))
            await ROTATOR.report(ident, consumed=False)
            await asyncio.sleep(min(1.5 * attempt, 6))
        print(f"[submit] attempt {attempt} failed: {last}", flush=True)
    raise HTTPException(status_code=502, detail=f"upstream submit failed: {last}")


async def upstream_poll(task_id: str, access_token: str, ident: Identity) -> dict[str, Any]:
    async with _client(ROTATOR.pick_proxy()) as client:
        resp = await client.get(
            f"{TRIAL_BASE}/video-generation/{task_id}",
            headers=ident.headers(),
            params={"access_token": access_token},
        )
    if resp.status_code != 200:
        raise UpstreamError(resp.status_code, "poll_error", resp.text[:300])
    return resp.json()


async def upstream_content(task_id: str, access_token: str, ident: Identity) -> tuple[bytes, str]:
    """Fetch the MP4. Returns (bytes, media_type)."""
    async with _client(ROTATOR.pick_proxy()) as client:
        resp = await client.get(
            f"{TRIAL_BASE}/video-generation/{task_id}/content",
            headers=ident.headers(),
            params={"client_id": ident.client_id, "access_token": access_token},
        )
    if resp.status_code != 200:
        raise UpstreamError(resp.status_code, "content_error", resp.text[:300])
    media = resp.headers.get("content-type", "video/mp4").split(";")[0]
    return resp.content, media


# --------------------------------------------------------------------------
# store
# --------------------------------------------------------------------------

@dataclass
class Task:
    id: str
    status: str
    model: str
    ratio: str
    duration: int
    prompt: str | None
    upstream_task_id: str | None = None
    access_token: str | None = None
    client_id: str | None = None
    forged_ip: str | None = None
    video_url: str | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    attempts: int = 0  # upstream resubmit count
    # earliest wall-clock at which a retryable upstream failure may trigger a
    # resubmit; replaces the background loop's inline backoff sleep
    resubmit_at: float = 0.0


class SqliteStore:
    """Local durable store (development and long-lived host deployments)."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS tasks(
                 id TEXT PRIMARY KEY, status TEXT, model TEXT, ratio TEXT,
                 duration INTEGER, prompt TEXT, upstream_task_id TEXT,
                 access_token TEXT, client_id TEXT, forged_ip TEXT,
                 video_url TEXT, error TEXT, created_at REAL, updated_at REAL,
                 attempts INTEGER DEFAULT 0, resubmit_at REAL DEFAULT 0)"""
        )
        # Migrate databases created before the respective columns existed.
        for column, ddl in (
            ("attempts", "ALTER TABLE tasks ADD COLUMN attempts INTEGER DEFAULT 0"),
            ("resubmit_at", "ALTER TABLE tasks ADD COLUMN resubmit_at REAL DEFAULT 0"),
        ):
            try:
                self._db.execute(ddl)
            except sqlite3.OperationalError:
                pass  # column already exists
        self._db.commit()

    async def save(self, t: Task) -> None:
        self._db.execute(
            """INSERT OR REPLACE INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (t.id, t.status, t.model, t.ratio, t.duration, t.prompt, t.upstream_task_id,
             t.access_token, t.client_id, t.forged_ip, t.video_url, t.error,
             t.created_at, t.updated_at, t.attempts, t.resubmit_at),
        )
        self._db.commit()

    async def get(self, task_id: str) -> Task | None:
        row = self._db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return _row_to_task(row)

    async def all(self) -> list[Task]:
        rows = self._db.execute("SELECT * FROM tasks ORDER BY created_at DESC").fetchall()
        return [t for t in (_row_to_task(r) for r in rows) if t]

    async def count(self) -> int:
        return int(self._db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])

    async def delete(self, task_id: str) -> None:
        self._db.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        self._db.commit()

    async def save_image(self, task_id: str, data: bytes) -> None:
        UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
        (UPLOADS_DIR / task_id).write_bytes(data)

    async def load_image(self, task_id: str) -> bytes | None:
        src = UPLOADS_DIR / task_id
        return src.read_bytes() if src.exists() else None

    async def drop_image(self, task_id: str) -> None:
        (UPLOADS_DIR / task_id).unlink(missing_ok=True)


def _row_to_task(row: tuple | None) -> Task | None:
    """Pad rows written by older schemas so new columns default cleanly."""
    if not row:
        return None
    if len(row) < len(Task.__dataclass_fields__):
        padded = tuple(f.default for f in fields(Task)[len(row):])
        row = row + padded
    return Task(*row)


class KVStore:
    """Vercel KV / Upstash Redis store, driven over its HTTPS REST API.

    One HTTP call per command keeps the client connection-free — frozen
    serverless instances never strand a Redis socket. Task rows are JSON
    blobs with a TTL matching upstream task retention; input images are
    base64 blobs under a separate prefix.
    """

    def __init__(self, base_url: str, token: str, ttl: int):
        self._base = base_url.rstrip("/")
        self._token = token
        self._ttl = ttl

    async def _command(
        self, method: str, path: str, body: str | None = None
    ) -> Any:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20, connect=10)) as client:
            resp = await client.request(
                method,
                f"{self._base}{path}",
                headers={"Authorization": f"Bearer {self._token}"},
                content=body,
            )
        if resp.status_code != 200:
            raise UpstreamError(
                resp.status_code, "kv_error", resp.text[:300]
            )
        try:
            payload = resp.json()
        except json.JSONDecodeError:
            raise UpstreamError(502, "kv_error", f"non-JSON KV response: {resp.text[:200]}")
        if payload.get("error"):
            raise UpstreamError(502, "kv_error", str(payload["error"])[:300])
        return payload.get("result")

    @staticmethod
    def _key(prefix: str, task_id: str) -> str:
        return quote(f"{prefix}{task_id}", safe="")

    async def save(self, t: Task) -> None:
        await self._command(
            "POST",
            f"/set/{self._key(KV_TASK_PREFIX, t.id)}?EX={self._ttl}",
            json.dumps(asdict(t)),
        )

    async def get(self, task_id: str) -> Task | None:
        raw = await self._command("GET", f"/get/{self._key(KV_TASK_PREFIX, task_id)}")
        if not raw:
            return None
        return Task(**json.loads(raw))

    async def all(self) -> list[Task]:
        keys = await self._command("GET", f"/keys/{quote(KV_TASK_PREFIX + '*')}") or []
        if not keys:
            return []
        rows = await asyncio.gather(*[
            self._command("GET", f"/get/{quote(k, safe='')}") for k in keys
        ])
        tasks = [Task(**json.loads(r)) for r in rows if r]
        tasks.sort(key=lambda t: t.created_at, reverse=True)
        return tasks

    async def count(self) -> int:
        keys = await self._command("GET", f"/keys/{quote(KV_TASK_PREFIX + '*')}") or []
        return len(keys)

    async def delete(self, task_id: str) -> None:
        await self._command("POST", f"/del/{self._key(KV_TASK_PREFIX, task_id)}")

    async def save_image(self, task_id: str, data: bytes) -> None:
        await self._command(
            "POST",
            f"/set/{self._key(KV_IMAGE_PREFIX, task_id)}?EX={self._ttl}",
            base64.b64encode(data).decode("ascii"),
        )

    async def load_image(self, task_id: str) -> bytes | None:
        raw = await self._command("GET", f"/get/{self._key(KV_IMAGE_PREFIX, task_id)}")
        if not raw:
            return None
        try:
            return base64.b64decode(raw)
        except binascii.Error:
            return None

    async def drop_image(self, task_id: str) -> None:
        await self._command("POST", f"/del/{self._key(KV_IMAGE_PREFIX, task_id)}")


def _make_store() -> SqliteStore | KVStore:
    if KV_REST_URL and KV_REST_TOKEN:
        return KVStore(KV_REST_URL, KV_REST_TOKEN, KV_TTL_SECONDS)
    return SqliteStore(DB_PATH)


STORE = _make_store()


# --------------------------------------------------------------------------
# background poller
# --------------------------------------------------------------------------

def video_cache_path(task_id: str) -> Path:
    return VIDEOS_DIR / f"{task_id}.mp4"


async def cache_video(task: Task) -> None:
    """Persist the finished MP4 locally — upstream deletes trial tasks after
    a day or two, so the canonical copy must live on disk. On Vercel the disk
    is ephemeral /tmp; a cache miss simply falls back to upstream lazily."""
    if not task.upstream_task_id or video_cache_path(task.id).exists():
        return
    ident = Identity(client_id=task.client_id, visitor_id="", forged_ip=task.forged_ip or "")
    try:
        data, _ = await upstream_content(task.upstream_task_id, task.access_token or "", ident)
        VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
        video_cache_path(task.id).write_bytes(data)
    except (UpstreamError, OSError):
        return  # transient miss — /content will retry upstream lazily


_RETRYABLE_TASK_ERR = re.compile(
    r"could not be started|try again|retryable|overload|timeout|timed out|busy|unavailable",
    re.I,
)


def _retryable_task_error(data: dict[str, Any]) -> bool:
    msg = str(data.get("error") or data.get("error_message") or data.get("message") or data)
    return bool(_RETRYABLE_TASK_ERR.search(msg))


# Serializes the read-driven state machine per task within one instance, so a
# browser poll and a local background loop can never resubmit the same task
# twice concurrently. Cross-instance races only cost a spare identity, which
# is free to mint, so no distributed lock is needed.
_PUMP_LOCKS: dict[str, asyncio.Lock] = {}
_TERMINAL_STATUSES = frozenset({"succeeded", "failed", "canceled"})


def pump_lock(task_id: str) -> asyncio.Lock:
    lock = _PUMP_LOCKS.get(task_id)
    if lock is None:
        lock = asyncio.Lock()
        _PUMP_LOCKS[task_id] = lock
    return lock


async def _resubmit_task(task: Task) -> bool:
    """Upstream killed the task before/at generation — resubmit the cached
    input image under a fresh identity and keep polling the new task."""
    image_bytes = await STORE.load_image(task.id)
    if not image_bytes or not task.upstream_task_id:
        return False
    try:
        result = await upstream_submit(image_bytes, "upload.jpg", task.ratio, task.duration, task.prompt)
    except Exception as exc:
        task.error = f"resubmit failed: {exc}"
        return False
    ident: Identity = result["identity"]
    td = result["task"]
    task.upstream_task_id = str(td.get("task_id", "")) or task.upstream_task_id
    task.access_token = td.get("access_token") or task.access_token
    task.client_id, task.forged_ip = ident.client_id, ident.forged_ip
    task.attempts += 1
    # Upstream workers flap in minutes-long windows — schedule any further
    # retry with growing backoff instead of burning attempts in one minute.
    task.resubmit_at = time.time() + min(30 * task.attempts, 150) + random.uniform(0, 10)
    task.status, task.error = "queued", None
    task.updated_at = time.time()
    await STORE.save(task)
    print(f"[poll] {task.id}: upstream task died, resubmitted as {task.upstream_task_id} (#{task.attempts})",
          flush=True)
    return True


async def pump_task_once(task: Task) -> Task:
    """Advance one task by a single upstream poll cycle and persist the result.

    Serverless replacement for the background poller: every
    GET /v1/videos/{id} drives the state machine (the bundled web UI polls
    every three seconds). On long-lived hosts the same function is called
    from poll_task's loop.
    """
    if task.status in _TERMINAL_STATUSES:
        return task
    if not task.upstream_task_id or not task.access_token:
        return task
    ident = Identity(client_id=task.client_id, visitor_id="", forged_ip=task.forged_ip or "")
    try:
        data = await upstream_poll(task.upstream_task_id, task.access_token, ident)
    except UpstreamError as exc:
        task.status = "failed"
        task.error = "upstream task expired" if exc.status == 404 else f"{exc.code}: {exc.message}"
        task.updated_at = time.time()
        await STORE.save(task)
        return task
    status = data.get("status", task.status)
    task.updated_at = time.time()
    if status == "failed" and _retryable_task_error(data) and task.attempts < MAX_TASK_RESUBMITS:
        if time.time() < task.resubmit_at:
            # Still inside the backoff window — surface the task as in-flight
            # and let a later poll perform the resubmit.
            task.status = "queued" if task.status == "queued" else "running"
            await STORE.save(task)
            return task
        if await _resubmit_task(task):
            return task  # ride on with the fresh upstream task
    if status in _TERMINAL_STATUSES:
        task.status = "succeeded" if status == "succeeded" else "failed"
        if task.status == "succeeded":
            await cache_video(task)
        else:
            task.error = json.dumps(data)[:500]
        await STORE.save(task)
        await STORE.drop_image(task.id)  # terminal — drop the input copy
        _PUMP_LOCKS.pop(task.id, None)
        return task
    task.status = "queued" if status == "queued" else "running"
    await STORE.save(task)
    return task


async def poll_task(task: Task) -> None:
    """Background loop for long-lived hosts only; never spawned on Vercel."""
    while True:
        async with pump_lock(task.id):
            await asyncio.sleep(POLL_INTERVAL + random.uniform(0, 1))
            fresh = await STORE.get(task.id)
            if fresh is not None:
                task = fresh
            await pump_task_once(task)
            if task.status in _TERMINAL_STATUSES:
                return


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def normalize_ratio(value: str | None) -> str:
    """The showcase channel (the only one honoring `prompt`) is 9:16-only
    upstream — reject anything else instead of silently producing vertical."""
    if not value:
        return "9:16"
    key = value.strip().lower().replace(" ", "")
    if RATIO_ALIASES.get(key) != "9:16":
        raise HTTPException(400, "only 9:16 vertical output is supported by the trial channel")
    return "9:16"


def normalize_duration(value: Any, model: str | None) -> int:
    if model:
        if model.endswith("-10s"):
            return 10
        if model.endswith("-15s"):
            return 15
    if value is None:
        return 6
    try:
        seconds = int(float(str(value)))
    except ValueError:
        raise HTTPException(400, f"invalid duration {value!r}")
    if seconds not in DURATION_ALIASES:
        raise HTTPException(400, f"unsupported duration {seconds}s; trial supports 6s, 10s and 15s")
    return DURATION_ALIASES[seconds]


def openai_error(message: str, code: str = "bad_request", status: int = 400) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": "invalid_request_error", "code": code}}, status_code=status)


async def fetch_image(source: str) -> tuple[bytes, str]:
    """image may be an http(s) URL or a data: URL."""
    if source.startswith("data:"):
        m = re.match(r"data:(?P<mime>[\w/+.-]+);base64,(?P<b64>.+)", source, re.S)
        if not m:
            raise HTTPException(400, "malformed data URL")
        try:
            data = base64.b64decode(m.group("b64"), validate=False)
        except binascii.Error:
            raise HTTPException(400, "invalid base64 image payload")
        ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}.get(m.group("mime"), "jpg")
        return data, f"upload.{ext}"
    if source.startswith(("http://", "https://")):
        async with _client(None) as client:
            resp = await client.get(source)
        if resp.status_code != 200:
            raise HTTPException(400, f"cannot fetch image_url: HTTP {resp.status_code}")
        return resp.content, Path(source.split("?")[0]).name or "upload.jpg"
    raise HTTPException(400, "image must be an http(s) URL or base64 data URL")


def check_image(data: bytes) -> None:
    if len(data) > IMAGE_MAX_BYTES:
        raise HTTPException(413, f"image too large ({len(data)} bytes > {IMAGE_MAX_BYTES})")
    if not (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" or data[:4] == b"RIFF"):
        raise HTTPException(400, "image must be JPEG, PNG or WebP")


# The browser UI exchanges the API key for an HttpOnly session cookie at the
# explicit /login form. Merely opening the site never grants a session.
SESSION_COOKIE = "h3_session"
SESSION_MAX_AGE = 7 * 24 * 3600
SESSION_TOKEN = (
    "h3sess-" + hmac.new(
        GATEWAY_API_KEY.encode(), b"h3-web-session-v1", hashlib.sha256
    ).hexdigest()
    if GATEWAY_API_KEY else ""
)
PUBLIC_PATHS = frozenset({"/health", "/login"})
LOGIN_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>登录 · H3 片场</title>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 24px;
    background: #f6f1e5; color: #262019;
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif; }
  main { width: min(100%, 420px); padding: 34px; background: #fffdf6;
    border: 2px solid #262019; border-radius: 18px 90px 18px 70px / 70px 18px 90px 18px;
    box-shadow: 6px 6px 0 #262019; }
  .stamp { display: inline-grid; place-items: center; width: 52px; height: 52px; margin-bottom: 18px;
    background: #e0532f; color: #fffdf6; font-weight: 900; font-size: 20px;
    border: 2px solid #262019; transform: rotate(-3deg); }
  h1 { margin: 0 0 8px; font-size: 28px; }
  p { margin: 0 0 24px; color: #5c5344; line-height: 1.6; font-size: 14px; }
  label { display: block; margin-bottom: 8px; font-weight: 700; font-size: 14px; }
  input { width: 100%; padding: 13px 14px; border: 2px solid #262019; border-radius: 8px;
    background: #fff; color: #262019; font: inherit; }
  input:focus { outline: 3px solid rgba(43, 74, 203, .22); outline-offset: 2px; }
  button { width: 100%; margin-top: 18px; padding: 13px 18px; border: 2px solid #262019;
    border-radius: 8px; background: #262019; color: #fffdf6; font: inherit; font-weight: 800;
    cursor: pointer; }
  button:hover { background: #e0532f; }
  .error { margin: 0 0 18px; padding: 10px 12px; background: #ffe1d8; color: #8a2712;
    border: 1px solid #b8442b; border-radius: 6px; }
</style>
</head>
<body>
<main>
  <div class="stamp">H3</div>
  <h1>进入 H3 片场</h1>
  <p>请输入部署时设置的 API Key。程序调用可直接使用 Bearer Token 或 X-API-Key 请求头。</p>
  __ERROR__
  <form method="post" action="/login">
    <input type="hidden" name="next" value="__NEXT_PATH__" />
    <label for="api-key">API Key</label>
    <input id="api-key" name="api_key" type="password" autocomplete="current-password"
      spellcheck="false" autofocus required />
    <button type="submit">登录</button>
  </form>
</main>
</body>
</html>"""


def safe_next_path(value: Any) -> str:
    target = str(value or "/")
    parsed = urlsplit(target)
    if (
        not target.startswith("/")
        or target.startswith("//")
        or "\\" in target
        or any(ord(char) < 32 for char in target)
        or parsed.scheme
        or parsed.netloc
        or parsed.path == "/login"
    ):
        return "/"
    return target


def render_login(next_path: str, *, invalid: bool = False, status_code: int = 200) -> HTMLResponse:
    error = '<div class="error">API Key 不正确，请重试。</div>' if invalid else ""
    safe_path = html.escape(next_path, quote=True)
    body = LOGIN_PAGE.replace("__ERROR__", error).replace("__NEXT_PATH__", safe_path)
    return HTMLResponse(body, status_code=status_code, headers={"Cache-Control": "no-store"})


def secrets_equal(left: str, right: str) -> bool:
    """Constant-time comparison that also accepts non-ASCII client input."""
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def request_has_valid_key(request: Request) -> bool:
    if not GATEWAY_API_KEY:
        return True
    authorization = request.headers.get("authorization", "")
    scheme, _, credentials = authorization.partition(" ")
    if scheme.lower() == "bearer" and secrets_equal(credentials.strip(), GATEWAY_API_KEY):
        return True
    x_api_key = request.headers.get("x-api-key", "")
    return bool(x_api_key) and secrets_equal(x_api_key.strip(), GATEWAY_API_KEY)


def request_has_session(request: Request) -> bool:
    if not GATEWAY_API_KEY:
        return True
    session = request.cookies.get(SESSION_COOKIE, "")
    return bool(session) and secrets_equal(session, SESSION_TOKEN)


def request_is_authenticated(request: Request) -> bool:
    return request_has_valid_key(request) or request_has_session(request)


def task_to_video_obj(t: Task, base_url: str) -> dict[str, Any]:
    obj: dict[str, Any] = {
        "id": t.id,
        "object": "video",
        "model": t.model,
        "status": t.status,
        "progress": 100 if t.status == "succeeded" else 0,
        "created": int(t.created_at),
        "ratio": t.ratio,
        "seconds": str(t.duration),
        "failure_reason": t.error,
    }
    if t.status == "succeeded":
        obj["video_url"] = f"{base_url}/v1/videos/{t.id}/content"
    return obj


def base_url_of(request: Request) -> str:
    return str(request.base_url).rstrip("/")


# --------------------------------------------------------------------------
# app
# --------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(_: FastAPI):
    # On Vercel there is no persistent process: read requests pump the state
    # machine via pump_task_once, so spawning background loops makes no sense.
    if ON_VERCEL:
        yield
        return
    for t in await STORE.all():
        if t.status in ("queued", "running") and t.upstream_task_id and t.access_token:
            asyncio.create_task(poll_task(t))
    yield


app = FastAPI(title="SiftQ MiniMax-H3 OpenAI Gateway", version="1.0.0", lifespan=lifespan)

# The bundled H3 Studio web UI is served same-origin; CORS stays permissive so
# the frontend can also be opened from a separate dev server if needed.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def enforce_access_control(request: Request, call_next):
    """Authenticate every page, asset and API route by default.

    Public surface is intentionally limited to /health and the login form.
    New routes are protected automatically; there is no per-route opt-in.
    """
    path = request.url.path
    if path in PUBLIC_PATHS or request.method == "OPTIONS":
        response = await call_next(request)
    elif request_is_authenticated(request):
        response = await call_next(request)
    elif path.startswith("/v1"):
        response = JSONResponse(
            {
                "error": {
                    "message": "invalid or missing API key; use Authorization: Bearer <key> "
                    "or X-API-Key",
                    "type": "invalid_request_error",
                    "code": "unauthorized",
                }
            },
            status_code=401,
            headers={
                "WWW-Authenticate": 'Bearer realm="h3-gateway"',
                "Cache-Control": "no-store",
            },
        )
    else:
        next_path = path
        if request.url.query:
            next_path = f"{path}?{request.url.query}"
        response = RedirectResponse(
            f"/login?next={quote(next_path, safe='')}", status_code=303
        )

    if path not in PUBLIC_PATHS:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


WEB_DIR = Path(__file__).parent / "web"


@app.get("/health")
async def health() -> dict[str, str]:
    # Liveness only: no task data, upstream quota or video URLs are exposed.
    return {"status": "ok"}


@app.get("/login", include_in_schema=False)
async def login_page(request: Request, next: str = "/") -> HTMLResponse:
    target = safe_next_path(next)
    if request_is_authenticated(request):
        return RedirectResponse(target, status_code=303)
    return render_login(target)


@app.post("/login", include_in_schema=False)
async def login_submit(request: Request):
    form = await request.form()
    target = safe_next_path(form.get("next"))
    api_key = str(form.get("api_key") or "")
    if not GATEWAY_API_KEY or not secrets_equal(api_key.strip(), GATEWAY_API_KEY):
        return render_login(target, invalid=True, status_code=401)
    response = RedirectResponse(target, status_code=303)
    response.set_cookie(
        SESSION_COOKIE,
        SESSION_TOKEN,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=GATEWAY_COOKIE_SECURE,
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/v1/models")
async def models() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [
            {"id": "minimax-h3", "object": "model", "created": 1, "owned_by": "siftq-trial",
             "description": "MiniMax H3 image-to-video, 6s (anonymous trial)"},
            {"id": "minimax-h3-10s", "object": "model", "created": 1, "owned_by": "siftq-trial",
             "description": "MiniMax H3 image-to-video, 10s (anonymous trial)"},
            {"id": "minimax-h3-15s", "object": "model", "created": 1, "owned_by": "siftq-trial",
             "description": "MiniMax H3 image-to-video, 15s (anonymous trial)"},
        ],
    }


@app.get("/v1/trial/usage")
async def trial_usage() -> dict[str, Any]:
    stats = ROTATOR.stats()
    stats["tasks"] = await STORE.count()
    stats["store"] = "kv" if isinstance(STORE, KVStore) else "sqlite"
    return stats


@app.post("/v1/videos")
async def create_video(request: Request) -> JSONResponse:
    """OpenAI Sora-style video creation. JSON body or multipart form."""
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        image_file = form.get("image")
        if not isinstance(image_file, UploadFile):
            return openai_error("multipart request needs an 'image' file field")
        image_bytes = await image_file.read()
        filename = image_file.filename or "upload.jpg"
        model = form.get("model") or "minimax-h3"
        ratio = normalize_ratio(form.get("size") or form.get("ratio"))
        duration = normalize_duration(form.get("seconds") or form.get("duration"), model)
        prompt = form.get("prompt") or None
    else:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return openai_error("body must be JSON or multipart/form-data")
        model = body.get("model") or "minimax-h3"
        ratio = normalize_ratio(body.get("size") or body.get("ratio"))
        duration = normalize_duration(body.get("seconds") or body.get("duration"), model)
        prompt = body.get("prompt")
        image_ref = body.get("image_url") or body.get("image")
        if isinstance(image_ref, dict):  # OpenAI style {"url": "..."}
            image_ref = image_ref.get("url")
        if not image_ref:
            return openai_error("image (URL/base64) is required: trial is image-to-video only")
        image_bytes, filename = await fetch_image(image_ref)

    check_image(image_bytes)

    async with SUBMIT_GATE:
        result = await upstream_submit(image_bytes, filename, ratio, duration, prompt)
    ident: Identity = result["identity"]
    task_data: dict[str, Any] = result["task"]

    task = Task(
        id=f"video_{uuid.uuid4().hex}",
        status="queued",
        model=model,
        ratio=ratio,
        duration=duration,
        prompt=prompt,
        upstream_task_id=str(task_data.get("task_id", "")),
        access_token=task_data.get("access_token"),
        client_id=ident.client_id,
        forged_ip=ident.forged_ip,
    )
    await STORE.save(task)
    await STORE.save_image(task.id, image_bytes)  # enables transparent resubmit
    if not ON_VERCEL:
        # Serverless instances freeze after the response; there, polling is
        # driven by GET /v1/videos/{id} instead.
        asyncio.create_task(poll_task(task))

    return JSONResponse(task_to_video_obj(task, base_url_of(request)), status_code=202)


@app.get("/v1/videos/{video_id}")
async def get_video(video_id: str, request: Request) -> dict[str, Any]:
    task = await STORE.get(video_id)
    if not task:
        raise HTTPException(404, "video task not found")
    if task.status not in _TERMINAL_STATUSES:
        # Drive the upstream state machine on every read — this replaces the
        # background poller on serverless hosts.
        async with pump_lock(video_id):
            task = await pump_task_once(task)
    return task_to_video_obj(task, base_url_of(request))


@app.get("/v1/videos/{video_id}/content")
async def get_video_content(video_id: str):
    task = await STORE.get(video_id)
    if not task:
        raise HTTPException(404, "video task not found")
    if task.status != "succeeded":
        raise HTTPException(409, f"task is {task.status}, not ready")
    cached = video_cache_path(task.id)
    if cached.exists():
        return FileResponse(cached, media_type="video/mp4", filename=f"{video_id}.mp4")
    ident = Identity(client_id=task.client_id, visitor_id="", forged_ip=task.forged_ip)
    try:
        data, media = await upstream_content(task.upstream_task_id, task.access_token, ident)
    except UpstreamError as exc:
        if exc.status == 404:
            raise HTTPException(404, "upstream expired this video; please regenerate")
        raise HTTPException(502, f"upstream content fetch failed: {exc.code} {exc.message}")
    try:
        VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(data)  # best-effort /tmp stash — upstream will reap the task
    except OSError:
        pass
    return StreamingResponse(iter([data]), media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{video_id}.mp4"',
        "Content-Length": str(len(data)),
    })


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    """Compatibility shim: image in the last user message -> generated video URL."""
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return openai_error("body must be JSON")

    messages = body.get("messages") or []
    if not messages:
        return openai_error("messages[] is required")
    last = messages[-1]
    content = last.get("content")
    text_parts: list[str] = []
    image_ref: str | None = None
    if isinstance(content, str):
        text_parts.append(content)
    elif isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                text_parts.append(str(part.get("text", "")))
            elif part.get("type") == "image_url":
                url = part.get("image_url")
                image_ref = url.get("url") if isinstance(url, dict) else url
    if not image_ref:
        return openai_error(
            "no image found in the last user message; the MiniMax-H3 trial is "
            "image-to-video only (send an image_url part)"
        )
    prompt = " ".join(p for p in text_parts if p).strip() or None

    video_cfg = body.get("video") or {}
    model = body.get("model") or video_cfg.get("model") or "minimax-h3"
    ratio = normalize_ratio(video_cfg.get("size") or video_cfg.get("ratio") or body.get("size"))
    duration = normalize_duration(
        video_cfg.get("seconds") or video_cfg.get("duration") or body.get("seconds"), model
    )
    wait_seconds = float(body.get("wait_seconds", video_cfg.get("wait_seconds", 0)) or 0)

    image_bytes, filename = await fetch_image(image_ref)
    check_image(image_bytes)
    async with SUBMIT_GATE:
        result = await upstream_submit(image_bytes, filename, ratio, duration, prompt)
    ident: Identity = result["identity"]
    task = Task(
        id=f"video_{uuid.uuid4().hex}",
        status="queued",
        model=model,
        ratio=ratio,
        duration=duration,
        prompt=prompt,
        upstream_task_id=str(result["task"].get("task_id", "")),
        access_token=result["task"].get("access_token"),
        client_id=ident.client_id,
        forged_ip=ident.forged_ip,
    )
    await STORE.save(task)
    await STORE.save_image(task.id, image_bytes)
    if not ON_VERCEL:
        asyncio.create_task(poll_task(task))

    base = base_url_of(request)
    content_url = f"{base}/v1/videos/{task.id}/content"
    note = ""
    message = (
        f"Video generation submitted.\n\n"
        f"- task: `{task.id}` (status: queued, {duration}s, {ratio})\n"
        f"- download: {content_url}\n"
        f"- poll: GET {base}/v1/videos/{task.id}{note}"
    )

    if wait_seconds > 0:
        deadline = time.time() + wait_seconds
        if WAIT_CAP:  # serverless: never outlive the function timeout
            deadline = min(deadline, time.time() + WAIT_CAP)
        while time.time() < deadline:
            await asyncio.sleep(POLL_INTERVAL)
            async with pump_lock(task.id):
                task = await STORE.get(task.id) or task
                await pump_task_once(task)
                task = await STORE.get(task.id) or task
            if task.status in ("succeeded", "failed"):
                break
        if task.status == "succeeded":
            message = f"Video ready.\n\n- download: {content_url}\n- task: `{task.id}`{note}"
        elif task.status == "failed":
            message = f"Video generation failed: {task.error}"

    if body.get("stream"):
        async def event_stream():
            chunk = lambda delta, finish=None: (
                "data: " + json.dumps({
                    "id": f"chatcmpl-{uuid.uuid4().hex}",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }) + "\n\n"
            )
            yield chunk({"role": "assistant"})
            for line in message.split("\n"):
                yield chunk({"content": line + "\n"})
            yield chunk({}, "stop")
            yield "data: [DONE]\n\n"
        return StreamingResponse(event_stream(), media_type="text/event-stream")

    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": message},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        "video": task_to_video_obj(task, base),
    }


# The protected static mount is registered last so /v1/* and /login always win.
if WEB_DIR.is_dir():
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="h3-studio")


if __name__ == "__main__":
    uvicorn.run(app, host=os.environ.get("GATEWAY_HOST", "127.0.0.1"),
                port=int(os.environ.get("GATEWAY_PORT", "8787")))
