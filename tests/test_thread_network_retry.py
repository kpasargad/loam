#!/usr/bin/env python3
"""Exercise real session journals and thread dispatches with fake providers."""

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import loam_broker as cfg
import loam_opencode as opencode
import loam_provider_session as ps
import loam_thread_engine as engine_mod
import loam_thread_inputs as inputs
import loam_threads as threads

RESET = "Cannot connect to API: ECONNRESET: The socket connection was closed unexpectedly"


class FakeOpenCode(ps.OpenCodeSession):
    def __init__(self, agent, model, scripts):
        super().__init__(agent, model=model)
        self.thread_id = "ses_fixture"
        self._oc = opencode.Translator(self.id, self.thread_id)
        self.state = "running"
        self.proc = SimpleNamespace(returncode=None)
        self.scripts = scripts
        self.prompts = []
        self.aborts = 0
        self._sse_queue = asyncio.Queue()
        self.stdout_task = asyncio.create_task(self._pump_sse())

    def frame(self, kind, **data):
        self._sse_queue.put_nowait({"type": kind, "data": {"sessionID": self.thread_id, **data}})

    async def _request(self, method, path, body=None, timeout=None):
        assert method == "POST"
        if path == f"/api/session/{self.thread_id}/model":
            return
        assert path == f"/api/session/{self.thread_id}/prompt"
        self.prompts.append(body)
        outcome = self.scripts.pop(0)
        if outcome == "quota":
            self.frame("session.retry.scheduled", attempt=1,
                       error={"message": "insufficient_quota HTTP 503"})
        elif outcome == "after tool":
            self.frame("session.tool.called", id="call-1", input={"message": "fixture"})
            self.frame("session.tool.success", id="call-1", output="done")
            self.frame("session.execution.failed", error={"message": RESET})
        elif outcome in ("network", "partial network"):
            if outcome == "partial network":
                self.frame("session.text.ended", assistantMessageID="msg_partial", text="Partial draft.")
            for attempt in range(1, 4):
                self.frame("session.retry.scheduled", attempt=attempt, error={"message": RESET})
            self.frame("session.execution.failed", error={"message": RESET})
        else:
            self.frame("session.text.ended", assistantMessageID="msg_fixture", text="Fixture reply.")
            self.frame("session.execution.succeeded")

    async def _http(self, method, path, body=None, timeout=None):
        assert (method, path) == ("POST", f"/api/session/{self.thread_id}/interrupt")
        self.aborts += 1
        return 200, True

    async def _reap(self):
        self.state = "exited"



class FakeClaude(ps.Session):
    def __init__(self, agent, model, scripts):
        super().__init__(agent, model=model)
        self.state = "running"
        self.proc = SimpleNamespace(returncode=None, stdin=object())
        self.scripts = scripts
        self.prompts = []

    async def send_raw(self, obj):
        self.prompts.append(obj)

        async def play(outcome):
            if outcome == "network":
                await self._handle({"type": "system", "subtype": "api_retry",
                                    "error": "connection_error"})
                await self._handle({"type": "assistant", "error": "unknown", "message": {
                    "model": "<synthetic>", "content": [{"type": "text",
                                                       "text": "API Error: Connection error."}]}})
                await self._handle({"type": "result", "subtype": "error_during_execution",
                                    "is_error": True, "errors": ["API Error: Connection error."]})
            else:
                await self._handle({"type": "assistant", "message": {
                    "model": self.model, "content": [{"type": "text", "text": "Fixture reply."}]}})
                await self._handle({"type": "result", "subtype": "success", "num_turns": 1})

        asyncio.get_running_loop().call_soon(asyncio.create_task, play(self.scripts.pop(0)))


class FakeBroker:
    stopping = False

    def __init__(self, scripts):
        self.sessions = {}
        self.scripts = scripts

    def load(self, sid):
        return self.sessions[sid]

    async def start_session(self, agent, sid=None, resume=False, provider=None,
                            model=None, effort=None):
        if sid:
            return self.load(sid)
        factory = FakeOpenCode if provider == "opencode" else FakeClaude
        session = factory(agent, model, self.scripts)
        self.sessions[session.id] = session
        return session

    async def close(self):
        for session in self.sessions.values():
            if session.stdout_task:
                session._sse_queue.put_nowait(None)
                await session.stdout_task


async def noop(*args):
    pass


def worker(broker):
    eng = engine_mod.ThreadEngine(broker)
    eng._memory_pins = noop
    eng.summary_due = lambda *_, **__: None
    return eng


async def until(predicate, timeout=3):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(.001)


async def check_turn(label, scripts, *, provider="opencode", mark=None, detail=None,
                     recover=False, aborts=None, attempts=None):
    broker = FakeBroker(scripts)
    eng = worker(broker)
    thread = threads.create("ada", label)["id"]
    threads.update(thread, engines={"ada": provider})
    key = (thread, "ada")
    eng.post_person(thread, "Original request.")
    try:
        if recover:
            await until(lambda: (inputs.items(*key)[0].get("dispatch") or {}).get("network_retry"))
            eng.workers[key].cancel()
            await asyncio.gather(eng.workers[key], return_exceptions=True)
            assert not eng.marks_for(thread)
            eng = worker(broker)
            eng.resume_inputs()
        await until(lambda: eng.workers.get(key) is None or eng.workers[key].done())
        session, = broker.sessions.values()
        replies = [m["text"] for m in threads.read(thread)[1] if m["author"] == "ada"]
        original = [m for m in threads.read(thread)[1] if m["text"] == "Original request."]
        assert len(original) == 1 and not inputs.items(*key)
        if mark:
            marks = eng.marks_for(thread)
            found, = marks
            assert found["kind"] == mark and detail in found["error"], marks
            assert not replies, replies
        else:
            assert replies == ["Fixture reply."] and not eng.marks_for(thread), replies
        if aborts is not None:
            assert session.aborts == aborts, session.aborts
        if attempts is not None:
            assert len(session.prompts) == attempts, len(session.prompts)
        receipts = [e["dispatch_id"] for e in session.replay(0)
                    if e.get("type") == "broker.user_message"]
        assert len(receipts) == len(session.prompts) == len(set(receipts)), receipts
        if provider == "opencode" and label.startswith("Network"):
            retries = [e for e in session.replay(0) if e.get("subtype") == "api_retry"]
            assert retries and all(e["message"] == RESET for e in retries)
            assert session.aborts == 0, "early native retries must not trigger an abort"
        print(f"PASS {label} ({len(session.prompts)} provider prompts)")
    finally:
        eng.stop_tail(thread, "ada")
        await broker.close()


async def main():
    # OpenCode may report a reset with Bun’s developer hint appended.
    bun = RESET + ". For more information, pass `verbose: true` in the second argument to fetch()"
    assert engine_mod._network_turn_error("opencode", None, bun, None, None) == RESET + ".", \
        engine_mod._network_turn_error("opencode", None, bun, None, None)
    print("PASS Bun's fetch hint is left out of the network failure text")
    await check_turn("Network recovery through a worker restart", ["partial network", "success"],
                     recover=True, attempts=2)
    with patch.object(engine_mod, "NETWORK_RETRY_WINDOW_S", .09):
        await check_turn("Network failure after backoff and the final retry", ["network"] * 50,
                         mark="network_error", detail="Loam had already retried this turn")
    await check_turn("Claude Code connection error recovers", ["network", "success"],
                     provider="claude-code", attempts=2)
    await check_turn("An action is not replayed after a disconnect", ["after tool"],
                     mark="provider_error", detail="ECONNRESET", attempts=1)
    await check_turn("Account failure takes precedence over HTTP 503", ["quota"],
                     mark="limit", detail="insufficient_quota", aborts=1, attempts=1)


with tempfile.TemporaryDirectory() as tmp:
    folder = Path(tmp)
    workspace = folder / "workspaces" / "ada"
    workspace.mkdir(parents=True)
    (workspace / "agent.json").write_text(json.dumps({"name": "Ada"}))
    (folder / "conversations").mkdir()
    (folder / "sessions").mkdir()
    threads.AI_LABS = cfg.AI_LABS = workspace.parent
    threads.STATE = folder / "state"
    threads.CONVERSATIONS = folder / "conversations"
    cfg.SESSION_DIR = folder / "sessions"
    threads.persona_defaults = lambda _, provider=None: {
        "provider": provider or "opencode",
        "model": "fixture/model" if provider != "claude-code" else "sonnet",
        "effort": None,
    }
    engine_mod._stored_provider_usage = lambda _: None
    with patch.object(engine_mod, "NETWORK_RETRY_DELAYS", (.04, .06)), \
         patch.object(engine_mod, "NETWORK_FINAL_WAIT_S", .01):
        asyncio.run(main())
