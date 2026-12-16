#!/usr/bin/env python3
"""Tests for off-loop execution and single-flight coalescing of GET /v1/threads,
GET /v1/threads/<id>, and GET /v1/plugins in bin/session-broker."""

from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import json
import os
import sys
import threading
import time
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
os.environ["LOAM_USAGE_READS"] = "off"


def _load_broker():
    path = ROOT / "bin" / "session-broker"
    loader = importlib.machinery.SourceFileLoader("session_broker_threads_async_test", str(path))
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


async def _http_req(port: int, token: str, method: str, path: str, body: dict | None = None):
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


def test_threads_listing_off_loop_and_single_flight() -> None:
    print("GET /v1/threads off-loop & single-flight:")
    mod = _load_broker()
    broker = mod.Broker()
    server = mod.Server(broker)

    listing_calls: list[bool] = []
    entered = threading.Event()
    gate = threading.Event()

    orig_ensure = mod.threads_rec.ensure_standing
    orig_listing = mod.threads_rec.listing
    orig_load_state = mod.threads_rec.load_state
    orig_cards = mod.thread_agent_cards

    def fake_ensure():
        return []

    def fake_listing(running=None, archived=False):
        listing_calls.append(bool(archived))
        entered.set()
        gate.wait(5)
        rows = [
            {"id": "t-1", "title": "Alpha", "default": "iris", "icon": None,
             "members": [{"persona": "iris", "engine": "claude-code", "engine_override": None,
                          "model": None, "effort": None, "default_model": None,
                          "default_effort": None, "last_spoke_at": None,
                          "running": False, "busy": False}],
             "last": None, "unread": 0, "pinned": False, "archived": False,
             "locked": [], "pin_first": False, "created": "2026-12-15T00:00:00Z",
             "imported_from": None, "source": None, "branched_from": None,
             "draft": None, "hello": False},
        ]
        if archived:
            rows.append({**rows[0], "id": "t-2", "title": "Archived", "archived": True})
        return rows

    def fake_load_state(name):
        return {}

    def fake_cards():
        return [{"id": "iris", "name": "Iris", "engine": "claude-code"}]

    mod.threads_rec.ensure_standing = fake_ensure
    mod.threads_rec.listing = fake_listing
    mod.threads_rec.load_state = fake_load_state
    mod.thread_agent_cards = fake_cards

    async def exercise():
        srv = await asyncio.start_server(server.handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        try:
            # 1. Start three concurrent GET /v1/threads?archived=1 calls; they must
            #    coalesce into one worker call and NOT block /v1/health on the loop.
            t_req1 = asyncio.create_task(_http_req(port, broker.token, "GET", "/v1/threads?archived=1"))
            await asyncio.to_thread(entered.wait, 2)
            t_req2 = asyncio.create_task(_http_req(port, broker.token, "GET", "/v1/threads?archived=1"))
            t_req3 = asyncio.create_task(_http_req(port, broker.token, "GET", "/v1/threads?archived=1"))

            # While listing is blocked in the thread pool, /up and /v1/owner must answer promptly.
            t0 = time.monotonic()
            h_status, h_body = await _http_req(port, broker.token, "GET", "/up")
            o_status, o_body = await _http_req(port, broker.token, "GET", "/v1/owner")
            h_elapsed = time.monotonic() - t0

            # Give t_req2 and t_req3 a beat to attach to the single-flight task.
            await asyncio.sleep(0.05)
            calls_during_burst = len(listing_calls)
            gate.set()

            r1, r2, r3 = await asyncio.gather(t_req1, t_req2, t_req3)

            # 2. After the flight finishes, a new request must invoke listing() again (no stale cache).
            r4 = await _http_req(port, broker.token, "GET", "/v1/threads?archived=1")
            calls_after_fresh = len(listing_calls)

            # 3. Different archived flag runs separately and returns its own shape.
            r5 = await _http_req(port, broker.token, "GET", "/v1/threads")
            return (h_status, h_body, o_status, h_elapsed, calls_during_burst,
                    r1, r2, r3, r4, calls_after_fresh, r5)
        finally:
            srv.close()
            await srv.wait_closed()

    try:
        (h_status, h_body, o_status, h_elapsed, calls_during_burst,
         r1, r2, r3, r4, calls_after_fresh, r5) = asyncio.run(exercise())
        check("/up and /v1/owner answer promptly while GET /v1/threads is running off-loop",
              (h_status, h_body.get("ok"), o_status, h_elapsed < 0.25), (200, True, 200, True))
        check("3 concurrent GET /v1/threads?archived=1 coalesce into 1 listing call",
              calls_during_burst, 1)
        check("all 3 concurrent callers receive identical 200 payload with decorated rows",
              (r1[0], r2[0], r3[0], r1[1] == r2[1] == r3[1], len(r1[1]["threads"])),
              (200, 200, 200, True, 2))
        check("subsequent GET /v1/threads after flight settles runs fresh (no cache)",
              (r4[0], calls_after_fresh), (200, 2))
        check("GET /v1/threads (archived=0) returns unarchived rows only",
              (r5[0], [t["id"] for t in r5[1]["threads"]]), (200, ["t-1"]))
    finally:
        mod.threads_rec.ensure_standing = orig_ensure
        mod.threads_rec.listing = orig_listing
        mod.threads_rec.load_state = orig_load_state
        mod.thread_agent_cards = orig_cards


def test_thread_detail_off_loop() -> None:
    print("GET /v1/threads/<id> off-loop:")
    mod = _load_broker()
    broker = mod.Broker()
    server = mod.Server(broker)

    entered = threading.Event()
    gate = threading.Event()

    orig_page = mod.threads_rec.page
    orig_mark_seen = mod.threads_rec.mark_seen
    orig_summary = mod.threads_rec.summary
    orig_load_state = mod.threads_rec.load_state
    orig_draft = mod.threads_rec.draft_reply_for
    orig_card_states = mod.loam_cards.thread_card_states
    orig_pending_cards = mod.loam_cards.list_pending_cards
    orig_thread_jobs = mod.activity.thread_jobs

    def fake_page(tid, before=None, limit=50):
        entered.set()
        gate.wait(5)
        return {
            "meta": {"id": tid, "title": "Detail", "default": "iris", "members": ["iris"], "engines": {}},
            "messages": [{"id": "m1", "author": "iris", "at": "2026-12-15T00:00:00Z", "kind": "message", "text": "hi"}],
            "has_more": False,
            "latest_id": "m1",
            "first_unseen_id": None,
        }

    def fake_summary(tid, running=None):
        return {
            "id": tid, "title": "Detail", "default": "iris", "icon": None,
            "members": [{"persona": "iris", "engine": "claude-code", "engine_override": None,
                         "model": None, "effort": None, "default_model": None,
                         "default_effort": None, "last_spoke_at": None,
                         "running": False, "busy": False}],
            "last": None, "unread": 0, "pinned": False, "archived": False,
            "locked": [], "pin_first": False, "created": "2026-12-15T00:00:00Z",
            "imported_from": None, "source": None, "branched_from": None,
            "draft": None, "hello": False,
        }

    mod.threads_rec.page = fake_page
    mod.threads_rec.mark_seen = lambda tid, latest, advance_only=True: False
    mod.threads_rec.summary = fake_summary
    mod.threads_rec.load_state = lambda name: {}
    mod.threads_rec.draft_reply_for = lambda tid: None
    mod.loam_cards.thread_card_states = lambda tid, msgs: {}
    mod.loam_cards.list_pending_cards = lambda thread_id=None, include_inline=False: []
    mod.activity.thread_jobs = lambda tid: []

    async def exercise():
        srv = await asyncio.start_server(server.handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        try:
            t_detail = asyncio.create_task(_http_req(port, broker.token, "GET", "/v1/threads/t-1"))
            await asyncio.to_thread(entered.wait, 2)
            t0 = time.monotonic()
            h_status, h_body = await _http_req(port, broker.token, "GET", "/up")
            h_elapsed = time.monotonic() - t0
            gate.set()
            d_status, d_body = await t_detail
            return h_status, h_body, h_elapsed, d_status, d_body
        finally:
            srv.close()
            await srv.wait_closed()

    try:
        h_status, h_body, h_elapsed, d_status, d_body = asyncio.run(exercise())
        check("/up answers promptly while GET /v1/threads/<id> is running off-loop",
              (h_status, h_body.get("ok"), h_elapsed < 0.25), (200, True, True))
        check("GET /v1/threads/<id> returns full expected detail payload",
              (d_status, d_body["thread"]["id"], len(d_body["messages"]), d_body["latest_id"]),
              (200, "t-1", 1, "m1"))
    finally:
        mod.threads_rec.page = orig_page
        mod.threads_rec.mark_seen = orig_mark_seen
        mod.threads_rec.summary = orig_summary
        mod.threads_rec.load_state = orig_load_state
        mod.threads_rec.draft_reply_for = orig_draft
        mod.loam_cards.thread_card_states = orig_card_states
        mod.loam_cards.list_pending_cards = orig_pending_cards
        mod.activity.thread_jobs = orig_thread_jobs


def test_plugins_single_flight() -> None:
    print("GET /v1/plugins single-flight:")
    mod = _load_broker()
    broker = mod.Broker()
    server = mod.Server(broker)

    calls = 0
    entered = threading.Event()
    gate = threading.Event()
    orig_listing = mod.loam_plugins.listing

    def fake_plugins_listing():
        nonlocal calls
        calls += 1
        entered.set()
        gate.wait(5)
        return {"plugins": [{"id": "demo", "on": True, "effective": True}]}

    mod.loam_plugins.listing = fake_plugins_listing

    async def exercise():
        srv = await asyncio.start_server(server.handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        try:
            t1 = asyncio.create_task(_http_req(port, broker.token, "GET", "/v1/plugins"))
            await asyncio.to_thread(entered.wait, 2)
            t2 = asyncio.create_task(_http_req(port, broker.token, "GET", "/v1/plugins"))
            t3 = asyncio.create_task(_http_req(port, broker.token, "GET", "/v1/plugins"))
            await asyncio.sleep(0.05)
            during = calls
            gate.set()
            r1, r2, r3 = await asyncio.gather(t1, t2, t3)
            r4 = await _http_req(port, broker.token, "GET", "/v1/plugins")
            return during, r1, r2, r3, r4, calls
        finally:
            srv.close()
            await srv.wait_closed()

    try:
        during, r1, r2, r3, r4, after = asyncio.run(exercise())
        check("3 concurrent GET /v1/plugins share 1 listing() call", during, 1)
        check("all 3 callers receive 200 with identical plugin list",
              (r1[0], r2[0], r3[0], r1[1] == r2[1] == r3[1]), (200, 200, 200, True))
        check("subsequent GET /v1/plugins after flight settles runs fresh (no cache)",
              (r4[0], after), (200, 2))
    finally:
        mod.loam_plugins.listing = orig_listing


def main() -> int:
    test_threads_listing_off_loop_and_single_flight()
    test_thread_detail_off_loop()
    test_plugins_single_flight()
    print(f"\nFAILURES: {results.count(False)}")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
