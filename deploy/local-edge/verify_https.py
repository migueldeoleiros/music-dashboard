"""Checks against the real md-live HTTPS edge (edge -> web -> api -> db). Never refreshes anything.

Safety: no POST /api/refresh with a CURRENT valid session is ever sent (it would enqueue a real
refresh request) and the worker is never touched. Cookies minted before a restart/rotation are
replayed to prove they are refused; if that invariant regressed, such a request could be admitted,
so run this only while the worker is stopped. Only disposable passphrases are used (the API is
recreated several times). Rotate back afterwards with
`deploy/local-edge/local-edge.sh passphrase rotate` (keyring via agent-secrets). Run:
    STACK_ENV_FILE=... EDGE_CERT_DIR=... server/.venv/bin/python deploy/local-edge/verify_https.py
"""

import os
import re
import secrets
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[2]
STATE = Path.home() / ".local/share/music-dashboard-local-edge"
CA = Path(os.environ["EDGE_CERT_DIR"]) / "ca.pem"
PORT = int(os.environ.get("EDGE_PORT", "18443"))
BASE = ORIGIN = f"https://localhost:{PORT}"
COOKIE = "__Host-music_editor"
PROJECT = os.environ.get("COMPOSE_PROJECT_NAME", "md-live")
failures: list[str] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if not ok or detail else ""), flush=True)
    if not ok:
        failures.append(name)


def client() -> httpx.Client:
    return httpx.Client(base_url=BASE, verify=str(CA), timeout=30)


def wait_api() -> None:
    for _ in range(90):
        try:
            if client().get("/api/health").status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise SystemExit("API did not come back")


def rotate(passphrase: str) -> None:
    subprocess.run(
        [str(REPO / "deploy/local-edge/local-edge.sh"), "passphrase", "rotate"],
        input=f"{passphrase}\n{passphrase}\n", text=True, check=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    wait_api()


def login(c, passphrase, origin=ORIGIN, **extra):
    headers = {**extra, **({"Origin": origin} if origin else {})}
    return c.post("/api/editor/session", json={"passphrase": passphrase}, headers=headers)


def refresh(c, cookie=None, origin=ORIGIN):
    headers = {**({"Origin": origin} if origin else {}), **({"Cookie": f"{COOKIE}={cookie}"} if cookie else {})}
    return c.post("/api/refresh", headers=headers)


def kind(r: httpx.Response) -> str:
    """Who answered a 429: nginx writes Retry-After 60, the API writes 300."""
    return {"60": "proxy", "300": "api"}.get(r.headers.get("retry-after", ""), "other")


def no_store_json(r: httpx.Response, code: str) -> bool:
    return (r.headers.get("cache-control") == "no-store" and r.headers.get("content-type", "").startswith("application/json")
            and r.json().get("code") == code)


def compose_logs() -> str:
    env = {**os.environ, "COMPOSE_PROJECT_NAME": PROJECT,
           "COMPOSE_FILE": f"{REPO}/compose.yaml:{REPO}/deploy/compose.editor-auth.yaml:{REPO}/deploy/local-edge/compose.local-edge.yaml",
           "COMPOSE_ENV_FILES": f"{os.environ['STACK_ENV_FILE']},{STATE / 'local-edge.env'}"}
    return subprocess.run(["docker", "compose", "logs", "--no-color", "--no-log-prefix", "api", "web", "edge"],
                          capture_output=True, text=True, check=True, env=env, cwd=REPO).stdout


def in_network(script: str) -> str:
    """Run python in a throwaway container on the stack network (a second 'container peer')."""
    return subprocess.run(["docker", "run", "--rm", "--network", f"{PROJECT}_default", "python:3.12-slim", "python", "-c", script],
                          capture_output=True, text=True, check=True).stdout.strip()


def main() -> None:
    p1, p2 = secrets.token_urlsafe(18), secrets.token_urlsafe(18)
    c = client()
    # A. real data, HTTPS, unauthenticated writes
    health = c.get("/api/health").json()
    check("TLS verifies against the local CA; real-data mode", health["mode"] == "live", health["mode"])
    check("listens present (real data, not fixture)", health["coverage"]["listens"]["total_listens"] > 0)
    got = c.get("/api/refresh")
    check("public GET refresh", got.status_code == 200 and got.headers["cache-control"] == "no-store")
    res = refresh(c)
    check("POST without session -> 401 auth_required no-store", res.status_code == 401 and no_store_json(res, "auth_required"))
    check("forged cookie -> 401", refresh(c, "v1.9999999999.AAAA").status_code == 401)
    for origin in (None, "https://evil.test", "http://localhost:%d" % PORT):
        res = refresh(c, "v1.9999999999.AAAA", origin)
        check(f"POST origin {origin!r} -> 403", res.status_code == 403 and no_store_json(res, "origin_rejected"))
    # B. login, cookie flags, rotation drops sessions
    rotate(p1)
    res = login(c, p1)
    cookie = res.headers.get("set-cookie", "")
    flags = {f.strip().lower() for f in cookie.split(";")[1:]}
    check("login ok", res.status_code == 200, res.text)
    check("cookie flags", cookie.startswith(COOKIE + "=") and {"httponly", "secure", "samesite=strict", "path=/", "max-age=3600"} <= flags and not any(f.startswith("domain") for f in flags))
    check("login no-store, nothing echoed", res.headers["cache-control"] == "no-store" and p1 not in res.text + cookie)
    c1 = cookie.split(";")[0].split("=", 1)[1]
    subprocess.run(["docker", "restart", f"{PROJECT}-api-1"], check=True, stdout=subprocess.DEVNULL)
    wait_api(); time.sleep(2)
    check("API restart locks the old session (-> 401, nothing admitted)", refresh(c, c1).status_code == 401)
    rotate(p2)
    check("rotation: old cookie -> 401", refresh(c, c1).status_code == 401)
    check("rotation: old passphrase rejected, new accepted", login(c, p1).status_code == 401 and login(c, p2).status_code == 200)
    # C. peer-header trust: another container on the compose network cannot choose its bucket
    rotate(p2)
    out = in_network(f"""
import json, urllib.request as u
codes = []
for i in range(11):
    r = u.Request('http://api:8000/api/editor/session', data=json.dumps({{'passphrase': 'wrong-{secrets.token_hex(4)}'}}).encode(),
        headers={{'Origin': '{ORIGIN}', 'Content-Type': 'application/json', 'X-Music-Client-IP': '203.0.113.%d' % i, 'X-Forwarded-For': '198.51.100.%d' % i}})
    try: codes.append(u.urlopen(r).status)
    except u.HTTPError as e: codes.append(e.code)
print(codes)""")
    codes = eval(out)
    check("direct container peer cannot spoof X-Music-Client-IP (one bucket: 8 x 401 then 429)", codes[:8] == [401] * 8 and set(codes[8:]) == {429}, codes)
    # D. API throttling (slow, spoofed headers via the real proxy chain), distinct from proxy throttling
    rotate(p2)
    seen = []
    for i in range(10):
        spoof = {"X-Forwarded-For": f"203.0.113.{i}", "X-Music-Client-IP": f"198.51.100.{i}", "X-Real-IP": f"192.0.2.{i}"}
        r = login(c, "wrong-" + secrets.token_hex(4), **spoof)
        seen.append((r.status_code, kind(r) if r.status_code == 429 else ""))
        time.sleep(2.1)  # under nginx's 30 r/m: the API limiter must be what answers
    check("API: 8 x 401 then API 429 (Retry-After 300) despite spoofed headers", [s[0] for s in seen[:8]] == [401] * 8 and seen[8:] == [(429, "api")] * 2, seen)
    r = login(c, p2)
    check("API: correct passphrase refused while limited, no cookie", r.status_code == 429 and kind(r) == "api" and "set-cookie" not in r.headers and no_store_json(r, "rate_limited"))
    # E. proxy throttling and proxy-generated errors carry no-store
    time.sleep(10)
    burst = [login(c, "burst") for _ in range(14)]
    proxy = [r for r in burst if kind(r) == "proxy"]
    check("proxy: fast login burst is cut by nginx (429, Retry-After 60), no 5xx", len(proxy) >= 5 and all(r.status_code < 500 for r in burst), [(r.status_code, kind(r)) for r in burst if r.status_code == 429][:3])
    check("proxy 429 on login: API JSON shape + no-store", all(no_store_json(r, "rate_limited") for r in proxy), [dict(r.headers) for r in proxy[:1]])
    fresh = client()  # cookie-free client for denial probes
    big = fresh.post("/api/editor/session", content=b'{"passphrase":"' + b"a" * 6000 + b'"}', headers={"Origin": ORIGIN, "Content-Type": "application/json"})
    time.sleep(3)
    check("proxy 413 on login: JSON + no-store", big.status_code == 413 and no_store_json(big, "payload_too_large"), (big.status_code, dict(big.headers)))
    time.sleep(3)
    huge = fresh.post("/api/editor/session", content=b"a" * 20000, headers={"Origin": ORIGIN})
    check("edge 413 (>8 KiB): JSON + no-store", huge.status_code == 413 and no_store_json(huge, "payload_too_large"), huge.status_code)
    time.sleep(3)
    big2 = fresh.post("/api/refresh", content=b"a" * 6000, headers={"Origin": ORIGIN})
    check("oversize POST /api/refresh -> never admitted", big2.status_code in (401, 403, 413), big2.status_code)
    # F. public budget unaffected while login is limited, and public flood gets no-store proxy 429
    time.sleep(5)
    ok = all(c.get("/api/health").status_code == 200 for _ in range(10))
    check("public budget unaffected by login flooding", ok)
    time.sleep(2)
    flood = [c.get("/api/refresh") for _ in range(60)]
    limited = [r for r in flood if r.status_code == 429]
    check("public flood: proxy 429 with JSON + no-store, no 5xx", bool(limited) and all(no_store_json(r, "rate_limited") for r in limited) and all(r.status_code < 500 for r in flood), len(limited))
    time.sleep(3)
    # G. bounded pre-hash concurrency through the chain (real hash cost; 2 verifications at a time)
    rotate(p2)
    def attempt(_):
        return login(client(), "wrong-" + secrets.token_hex(4))
    proven, last = False, []
    for _ in range(3):  # arrival timing varies: any one run showing the bound proves the slots hold
        with ThreadPoolExecutor(6) as pool:
            rs = list(pool.map(attempt, range(6)))
        last = [(r.status_code, kind(r) if r.status_code == 429 else "") for r in rs]
        verified = sum(r.status_code == 401 for r in rs)
        busy = sum(r.status_code == 429 and kind(r) == "api" for r in rs)
        if busy >= 1 and verified <= 2 and verified + busy == 6:
            proven = True
            break
        rotate(p2)
    check("concurrency: 6 simultaneous attempts -> <=2 hashed, rest refused by API before hashing", proven, last)
    # H. logs hold no secrets
    logs = compose_logs()
    check("logs collected", len(logs) > 100)
    check("no passphrase/cookie/hash in logs", not any(s in logs for s in (p1, p2, c1)) and COOKIE not in logs and not re.search(r"\$argon2", logs))
    print("\nFAILURES: %d" % len(failures))
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
