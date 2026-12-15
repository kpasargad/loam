#!/usr/bin/env python3
"""Verify one-time GitHub Device Flow user-to-server grants for opening
upstream pull requests and posting ``--update N --reply`` comments in the
owner's own GitHub name (never a bot's), with zero client secret on the box
and full compare-page fallback preservation.

Run: python3 tests/run-all test_pr_device_flow.py
"""

from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

AGENTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(AGENTS / "lib"))

import loam_cards as cards  # noqa: E402
import loam_config as lc  # noqa: E402
import loam_feedback as fb  # noqa: E402
import loam_github_app as gh  # noqa: E402
import loam_pr_contribution as prc  # noqa: E402
import loam_report_delivery as delivery  # noqa: E402
import loam_threads as threads  # noqa: E402

EXPECTED_DEFAULT_CLIENT_ID = "Iv23li6d7dszJaz5k6hw"
CLIENT_ID = prc.DEFAULT_PR_APP_CLIENT_ID
PERSONAL_TOKEN = "ghu_personal_app_token_0001"
ADA_ID = 2048123
ADA_LOGIN = "ada-sample"
ADA_NAME = "Ada Sample"

fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global fails
    fails += not cond
    print(f"{'PASS' if cond else 'FAIL'}  {label}{'' if cond else '  | ' + detail}")


def git(repo: Path, *args: str, env: dict | None = None) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True, env=env,
    )
    return res.stdout.strip()


def make_commit(repo: Path, filename: str, content: str, subject: str, *,
                name: str = ADA_NAME, email: str = "ada-sample@example.org") -> str:
    target = repo / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    git(repo, "add", filename)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
    }
    git(repo, "commit", "--quiet", "--no-verify", "-m", subject, env=env)
    return git(repo, "rev-parse", "HEAD")


class _FakeWriter:
    def __init__(self):
        self.chunks: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.chunks.append(data)

    async def drain(self) -> None:
        return None

    def parsed(self) -> tuple[int, dict]:
        raw = b"".join(self.chunks).decode("utf-8")
        head, body = raw.split("\r\n\r\n", 1)
        return int(head.split()[1]), json.loads(body)


class _FakeGitHub:
    """Loopback fake handling both GitHub REST API and Device Flow / OAuth endpoints."""

    def __init__(self, remote_root: Path):
        self.remote_root = remote_root
        self.base_url = ""
        self.lock = threading.Lock()
        self.calls: list[tuple[str, str, str, object]] = []
        self.device_flow_enabled = True
        self.device_seq = 0
        self.token_seq = 0
        self.pr_seq = 40
        self.comment_seq = 900
        # device_code -> queue of responses (dicts)
        self.poll_queues: dict[str, list[dict]] = {}
        # active grant tokens -> {"login": str, "type": "User"|"Bot", "revoked": bool, "forbid_pr": bool}
        self.grant_tokens: dict[str, dict] = {}
        # active refresh tokens -> {"login": str, "client_id": str}
        self.refresh_tokens: dict[str, dict] = {}
        self.refresh_fail_mode: str | None = None  # None | "bad_refresh_token" | "expired_token" | "http_500"
        self.require_maintainer_modify_false = False
        self.fork_exists = False
        self.prs: dict[int, dict] = {}
        self.comments: list[dict] = []

    def mint_grant_pair(self, login: str = ADA_LOGIN, *, user_type: str = "User",
                        forbid_pr: bool = False, expiring: bool = True) -> dict:
        self.token_seq += 1
        at = f"ghu_upstream_grant_{self.token_seq:04d}"
        self.grant_tokens[at] = {"login": login, "type": user_type, "revoked": False, "forbid_pr": forbid_pr}
        out = {"access_token": at, "token_type": "bearer", "scope": ""}
        if expiring:
            rt = f"ghr_upstream_refresh_{self.token_seq:04d}"
            self.refresh_tokens[rt] = {"login": login, "client_id": CLIENT_ID}
            out["expires_in"] = 28800
            out["refresh_token"] = rt
            out["refresh_token_expires_in"] = 15897600
        return out

    def ensure_fork_bare(self, full_name: str, source_repo: Path) -> None:
        bare = self.remote_root / f"{full_name}.git"
        if not bare.is_dir():
            bare.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "--quiet", "--bare", str(bare)], check=True)
            git(source_repo, "push", "--quiet", str(bare), "refs/heads/main:refs/heads/main")
        self.fork_exists = True

    def make_handler(self, source_repo: Path):
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _send(self, code: int, payload):
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _bearer(self) -> str:
                auth = self.headers.get("Authorization") or ""
                if auth.lower().startswith("bearer "):
                    return auth[7:].strip()
                return ""

            def _read_body(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n).decode("utf-8") if n else ""
                ct = (self.headers.get("Content-Type") or "").lower()
                if "x-www-form-urlencoded" in ct:
                    return {k: v[0] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}
                return json.loads(raw) if raw else {}

            def do_GET(self):  # noqa: N802
                tok = self._bearer()
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                with state.lock:
                    state.calls.append(("GET", self.path, tok, None))
                    if path == "/user":
                        if tok == PERSONAL_TOKEN:
                            return self._send(200, {"id": ADA_ID, "login": ADA_LOGIN, "name": ADA_NAME, "type": "User"})
                        ginfo = state.grant_tokens.get(tok)
                        if ginfo and not ginfo["revoked"]:
                            return self._send(200, {
                                "id": ADA_ID if ginfo["login"] == ADA_LOGIN else 999999,
                                "login": ginfo["login"],
                                "name": ADA_NAME if ginfo["login"] == ADA_LOGIN else "Bob Other",
                                "type": ginfo["type"],
                            })
                        return self._send(401, {"message": "Bad credentials"})
                    if path == f"/repos/{ADA_LOGIN}/loam":
                        if state.fork_exists:
                            return self._send(200, {
                                "id": 5001,
                                "full_name": f"{ADA_LOGIN}/loam",
                                "fork": True,
                                "parent": {"full_name": "loamhq/loam"},
                            })
                        return self._send(404, {"message": "Not Found"})
                    if path == "/user/repos":
                        return self._send(200, [])
                    if path == "/repos/loamhq/loam/pulls":
                        qs = urllib.parse.parse_qs(parsed.query)
                        head = (qs.get("head") or [""])[0]
                        st_want = (qs.get("state") or ["open"])[0]
                        hits = [
                            p for p in state.prs.values()
                            if (not head or p["head"]["label"] == head)
                            and (st_want == "all" or p["state"] == st_want)
                        ]
                        return self._send(200, hits)
                    return self._send(404, {"message": "Not Found"})

            def do_POST(self):  # noqa: N802
                tok = self._bearer()
                body = self._read_body()
                path = urllib.parse.urlsplit(self.path).path
                with state.lock:
                    state.calls.append(("POST", path, tok, body))
                    if path == "/login/device/code":
                        if not state.device_flow_enabled:
                            return self._send(400, {
                                "error": "device_flow_disabled",
                                "error_description": "Device Flow must be explicitly enabled for this App",
                            })
                        cid = body.get("client_id")
                        if cid != CLIENT_ID:
                            return self._send(400, {"error": "incorrect_client_credentials"})
                        state.device_seq += 1
                        dc = f"dc_secret_server_only_{state.device_seq:04d}"
                        uc = f"WDJB-M{state.device_seq:03d}"
                        return self._send(200, {
                            "device_code": dc,
                            "user_code": uc,
                            "verification_uri": f"{state.base_url}/login/device",
                            "expires_in": 900,
                            "interval": 5,
                        })
                    if path == "/login/oauth/access_token":
                        gt = body.get("grant_type")
                        if gt == gh.DEVICE_GRANT_TYPE:
                            dc = body.get("device_code") or ""
                            q = state.poll_queues.get(dc)
                            if q:
                                nxt = q.pop(0)
                                code = nxt.pop("_http", 200)
                                return self._send(code, nxt)
                            return self._send(200, {"error": "authorization_pending"})
                        if gt == "refresh_token":
                            # Device flow refresh MUST NOT require client_secret.
                            if state.refresh_fail_mode == "http_500":
                                return self._send(500, {"message": "Internal Server Error"})
                            if state.refresh_fail_mode in ("bad_refresh_token", "expired_token"):
                                return self._send(200, {
                                    "error": state.refresh_fail_mode,
                                    "error_description": "The refresh token passed is incorrect or expired.",
                                })
                            rt = body.get("refresh_token") or ""
                            rinfo = state.refresh_tokens.pop(rt, None)
                            if not rinfo or body.get("client_id") != rinfo["client_id"]:
                                return self._send(200, {"error": "bad_refresh_token"})
                            return self._send(200, state.mint_grant_pair(rinfo["login"]))
                        return self._send(400, {"error": "unsupported_grant_type"})
                    if path == "/repos/loamhq/loam/forks":
                        if tok != PERSONAL_TOKEN:
                            return self._send(403, {"message": "Resource not accessible by integration"})
                        state.ensure_fork_bare(f"{ADA_LOGIN}/loam", source_repo)
                        return self._send(202, {
                            "id": 5001,
                            "full_name": f"{ADA_LOGIN}/loam",
                            "fork": True,
                            "parent": {"full_name": "loamhq/loam"},
                        })
                    if path == "/repos/loamhq/loam/pulls":
                        if tok == PERSONAL_TOKEN:
                            return self._send(403, {"message": "Resource not accessible by integration"})
                        ginfo = state.grant_tokens.get(tok)
                        if not ginfo or ginfo["revoked"]:
                            return self._send(401, {"message": "Bad credentials"})
                        if ginfo["forbid_pr"]:
                            return self._send(403, {"message": "Resource not accessible by integration"})
                        if state.require_maintainer_modify_false and body.get("maintainer_can_modify") is not False:
                            return self._send(422, {
                                "message": "Validation Failed",
                                "errors": [{"resource": "PullRequest", "field": "fork_collab",
                                            "message": "fork_collab can't be granted by someone without permission"}],
                            })
                        state.pr_seq += 1
                        num = state.pr_seq
                        pr_obj = {
                            "number": num,
                            "state": "open",
                            "title": body.get("title"),
                            "body": body.get("body"),
                            "html_url": f"https://github.com/loamhq/loam/pull/{num}",
                            "user": {"login": ginfo["login"], "type": ginfo["type"], "id": ADA_ID},
                            "head": {"label": body.get("head")},
                            "base": {"ref": body.get("base")},
                            "maintainer_can_modify": bool(body.get("maintainer_can_modify")),
                        }
                        state.prs[num] = pr_obj
                        return self._send(201, pr_obj)
                    if path.startswith("/repos/loamhq/loam/issues/") and path.endswith("/comments"):
                        if tok == PERSONAL_TOKEN:
                            return self._send(403, {"message": "Resource not accessible by integration"})
                        ginfo = state.grant_tokens.get(tok)
                        if not ginfo or ginfo["revoked"]:
                            return self._send(401, {"message": "Bad credentials"})
                        if ginfo["forbid_pr"]:
                            return self._send(403, {"message": "Resource not accessible by integration"})
                        num = int(path.split("/")[5])
                        state.comment_seq += 1
                        cid = state.comment_seq
                        cobj = {
                            "id": cid,
                            "body": body.get("body"),
                            "html_url": f"https://github.com/loamhq/loam/pull/{num}#issuecomment-{cid}",
                            "user": {"login": ginfo["login"], "type": ginfo["type"], "id": ADA_ID},
                        }
                        state.comments.append(cobj)
                        return self._send(201, cobj)
                    return self._send(404, {"message": "Not Found"})

        return Handler


def seed_personal_github(clock_now: float) -> None:
    gh.save({
        "app": {
            "id": 5143053,
            "slug": "ada-loam-app",
            "owner": ADA_LOGIN,
            "client_id": "Iv23liPersonalApp000",
            "client_secret": "personal_secret_stub",
            "pem": "unused",
        },
        "installation": {
            "installation_id": 1001,
            "account": ADA_LOGIN,
            "repository_selection": "all",
        },
        "user": {
            "login": ADA_LOGIN,
            "token": PERSONAL_TOKEN,
            "token_expires_at": gh.iso(clock_now + 28800),
            "refresh_token": "ghr_personal_0001",
            "refresh_expires_at": gh.iso(clock_now + 15897600),
            "authorized_at": gh.iso(clock_now),
        },
        "health": {"last_ok_at": gh.iso(clock_now), "last_error": None},
    })


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="loam-pr-df-"))
    fake_clock = [1_800_000_000.0]

    def clock() -> float:
        return fake_clock[0]

    try:
        src = tmp / "src"
        src.mkdir()
        git(src, "init", "--quiet", "-b", "main")
        make_commit(src, "app.py", "VERSION = 1\n", "Initial commit")
        git(src, "tag", "v0.2.55")
        c1 = make_commit(src, "app.py", "VERSION = 2\n", "Fix startup buffer flush")
        c2 = make_commit(src, "util.py", "HELPER = True\n", "Add small helper")
        c3 = make_commit(src, "extra.py", "EXTRA = 1\n", "Third clean fix")
        c4 = make_commit(src, "fourth.py", "FOURTH = 1\n", "Fourth clean fix")
        c5 = make_commit(src, "fifth.py", "FIFTH = 1\n", "Fifth clean fix")
        c_upd = make_commit(src, "app.py", "VERSION = 3\n", "Handle empty buffer edge case")

        remotes = tmp / "remotes"
        remotes.mkdir()
        upstream_bare = remotes / "loamhq" / "loam.git"
        upstream_bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "--quiet", "--bare", "-b", "main", str(upstream_bare)], check=True)
        git(src, "push", "--quiet", str(upstream_bare), "refs/tags/v0.2.55^{commit}:refs/heads/main")
        fake = _FakeGitHub(remotes)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), fake.make_handler(src))
        port = srv.server_address[1]
        fake.base_url = f"http://127.0.0.1:{port}"
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        orig_gh = (gh.STORE_DIR, gh.STORE_PATH, gh.LOCK_PATH, gh.CHECKED_PATH, gh.API, gh.WEB, gh.now)
        orig_prc = (prc.REMOTE_BASE, prc.FORK_READY_TRIES, prc.FORK_READY_WAIT_S, prc.DEFAULT_PR_APP_CLIENT_ID)
        orig_get = lc.get

        cfg_overrides: dict[str, object] = {
            "feedback.repo": "loamhq/loam",
            "feedback.pr_app_client_id": None,
        }

        def patched_get(key: str, default=None):
            if key in cfg_overrides:
                val = cfg_overrides[key]
                return default if val is None else val
            return orig_get(key, default)

        try:
            gh.STORE_DIR = tmp / "github"
            gh.STORE_PATH = gh.STORE_DIR / "integration.json"
            gh.LOCK_PATH = gh.STORE_DIR / "integration.lock"
            gh.CHECKED_PATH = gh.STORE_DIR / "checked-on"
            gh.API = fake.base_url
            gh.WEB = fake.base_url
            gh.now = clock
            prc.REMOTE_BASE = str(remotes)
            prc.FORK_READY_TRIES = 2
            prc.FORK_READY_WAIT_S = 0.01
            lc.get = patched_get

            seed_personal_github(clock())

            # ---------------------------------------------------------------
            # 1. Config contract for real shipped DEFAULT_PR_APP_CLIENT_ID
            #    and feedback.pr_app_client_id overrides
            # ---------------------------------------------------------------
            check("shipped DEFAULT_PR_APP_CLIENT_ID is the public loam-contributions client ID",
                  prc.DEFAULT_PR_APP_CLIENT_ID == EXPECTED_DEFAULT_CLIENT_ID
                  and CLIENT_ID == EXPECTED_DEFAULT_CLIENT_ID,
                  repr(prc.DEFAULT_PR_APP_CLIENT_ID))
            check("stock install (loamhq/loam, no feedback.pr_app_client_id) enables Device Flow by default",
                  prc.upstream_pr_app_client_id("loamhq/loam") == EXPECTED_DEFAULT_CLIENT_ID
                  and prc.upstream_pr_app_client_id() == EXPECTED_DEFAULT_CLIENT_ID
                  and prc.upstream_grant_state("loamhq/loam", ADA_LOGIN) == {
                      "client_id": EXPECTED_DEFAULT_CLIENT_ID,
                      "configured": True,
                      "has_org_app": False,
                      "has_user_grant": False,
                      "grant_expired": False,
                      "ready": False,
                  },
                  repr(prc.upstream_grant_state("loamhq/loam", ADA_LOGIN)))
            cfg_overrides["feedback.pr_app_client_id"] = ""
            check("explicit empty feedback.pr_app_client_id disables Device Flow",
                  prc.upstream_pr_app_client_id("loamhq/loam") is None
                  and prc.upstream_grant_state("loamhq/loam", ADA_LOGIN)["configured"] is False)
            cfg_overrides["feedback.pr_app_client_id"] = None
            cfg_overrides["feedback.repo"] = "other/loam"
            check("custom feedback.repo stays compare-only unless it configures its own client ID",
                  prc.upstream_pr_app_client_id("other/loam") is None
                  and prc.upstream_pr_app_client_id() is None
                  and prc.upstream_grant_state("other/loam", ADA_LOGIN)["configured"] is False)
            cfg_overrides["feedback.pr_app_client_id"] = "Iv23liCustomFork0001"
            check("custom feedback.repo can opt in with its own feedback.pr_app_client_id",
                  prc.upstream_pr_app_client_id("other/loam") == "Iv23liCustomFork0001"
                  and prc.upstream_pr_app_client_id() == "Iv23liCustomFork0001")
            cfg_overrides["feedback.repo"] = "loamhq/loam"
            cfg_overrides["feedback.pr_app_client_id"] = "bad id with spaces"
            bad_raised = False
            try:
                prc.upstream_pr_app_client_id("loamhq/loam")
            except ValueError:
                bad_raised = True
            check("invalid feedback.pr_app_client_id format rejected", bad_raised)
            # Leave feedback.pr_app_client_id unset (None) so the full suite below
            # exercises the real stock DEFAULT_PR_APP_CLIENT_ID end-to-end.
            cfg_overrides["feedback.pr_app_client_id"] = None

            # 1b. End-to-end Send with feedback.pr_app_client_id = "" stays compare-only
            #     without starting Device Flow or touching /login/device/code
            cfg_overrides["feedback.pr_app_client_id"] = ""
            c_off = make_commit(src, "disabled.py", "OFF = True\n", "Disabled Device Flow check")
            p_off = delivery.save(prc.prepare(
                title="Disabled Device Flow check",
                body="Verifies explicit empty feedback.pr_app_client_id stays compare-only.",
                commits=[c_off],
                repo_dir=src,
                names=[], paths=[], domain=None,
            ), topic="report:df-disabled")
            res_off = delivery.send_pr(p_off["id"], True, names=[], paths=[], domain=None)
            dc_after_off = [c for c in fake.calls if c[1] == "/login/device/code"]
            check("Send with feedback.pr_app_client_id='' skips Device Flow and returns compare URL",
                  res_off["state"] == "pushed"
                  and res_off["grant_required"] is False
                  and res_off.get("device_grant") is None
                  and bool(res_off.get("compare_url"))
                  and len(dc_after_off) == 0,
                  repr((res_off, dc_after_off)))
            cfg_overrides["feedback.pr_app_client_id"] = None

            # ---------------------------------------------------------------
            # 2. First-time Send -> pushes branch -> starts Device Flow ->
            #    pending -> slow_down -> multi-tab pacing -> authorized ->
            #    auto-opens PR as owner (no client_secret, no device_code leak)
            # ---------------------------------------------------------------
            p1 = delivery.save(prc.prepare(
                title="Fix startup buffer flush",
                body="Flush buffer cleanly on startup.",
                commits=[c1],
                repo_dir=src,
                names=[], paths=[], domain=None,
            ), topic="report:df-1")
            res1 = delivery.send_pr(p1["id"], True, names=[], paths=[], domain=None)
            dg1 = res1.get("device_grant") or {}
            check("first Send pushes signed branch and starts Device Flow",
                  res1.get("state") == "pushed"
                  and res1.get("grant_required") is True
                  and res1.get("grant_reason") == "missing"
                  and dg1.get("user_code") == "WDJB-M001"
                  and dg1.get("verification_uri") == f"{fake.base_url}/login/device"
                  and bool(res1.get("compare_url")),
                  repr(res1))
            check("device_code is NEVER exposed in public device_grant response",
                  "device_code" not in dg1 and "dc_secret" not in json.dumps(res1),
                  repr(dg1))
            dc_calls = [c for c in fake.calls if c[1] == "/login/device/code"]
            check("POST /login/device/code sends public client_id only (no client_secret)",
                  len(dc_calls) == 1 and dc_calls[0][3] == {"client_id": CLIENT_ID},
                  repr(dc_calls))
            store_mode = stat.S_IMODE(gh.STORE_PATH.stat().st_mode)
            check("integration.json stays mode 0600", store_mode == 0o600, oct(store_mode))

            # status_for_card exposes active grant locally (reloading page preserves code!)
            sc1 = delivery.status_for_card(p1["id"])
            check("status_for_card returns active device_grant without device_code",
                  sc1["state"] == "pushed" and sc1["grant_required"] is True
                  and sc1["device_grant"]["user_code"] == "WDJB-M001"
                  and "device_code" not in sc1["device_grant"],
                  repr(sc1))

            # Server-side pacing prevents hitting GitHub before interval elapses
            polls_before = len([c for c in fake.calls if c[1] == "/login/oauth/access_token"])
            early = delivery.poll_pr_grant(p1["id"], dg1["flow_id"])
            polls_after = len([c for c in fake.calls if c[1] == "/login/oauth/access_token"])
            check("early concurrent poll returns pending without hitting GitHub",
                  early["grant_status"] == "pending" and polls_after == polls_before
                  and early["wait_seconds"] == 5,
                  repr((early, polls_before, polls_after)))

            # Queue: authorization_pending -> slow_down (interval 10) -> authorized!
            minted1 = fake.mint_grant_pair(ADA_LOGIN)
            fake.poll_queues["dc_secret_server_only_0001"] = [
                {"error": "authorization_pending"},
                {"error": "slow_down", "interval": 10},
                minted1,
            ]
            fake_clock[0] += 5
            pol_a = delivery.poll_pr_grant(p1["id"], dg1["flow_id"])
            check("poll handles authorization_pending",
                  pol_a["grant_status"] == "pending" and pol_a["interval"] == 5, repr(pol_a))

            fake_clock[0] += 5
            pol_b = delivery.poll_pr_grant(p1["id"], dg1["flow_id"])
            check("poll handles slow_down and raises interval to 10s",
                  pol_b["grant_status"] == "pending" and pol_b.get("slow_down") is True
                  and pol_b["interval"] == 10, repr(pol_b))

            # At +6s (<10s), pacing still holds without touching GitHub
            pcount_mid = len([c for c in fake.calls if c[1] == "/login/oauth/access_token"])
            fake_clock[0] += 6
            pol_hold = delivery.poll_pr_grant(p1["id"], dg1["flow_id"])
            check("slow_down backoff enforced server-side",
                  pol_hold["grant_status"] == "pending"
                  and len([c for c in fake.calls if c[1] == "/login/oauth/access_token"]) == pcount_mid,
                  repr(pol_hold))

            # Advance past 10s -> authorized -> automatically opens PR #41 as ada-sample!
            fake_clock[0] += 5
            pol_ok = delivery.poll_pr_grant(p1["id"], dg1["flow_id"])
            check("poll completes authorization and automatically opens PR as owner",
                  pol_ok["grant_status"] == "authorized"
                  and pol_ok["state"] == "sent"
                  and pol_ok["number"] == 41
                  and pol_ok["author"] == ADA_LOGIN
                  and fake.prs[41]["user"]["login"] == ADA_LOGIN
                  and fake.prs[41]["user"]["type"] == "User"
                  and not fake.prs[41]["user"]["login"].endswith("[bot]"),
                  repr((pol_ok, fake.prs.get(41))))
            check("device_flows cleaned up and user_grants persisted in integration.json",
                  not gh.load().get("device_flows")
                  and gh.load()["user_grants"][CLIENT_ID]["login"] == ADA_LOGIN
                  and gh.load()["user_grants"][CLIENT_ID]["token"] == minted1["access_token"])
            check("public_view never leaks user_grants tokens",
                  minted1["access_token"] not in json.dumps(gh.public_view())
                  and minted1["refresh_token"] not in json.dumps(gh.public_view()))

            # ---------------------------------------------------------------
            # 3. Second PR after 8h access-token expiry -> refreshes WITHOUT
            #    client_secret, rotates refresh_token, opens PR in one tap!
            # ---------------------------------------------------------------
            fake_clock[0] += 8 * 3600 + 60  # access token expired; refresh token still valid
            # Keep personal token fresh in store
            d_now = gh.load()
            d_now["user"]["token_expires_at"] = gh.iso(clock() + 28800)
            gh.save(d_now)

            old_rt = minted1["refresh_token"]
            p2 = delivery.save(prc.prepare(
                title="Add small helper",
                body="Small focused helper.",
                commits=[c2],
                repo_dir=src,
                names=[], paths=[], domain=None,
            ), topic="report:df-2")
            res2 = delivery.send_pr(p2["id"], True, names=[], paths=[], domain=None)
            ref_calls = [
                c for c in fake.calls
                if c[1] == "/login/oauth/access_token" and (c[3] or {}).get("grant_type") == "refresh_token"
            ]
            check("second PR auto-refreshes without client_secret and opens PR #42 directly",
                  res2["state"] == "sent" and res2["number"] == 42 and res2["author"] == ADA_LOGIN
                  and len(ref_calls) == 1
                  and "client_secret" not in ref_calls[0][3]
                  and ref_calls[0][3]["client_id"] == CLIENT_ID
                  and ref_calls[0][3]["refresh_token"] == old_rt,
                  repr((res2, ref_calls)))
            new_rt = gh.load()["user_grants"][CLIENT_ID]["refresh_token"]
            check("refresh token rotated and saved atomically",
                  bool(new_rt) and new_rt != old_rt, repr((old_rt, new_rt)))

            # ---------------------------------------------------------------
            # 4. Transient HTTP 500 on refresh keeps stored grant intact &
            #    falls back to compare URL cleanly (no wipe!)
            # ---------------------------------------------------------------
            fake_clock[0] += 8 * 3600 + 60
            d_now = gh.load()
            d_now["user"]["token_expires_at"] = gh.iso(clock() + 28800)
            gh.save(d_now)
            fake.refresh_fail_mode = "http_500"
            p3 = delivery.save(prc.prepare(
                title="Third clean fix",
                body="Third change.",
                commits=[c3],
                repo_dir=src,
                names=[], paths=[], domain=None,
            ), topic="report:df-3")
            res3 = delivery.send_pr(p3["id"], True, names=[], paths=[], domain=None)
            check("transient 500 during refresh preserves user_grant and falls back to compare URL",
                  res3["state"] == "pushed" and res3["grant_required"] is False
                  and bool(res3["compare_url"])
                  and CLIENT_ID in (gh.load().get("user_grants") or {}),
                  repr(res3))
            fake.refresh_fail_mode = None

            # Retry Send on p3 now that GitHub recovered -> opens without re-pushing!
            res3_retry = delivery.send_pr(p3["id"], True, names=[], paths=[], domain=None)
            check("retry Send after transient error refreshes grant and opens PR #43 directly",
                  res3_retry["state"] == "sent" and res3_retry["number"] == 43,
                  repr(res3_retry))

            # ---------------------------------------------------------------
            # 5. Revoked grant (HTTP 401 on POST /pulls + bad_refresh_token)
            #    clears dead grant, keeps pushed branch, re-prompts Device Flow
            # ---------------------------------------------------------------
            cur_tok = gh.load()["user_grants"][CLIENT_ID]["token"]
            fake.grant_tokens[cur_tok]["revoked"] = True
            fake.refresh_fail_mode = "bad_refresh_token"
            p4 = delivery.save(prc.prepare(
                title="Fourth clean fix",
                body="Fourth change.",
                commits=[c4],
                repo_dir=src,
                names=[], paths=[], domain=None,
            ), topic="report:df-4")
            res4 = delivery.send_pr(p4["id"], True, names=[], paths=[], domain=None)
            fake.refresh_fail_mode = None
            check("revoked token clears dead grant and starts renewal Device Flow (nothing lost)",
                  res4["state"] == "pushed" and res4["grant_required"] is True
                  and res4["grant_reason"] == "revoked"
                  and CLIENT_ID not in (gh.load().get("user_grants") or {})
                  and bool(res4["compare_url"]),
                  repr(res4))

            # Wrong GitHub account approves -> rejected, NOT saved!
            dc2 = f"dc_secret_server_only_{fake.device_seq:04d}"
            wrong_pair = fake.mint_grant_pair("bob-other")
            fake.poll_queues[dc2] = [wrong_pair]
            fake_clock[0] += 5
            pol_wrong = delivery.poll_pr_grant(p4["id"], res4["device_grant"]["flow_id"])
            check("wrong GitHub account authorization is rejected and NOT stored",
                  pol_wrong["grant_status"] == "wrong_account"
                  and pol_wrong["got_login"] == "bob-other"
                  and pol_wrong["expected_login"] == ADA_LOGIN
                  and CLIENT_ID not in (gh.load().get("user_grants") or {}),
                  repr(pol_wrong))

            # Bot-typed actor is rejected and never stored or used to open PRs
            g_bot = delivery.start_pr_grant(p4["id"], force_new=True, reason="revoked")
            bot_pair = fake.mint_grant_pair("loam-contributions[bot]", user_type="Bot")
            fake.poll_queues[f"dc_secret_server_only_{fake.device_seq:04d}"] = [bot_pair]
            fake_clock[0] += 5
            pol_bot = delivery.poll_pr_grant(p4["id"], g_bot["device_grant"]["flow_id"])
            check("bot actor authorization is rejected (invalid_actor) and NOT stored",
                  pol_bot["grant_status"] == "error"
                  and pol_bot.get("error_code") == "invalid_actor"
                  and CLIENT_ID not in (gh.load().get("user_grants") or {}),
                  repr(pol_bot))

            # Start fresh code -> test expired_token -> start fresh -> test access_denied
            g_exp = delivery.start_pr_grant(p4["id"], force_new=True, reason="revoked")
            fake.poll_queues[f"dc_secret_server_only_{fake.device_seq:04d}"] = [{"error": "expired_token"}]
            fake_clock[0] += 5
            pol_exp = delivery.poll_pr_grant(p4["id"], g_exp["device_grant"]["flow_id"])
            check("expired_token cleans up flow and keeps compare URL",
                  pol_exp["grant_status"] == "expired" and bool(pol_exp["compare_url"]), repr(pol_exp))

            g_den = delivery.start_pr_grant(p4["id"], force_new=True, reason="revoked")
            fake.poll_queues[f"dc_secret_server_only_{fake.device_seq:04d}"] = [{"error": "access_denied"}]
            fake_clock[0] += 5
            pol_den = delivery.poll_pr_grant(p4["id"], g_den["device_grant"]["flow_id"])
            check("access_denied cleans up flow and keeps compare URL",
                  pol_den["grant_status"] == "denied" and bool(pol_den["compare_url"]), repr(pol_den))

            # Start fresh -> approve as ada-sample with fork_collab 422 retry!
            fake.require_maintainer_modify_false = True
            g_ok4 = delivery.start_pr_grant(p4["id"], force_new=True, reason="revoked")
            minted4 = fake.mint_grant_pair(ADA_LOGIN)
            fake.poll_queues[f"dc_secret_server_only_{fake.device_seq:04d}"] = [minted4]
            fake_clock[0] += 5
            pol_ok4 = delivery.poll_pr_grant(p4["id"], g_ok4["device_grant"]["flow_id"])
            fake.require_maintainer_modify_false = False
            check("422 fork_collab retries once with maintainer_can_modify=False and opens PR #44",
                  pol_ok4["grant_status"] == "authorized" and pol_ok4["state"] == "sent"
                  and pol_ok4["number"] == 44
                  and fake.prs[44]["maintainer_can_modify"] is False,
                  repr((pol_ok4, fake.prs.get(44))))

            # ---------------------------------------------------------------
            # 6. --update N --reply posts comment as owner via user_grant;
            #    when grant is missing, pushes fast-forward AND posts reply
            #    automatically once Device Flow finishes!
            # ---------------------------------------------------------------
            # First test with valid grant -> posts immediately
            upd1 = delivery.save(prc.prepare(
                updates_pr=41,
                body="Handle empty buffer.",
                reply="Handled the empty-buffer edge case — thanks for reviewing!",
                commits=[c_upd],
                repo_dir=src,
                names=[], paths=[], domain=None,
            ), topic="report:df-upd1")
            # Clear grant to test the inline reply grant path end-to-end!
            gh.clear_user_grant(CLIENT_ID)
            res_u = delivery.send_pr(upd1["id"], True, names=[], paths=[], domain=None)
            check("--update 41 --reply without grant pushes branch and starts reply Device Flow",
                  res_u["state"] == "sent" and res_u["updated"] is True
                  and res_u["reply"]["state"] == "manual"
                  and res_u["reply"].get("needs_grant") is True
                  and res_u["grant_required"] is True
                  and res_u["device_grant"]["purpose"] == "reply",
                  repr(res_u))

            minted_r = fake.mint_grant_pair(ADA_LOGIN)
            fake.poll_queues[f"dc_secret_server_only_{fake.device_seq:04d}"] = [minted_r]
            fake_clock[0] += 5
            pol_r = delivery.poll_pr_grant(upd1["id"], res_u["device_grant"]["flow_id"])
            check("completing reply Device Flow posts comment as owner (never a bot)",
                  pol_r["grant_status"] == "authorized"
                  and pol_r["reply"]["state"] == "posted"
                  and pol_r["reply"]["author"] == ADA_LOGIN
                  and len(fake.comments) == 1
                  and fake.comments[0]["user"]["login"] == ADA_LOGIN,
                  repr((pol_r, fake.comments)))

            # ---------------------------------------------------------------
            # 7. Valid grant that still receives HTTP 403 does NOT loop into
            #    Device Flow — falls back to compare URL cleanly!
            # ---------------------------------------------------------------
            gh.clear_user_grant(CLIENT_ID)
            forbid_pair = fake.mint_grant_pair(ADA_LOGIN, forbid_pr=True)
            d_now = gh.load()
            d_now["user_grants"] = {
                CLIENT_ID: {
                    "client_id": CLIENT_ID,
                    "repo": "loamhq/loam",
                    "login": ADA_LOGIN,
                    "token": forbid_pair["access_token"],
                    "token_expires_at": gh.iso(clock() + 28800),
                    "refresh_token": forbid_pair["refresh_token"],
                    "refresh_expires_at": gh.iso(clock() + 15897600),
                    "authorized_at": gh.iso(clock()),
                }
            }
            gh.save(d_now)
            p5 = delivery.save(prc.prepare(
                title="Fifth clean fix",
                body="Fifth change.",
                commits=[c5],
                repo_dir=src,
                names=[], paths=[], domain=None,
            ), topic="report:df-5")
            res5 = delivery.send_pr(p5["id"], True, names=[], paths=[], domain=None)
            check("HTTP 403 on valid user_grant falls back to compare URL without re-auth loop",
                  res5["state"] == "pushed" and res5["grant_required"] is False
                  and res5.get("api_status") == 403
                  and bool(res5["compare_url"])
                  and CLIENT_ID in (gh.load().get("user_grants") or {}),
                  repr(res5))

            # ---------------------------------------------------------------
            # 8. device_flow_disabled (HTTP 400) degrades gracefully to compare URL
            # ---------------------------------------------------------------
            gh.clear_user_grant(CLIENT_ID)
            fake.device_flow_enabled = False
            c6 = make_commit(src, "sixth.py", "SIXTH = 1\n", "Sixth clean fix")
            p6 = delivery.save(prc.prepare(
                title="Sixth clean fix",
                body="Sixth change.",
                commits=[c6],
                repo_dir=src,
                names=[], paths=[], domain=None,
            ), topic="report:df-6")
            res6 = delivery.send_pr(p6["id"], True, names=[], paths=[], domain=None)
            check("400 device_flow_disabled never loses push and falls back to compare URL",
                  res6["state"] == "pushed" and res6["grant_required"] is False
                  and res6.get("grant_unavailable") == "device_flow_disabled"
                  and bool(res6["compare_url"]),
                  repr(res6))
            fake.device_flow_enabled = True

            # ---------------------------------------------------------------
            # 9. Expired 6-month refresh token clears grant & starts renewal
            # ---------------------------------------------------------------
            exp_pair = fake.mint_grant_pair(ADA_LOGIN)
            d_now = gh.load()
            d_now["user_grants"] = {
                CLIENT_ID: {
                    "client_id": CLIENT_ID,
                    "repo": "loamhq/loam",
                    "login": ADA_LOGIN,
                    "token": exp_pair["access_token"],
                    "token_expires_at": gh.iso(clock() - 100),
                    "refresh_token": exp_pair["refresh_token"],
                    "refresh_expires_at": gh.iso(clock() - 10),
                    "authorized_at": gh.iso(clock() - 16_000_000),
                }
            }
            gh.save(d_now)
            err_reason = None
            try:
                gh.user_grant_token(CLIENT_ID, expected_login=ADA_LOGIN)
            except gh.GrantError as exc:
                err_reason = exc.reason
            check("expired 6-month refresh token raises GrantError(expired) and clears store",
                  err_reason == "expired" and CLIENT_ID not in (gh.load().get("user_grants") or {}),
                  repr(err_reason))

            # ---------------------------------------------------------------
            # 10. Broker thread_card_report actions (send -> grant_poll ->
            #     SSE card.updated + inline-cards.json persistence, cancel)
            # ---------------------------------------------------------------
            c7 = make_commit(src, "seventh.py", "SEVENTH = 1\n", "Broker flow test fix")
            p7 = delivery.save(prc.prepare(
                title="Broker flow test fix",
                body="Tests broker card actions end-to-end.",
                commits=[c7],
                repo_dir=src,
                names=[], paths=[], domain=None,
            ), topic="report:df-broker")

            async def run_broker():
                loader = importlib.machinery.SourceFileLoader("broker_df_test", str(AGENTS / "bin" / "session-broker"))
                spec = importlib.util.spec_from_loader("broker_df_test", loader)
                bmod = importlib.util.module_from_spec(spec)
                loader.exec_module(bmod)

                published: list[tuple[str, dict]] = []

                class _FakeEngine:
                    def publish_card(self, tid, evt):
                        published.append((tid, evt))

                broker = bmod.Server.__new__(bmod.Server)
                broker.threads = _FakeEngine()
                broker._card_app_host = lambda _p: "example.test"
                broker._card_apps_domain = lambda: "example.test"

                trec = threads.create(None, "PR grant test")
                tid = trec["id"]
                threads.update(tid, add=["iris"])
                msg = threads.append(
                    tid, "iris",
                    f"Would you like to offer this to Loam?\n\n{p7['card']}\n",
                )
                cid = f"{msg['id']}:0"

                async def call(method: str, body: dict | None = None):
                    w = _FakeWriter()
                    await broker.thread_card_report(method, tid, cid, body or {}, w)
                    return w.parsed()

                st_g, bg = await call("GET")
                check("broker GET PR card reports pr_app_configured=True, has_upstream_grant=False",
                      st_g == 200 and bg["state"] == "open"
                      and bg["pr_app_configured"] is True
                      and bg["has_upstream_grant"] is False,
                      repr((st_g, bg.get("state"), bg.get("pr_app_configured"))))

                st_s, bs = await call("POST", {"action": "send"})
                check("broker POST send returns state=pushed with device_grant (no device_code)",
                      st_s == 200 and bs["state"] == "pushed" and bs["grant_required"] is True
                      and bool((bs.get("device_grant") or {}).get("flow_id"))
                      and "device_code" not in (bs.get("device_grant") or {}),
                      repr((st_s, bs.get("state"), bs.get("device_grant"))))

                # Cancel drops flow cleanly and keeps compare URL
                fid_a = bs["device_grant"]["flow_id"]
                st_x, bx = await call("POST", {"action": "grant_cancel", "flow_id": fid_a})
                check("broker POST grant_cancel clears flow and keeps pushed card",
                      st_x == 200 and bx["cancelled"] is True and bx["device_grant"] is None
                      and bx["state"] == "pushed", repr((st_x, bx.get("cancelled"))))

                # Restart via grant_start -> poll pending -> poll authorized -> SSE + answered!
                st_r, br = await call("POST", {"action": "grant_start", "purpose": "pr"})
                fid_b = (br.get("device_grant") or {}).get("flow_id")
                check("broker POST grant_start issues fresh code",
                      st_r == 200 and br["grant_required"] is True and bool(fid_b), repr((st_r, br.get("device_grant"))))

                minted_b = fake.mint_grant_pair(ADA_LOGIN)
                fake.poll_queues[f"dc_secret_server_only_{fake.device_seq:04d}"] = [
                    {"error": "authorization_pending"},
                    minted_b,
                ]
                fake_clock[0] += 5
                st_p1, bp1 = await call("POST", {"action": "grant_poll", "flow_id": fid_b})
                check("broker POST grant_poll returns pending",
                      st_p1 == 200 and bp1["grant_status"] == "pending", repr((st_p1, bp1.get("grant_status"))))

                fake_clock[0] += 5
                st_p2, bp2 = await call("POST", {"action": "grant_poll", "flow_id": fid_b})
                check("broker POST grant_poll opens PR #45, marks card answered, publishes SSE",
                      st_p2 == 200 and bp2["grant_status"] == "authorized"
                      and bp2["state"] == "sent" and bp2["pr_number"] == 45
                      and bp2["card_state"]["status"] == "answered"
                      and bp2["card_state"]["kind"] == "report_sent"
                      and bp2["card_state"]["pr_number"] == 45
                      and len(published) >= 2,
                      repr((st_p2, bp2.get("grant_status"), bp2.get("state"), bp2.get("pr_number"))))

                # Verify card_state carries reply metadata across reloads in loam_cards
                st_reply = cards.mark_inline_answered(
                    tid, f"{msg['id']}:9",
                    kind="report_sent",
                    summary="Pull request updated",
                    extra={
                        "report_id": upd1["id"],
                        "pr_url": "https://github.com/loamhq/loam/pull/41",
                        "pr_number": 41,
                        "pr_state": "updated",
                        "updated": True,
                        "reply": {"state": "posted", "url": "https://github.com/loamhq/loam/pull/41#issuecomment-901"},
                    },
                )
                loaded_states = cards.thread_card_states(tid)
                saved_reply = (loaded_states.get(f"{msg['id']}:9") or {}).get("reply")
                check("loam_cards persists reply/updated/pr_number in inline-cards.json",
                      st_reply.get("updated") is True
                      and isinstance(saved_reply, dict)
                      and saved_reply.get("state") == "posted",
                      repr(loaded_states.get(f"{msg['id']}:9")))

            asyncio.run(run_broker())

            # ---------------------------------------------------------------
            # 11. daily_check rotates due user_grant quietly without warnings;
            #     forget_account(personal) clears user_grants & device_flows
            # ---------------------------------------------------------------
            before_rot = gh.load()["user_grants"][CLIENT_ID]["refresh_token"]
            fake_clock[0] += 8 * 3600 + 60
            gh.refresh_user_grants_quietly()
            after_rot = gh.load()["user_grants"][CLIENT_ID]["refresh_token"]
            check("refresh_user_grants_quietly rotates due refresh token",
                  bool(after_rot) and after_rot != before_rot, repr((before_rot, after_rot)))

            gh.forget_account(ADA_LOGIN)
            check("forget_account(personal) removes integration store including user_grants",
                  not gh.STORE_PATH.exists() or not gh.load().get("user_grants"))

            inst_token_calls = [c for c in fake.calls if "/access_tokens" in c[1]]
            check("no installation or bot token ever requested or used to open a PR or reply",
                  len(inst_token_calls) == 0
                  and all(
                      pr["user"]["type"] == "User" and not pr["user"]["login"].endswith("[bot]")
                      for pr in fake.prs.values()
                  )
                  and all(
                      cm["user"]["type"] == "User" and not cm["user"]["login"].endswith("[bot]")
                      for cm in fake.comments
                  ),
                  repr((inst_token_calls, fake.prs, fake.comments)))

        finally:
            gh.STORE_DIR, gh.STORE_PATH, gh.LOCK_PATH, gh.CHECKED_PATH, gh.API, gh.WEB, gh.now = orig_gh
            prc.REMOTE_BASE, prc.FORK_READY_TRIES, prc.FORK_READY_WAIT_S, prc.DEFAULT_PR_APP_CLIENT_ID = orig_prc
            lc.get = orig_get
            srv.shutdown()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n{'OK' if fails == 0 else 'FAILED'}: {fails} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
