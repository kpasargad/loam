#!/usr/bin/env python3
"""Tests for browser launch timeline storage, CLI formatting, broker route,
and local /v1/providers concurrency/caching fixes."""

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
import time
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
os.environ["LOAM_USAGE_READS"] = "off"

import loam_antigravity as agy  # noqa: E402
import loam_broker as cfg  # noqa: E402
import loam_codex as codex  # noqa: E402
import loam_launches as launches  # noqa: E402
import loam_opencode as opencode  # noqa: E402
import loam_provider_usage as usage_store  # noqa: E402


def _load_broker():
    path = ROOT / "bin" / "session-broker"
    loader = importlib.machinery.SourceFileLoader("session_broker_launches_test", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


results: list[bool] = []


def check(label: str, got, want=True) -> None:
    ok = got == want
    results.append(ok)
    mark = "PASS" if ok else "FAIL"
    print(f"  [{mark}] {label}")
    if not ok:
        print(f"         got:  {got!r}")
        print(f"         want: {want!r}")


def sample_payload(device: str = "phone", tappable_ms: float = 1200.0, providers_in_flight: bool = True) -> dict:
    return {
        "v": 1,
        "reason": "tappable",
        "device": device,
        "viewport": {"w": 390 if device == "phone" else 1440, "h": 844 if device == "phone" else 960, "dpr": 2},
        "standalone": device == "phone",
        "connection": {"effective_type": "4g", "type": "cellular" if device == "phone" else "wifi", "rtt_ms": 50, "downlink_mbps": 10.5, "save_data": False},
        "path": "/?secret=nope&thread=t-1#frag",
        "screen": "chats",
        "app_version": "0.2.99",
        "message_content": "MUST BE STRIPPED",
        "cookies": "MUST BE STRIPPED",
        "navigation": {
            "type": "navigate",
            "protocol": "h2",
            "ttfb_ms": 42.34,
            "response_ms": 51.0,
            "dom_interactive_ms": 180.5,
            "first_contentful_paint_ms": 210.0,
            "transfer_size": 2400,
            "decoded_size": 4100,
            "cached": False,
        },
        "marks": {
            "boot_script_ms": 170.0,
            "script_start_ms": 380.2,
            "first_screen_drawn_ms": 410.0,
            "making_room_gone_ms": tappable_ms - 20.0,
            "chat_list_shown_ms": tappable_ms - 18.0,
            "list_tappable_ms": tappable_ms,
            "sent_ms": tappable_ms + 1.5,
        },
        "resources": [
            {
                "name": "https://example.test/api/threads?archived=1&token=xyz",
                "kind": "api",
                "initiator": "fetch",
                "start_ms": 415.0,
                "duration_ms": tappable_ms - 440.0,
                "transfer_size": 45000,
                "decoded_size": 190000,
                "cached": False,
                "cache": "miss",
                "status": 200,
                "protocol": "h2",
            },
            {
                "name": "/app.js",
                "kind": "script",
                "initiator": "script",
                "start_ms": 60.0,
                "duration_ms": 12.0,
                "transfer_size": 0,
                "decoded_size": 85000,
                "cached": True,
                "cache": "hit",
                "status": 200,
            },
            {
                "name": "/api/plugins/comments/files/page/main.js?v=123",
                "kind": "plugin",
                "initiator": "script",
                "start_ms": 420.0,
                "duration_ms": 95.0,
                "transfer_size": 210,
                "decoded_size": 12000,
                "cached": False,
                "cache": "revalidated",
                "status": 304,
            },
        ],
        "in_flight": [{"name": "/api/providers?agent=iris", "start_ms": 416.0, "elapsed_ms": tappable_ms - 416.0}] if providers_in_flight else [],
    }


def test_store_and_cli(tmp: Path) -> None:
    print("Store, sanitization, retention, and CLI:")
    log_path = tmp / "launches.jsonl"

    rec = launches.record(sample_payload("phone", 1100.0), path=log_path, limit=5)
    check("id is generated", rec["id"].startswith("ln-"), True)
    check("message_content and cookies are stripped",
          ("message_content" not in rec, "cookies" not in rec), (True, True))
    check("path strips query and fragment", rec["path"], "/")
    check("resource URL strips query string",
          [r["name"] for r in rec["resources"]],
          ["/app.js", "external:example.test/api/threads", "/api/plugins/comments/files/page/main.js"])
    check("in_flight strips query string", rec["in_flight"][0]["name"], "/api/providers")
    check("file permissions are 0600", stat.S_IMODE(log_path.stat().st_mode), 0o600)

    # Ring buffer retention
    for i in range(7):
        launches.record(sample_payload("desktop" if i % 2 else "phone", 800.0 + i * 100.0), path=log_path, limit=5)
    stored = launches.read_launches(path=log_path)
    check("ring buffer keeps only last limit launches", len(stored), 5)
    check("oldest entries were evicted",
          [r["marks"]["list_tappable_ms"] for r in stored],
          [1000.0, 1100.0, 1200.0, 1300.0, 1400.0])

    phones = launches.read_launches(path=log_path, device="phone")
    desktops = launches.read_launches(path=log_path, device="desktop")
    check("device filter separates phone and desktop",
          (len(phones), len(desktops)), (3, 2))

    # Percentile & summary math
    summary = launches.summarize(stored)
    tappable_step = next(s for s in summary["steps"] if s["key"] == "list_tappable_ms")
    check("summary median and p90 match linear interpolation",
          (tappable_step["p50_ms"], tappable_step["p90_ms"]), (1200.0, 1360.0))

    # CLI output via `bin/loam launches`
    res = subprocess.run(
        [str(ROOT / "bin" / "loam"), "launches", "2", "--path", str(log_path)],
        capture_output=True, text=True, check=False,
    )
    check("`loam launches 2` exits 0", res.returncode, 0)
    check("CLI output includes Summary, median/p90 header, and waterfalls",
          all(s in res.stdout for s in ("Summary (", "p50", "p90", "List tappable", "Launch ", "in-flight")),
          True)
    res_json = subprocess.run(
        [str(ROOT / "bin" / "loam"), "launches", "2", "--device", "phone", "--json", "--path", str(log_path)],
        capture_output=True, text=True, check=False,
    )
    parsed = json.loads(res_json.stdout)
    check("`loam launches --device phone --json` returns filtered JSON array",
          (res_json.returncode, len(parsed), all(r["device"] == "phone" for r in parsed)),
          (0, 2, True))


def test_broker_route(tmp: Path) -> None:
    print("Broker POST /v1/launches route:")
    broker_mod = _load_broker()
    log_path = tmp / "broker-launches.jsonl"
    saved_env = os.environ.get("LOAM_LAUNCHES_PATH")
    os.environ["LOAM_LAUNCHES_PATH"] = str(log_path)

    async def exercise():
        server = broker_mod.Server(broker_mod.Broker())
        token = server.broker.token
        srv = await asyncio.start_server(server.handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        try:
            async def req(method: str, path: str, body: dict | None = None):
                r, w = await asyncio.open_connection("127.0.0.1", port)
                raw = json.dumps(body).encode() if body is not None else b""
                headers = [
                    f"{method} {path} HTTP/1.1",
                    "Host: 127.0.0.1",
                    f"Authorization: Bearer {token}",
                    "Connection: close",
                ]
                if body is not None:
                    headers.append("Content-Type: application/json")
                    headers.append(f"Content-Length: {len(raw)}")
                w.write(("\r\n".join(headers) + "\r\n\r\n").encode() + raw)
                await w.drain()
                resp = await r.read()
                w.close()
                head, _, payload = resp.partition(b"\r\n\r\n")
                status = int(head.split(b" ", 2)[1])
                return status, json.loads(payload.decode() or "{}")

            st_post, body_post = await req("POST", "/v1/launches", sample_payload("desktop", 920.0))
            st_get, _ = await req("GET", "/v1/launches")
            return st_post, body_post, st_get
        finally:
            srv.close()
            await srv.wait_closed()

    try:
        st_post, body_post, st_get = asyncio.run(exercise())
        check("POST /v1/launches answers 201 with id",
              (st_post, body_post.get("ok"), str(body_post.get("id", "")).startswith("ln-")),
              (201, True, True))
        check("GET /v1/launches answers 405", st_get, 405)
        rows = launches.read_launches(path=log_path)
        check("POST /v1/launches persists record to state store",
              (len(rows), rows[0]["marks"]["list_tappable_ms"]), (1, 920.0))
    finally:
        if saved_env is None:
            os.environ.pop("LOAM_LAUNCHES_PATH", None)
        else:
            os.environ["LOAM_LAUNCHES_PATH"] = saved_env


def test_provider_optimizations(tmp: Path) -> None:
    print("Provider /v1/providers local optimizations:")

    # 1. Refresh.on_fetch skips inline block when kept() already exists on disk
    os.environ.pop("LOAM_USAGE_READS", None)
    try:
        gate = threading.Event()
        called: list[str] = []

        def slow_read(name: str):
            def fn():
                gate.wait(5)
                called.append(name)
                return {"provider": name, "source": "read"}
            return fn

        refresh = usage_store.Refresh([
            usage_store.Reader("p1", observe=lambda e: None, kept=lambda: {"source": "read"}, read=slow_read("p1")),
            usage_store.Reader("p2", observe=lambda e: None, kept=lambda: {"source": "read"}, read=slow_read("p2")),
        ])
        t0 = time.monotonic()
        done = refresh.on_fetch()
        elapsed = time.monotonic() - t0
        check("on_fetch schedules both providers without blocking when kept() exists",
              (sorted(done), elapsed < 0.5), (["p1", "p2"], True))
        gate.set()
        refresh.last_thread.join(5)
        check("...and background thread runs both reads to completion", sorted(called), ["p1", "p2"])
    finally:
        os.environ["LOAM_USAGE_READS"] = "off"

    # 2. Server.providers() builds the four provider rows in parallel
    broker_mod = _load_broker()
    saved_fns = (
        broker_mod.Server.codex_row,
        broker_mod.Server.antigravity_row,
        broker_mod.Server.opencode_row,
        cfg.login_state,
        cfg.read_usage,
        cfg.claude_code_row_login,
        cfg.alias_table,
    )
    try:
        def delayed(payload):
            def fn(*_a, **_kw):
                time.sleep(0.25)
                return payload
            return fn

        broker_mod.Server.codex_row = staticmethod(delayed({"connected": True, "reason": None, "models": [], "efforts": [], "login": {}}))
        broker_mod.Server.antigravity_row = staticmethod(delayed({"connected": True, "reason": None, "models": [], "efforts": [], "login": {}}))
        broker_mod.Server.opencode_row = staticmethod(delayed({"connected": False, "reason": None, "models": [], "efforts": [], "login": {}}))
        cfg.login_state = lambda: {"connected": True, "reason": None, "expires_at": None, "days_left": None, "source": "credentials-file"}
        cfg.read_usage = lambda: None
        cfg.claude_code_row_login = lambda _s=None: {"source": "credentials-file", "account": None}
        cfg.alias_table = delayed({"version": "1.0", "binary": None, "aliases": {}, "best": None})

        srv = broker_mod.Server(broker_mod.Broker())
        t0 = time.monotonic()
        rows = srv.providers()
        dt = time.monotonic() - t0
        check("Server.providers() runs 4 x 0.25s rows in parallel (< 0.6s) and preserves order",
              ([r["id"] for r in rows], dt < 0.6),
              (list(cfg.PROVIDERS), True))
    finally:
        (
            broker_mod.Server.codex_row,
            broker_mod.Server.antigravity_row,
            broker_mod.Server.opencode_row,
            cfg.login_state,
            cfg.read_usage,
            cfg.claude_code_row_login,
            cfg.alias_table,
        ) = saved_fns

    # 3. agy.login_state() background refresh on in-place OAuth token touch + single-flight
    saved_agy = (agy.TOKEN_FILE, agy.ACCOUNT_FILE, agy._probe, agy._login_cache)
    try:
        tok = tmp / "agy-token"
        acct = tmp / "agy-account.json"
        tok.write_text("token-v1", encoding="utf-8")
        acct.write_text('{"account":"sam@example.test"}\n', encoding="utf-8")
        agy.TOKEN_FILE = tok
        agy.ACCOUNT_FILE = acct
        agy._login_cache = None

        probe_calls = 0
        probe_gate = threading.Event()
        probe_entered = threading.Event()

        def fake_probe():
            nonlocal probe_calls
            probe_calls += 1
            probe_entered.set()
            probe_gate.wait(2)
            connected = tok.is_file()
            return {"source": "google-account" if connected else "none",
                    "connected": connected, "reason": None if connected else "no login on the box",
                    "account": "sam@example.test" if connected else None,
                    "plan": None, "expires_at": None, "days_left": None, "models": []}

        agy._probe = fake_probe

        # Two concurrent cold callers share one probe (single-flight).
        out_pair: list[dict] = []
        t1 = threading.Thread(target=lambda: out_pair.append(agy.login_state()))
        t2 = threading.Thread(target=lambda: out_pair.append(agy.login_state()))
        t1.start()
        probe_entered.wait(2)
        t2.start()
        time.sleep(0.05)
        probe_gate.set()
        t1.join(2)
        t2.join(2)
        check("agy.login_state() deduplicates concurrent cold probes into one",
              (probe_calls, len(out_pair), all(r["connected"] for r in out_pair)),
              (1, 2, True))

        # In-place OAuth token refresh (mtime/size change while still present & connected)
        # serves cached state immediately without blocking on _probe().
        probe_gate.clear()
        probe_entered.clear()
        tok.write_text("token-v2-refreshed-longer", encoding="utf-8")
        t0 = time.monotonic()
        st = agy.login_state()
        dt = time.monotonic() - t0
        check("agy.login_state() serves cached connected state immediately on in-place token refresh",
              (st["connected"], dt < 0.2), (True, True))
        probe_gate.set()
        # Wait for background refresh thread to release lock
        time.sleep(0.1)

        # Sign-out (TOKEN_FILE removed) probes synchronously and reports disconnected immediately.
        tok.unlink()
        st_out = agy.login_state()
        check("agy.login_state() probes synchronously when TOKEN_FILE is removed (sign-out)",
              st_out["connected"], False)
    finally:
        agy.TOKEN_FILE, agy.ACCOUNT_FILE, agy._probe, agy._login_cache = saved_agy

    # 4. opencode.login_state() single-flight on concurrent cold probes
    saved_oc = (opencode._probe, opencode._login_cache)
    try:
        opencode._login_cache = None
        oc_calls = 0
        oc_gate = threading.Event()
        oc_entered = threading.Event()

        def fake_oc_probe():
            nonlocal oc_calls
            oc_calls += 1
            oc_entered.set()
            oc_gate.wait(2)
            return {"source": "none", "connected": False, "reason": "none",
                    "account": None, "plan": None, "expires_at": None,
                    "days_left": None, "backends": [], "opencode_providers": [],
                    "models": [], "default_model": None}

        opencode._probe = fake_oc_probe
        outs: list[dict] = []
        t1 = threading.Thread(target=lambda: outs.append(opencode.login_state()))
        t2 = threading.Thread(target=lambda: outs.append(opencode.login_state()))
        t1.start()
        oc_entered.wait(2)
        t2.start()
        time.sleep(0.05)
        oc_gate.set()
        t1.join(2)
        t2.join(2)
        check("opencode.login_state() deduplicates concurrent cold probes into one",
              (oc_calls, len(outs)), (1, 2))
    finally:
        opencode._probe, opencode._login_cache = saved_oc


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="loam-launches-test-"))
    try:
        test_store_and_cli(tmp)
        test_broker_route(tmp)
        test_provider_optimizations(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nFAILURES: {results.count(False)}")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
