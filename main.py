import asyncio
import hashlib
import json
import math
import os
import re
import secrets
import sys
import time
import uuid
from typing import Optional
from urllib.parse import urlparse

import httpx
import redis.asyncio as redis
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import accounts
import pilot

# Set these once you sign up with a TURN provider (e.g. metered.ca). Until
# then this endpoint just returns Google's public STUN server, which is
# enough for P2P to work on most home/office networks but will fail behind
# stricter NATs and some mobile carriers.
TURN_API_KEY = os.environ.get("TURN_API_KEY")
TURN_DOMAIN = os.environ.get("TURN_DOMAIN")  # e.g. "yourapp.metered.live"

# Simplest option for Metered's newer dashboard: use a credential's username and password directly
# (Metered, TURN Server, Credentials). They are handed to every browser by /ice-servers, so make
# a credential just for this and treat it as public. TURN_RELAY_HOST is Metered's shared relay host.
TURN_USERNAME = os.environ.get("TURN_USERNAME")
TURN_PASSWORD = os.environ.get("TURN_PASSWORD")
TURN_RELAY_HOST = os.environ.get("TURN_RELAY_HOST", "global.relay.metered.ca")

# Cloudflare Realtime TURN is the other supported provider (1,000 GB a month free).
# Create a TURN key in the Cloudflare dashboard (Realtime, TURN) and set both values.
# If these are set they win over the Metered settings above.
CF_TURN_KEY_ID = os.environ.get("CF_TURN_KEY_ID")
CF_TURN_API_TOKEN = os.environ.get("CF_TURN_API_TOKEN")
CF_TURN_BASE = os.environ.get("CF_TURN_BASE", "https://rtc.live.cloudflare.com")  # only changed in tests
CF_CREDENTIAL_TTL_S = 86400      # how long Cloudflare keeps each credential valid
CF_CACHE_FOR_S = 3600            # we reuse one credential for this long instead of asking on every page load


def turn_host(value) -> str:
    """Accept whatever got pasted into TURN_DOMAIN: 'yourapp', 'yourapp.metered.live',
    or a full 'https://yourapp.metered.live/'. A bare name gets Metered's domain added."""
    host = (value or "").strip()
    host = re.sub(r"^https?://", "", host, flags=re.I).split("/")[0].strip()
    if host and "." not in host:
        host += ".metered.live"
    return host

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379")

# Moderation: OpenAI's moderation endpoint is free. Without a key set, chat
# still works, messages just aren't screened, logged clearly below so this
# doesn't fail silently in production.
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")

# Where moderation requests go. Defaults to OpenAI. Overridable so a test can
# point it at a local stand-in instead of the real service.
MODERATION_URL = os.environ.get("MODERATION_URL", "https://api.openai.com/v1/moderations")

# Video screening: each browser samples a still of the OTHER person's video and
# sends it here. Frames are checked in memory and never written anywhere.
FRAME_INTERVAL_MS = 5000       # how often browsers are told to sample
FRAME_MIN_INTERVAL_S = 2.0     # frames arriving faster than this from one connection are dropped
FRAME_MAX_CHARS = 200_000      # size cap for one frame (a base64 JPEG data URL), roughly 150 KB

# Salts the hashed IP used for bans, so raw IPs are never stored. Set your
# own random value in production; this default is fine for local testing only.
BAN_SALT = os.environ.get("BAN_SALT", "dev-only-change-me")

# Shared secret for the /admin endpoints. There's no login system yet, this
# is a single token you keep private, not real auth, treat it like a password.
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN")

WAITING_GEO_KEY = "waiting:geo"        # geo set: user_id -> (lon, lat)
CAMPUS_GEO_KEY = "waiting:geo:campus"  # same, for verified campus accounts only. The two pools never mix
WAITING_META_PREFIX = "waiting:meta:"  # hash per user_id: radius_km, joined_at
ROOM_PREFIX = "room:"                  # user_id -> peer_id while paired
RECENT_PREFIX = "recent:"              # user_id -> set of peers they just skipped or left
BANNED_CLIENTS_KEY = "banned:clients"  # set of banned client_id values (browser-stored)
BANNED_IPS_KEY = "banned:ips"          # set of banned hashed-IP values
FLAGGED_COUNT_PREFIX = "flagged:"      # client_id -> count of moderation-flagged messages
REPORTS_KEY = "reports:pending"        # list of pending report records, newest last
MAX_PENDING_REPORTS = 500              # oldest reports drop off past this, so the list can't grow forever

TOLERANCE_CAP_KM = 30   # most extra distance a pair may get to allow for inaccurate device locations
MIN_RADIUS_KM = 10
MAX_RADIUS_KM = 20050                  # more than half the Earth's circumference, i.e. "anywhere"
RECENT_SKIP_TTL_SECONDS = 60           # don't re-match the same pair right after a skip

# Reach statistics: plain counters per day, no cookies, nothing personal stored.
STATS_PREFIX = "stats:"
STATS_KEEP_DAYS = 180
MAX_SOURCES_PER_DAY = 200              # cap on distinct link tags / referring sites per day, so junk can't pile up
try:
    STATS_UTC_OFFSET_MINUTES = int(os.environ.get("STATS_UTC_OFFSET_MINUTES", "330"))  # 330 = India (IST)
except ValueError:
    STATS_UTC_OFFSET_MINUTES = 330
VISIT_PATHS = {"/", "/talk/", "/terms/", "/privacy/"}
SOURCE_TAG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
HOST_NAME = re.compile(r"^[a-z0-9][a-z0-9.-]{0,60}$")
# Only bots that run JavaScript can reach the visit counter at all; this drops the common ones.
BOT_AGENT = re.compile(r"bot|crawl|spider|slurp|headless|lighthouse|monitor|uptime|curl|wget|python-requests|httpx", re.I)

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
CSP_ENFORCE = os.environ.get("CSP_ENFORCE") == "1"
CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline' https://accounts.google.com/gsi/client",
    "style-src 'self' 'unsafe-inline' https://accounts.google.com/gsi/style",
    "img-src 'self' data: blob: https://*.googleusercontent.com",
    "media-src 'self' blob:",
    "font-src 'self' data:",
    "connect-src 'self' wss: https://accounts.google.com",
    "frame-src https://accounts.google.com",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    h = response.headers
    h["X-Content-Type-Options"] = "nosniff"
    h["X-Frame-Options"] = "DENY"
    h["Referrer-Policy"] = "strict-origin-when-cross-origin"
    h["Permissions-Policy"] = "camera=(self), microphone=(self), geolocation=(self), payment=(), usb=()"
    h["Cross-Origin-Opener-Policy"] = "same-origin-allow-popups"  # Google sign-in opens a popup
    h["Content-Security-Policy-Report-Only" if not CSP_ENFORCE else "Content-Security-Policy"] = CSP
    if request.headers.get("x-forwarded-proto", request.url.scheme) == "https":
        h["Strict-Transport-Security"] = "max-age=15552000"
    return response


redis_client: Optional["redis.Redis"] = None
claim_pair_script = None

# Two people searching at the same moment can each find the other in the pool.
# This script removes both from the pool in one atomic step, and only if both
# are still there, so exactly one side gets to create the pairing.
CLAIM_PAIR_LUA = """
if redis.call('ZSCORE', KEYS[1], ARGV[1]) and redis.call('ZSCORE', KEYS[1], ARGV[2]) then
  redis.call('ZREM', KEYS[1], ARGV[1], ARGV[2])
  return 1
end
return 0
"""

# in-process map of user_id -> live websocket. Works for a single backend
# process. If you scale to multiple workers/instances later, this needs to
# move to something shared (e.g. Redis pub/sub) so a message can reach a
# user connected to a different process.
connections: dict[str, WebSocket] = {}
identities: dict[str, dict] = {}  # user_id -> {"client_id": ..., "ip_hash": ...}
last_frame_at: dict[str, float] = {}  # user_id -> monotonic time of the last accepted frame

# Per-connection message limits. Nginx limits HTTP requests, not WebSocket messages, so without
# this one connection could send chat/find/report messages in a loop. Each chat message costs a
# moderation call and each find costs a Redis search. Normal use stays far below these numbers.
MAX_MESSAGE_CHARS = 300_000   # one frame is capped at 200k chars, so anything bigger is not a real message
MAX_STRIKES = 100             # messages dropped for going over a limit before the connection is closed
REPORT_REASON_MAX_CHARS = 300


class TokenBucket:
    """Allows short bursts but a steady rate no higher than refill_per_s."""

    def __init__(self, capacity: float, refill_per_s: float):
        self.capacity = capacity
        self.refill_per_s = refill_per_s
        self.tokens = capacity
        self.updated = time.monotonic()

    def allow(self) -> bool:
        now = time.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.refill_per_s)
        self.updated = now
        if self.tokens >= 1:
            self.tokens -= 1
            return True
        return False


def new_limiters() -> dict[str, TokenBucket]:
    return {
        "all": TokenBucket(80, 20),         # every message; signaling sends a burst of ICE candidates at call start
        "find": TokenBucket(10, 1),          # starting a search; generous so rapid Skip clicks still work
        "chat": TokenBucket(8, 1.5),        # chat messages, and so moderation calls
        "report": TokenBucket(3, 1 / 20),   # reports
    }
background_tasks: set = set()         # keeps frame-check tasks alive until they finish


async def clear_stale_state():
    """This process keeps every live connection in memory, so right after a start
    nobody is actually connected. Anything Redis still holds from before a restart
    or redeploy (people 'waiting', rooms) belongs to connections that no longer
    exist, and would otherwise get matched with real users and go nowhere. Bans,
    reports and flag counts are deliberately left alone."""
    await redis_client.delete(WAITING_GEO_KEY, CAMPUS_GEO_KEY)
    for prefix in (WAITING_META_PREFIX, ROOM_PREFIX):
        async for key in redis_client.scan_iter(match=prefix + "*", count=500):
            await redis_client.delete(key)


@app.on_event("startup")
async def startup():
    global redis_client, claim_pair_script
    redis_client = redis.from_url(REDIS_URL, decode_responses=True)
    claim_pair_script = redis_client.register_script(CLAIM_PAIR_LUA)
    await clear_stale_state()
    if not OPENAI_API_KEY:
        print("WARNING: OPENAI_API_KEY is not set, so chat and video are NOT being screened.")
    if not ADMIN_TOKEN:
        print("WARNING: ADMIN_TOKEN is not set, so the admin routes are disabled.")
    if BAN_SALT == "dev-only-change-me":
        print("WARNING: BAN_SALT is the public default, set your own secret before real users arrive.")


@app.on_event("shutdown")
async def shutdown():
    if redis_client:
        await redis_client.close()


def pool_key_for(user_id: str) -> str:
    return CAMPUS_GEO_KEY if identities.get(user_id, {}).get("campus") else WAITING_GEO_KEY


async def remove_from_pool(user_id: str):
    await redis_client.zrem(WAITING_GEO_KEY, user_id)
    await redis_client.zrem(CAMPUS_GEO_KEY, user_id)
    await redis_client.delete(WAITING_META_PREFIX + user_id)


def clamp_accuracy_km(value) -> float:
    """How far off a device says its own position might be, in km (the page sends metres).
    Capped, so nobody can claim a huge error to reach people outside their radius."""
    try:
        metres = float(value)
    except (TypeError, ValueError):
        return 0.0
    if metres != metres or metres < 0:  # NaN or negative
        return 0.0
    return min(metres / 1000.0, TOLERANCE_CAP_KM)


def pair_slack_km(acc_a_km: float, acc_b_km: float) -> float:
    """Two positions can each be off, so a pair is allowed a little extra distance:
    the sum of both errors, never more than TOLERANCE_CAP_KM in total."""
    return min(TOLERANCE_CAP_KM, acc_a_km + acc_b_km)


def meta_accuracy_km(meta: dict) -> float:
    try:
        return max(0.0, min(float(meta.get("acc_km", 0)), TOLERANCE_CAP_KM))
    except (TypeError, ValueError):
        return 0.0


def clamp_radius(value) -> float:
    """Server-side radius limits. The UI enforces these too, but a client can
    send anything over the socket."""
    try:
        radius = float(value)
    except (TypeError, ValueError):
        return float(MIN_RADIUS_KM)
    if radius != radius:  # NaN
        return float(MIN_RADIUS_KM)
    return max(float(MIN_RADIUS_KM), min(float(MAX_RADIUS_KM), radius))


async def claim_pair(a: str, b: str, key: str = WAITING_GEO_KEY) -> bool:
    return bool(await claim_pair_script(keys=[key], args=[a, b]))


async def mark_recent(a: str, b: str):
    for user, other in ((a, b), (b, a)):
        await redis_client.sadd(RECENT_PREFIX + user, other)
        await redis_client.expire(RECENT_PREFIX + user, RECENT_SKIP_TTL_SECONDS)


async def find_match(user_id: str, lat: float, lon: float, radius_km: float, acc_km: float = 0.0,
                     key: str = WAITING_GEO_KEY) -> Optional[str]:
    """Find a waiting user inside radius_km whose own radius also covers us
    (mutual match, not one-sided). Both radii get the pair's location slack, because a
    laptop's position is often off by several km and two devices on one desk can read
    as further apart than the radius."""
    candidates = await redis_client.geosearch(
        key,
        longitude=lon,
        latitude=lat,
        radius=radius_km + TOLERANCE_CAP_KM,
        unit="km",
        sort="ASC",
        withdist=True,
    )
    recent = await redis_client.smembers(RECENT_PREFIX + user_id)
    for candidate_id, dist in candidates:
        if candidate_id == user_id or candidate_id in recent:
            continue
        if candidate_id not in connections:
            # left without being cleaned up: drop the stale entry instead of matching a ghost
            await remove_from_pool(candidate_id)
            continue
        meta = await redis_client.hgetall(WAITING_META_PREFIX + candidate_id)
        if not meta:
            continue
        candidate_radius = float(meta.get("radius_km", 0))
        slack = pair_slack_km(acc_km, meta_accuracy_km(meta))
        d = float(dist)
        if d <= radius_km + slack and d <= candidate_radius + slack:
            return candidate_id
    return None


SNAPSHOT_MAX_CANDIDATES = 200


async def pool_snapshot(user_id: str, lat: float, lon: float, radius_km: float, acc_km: float = 0.0,
                        key: str = WAITING_GEO_KEY) -> dict:
    """Counts only, for the 'why haven't I been matched' message: how many other people are
    searching right now, and how many of those are inside this person's radius (with the same
    location slack the matching uses). Never positions."""
    total = max(0, await redis_client.zcard(key) - 1)
    inside = await redis_client.geosearch(
        key, longitude=lon, latitude=lat, radius=radius_km + TOLERANCE_CAP_KM,
        unit="km", withdist=True,
    )
    recent = await redis_client.smembers(RECENT_PREFIX + user_id)
    nearby = 0
    for candidate_id, dist in inside[:SNAPSHOT_MAX_CANDIDATES]:
        if candidate_id == user_id or candidate_id in recent:
            continue
        meta = await redis_client.hgetall(WAITING_META_PREFIX + candidate_id)
        if not meta:
            continue
        if float(dist) <= radius_km + pair_slack_km(acc_km, meta_accuracy_km(meta)):
            nearby += 1
    return {"total": total, "nearby": nearby}


async def pair_users(a: str, b: str):
    await remove_from_pool(a)
    await remove_from_pool(b)
    await redis_client.set(ROOM_PREFIX + a, b, ex=3600)
    await redis_client.set(ROOM_PREFIX + b, a, ex=3600)


async def unpair(user_id: str) -> Optional[str]:
    peer = await redis_client.get(ROOM_PREFIX + user_id)
    await redis_client.delete(ROOM_PREFIX + user_id)
    if peer:
        await redis_client.delete(ROOM_PREFIX + peer)
        end_call(user_id, peer)
    return peer


def log_pilot(user_id: str, kind: str, secs: Optional[float] = None, n: Optional[int] = None) -> None:
    """Pilot metrics: only for campus-verified people, never for the admin's own test browsers.
    Runs in the background so a slow disk can never hold up a search or a call."""
    ident = identities.get(user_id)
    if not ident or not ident.get("campus") or ident.get("ignore") or not ident.get("account_id"):
        return
    task = asyncio.create_task(pilot.record(ident["account_id"], kind, secs, n))
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


def start_call(a: str, b: str) -> None:
    now = time.time()
    for user in (a, b):
        if user in identities:
            identities[user]["matched_at"] = now
            identities[user]["chats"] = 0
        log_pilot(user, "match")


def end_call(a: str, b: str) -> None:
    """Called from unpair, the one place every call ends, so each call is counted once per side."""
    now = time.time()
    for user in (a, b):
        ident = identities.get(user)
        started = ident.pop("matched_at", None) if ident else None
        if started:
            log_pilot(user, "call_end", secs=round(now - started, 1), n=ident.pop("chats", 0))


async def send_to(user_id: str, payload: dict):
    ws = connections.get(user_id)
    if ws:
        try:
            await ws.send_text(json.dumps(payload))
        except Exception:
            pass


def hash_ip(ip: str) -> str:
    return hashlib.sha256((BAN_SALT + ip).encode()).hexdigest()


def client_ip(conn) -> str:
    """The visitor's address. Cloudflare puts it in CF-Connecting-IP. X-Forwarded-For is NOT used,
    because anyone can type that header themselves. This is only trustworthy while the server's
    firewall accepts web traffic from Cloudflare alone (see Operating.md)."""
    cf = (conn.headers.get("cf-connecting-ip") or "").strip()
    if cf:
        return cf[:64]
    return conn.client.host if conn.client else "unknown"


# --- WebSocket guards: only our own pages may connect, and one address can only hold a few sockets.
ALLOWED_ORIGINS = {
    o.strip().lower().rstrip("/")
    for o in os.environ.get("ALLOWED_ORIGINS", "https://nearhi.in,https://www.nearhi.in").split(",")
    if o.strip()
}
try:
    MAX_WS_PER_IP = int(os.environ.get("MAX_WS_PER_IP", "40"))
except ValueError:
    MAX_WS_PER_IP = 40
_ws_per_ip: dict[str, int] = {}


def origin_ok(conn) -> bool:
    """Browsers always send Origin on a WebSocket. A page on another site cannot fake it, so a
    mismatch means some other website is trying to use our server through a visitor's browser."""
    origin = (conn.headers.get("origin") or "").strip().lower().rstrip("/")
    if not origin:
        return True  # not a browser (a script or tool): the Origin check is only about other websites
    if origin in ALLOWED_ORIGINS:
        return True
    host = (conn.headers.get("host") or "").strip().lower()
    return bool(host) and origin in (f"https://{host}", f"http://{host}") and host.split(":")[0] in ("localhost", "127.0.0.1")


async def guarded_socket(websocket: WebSocket, handler) -> None:
    """Runs a socket handler after the Origin check and the per-address cap."""
    if not origin_ok(websocket):
        await websocket.close(code=1008)
        return
    ip = client_ip(websocket)
    if _ws_per_ip.get(ip, 0) >= MAX_WS_PER_IP:
        await websocket.close(code=1013)  # try again later
        return
    _ws_per_ip[ip] = _ws_per_ip.get(ip, 0) + 1
    try:
        await handler(websocket)
    finally:
        left = _ws_per_ip.get(ip, 1) - 1
        if left <= 0:
            _ws_per_ip.pop(ip, None)
        else:
            _ws_per_ip[ip] = left


def stats_day(ts: Optional[float] = None) -> str:
    """The calendar day a count belongs to, in the configured time zone (India by default)."""
    moment = (time.time() if ts is None else ts) + STATS_UTC_OFFSET_MINUTES * 60
    return time.strftime("%Y-%m-%d", time.gmtime(moment))


async def bump(field: str, amount: int = 1):
    """Add to today's count of something. Statistics must never be the reason a call or page fails."""
    try:
        key = f"{STATS_PREFIX}{stats_day()}"
        await redis_client.hincrby(key, field, amount)
        await redis_client.expire(key, STATS_KEEP_DAYS * 86400)
    except Exception:
        pass


async def count_unique(name: str, value: str, day: Optional[str] = None):
    """Count distinct values (people) without keeping any of them: Redis HyperLogLog stores
    a small summary, from which the values cannot be read back."""
    if not value:
        return
    try:
        day = day or stats_day()
        key = f"{STATS_PREFIX}{day}:{name}"
        await redis_client.pfadd(key, f"{BAN_SALT}:{day}:{value}")
        await redis_client.expire(key, STATS_KEEP_DAYS * 86400)
    except Exception:
        pass


async def count_source(kind: str, name: str, visitor: str):
    """Count a distinct visitor arriving from a tagged link ('ref') or another website ('host')."""
    try:
        day = stats_day()
        names_key = f"{STATS_PREFIX}{day}:src:{kind}"
        if not await redis_client.sismember(names_key, name) and await redis_client.scard(names_key) >= MAX_SOURCES_PER_DAY:
            return
        await redis_client.sadd(names_key, name)
        await redis_client.expire(names_key, STATS_KEEP_DAYS * 86400)
        await count_unique(f"src:{kind}:{name}", visitor, day)
    except Exception:
        pass


async def record_peak(online: int):
    try:
        key = f"{STATS_PREFIX}{stats_day()}"
        current = await redis_client.hget(key, "peak_online")
        if current is None or online > int(current):
            await redis_client.hset(key, "peak_online", online)
            await redis_client.expire(key, STATS_KEEP_DAYS * 86400)
    except Exception:
        pass


def is_ignored(user_id: str) -> bool:
    """True for someone who asked, from the admin page, not to be counted (that is you, testing)."""
    return bool(identities.get(user_id, {}).get("ignore"))


async def count_match(a: str, b: str):
    if is_ignored(a) and is_ignored(b):
        return
    await bump("matches")


async def is_banned(client_id: str, ip_hash: str) -> bool:
    if client_id and await redis_client.sismember(BANNED_CLIENTS_KEY, client_id):
        return True
    if ip_hash and await redis_client.sismember(BANNED_IPS_KEY, ip_hash):
        return True
    return False


async def check_message(text: str) -> bool:
    """True if the text is safe to relay. Fails open (allows the message) if
    no API key is set or the moderation call itself fails, since a broken
    moderation call should never be the reason chat stops working."""
    if not OPENAI_API_KEY or not text:
        return True
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.post(
                MODERATION_URL,
                headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
                json={"input": text},
            )
            resp.raise_for_status()
            result = resp.json()["results"][0]
            return not result["flagged"]
    except Exception:
        return True


async def check_image(data_url: str) -> bool:
    """True if one video frame is safe. Same fail-open rule as text. The image is
    only ever held in memory for this call, never written anywhere. This is a
    general content check, it is NOT a detector for child sexual abuse material."""
    if not OPENAI_API_KEY:
        return True
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            resp = await client.post(
                MODERATION_URL,
                headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
                json={
                    "model": "omni-moderation-latest",
                    "input": [{"type": "image_url", "image_url": {"url": data_url}}],
                },
            )
            resp.raise_for_status()
            return not resp.json()["results"][0]["flagged"]
    except Exception:
        return True


async def record_flag(client_id: str):
    if client_id:
        await redis_client.incr(FLAGGED_COUNT_PREFIX + client_id)


async def record_report(reported: dict, reporter: dict, reason: str, source: str = "user"):
    record = {
        "reported_client_id": reported.get("client_id"),
        "reported_ip_hash": reported.get("ip_hash"),
        "reporter_client_id": reporter.get("client_id"),
        "reason": str(reason or "")[:280],
        "source": source,  # "user" for the Report button, "video-screen" for an automatic flag
        "ts": time.time(),
    }
    await redis_client.rpush(REPORTS_KEY, json.dumps(record))
    await redis_client.ltrim(REPORTS_KEY, -MAX_PENDING_REPORTS, -1)


async def screen_frame(user_id: str, peer_id: str, data_url: str):
    """Check one frame of the other person's video. Runs as its own task so a slow
    moderation call never stalls chat or signaling for this user."""
    if await check_image(data_url):
        return
    # They may have skipped or been re-matched while the check ran: only act if
    # this user is still paired with the same person.
    if await redis_client.get(ROOM_PREFIX + user_id) != peer_id:
        return
    reported = identities.get(peer_id, {})
    await bump("flagged_video")
    await record_flag(reported.get("client_id", ""))
    await record_report(
        reported=reported,
        reporter=identities.get(user_id, {}),
        reason="auto: video frame flagged by screening",
        source="video-screen",
    )
    await unpair(user_id)
    await mark_recent(user_id, peer_id)
    await send_to(user_id, {"type": "video_blocked"})
    await send_to(peer_id, {"type": "peer_left"})


@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket):
    await guarded_socket(websocket, ws_session)


async def ws_session(websocket: WebSocket):
    await websocket.accept()
    user_id = str(uuid.uuid4())
    connections[user_id] = websocket
    await record_peak(len(connections))
    await websocket.send_text(json.dumps({
        "type": "hello",
        "user_id": user_id,
        "video_screening": bool(OPENAI_API_KEY),
        "frame_interval_ms": FRAME_INTERVAL_MS,
        "supports_ping": True,   # lets the page check the connection is really alive
    }))

    limiters = new_limiters()
    strikes = 0

    try:
        while True:
            raw = await websocket.receive_text()
            if len(raw) > MAX_MESSAGE_CHARS:
                await websocket.close(code=1009)  # message too big
                return
            try:
                msg = json.loads(raw)
            except ValueError:
                continue  # not JSON, ignore it instead of dropping the connection
            if not isinstance(msg, dict):
                continue
            mtype = msg.get("type")

            # Drop messages that arrive faster than any real page sends them. A client that
            # keeps doing it gets disconnected.
            if not limiters["all"].allow() or (mtype in limiters and not limiters[mtype].allow()):
                strikes += 1
                if strikes >= MAX_STRIKES:
                    await websocket.close(code=1008)  # policy violation
                    return
                continue

            if mtype == "find":
                # identity is attached to the 'find' message (the first real action a
                # client takes), rather than at connect time, so the client has had a
                # chance to load or generate its stored client_id first.
                client_id = str(msg.get("client_id") or "")[:128]
                ip_hash = hash_ip(client_ip(websocket))

                # Campus space: the signed-in account must have a verified email on a campus domain.
                # Checked here, on the server, from the session cookie. Nothing the page sends counts.
                campus_account = None
                if msg.get("space") == "campus":
                    campus_account = await accounts.current_account(websocket)
                    if not campus_account:
                        await send_to(user_id, {"type": "campus_required", "reason": "signin"})
                        continue
                    if not campus_account.get("campus"):
                        await send_to(user_id, {"type": "campus_required", "reason": "domain"})
                        continue
                    client_id = "acct:" + campus_account["id"]   # bans and reports follow the account, not the browser
                await remove_from_pool(user_id)   # in case this connection was waiting in the other pool
                identities[user_id] = {"client_id": client_id, "ip_hash": ip_hash, "ignore": bool(msg.get("ignore"))}
                if campus_account:
                    identities[user_id].update(campus=True, account_id=campus_account["id"])
                pool = pool_key_for(user_id)

                if await is_banned(client_id, ip_hash):
                    await websocket.send_text(json.dumps({"type": "banned"}))
                    await websocket.close()
                    return

                try:
                    lat = float(msg["lat"])
                    lon = float(msg["lon"])
                except (KeyError, TypeError, ValueError):
                    continue
                if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
                    continue  # Redis rejects out-of-range coordinates, so don't pass them on
                radius_km = clamp_radius(msg.get("radius_km"))
                acc_km = clamp_accuracy_km(msg.get("accuracy_m"))

                if not is_ignored(user_id):
                    await bump("searches")
                    await count_unique("searchers", client_id)
                log_pilot(user_id, "search")

                await redis_client.geoadd(pool, (lon, lat, user_id))
                await redis_client.hset(
                    WAITING_META_PREFIX + user_id,
                    mapping={"radius_km": radius_km, "acc_km": acc_km, "joined_at": time.time()},
                )

                for _ in range(20):
                    peer_id = await find_match(user_id, lat, lon, radius_km, acc_km, pool)
                    if not peer_id:
                        break  # nobody suitable right now, stay in the pool
                    if await claim_pair(user_id, peer_id, pool):
                        await pair_users(user_id, peer_id)
                        await count_match(user_id, peer_id)
                        start_call(user_id, peer_id)
                        initiator = user_id < peer_id  # deterministic, both sides agree
                        await send_to(user_id, {"type": "matched", "peer_id": peer_id, "initiator": initiator})
                        await send_to(peer_id, {"type": "matched", "peer_id": user_id, "initiator": not initiator})
                        break
                    if await redis_client.zscore(pool, user_id) is None:
                        break  # someone else already paired us, they send the notifications
                    # otherwise that candidate was taken by someone else, look again

                if await redis_client.zscore(pool, user_id) is not None:
                    # still waiting: say how many others are searching, so the page can explain
                    await send_to(user_id, {"type": "searching", **await pool_snapshot(user_id, lat, lon, radius_km, acc_km, pool)})

            elif mtype == "signal":
                peer_id = await redis_client.get(ROOM_PREFIX + user_id)
                if peer_id:
                    await send_to(peer_id, {"type": "signal", "data": msg.get("data")})

            elif mtype == "chat":
                peer_id = await redis_client.get(ROOM_PREFIX + user_id)
                if not peer_id:
                    continue
                text = msg.get("data")
                if not isinstance(text, str) or not text.strip():
                    continue
                text = text[:2000]
                if await check_message(text):
                    await send_to(peer_id, {"type": "chat", "data": text})
                    if user_id in identities:
                        identities[user_id]["chats"] = identities[user_id].get("chats", 0) + 1
                    if not is_ignored(user_id):
                        await bump("chats")
                else:
                    await record_flag(identities.get(user_id, {}).get("client_id", ""))
                    await send_to(user_id, {"type": "chat_blocked"})
                    if not is_ignored(user_id):
                        await bump("flagged_chat")

            elif mtype == "link":
                # The page says whether the video link came up or not, which is how you can see
                # whether people are actually getting video, not just getting matched.
                if not is_ignored(user_id):
                    await bump("link_up" if msg.get("ok") else "link_failed")
                log_pilot(user_id, "link_up" if msg.get("ok") else "link_failed")

            elif mtype == "where":
                # the page asks again every so often while someone waits, so the message stays current
                meta = await redis_client.hgetall(WAITING_META_PREFIX + user_id)
                where_pool = pool_key_for(user_id)
                pos = await redis_client.geopos(where_pool, user_id)
                if meta and pos and pos[0]:
                    lon, lat = pos[0]
                    snapshot = await pool_snapshot(
                        user_id, lat, lon, float(meta.get("radius_km", MIN_RADIUS_KM)), meta_accuracy_km(meta), where_pool
                    )
                    await send_to(user_id, {"type": "searching", **snapshot})

            elif mtype == "ping":
                # A phone can show a connection as open long after the network killed it.
                # The page pings, and if nothing comes back it starts over.
                await websocket.send_text(json.dumps({"type": "pong"}))

            elif mtype == "frame":
                if not OPENAI_API_KEY:
                    continue
                now = time.monotonic()
                data_url = msg.get("data")
                last = last_frame_at.get(user_id)
                if (
                    (last is not None and now - last < FRAME_MIN_INTERVAL_S)
                    or not isinstance(data_url, str)
                    or len(data_url) > FRAME_MAX_CHARS
                    or not data_url.startswith("data:image/jpeg;base64,")
                ):
                    continue
                peer_id = await redis_client.get(ROOM_PREFIX + user_id)
                if not peer_id:
                    continue
                last_frame_at[user_id] = now
                task = asyncio.create_task(screen_frame(user_id, peer_id, data_url))
                background_tasks.add(task)
                task.add_done_callback(background_tasks.discard)

            elif mtype == "report":
                peer_id = await redis_client.get(ROOM_PREFIX + user_id)
                if peer_id:
                    log_pilot(user_id, "report")
                    await bump("reports")
                    await record_report(
                        reported=identities.get(peer_id, {}),
                        reporter=identities.get(user_id, {}),
                        reason=str(msg.get("reason") or "")[:REPORT_REASON_MAX_CHARS],
                    )

            elif mtype == "skip":
                await remove_from_pool(user_id)
                peer_id = await unpair(user_id)
                if peer_id:
                    await mark_recent(user_id, peer_id)
                    await send_to(peer_id, {"type": "peer_left"})

    except WebSocketDisconnect:
        pass
    finally:
        peer_id = await unpair(user_id)
        if peer_id:
            await send_to(peer_id, {"type": "peer_left"})
        await remove_from_pool(user_id)
        connections.pop(user_id, None)
        identities.pop(user_id, None)
        last_frame_at.pop(user_id, None)


STUN_ONLY = [{"urls": "stun:stun.l.google.com:19302"}]
_cf_cache = {"until": 0.0, "servers": None}
_turn_last_warning = 0.0


def turn_configured() -> bool:
    cloudflare = bool((CF_TURN_KEY_ID or "").strip() and (CF_TURN_API_TOKEN or "").strip())
    metered = bool((TURN_API_KEY or "").strip() and turn_host(TURN_DOMAIN))
    static = bool((TURN_USERNAME or "").strip() and (TURN_PASSWORD or "").strip())
    return cloudflare or metered or static


def static_ice_servers():
    """ICE list built from a Metered username and password, no API call needed."""
    host = re.sub(r"^https?://", "", (TURN_RELAY_HOST or "").strip(), flags=re.I).split("/")[0] or "global.relay.metered.ca"
    user, password = TURN_USERNAME.strip(), TURN_PASSWORD.strip()
    urls = [
        f"turn:{host}:80",
        f"turn:{host}:80?transport=tcp",
        f"turn:{host}:443",
        f"turns:{host}:443?transport=tcp",
    ]
    return [
        {"urls": "stun:stun.relay.metered.ca:80"},
        {"urls": urls, "username": user, "credential": password},
    ]


def warn_turn_failed(provider: str, error: Exception):
    """Say in the server log when the relay provider could not be reached, at most once a minute,
    and never with the keys or the URL. Silent fallback to STUN is what makes this hard to spot."""
    global _turn_last_warning
    now = time.monotonic()
    if now - _turn_last_warning > 60:
        _turn_last_warning = now
        print(f"WARNING: could not get relay (TURN) servers from {provider} ({type(error).__name__}), "
              "falling back to STUN only. Calls between some networks will not get video.")


async def cloudflare_ice_servers():
    now = time.monotonic()
    if _cf_cache["servers"] and now < _cf_cache["until"]:
        return _cf_cache["servers"]
    async with httpx.AsyncClient(timeout=5) as client:
        resp = await client.post(
            f"{CF_TURN_BASE}/v1/turn/keys/{CF_TURN_KEY_ID.strip()}/credentials/generate-ice-servers",
            headers={"Authorization": f"Bearer {CF_TURN_API_TOKEN.strip()}"},
            json={"ttl": CF_CREDENTIAL_TTL_S},
        )
        resp.raise_for_status()
        servers = resp.json()["iceServers"]
    # port 53 URLs time out in browsers, so drop them
    for entry in servers:
        if isinstance(entry.get("urls"), list):
            entry["urls"] = [u for u in entry["urls"] if ":53" not in u.split("?")[0]]
    _cf_cache.update(until=now + CF_CACHE_FOR_S, servers=servers)
    return servers


_ice_hits: dict[str, TokenBucket] = {}


@app.get("/ice-servers")
async def ice_servers(request: Request):
    # a page loads this once per call, so a generous limit per address still stops hammering
    if len(_ice_hits) > 20000:
        _ice_hits.clear()
    bucket = _ice_hits.setdefault(client_ip(request), TokenBucket(60, 1))
    if not bucket.allow():
        raise HTTPException(status_code=429, detail="slow down")
    if (CF_TURN_KEY_ID or "").strip() and (CF_TURN_API_TOKEN or "").strip():
        try:
            return await cloudflare_ice_servers()
        except Exception as e:
            warn_turn_failed("Cloudflare", e)
            return STUN_ONLY
    if (TURN_USERNAME or "").strip() and (TURN_PASSWORD or "").strip():
        return static_ice_servers()
    host = turn_host(TURN_DOMAIN)
    api_key = (TURN_API_KEY or "").strip()
    if not api_key or not host:
        return STUN_ONLY
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(
                f"https://{host}/api/v1/turn/credentials",
                params={"apiKey": api_key},
            )
            resp.raise_for_status()
            return resp.json()
    except Exception as e:
        # if the TURN provider is unreachable, fail back to STUN-only
        # rather than breaking the whole app
        warn_turn_failed("Metered", e)
        return STUN_ONLY


def require_admin(authorization: str = Header(default="")):
    """The admin token travels in an Authorization header, not the URL, so it never
    lands in server logs or browser history. 404 rather than 401 so these routes
    don't advertise that they exist."""
    supplied = authorization[7:] if authorization.lower().startswith("bearer ") else ""
    if not ADMIN_TOKEN or not secrets.compare_digest(supplied.encode(), ADMIN_TOKEN.encode()):
        raise HTTPException(status_code=404)


class Target(BaseModel):
    client_id: str = ""
    ip_hash: str = ""


async def kick_matching(client_id: str, ip_hash: str):
    """Disconnect anyone connected right now who matches a fresh ban, so it takes
    effect immediately instead of at their next search."""
    for uid, ident in list(identities.items()):
        if (client_id and ident.get("client_id") == client_id) or (ip_hash and ident.get("ip_hash") == ip_hash):
            await send_to(uid, {"type": "banned"})
            ws = connections.get(uid)
            if ws:
                try:
                    await ws.close()
                except Exception:
                    pass


@app.post("/hit", status_code=204)
async def hit(request: Request):
    """Counts one page visit. No cookies, and nothing personal is kept: the visitor is counted
    through a HyperLogLog (a count with no way to read the values back), mixed with a secret that
    changes daily. Everything about it is best effort and silent, it must never break a page."""
    try:
        body = await request.body()
        data = json.loads(body) if 0 < len(body) <= 2000 else {}
        if not isinstance(data, dict) or data.get("path") not in VISIT_PATHS:
            return Response(status_code=204)
        agent = request.headers.get("user-agent", "")[:300]
        if BOT_AGENT.search(agent):
            await bump("bot_hits")
            return Response(status_code=204)
        # the random browser id when the page sent one, otherwise IP and browser type as a fallback
        visitor = str(data.get("id") or "")[:128] or f"{client_ip(request)}|{agent}"
        await count_unique("visitors", visitor)
        await bump("views")
        await bump(f"views:{data['path']}")
        tag = str(data.get("ref") or "").strip().lower()
        if SOURCE_TAG.match(tag):
            await count_source("ref", tag, visitor)
        host = (urlparse(str(data.get("from") or "")).hostname or "").lower()
        own = (request.headers.get("host") or "").split(":")[0].lower()
        if host and host != own and HOST_NAME.match(host):
            await count_source("host", host, visitor)
    except Exception:
        pass
    return Response(status_code=204)


@app.get("/status")
async def status(request: Request):
    """Lets you confirm the safety settings took effect. Only answers calls made on the server itself:
    anything that came through Cloudflare carries CF-Connecting-IP and gets a 404."""
    if request.headers.get("cf-connecting-ip"):
        raise HTTPException(status_code=404)
    return {
        "text_screening": bool(OPENAI_API_KEY),
        "video_screening": bool(OPENAI_API_KEY),
        "ban_salt_set": BAN_SALT != "dev-only-change-me",
        "relay_configured": turn_configured(),
    }


@app.get("/admin/reports", dependencies=[Depends(require_admin)])
async def admin_reports():
    raw = await redis_client.lrange(REPORTS_KEY, 0, -1)
    reports = [json.loads(r) for r in raw]
    counts = {}
    for r in reports:
        cid = r.get("reported_client_id")
        if cid:
            counts[cid] = counts.get(cid, 0) + 1
    flags = {}
    async for key in redis_client.scan_iter(match=FLAGGED_COUNT_PREFIX + "*", count=200):
        value = await redis_client.get(key)
        if value and len(flags) < 500:
            flags[key[len(FLAGGED_COUNT_PREFIX):]] = int(value)
    return {
        "reports": list(reversed(reports)),
        "report_counts_by_client_id": counts,
        "flag_counts_by_client_id": flags,
    }


@app.get("/admin/stats", dependencies=[Depends(require_admin)])
async def admin_stats():
    """Live counts, for working out why two people are not meeting: how many are connected,
    how many are waiting in the search pool, and how many calls are in progress."""
    in_rooms = 0
    async for _ in redis_client.scan_iter(match=ROOM_PREFIX + "*", count=500):
        in_rooms += 1
    return {
        "connected": len(connections),
        "searching": await redis_client.zcard(WAITING_GEO_KEY),
        "in_calls": in_rooms // 2,   # each call has one room key per person
    }


@app.get("/admin/reach", dependencies=[Depends(require_admin)])
async def admin_reach(days: int = 14):
    """Daily counts for the last few days, plus where visitors came from. Visitors are people
    counted once per day; a person who comes back on another day counts again."""
    days = max(1, min(days, 90))
    rows = []
    sources = {"ref": {}, "host": {}}
    for back in range(days):
        day = stats_day(time.time() - back * 86400)
        h = await redis_client.hgetall(f"{STATS_PREFIX}{day}")
        number = lambda field: int(h.get(field, 0))
        rows.append({
            "day": day,
            "visitors": await redis_client.pfcount(f"{STATS_PREFIX}{day}:visitors"),
            "views": number("views"),
            "landing_views": number("views:/"),
            "app_views": number("views:/talk/"),
            "searchers": await redis_client.pfcount(f"{STATS_PREFIX}{day}:searchers"),
            "searches": number("searches"),
            "matches": number("matches"),
            "link_up": number("link_up"),
            "link_failed": number("link_failed"),
            "chats": number("chats"),
            "flagged_chat": number("flagged_chat"),
            "flagged_video": number("flagged_video"),
            "reports": number("reports"),
            "peak_online": number("peak_online"),
            "bot_hits": number("bot_hits"),
        })
        for kind in ("ref", "host"):
            for name in await redis_client.smembers(f"{STATS_PREFIX}{day}:src:{kind}"):
                count = await redis_client.pfcount(f"{STATS_PREFIX}{day}:src:{kind}:{name}")
                sources[kind][name] = sources[kind].get(name, 0) + count
    top = lambda d: sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))[:25]
    return {
        "utc_offset_minutes": STATS_UTC_OFFSET_MINUTES,
        "days": rows,
        "sources": {"ref": top(sources["ref"]), "host": top(sources["host"])},
    }


@app.get("/admin/pilot", dependencies=[Depends(require_admin)])
async def admin_pilot():
    """Campus pilot numbers: weekly actives, connect rate, call length, week-one return."""
    return await pilot.summary()


@app.get("/admin/bans", dependencies=[Depends(require_admin)])
async def admin_bans():
    return {
        "client_ids": sorted(await redis_client.smembers(BANNED_CLIENTS_KEY)),
        "ip_hashes": sorted(await redis_client.smembers(BANNED_IPS_KEY)),
    }


@app.post("/admin/ban", dependencies=[Depends(require_admin)])
async def admin_ban(target: Target):
    if not target.client_id and not target.ip_hash:
        raise HTTPException(status_code=400, detail="provide client_id and/or ip_hash")
    if target.client_id:
        await redis_client.sadd(BANNED_CLIENTS_KEY, target.client_id)
    if target.ip_hash:
        await redis_client.sadd(BANNED_IPS_KEY, target.ip_hash)
    await kick_matching(target.client_id, target.ip_hash)
    return {"banned": {"client_id": target.client_id or None, "ip_hash": target.ip_hash or None}}


@app.post("/admin/unban", dependencies=[Depends(require_admin)])
async def admin_unban(target: Target):
    if not target.client_id and not target.ip_hash:
        raise HTTPException(status_code=400, detail="provide client_id and/or ip_hash")
    if target.client_id:
        await redis_client.srem(BANNED_CLIENTS_KEY, target.client_id)
    if target.ip_hash:
        await redis_client.srem(BANNED_IPS_KEY, target.ip_hash)
    return {"unbanned": {"client_id": target.client_id or None, "ip_hash": target.ip_hash or None}}


@app.post("/admin/dismiss", dependencies=[Depends(require_admin)])
async def admin_dismiss(target: Target):
    """Clear every pending report and the flag count for one browser, once you've
    reviewed them. Not atomic: a report filed during the same instant could be lost,
    which is acceptable at this scale."""
    if not target.client_id:
        raise HTTPException(status_code=400, detail="provide client_id")
    raw = await redis_client.lrange(REPORTS_KEY, 0, -1)
    keep = [r for r in raw if json.loads(r).get("reported_client_id") != target.client_id]
    await redis_client.delete(REPORTS_KEY)
    if keep:
        await redis_client.rpush(REPORTS_KEY, *keep)
    await redis_client.delete(FLAGGED_COUNT_PREFIX + target.client_id)
    return {"dismissed": target.client_id, "removed": len(raw) - len(keep)}


@app.get("/talk")
async def talk_redirect():
    # relative redirect, so it keeps whatever scheme and host the visitor used
    return RedirectResponse("/talk/")


# Accounts and rooms live in their own files. Random 1-on-1 chat above does not use them.
import rooms  # noqa: E402

rooms.install(app, sys.modules[__name__])
pilot.install(app)

app.mount("/", StaticFiles(directory="static", html=True), name="static")