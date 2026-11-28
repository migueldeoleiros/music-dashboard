"""End-to-end checks against the real preview HTTPS chain (edge -> web -> api -> db).

Uses ONLY disposable generated passphrases (rotating the preview credentials twice, which
restarts the API). Never reads the real passphrase. Run with the server venv:
    server/.venv/bin/python deploy/preview/verify_https.py
Afterwards rotate the preview passphrase back with `deploy/preview/preview.sh passphrase rotate`.
"""

import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[2]
STATE = Path(os.environ.get("PREVIEW_STATE_DIR", Path.home() / ".local/share/music-dashboard-editor-preview"))
PORT = int(os.environ.get("EDGE_PORT", "18443"))
BASE = f"https://localhost:{PORT}"
ORIGIN = BASE
COOKIE = "__Host-music_editor"
failures: list[str] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if not ok or detail else ""))
    if not ok:
        failures.append(name)


def client() -> httpx.Client:
    return httpx.Client(base_url=BASE, verify=str(STATE / "certs/ca.pem"), timeout=30)


def rotate(passphrase: str) -> None:
    subprocess.run(
        [str(REPO / "deploy/preview/preview.sh"), "passphrase", "rotate"],
        input=f"{passphrase}\n{passphrase}\n", text=True, check=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(60):  # API + web are back
        try:
            if client().get("/api/health").status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise SystemExit("API did not come back")


def login(c: httpx.Client, passphrase: str, origin: str | None = ORIGIN, **extra: str) -> httpx.Response:
    headers = {**extra, **({"Origin": origin} if origin else {})}
    return c.post("/api/editor/session", json={"passphrase": passphrase}, headers=headers)


def refresh(c: httpx.Client, cookie: str | None = None, origin: str | None = ORIGIN) -> httpx.Response:
    headers = {**({"Origin": origin} if origin else {}), **({"Cookie": f"{COOKIE}={cookie}"} if cookie else {})}
    return c.post("/api/refresh", headers=headers)


def token(response: httpx.Response) -> str:
    return response.headers["set-cookie"].split(";")[0].split("=", 1)[1]


def main() -> None:
    p1, p2 = secrets.token_urlsafe(18), secrets.token_urlsafe(18)
    c = client()
    # A. HTTPS chain, public paths, unauthenticated writes
    check("TLS verifies against the local CA", c.get("/api/health").status_code == 200)
    for plain in (18199, 18080, 8080):
        try:
            httpx.get(f"http://127.0.0.1:{plain}/api/health", timeout=2)
            check(f"no plain HTTP on {plain}", False)
        except httpx.HTTPError:
            check(f"no plain HTTP on {plain}", True)
    got = c.get("/api/refresh")
    check("public GET refresh unchanged", got.status_code == 200 and got.json()["enabled"] is True and got.headers["cache-control"] == "no-store")
    res = refresh(c)
    check("POST without session -> 401 auth_required, no-store", res.status_code == 401 and res.json()["code"] == "auth_required" and res.headers["cache-control"] == "no-store", res.text)
    check("forged cookie -> 401", refresh(c, "v1.9999999999.AAAA").status_code == 401)
    for origin in (None, "https://evil.test", "http://localhost:%d" % PORT):
        res = refresh(c, "v1.9999999999.AAAA", origin)
        check(f"POST origin {origin!r} -> 403", res.status_code == 403 and res.json()["code"] == "origin_rejected", res.text)
    res = login(c, "x", "https://evil.test")
    check("login cross-origin -> 403", res.status_code == 403 and res.headers["cache-control"] == "no-store")
    # B. session cookie, replay, restart invalidation
    rotate(p1)
    res = login(c, p1)
    cookie = res.headers.get("set-cookie", "")
    flags = [f.strip().lower() for f in cookie.split(";")[1:]]
    check("login ok", res.status_code == 200, res.text)
    check("cookie flags", cookie.startswith(COOKIE + "=") and {"httponly", "secure", "samesite=strict", "path=/", "max-age=3600"} <= set(flags) and not any(f.startswith("domain") for f in flags), cookie.split("=")[0])
    check("login no-store, no secret echoed", res.headers["cache-control"] == "no-store" and p1 not in res.text + cookie)
    c1 = token(res)
    res = refresh(c, c1)
    check("unlocked POST admitted", res.status_code in (200, 202) and res.json()["enabled"] is True, res.text)
    check("unlocked POST, cooldown/coalesce still applies", refresh(c, c1).status_code in (200, 202))
    check("valid session + foreign origin -> 403", refresh(c, c1, "https://evil.test").status_code == 403)
    subprocess.run(["docker", "restart", "md-editor-preview-api-1"], check=True, stdout=subprocess.DEVNULL)
    time.sleep(6)
    check("API restart locks old session", refresh(c, c1).status_code == 401)
    # C. rotation reloads the mounted hash and drops stale sessions
    c2 = token(login(c, p1))
    check("session valid before rotation", refresh(c, c2).status_code in (200, 202))
    rotate(p2)
    check("rotation invalidates old session", refresh(c, c2).status_code == 401)
    check("old passphrase rejected", login(c, p1).status_code == 401)
    res = login(c, p2)
    check("new passphrase accepted (mount shows new file)", res.status_code == 200)
    # D. throttling before hashing; spoofed forwarding headers never create new buckets
    rotate(p2)  # fresh throttle window
    codes = []
    for i in range(10):
        spoof = {"X-Forwarded-For": f"203.0.113.{i}", "X-Music-Client-IP": f"198.51.100.{i}", "X-Real-IP": f"192.0.2.{i}"}
        res = login(c, "wrong-" + secrets.token_hex(4), **spoof)
        codes.append((res.status_code, res.headers.get("content-type", "").split(";")[0]))
        time.sleep(2.1)  # stay under nginx's 30 r/m so the API limiter is what answers
    check("8 wrong attempts answered by API (401)", [c_[0] for c_ in codes[:8]] == [401] * 8, codes)
    check("9th/10th attempt limited by API JSON 429 despite spoofed headers", all(c_ == (429, "application/json") for c_ in codes[8:]), codes)
    res = login(c, p2)
    check("correct passphrase also refused while limited (no hashing)", res.status_code == 429 and "set-cookie" not in res.headers and res.headers.get("retry-after") == "300")
    check("public browsing unaffected while login is limited", c.get("/api/health").status_code == 200 and c.get("/api/refresh").status_code == 200)
    statuses = [login(c, "burst", "https://localhost:%d" % PORT) for _ in range(12)]
    check("burst: no 5xx and every refusal is a 429", all(r.status_code == 429 for r in statuses), [r.status_code for r in statuses])
    ok = all(c.get("/api/summary", params={"from": "2026-01-01", "to": "2026-01-31", "tz": "UTC"}).status_code == 200 for _ in range(10))
    check("login flooding does not spend the public API budget", ok)
    # E. logs contain no credentials or cookies
    logs = subprocess.run(
        ["docker", "compose", "-p", "md-editor-preview", "logs", "--no-color"],
        capture_output=True, text=True, check=True, env={**os.environ, "COMPOSE_FILE": f"{REPO}/compose.yaml:{REPO}/deploy/compose.editor-auth.yaml:{REPO}/deploy/preview/compose.preview.yaml", "COMPOSE_ENV_FILES": str(STATE / "preview.env")}, cwd=REPO,
    ).stdout
    check("logs collected", len(logs) > 100)
    check("no passphrase/cookie in container logs", not any(s in logs for s in (p1, p2, c1, c2)) and COOKIE not in logs and not re.search(r"\$argon2", logs))
    print("\nFAILURES: %d" % len(failures))
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
