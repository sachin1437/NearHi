"""Campus space and pilot metrics. Needs the `redis-server` binary on PATH; starts its own on port 6391.

Run from the repo root:  python -m pytest tests -q
"""

import hashlib
import os
import secrets
import subprocess
import sys
import tempfile
import time

import pytest

REDIS_PORT = 6391
os.environ.update(
    REDIS_URL=f"redis://127.0.0.1:{REDIS_PORT}",
    DB_PATH=os.path.join(tempfile.mkdtemp(), "t.db"),
    DEV_LOGIN="1",
    CAMPUS_DOMAINS="dev.local, Uni.EDU",
    CAMPUS_NAME="Test Uni",
    ADMIN_TOKEN="adm",
    BAN_SALT="test-salt",
)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import accounts  # noqa: E402
import pilot  # noqa: E402


@pytest.fixture(scope="module")
def redis_server():
    proc = subprocess.Popen(["redis-server", "--port", str(REDIS_PORT), "--save", "", "--appendonly", "no"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    import redis as redis_sync
    r = redis_sync.Redis(port=REDIS_PORT)
    for _ in range(50):
        try:
            r.ping()
            break
        except Exception:
            time.sleep(0.1)
    yield
    proc.terminate()


@pytest.fixture(scope="module")
def client(redis_server):
    from fastapi.testclient import TestClient
    import main
    with TestClient(main.app) as c:
        yield c


def login(client, name):
    client.cookies.clear()
    r = client.post("/auth/dev", json={"name": name}, headers={"X-NH": "1"})
    assert r.status_code == 200, r.text
    assert r.json()["account"]["campus"] is True
    token = [v for k, v in r.cookies.items() if k == accounts.COOKIE_NAME][0]
    client.cookies.clear()
    return f"{accounts.COOKIE_NAME}={token}"


def outsider_cookie(email="someone@gmail.com"):
    """An account with a real session but a non-campus email, written straight into the database."""
    token = secrets.token_urlsafe(16)
    acct = secrets.token_hex(8)
    accounts._run("INSERT INTO accounts (id, google_sub, email, created_at) VALUES (?, ?, ?, ?)",
                  (acct, "sub-" + acct, email, time.time()))
    accounts._run("INSERT INTO sessions (token_hash, account_id, expires_at) VALUES (?, ?, ?)",
                  (hashlib.sha256(token.encode()).hexdigest(), acct, time.time() + 3600))
    return f"{accounts.COOKIE_NAME}={token}"


def open_ws(client, cookie=None):
    ws = client.websocket_connect("/ws", headers={"cookie": cookie} if cookie else {})
    sock = ws.__enter__()
    assert sock.receive_json()["type"] == "hello"
    return ws, sock


def find(sock, space=None, lat=28.6, lon=77.2, **extra):
    msg = {"type": "find", "client_id": "c-" + secrets.token_hex(4), "lat": lat, "lon": lon,
           "radius_km": 10, "accuracy_m": 10, **extra}
    if space:
        msg["space"] = space
    sock.send_json(msg)


def drain_until(sock, wanted, limit=6):
    seen = []
    for _ in range(limit):
        m = sock.receive_json()
        seen.append(m["type"])
        if m["type"] == wanted:
            return m
    raise AssertionError(f"never saw {wanted}, saw {seen}")


def events(kind=None):
    rows = accounts._run("SELECT ts, pid, kind, secs, n FROM pilot_events ORDER BY id", (), "all") or []
    return [tuple(r) for r in rows if kind is None or r["kind"] == kind]


def wait_for(cond, seconds=3):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


# --- domain matching -------------------------------------------------------------------------

@pytest.mark.parametrize("email,ok", [
    ("a@uni.edu", True), ("A@UNI.EDU", True), ("a@cs.uni.edu", True), ("a@dev.local", True),
    ("a@notuni.edu", False), ("a@uni.edu.evil.com", False), ("a@evil-uni.edu", False),
    ("a@b@uni.edu", False), ("uni.edu", False), ("", False), ("a@gmail.com", False),
])
def test_domain_check(email, ok):
    assert accounts.is_campus_email(email) is ok


def test_domains_empty_means_off(monkeypatch):
    monkeypatch.setattr(accounts, "CAMPUS_DOMAINS", [])
    assert accounts.is_campus_email("a@uni.edu") is False


def test_config_exposes_campus_name(client):
    assert client.get("/auth/config").json()["campus"] == {"name": "Test Uni"}


# --- the server decides, not the page ---------------------------------------------------------

def test_anonymous_cannot_use_campus(client):
    ws, sock = open_ws(client)
    try:
        find(sock, "campus")
        assert sock.receive_json() == {"type": "campus_required", "reason": "signin"}
    finally:
        ws.__exit__(None, None, None)


def test_non_campus_account_is_refused(client):
    before = len(events())
    ws, sock = open_ws(client, outsider_cookie())
    try:
        find(sock, "campus")
        assert sock.receive_json() == {"type": "campus_required", "reason": "domain"}
    finally:
        ws.__exit__(None, None, None)
    time.sleep(0.3)
    assert len(events()) == before   # refused people leave no trace in the metrics


def test_campus_and_open_pools_never_mix(client):
    cookie = login(client, "mixa")
    wa, a = open_ws(client, cookie)
    wo, o = open_ws(client)            # anonymous, open space, same place
    try:
        find(a, "campus")
        assert drain_until(a, "searching")["type"] == "searching"
        find(o)
        assert drain_until(o, "searching")["type"] == "searching"   # waits, does not get matched with the campus user
    finally:
        wa.__exit__(None, None, None)
        wo.__exit__(None, None, None)


def test_open_space_still_matches(client):
    before = len(events())
    w1, a = open_ws(client)
    w2, b = open_ws(client)
    try:
        find(a, lat=10, lon=10)
        drain_until(a, "searching")
        find(b, lat=10, lon=10)
        assert drain_until(b, "matched")["type"] == "matched"
        assert drain_until(a, "matched")["type"] == "matched"
    finally:
        w1.__exit__(None, None, None)
        w2.__exit__(None, None, None)
    time.sleep(0.3)
    assert len(events()) == before   # open-space matches are not part of the pilot numbers


# --- a full campus session, and the numbers it leaves behind ----------------------------------

def test_campus_call_is_logged(client):
    before = len(events())
    ca, cb = login(client, "alice"), login(client, "bob")
    wa, a = open_ws(client, ca)
    wb, b = open_ws(client, cb)
    try:
        find(a, "campus", lat=30, lon=75)
        drain_until(a, "searching")
        find(b, "campus", lat=30, lon=75)
        assert drain_until(b, "matched")["type"] == "matched"
        assert drain_until(a, "matched")["type"] == "matched"
        a.send_json({"type": "link", "ok": True})
        a.send_json({"type": "chat", "data": "hello there"})
        assert drain_until(b, "chat")["data"] == "hello there"
        time.sleep(0.2)
        a.send_json({"type": "skip"})
        assert drain_until(b, "peer_left")["type"] == "peer_left"
    finally:
        wa.__exit__(None, None, None)
        wb.__exit__(None, None, None)
    assert wait_for(lambda: len(events("call_end")) >= 2)
    new = events()[before:]
    kinds = sorted(e[2] for e in new)
    assert kinds.count("search") == 2 and kinds.count("match") == 2
    assert kinds.count("call_end") == 2 and kinds.count("link_up") == 1
    ends = [e for e in new if e[2] == "call_end"]
    assert all(e[3] is not None and e[3] >= 0.2 for e in ends)
    assert sorted(e[4] for e in ends) == [0, 1]          # one side sent a chat message
    # the log holds no email, no text, only opaque ids
    assert all(len(e[1]) == 20 and "@" not in e[1] for e in new)


def test_ignored_browsers_are_not_logged(client):
    before = len(events())
    wa, a = open_ws(client, login(client, "tester1"))
    try:
        find(a, "campus", lat=1, lon=1, ignore=True)
        drain_until(a, "searching")
    finally:
        wa.__exit__(None, None, None)
    time.sleep(0.3)
    assert len(events()) == before


def test_open_space_is_never_logged(client):
    before = len(events())
    w1, a = open_ws(client, login(client, "carol"))   # signed in, but searching in the open space
    try:
        find(a, lat=5, lon=5)
        drain_until(a, "searching")
    finally:
        w1.__exit__(None, None, None)
    time.sleep(0.3)
    assert len(events()) == before


def test_admin_pilot_endpoint(client):
    assert client.get("/admin/pilot").status_code in (401, 403, 404)
    r = client.get("/admin/pilot", headers={"Authorization": "Bearer adm"})
    assert r.status_code == 200
    body = r.json()
    assert body["people_ever"] >= 2 and body["calls"]["total"] >= 1
    assert body["weeks"][0]["weekly_actives"] >= 2


def test_account_deletion_removes_events(client):
    cookie = login(client, "dave")
    w, a = open_ws(client, cookie)
    try:
        find(a, "campus", lat=2, lon=2)
        drain_until(a, "searching")
    finally:
        w.__exit__(None, None, None)
    me = client.get("/auth/me", headers={"cookie": cookie}).json()["account"]
    pid = pilot.person_id(me["id"])
    assert wait_for(lambda: any(e[1] == pid for e in events()))
    assert client.delete("/auth/me", headers={"cookie": cookie, "X-NH": "1"}).status_code == 200
    assert not any(e[1] == pid for e in events())


# --- the arithmetic behind the pitch numbers ---------------------------------------------------

DAY = 86400


def rows_for(pid, kind, *days, base):
    return [(base + d * DAY + 3600, pid, kind, None, None) for d in days]


def test_summary_numbers():
    base = 1_700_000_000 - (1_700_000_000 % DAY) - 330 * 60   # a local midnight (IST)
    now = base + 20 * DAY + 7200
    rows = []
    rows += rows_for("p1", "search", 0, 2, base=base)       # returns inside 7 days
    rows += rows_for("p2", "search", 0, base=base)           # never returns
    rows += rows_for("p3", "search", 0, 9, base=base)        # returns only after day 7: does not count
    rows += rows_for("p4", "search", 19, base=base)          # too new to judge
    rows += rows_for("p1", "match", 0, base=base) + rows_for("p2", "match", 0, base=base)
    rows += [(base + 100, "p1", "call_end", 30.0, 0), (base + 200, "p2", "call_end", 90.0, 2),
             (base + 300, "p3", "call_end", 150.0, 5)]
    rows += rows_for("p1", "link_up", 0, base=base) + rows_for("p2", "link_failed", 0, base=base)
    s = pilot.summarize(rows, now=now)
    wk1 = s["week_one_return"]
    assert (wk1["people"], wk1["returned"], wk1["rate"]) == (3, 1, 0.333)    # p4 excluded, p3 not a returner
    assert s["calls"]["total"] == 3 and s["calls"]["median_secs"] == 90 and s["calls"]["real_calls"] == 2
    assert s["video"]["success_rate"] == 0.5
    first = [w for w in s["weeks"] if w["searches"] >= 4][-1]
    assert first["people_who_connected"] == 2 and first["connect_rate_people"] == round(2 / first["weekly_actives"], 3)


def test_summary_empty():
    s = pilot.summarize([], now=1_700_000_000)
    assert s["people_ever"] == 0 and s["weeks"] == [] and s["week_one_return"]["rate"] is None
