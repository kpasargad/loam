#!/usr/bin/env python3
"""Deliver completed jobs to the calling run when it has no thread. Recover pending
deliveries without starting duplicate runs.

Run: python3 tests/test_results.py
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

AGENTS = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="loam-results-"))
os.environ["LOAM_ATTENTION_DIR"] = str(TMP / "attention")
os.environ["LOAM_WAITERS_DIR"] = str(TMP / "waiters")
os.environ["LOAM_LOCK_DIR"] = str(TMP / "locks")
os.environ["LOAM_SCHEDULE_STATE"] = str(TMP / "schedules")
os.environ.pop("LOAM_RESULTS_KICK", None)
sys.path.insert(0, str(AGENTS / "lib"))
import loam_lock  # noqa: E402
import loam_results as lr  # noqa: E402
import loam_session  # noqa: E402
import loam_waiters as w  # noqa: E402

w.LOG = TMP / "deliveries.jsonl"
loam_session.SESSIONS_DIR = TMP / "claude" / "projects"
AGENT = "resultstest"
results: list[bool] = []


def check(label: str, ok: bool, detail="") -> None:
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {label}")
    if not ok and detail != "":
        print(f"      {detail!r}"[:1500])


def load_wake():
    loader = importlib.machinery.SourceFileLoader("wake_results", str(AGENTS / "bin" / "wake"))
    spec = importlib.util.spec_from_loader("wake_results", loader)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CALLS = TMP / "calls.jsonl"
FAKE_CLI = f"""#!/usr/bin/env python3
import json, sys
argv = sys.argv[1:]
with open({str(CALLS)!r}, "a") as fh:
    fh.write(json.dumps(argv) + "\\n")
sid = None
for flag in ("--resume", "--session-id"):
    if flag in argv:
        sid = argv[argv.index(flag) + 1]
if "--resume" in argv and sid.startswith("refused"):
    print("No conversation found with session ID: " + sid)
    sys.exit(1)
print(json.dumps({{"subtype": "success", "result": "", "num_turns": 1,
                  "session_id": sid}}))
"""

ws = TMP / "ai-labs" / AGENT
(ws / "crons").mkdir(parents=True)
vault = TMP / "vault"
(vault / "00_INBOX" / "from-agents").mkdir(parents=True)
(ws / "agent.json").write_text(json.dumps({"name": AGENT, "workspace": str(ws),
                                           "vault": str(vault),
                                           "provider": "claude-code"}))
(ws / "map.md").write_text("Reflect.\n")
(ws / "crons" / "watch.md").write_text("---\nschedule: daily at 09:00\n---\nWATCH-THE-BOX\n")
cli = TMP / "claude-cli"
cli.write_text(FAKE_CLI)
cli.chmod(0o755)

wake = load_wake()
wake.CLAUDE = str(cli)
wake.LOG_DIR = TMP / "logs"
WAKE_LOG = wake.LOG_DIR / f"wake-{AGENT}.jsonl"


def job(job_id: str, finished: str, caller: dict, brief: str = "Do the thing.") -> Path:
    d = TMP / "jobs" / job_id
    d.mkdir(parents=True)
    (d / "brief.md").write_text(f"---\ntitle: Job {job_id[-4:]}\n---\n\n{brief}\n")
    w.register(job_id, "Loam", d, AGENT, caller)
    (d / "result.json").write_text(json.dumps({
        "ok": True, "stage": "done", "outcome": "completed", "finished": finished,
        "landing_state": "landed", "landing": "landed at abc1234",
        "vault_receipt": f"/v/{job_id}.md"}))
    return d


def session_file(sid: str) -> None:
    d = loam_session.SESSIONS_DIR / lr.project_slug(ws)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.jsonl").write_text("{}\n")


def calls() -> list[list[str]]:
    if not CALLS.exists():
        return []
    return [json.loads(x) for x in CALLS.read_text().splitlines()]


def rows() -> list[dict]:
    if not WAKE_LOG.exists():
        return []
    return [json.loads(x) for x in WAKE_LOG.read_text().splitlines()]


def deliveries() -> list[dict]:
    if not w.LOG.exists():
        return []
    return [json.loads(x) for x in w.LOG.read_text().splitlines()]


def prompt(argv: list[str]) -> str:
    return argv[argv.index("-p") + 1]


def appended(argv: list[str]) -> str | None:
    if "--append-system-prompt-file" not in argv:
        return None
    return argv[argv.index("--append-system-prompt-file") + 1]


try:
    # -- 1 and 2: resumed, in order, once each --------------------------------
    cron = {"caller": "cron", "caller_lane": "cron:watch", "caller_session": "sess-cron"}
    session_file("sess-cron")
    job("20261119-100000-0000bbbb", "2026-11-19T18:10:00Z", cron)    # finished second
    job("20261119-100000-0000aaaa", "2026-11-19T18:05:00Z", cron)    # finished first
    seen_lanes: list[str] = []
    real_claude_argv = wake.claude_argv

    def spy_argv(*a, **k):
        # The lane file is a temp file removed after the run: read it now.
        argv = real_claude_argv(*a, **k)
        lf = appended(argv)
        seen_lanes.append(Path(lf).read_text() if lf else "")
        return argv
    wake.claude_argv = spy_argv
    rc = wake.results_main(ws)
    got = calls()
    check("two results, two runs, exit 0", rc == 0 and len(got) == 2, (rc, got))
    check("...oldest verdict first", [("0000aaaa" in prompt(a)) for a in got] == [True, False],
          [prompt(a)[:90] for a in got])
    check("...each resumes the asking session, and names no new one",
          all(a[a.index("--resume") + 1] == "sess-cron" and "--session-id" not in a
              for a in got), got)
    check("...with the cron's own file loaded again",
          all("WATCH-THE-BOX" in t for t in seen_lanes), seen_lanes)
    first = prompt(got[0])
    check("...its input is the result: job, receipt, verdict, landing, and silence",
          all(s in first for s in ("20261119-100000-0000aaaa", "/v/20261119-100000-0000aaaa.md",
                                   "completed: landed at abc1234", "Landing: landed",
                                   "resumed your session", "nothing has been posted")), first)
    r = rows()
    check("...each its own row in the wake log, lane result:<job>, resumed",
          [(x["lane"], x["ok"], x["resumed"], x["result_of"], x["asked_by_lane"]) for x in r]
          == [("result:20261119-100000-0000aaaa", True, True, "20261119-100000-0000aaaa", "cron:watch"),
              ("result:20261119-100000-0000bbbb", True, True, "20261119-100000-0000bbbb", "cron:watch")],
          r)
    fires = [json.loads(x) for x in (TMP / "schedules" / "events.jsonl").read_text().splitlines()]
    check("...and a fire each in the schedule log, under the cron that asked",
          [(f["record"], f["lane"], f["outcome"], f["resumed"]) for f in fires]
          == [("watch", "result:20261119-100000-0000aaaa", "ran", True),
              ("watch", "result:20261119-100000-0000bbbb", "ran", True)], fires)
    check("...the records gone, each delivered once",
          (w.records(), [(d["job"], d["outcome"]) for d in deliveries()])
          == ([], [("20261119-100000-0000aaaa", "resumed"), ("20261119-100000-0000bbbb", "resumed")]),
          (w.records(), deliveries()))
    check("...and the cron's own schedule is untouched (no done mark, no change)",
          "done:" not in (ws / "crons" / "watch.md").read_text(), "")
    wake.claude_argv = real_claude_argv
    seen_lanes.clear()

    # -- 3: the fallback ------------------------------------------------------
    CALLS.unlink()
    wake.claude_argv = spy_argv
    job("20261119-110000-0000cccc", "2026-11-19T19:00:00Z",
        {"caller": "wake", "caller_lane": "reflection", "caller_session": "sess-gone"},
        brief="Find out why the BOX-IS-SLOW and say.")
    job("20261119-110000-0000dddd", "2026-11-19T19:05:00Z",
        {"caller": "cron", "caller_lane": "cron:watch", "caller_session": "refused-1"})
    session_file("refused-1")
    rc = wake.results_main(ws)
    got = calls()
    check("a session whose file is gone: one fresh run with a new session id",
          len(got) == 3 and "--resume" not in got[0] and "--session-id" in got[0], got)
    fresh = prompt(got[0])
    check("...carrying the result, the asker's lane, its brief word for word, and why",
          all(s in fresh for s in ("20261119-110000-0000cccc", "your reflection wake",
                                   "BOX-IS-SLOW", "its session file is gone",
                                   "/v/20261119-110000-0000cccc.md", "fresh run")), fresh)
    check("...the fresh reflection result uses the shared imports", seen_lanes[0] == "", seen_lanes)
    check("a session the CLI refuses: tried, then a fresh run in the same pass",
          "--resume" in got[1] and "--session-id" in got[2]
          and "could not find the session" in prompt(got[2])
          and "crons/watch.md" in prompt(got[2]), [prompt(a)[:200] for a in got[1:]])
    r = rows()[-2:]
    check("...both rows say not resumed, and why",
          [(x["resumed"], bool(x.get("not_resumed"))) for x in r] == [(False, True), (False, True)], r)
    check("...delivered once each, as fresh",
          [(d["job"], d["outcome"]) for d in deliveries()[-2:]]
          == [("20261119-110000-0000cccc", "fresh"), ("20261119-110000-0000dddd", "fresh")],
          deliveries())
    wake.claude_argv = real_claude_argv

    # -- 4: given, then dead --------------------------------------------------
    CALLS.unlink()
    d = job("20261119-120000-0000eeee", "2026-11-19T20:00:00Z", cron)
    rec = json.loads(w._path("20261119-120000-0000eeee").read_text())
    w.write({**rec, "given": "2026-11-19T20:01:00Z"})
    rc = wake.results_main(ws)
    failures = (vault / "00_INBOX" / "from-agents").glob("*.md")
    said = "".join(p.read_text() for p in failures)
    check("a record already given: not handed over again",
          (calls(), w.records()) == ([], []), (calls(), w.records()))
    check("...logged, and said in the failure log",
          deliveries()[-1]["outcome"].startswith("given")
          and "20261119-120000-0000eeee" in said, (deliveries()[-1], said[-400:]))

    # -- 5: the lock ----------------------------------------------------------
    job("20261119-130000-0000ffff", "2026-11-19T21:00:00Z", cron)
    loam_lock.WAIT_SECONDS = 0.5
    with loam_lock.hold(AGENT, "reflection", wait_seconds=1):
        rc = wake.results_main(ws)
    rec = json.loads(w._path("20261119-130000-0000ffff").read_text())
    check("while another run holds the lock: nothing given, the record stays",
          (calls(), "given" in rec, rows()[-1]["stage"]) == ([], False, "lock_timeout"),
          (calls(), rec, rows()[-1]))
    w.settle("20261119-130000-0000ffff")

    # -- 6: kicks -------------------------------------------------------------
    check("kicks are off under a scratch records directory", lr.kicks_enabled() is False)
    import loam_offline  # noqa: PLC0415
    from unittest.mock import patch  # noqa: PLC0415
    with patch.dict(os.environ, {"LOAM_RESULTS_KICK": "1"}, clear=False):
        saved_vars = {k: os.environ.pop(k, None)
                      for k in ("LOAM_WAITERS_DIR", "LOAM_ATTENTION_DIR", "LOAM_CONFIG")}
        try:
            with patch.object(lr.subprocess, "run") as run_spy:
                check("kicks stay off inside a test even with LOAM_RESULTS_KICK=1 and no scratch env",
                      lr.kicks_enabled() is False and lr.kick(AGENT) == "off"
                      and run_spy.call_count == 0,
                      (lr.kicks_enabled(), run_spy.call_count))
            with patch.object(loam_offline, "offline", return_value=False):
                check("outside tests, LOAM_RESULTS_KICK=1 opts in", lr.kicks_enabled() is True)
                os.environ.pop("LOAM_RESULTS_KICK", None)
                check("outside tests with no scratch overrides, kicks are enabled",
                      lr.kicks_enabled() is True)
                for var in ("LOAM_WAITERS_DIR", "LOAM_ATTENTION_DIR", "LOAM_CONFIG"):
                    with patch.dict(os.environ, {var: str(TMP / "x")}, clear=False):
                        check(f"outside tests, {var} disables kicks by default",
                              lr.kicks_enabled() is False)
                # An install's user manager carries LOAM_CONFIG naming the
                # install's own file into every unit (2026-12-13): not scratch.
                with patch.dict(os.environ, {"LOAM_CONFIG": str(lr.lc.INSTALL_CONFIG_FILE)}, clear=False):
                    check("outside tests, LOAM_CONFIG naming the install's own file keeps kicks on",
                          lr.kicks_enabled() is True)
        finally:
            for k, v in saved_vars.items():
                if v is not None:
                    os.environ[k] = v
    started = []
    real_kick = lr.kick
    lr.kick = lambda agent: started.append(agent) or "started"
    job("20261119-140000-00001111", "2026-11-19T22:00:00Z", cron)
    job("20261119-140000-00002222", "2026-11-19T22:00:00Z",
        {"caller": "conversation", "caller_session": "s", "thread": "t-x"})
    check("a run's record is in a folder of its own, out of an older broker's sight",
          (w._path("20261119-140000-00001111").parent == w.RUNS,
           w._path("20261119-140000-00002222").parent == w.STATE,
           sorted(x.name for x in w.STATE.glob("*.json")))
          == (True, True, ["20261119-140000-00002222.json"]))
    check("kick_for: a run's record starts its persona's drain; a thread's does not",
          (lr.kick_for("20261119-140000-00001111"), lr.kick_for("20261119-140000-00002222"),
           started) == ("started", None, [AGENT]), started)
    import loam_attention
    with patch.object(loam_attention, "persona", return_value="fixture-attention"):
        check("kick_all: one drain for the result and one for the previously refused run",
              lr.kick_all() == {AGENT: "started", "fixture-attention": "started"})
    rec = json.loads(w._path("20261119-140000-00002222").read_text())
    lr.to_headless(rec, "thread gone")
    moved = json.loads(w._path("20261119-140000-00002222").read_text())
    check("a thread result whose thread is gone goes by a run instead",
          (w.route(moved), moved.get("headless_why"), started[-1],
           w._path("20261119-140000-00002222").parent) == ("run", "thread gone", AGENT, w.RUNS),
          moved)
    lr.kick = real_kick
    fresh = lr.fresh_text({**moved, "result": json.loads(
        (TMP / "jobs" / "20261119-140000-00002222" / "result.json").read_text())},
        "it was a conversation's")
    check("...and its fresh run says which thread could not take it",
          "t-x" in fresh and "thread gone" in fresh, fresh)
    session, why = lr.resumable(moved, ws, "claude-code")
    check("...never resuming a session the session host may hold", session is None, why)

    # -- 7: ChatGPT, Gemini, and OpenCode session resumption & fallbacks ------
    import sqlite3  # noqa: PLC0415
    import loam_agy_files  # noqa: PLC0415
    import loam_antigravity_wake as aw  # noqa: PLC0415
    import loam_codex as codex_mod  # noqa: PLC0415
    import loam_codex_wake as cw  # noqa: PLC0415
    import loam_opencode as oc_mod  # noqa: PLC0415
    import loam_opencode_wake as ow  # noqa: PLC0415
    import loam_profile  # noqa: PLC0415

    # Clean unsettled fixture records before section 7 delivery tests.
    w.settle("20261119-140000-00001111")
    w.settle("20261119-140000-00002222")

    # LOAM_SESSION_FILE lookup (direct env + /proc ancestor walk)
    sf = TMP / "active-session-id"
    w.write_session_file(sf, "ses_file_test_1")
    check("calling_session reads LOAM_SESSION_FILE directly",
          w.calling_session({w.SESSION_FILE_ENV: str(sf)}) == "ses_file_test_1",
          w.calling_session({w.SESSION_FILE_ENV: str(sf)}))
    fake_proc = TMP / "fake-proc"
    (fake_proc / "100").mkdir(parents=True)
    (fake_proc / "100" / "stat").write_text("100 (python3) S 1 1 1 0 0\n")
    (fake_proc / "100" / "environ").write_bytes(
        f"{w.SESSION_FILE_ENV}={sf}\0".encode("utf-8"))
    (fake_proc / "100" / "cmdline").write_bytes(b"codex\0app-server\0")
    (fake_proc / "200").mkdir(parents=True)
    (fake_proc / "200" / "stat").write_text("200 (mcp) S 100 100 100 0 0\n")
    (fake_proc / "200" / "environ").write_bytes(b"PATH=/usr/bin\0")
    (fake_proc / "200" / "cmdline").write_bytes(b"python3\0engineer_server.py\0")
    check("calling_session finds LOAM_SESSION_FILE on ancestor process",
          w.calling_session({}, 200, fake_proc) == "ses_file_test_1",
          w.calling_session({}, 200, fake_proc))

    # Isolated provider stores
    orig_codex_home = codex_mod.CODEX_HOME
    orig_oc_data = oc_mod.DATA_HOME
    orig_agy_env = os.environ.get("LOAM_AGY_CLI_HOME")
    codex_mod.CODEX_HOME = TMP / "codex-home"
    oc_mod.DATA_HOME = TMP / "oc-data"
    os.environ["LOAM_AGY_CLI_HOME"] = str(TMP / "agy-cli")
    try:
        # Missing session id -> names provider
        for prov, label in (("codex", "ChatGPT"), ("antigravity", "Gemini"), ("opencode", "OpenCode")):
            s, reason = lr.resumable({"caller": "cron"}, ws, prov)
            check(f"{label}: missing caller_session is not resumable and names {label}",
                  s is None and label in reason, (s, reason))
            s2, reason2 = lr.resumable({"caller": "cron", "caller_session": "missing-id"}, ws, prov)
            check(f"{label}: missing session file/row is not resumable and names {label}",
                  s2 is None and label in reason2, (s2, reason2))
            s3, _ = lr.resumable({"caller": "conversation", "caller_session": "missing-id"}, ws, prov)
            check(f"{label}: conversation caller is never resumed", s3 is None, s3)

        # Seed valid Codex rollout + wrong-workspace rollout
        roll_dir = codex_mod.CODEX_HOME / "sessions" / "2026" / "12" / "04"
        roll_dir.mkdir(parents=True)
        (roll_dir / "rollout-2026-12-04T09-00-00-thr-good.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "thr-good", "cwd": str(ws)}}) + "\n")
        (roll_dir / "rollout-2026-12-04T09-00-00-thr-other.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "thr-other", "cwd": str(TMP / "other-ws")}}) + "\n")
        check("ChatGPT: intact rollout in same workspace is resumable",
              lr.resumable({"caller": "cron", "caller_session": "thr-good"}, ws, "codex") == ("thr-good", ""),
              lr.resumable({"caller": "cron", "caller_session": "thr-good"}, ws, "codex"))
        s_other, r_other = lr.resumable({"caller": "cron", "caller_session": "thr-other"}, ws, "codex")
        check("ChatGPT: rollout for another workspace is not resumable and names ChatGPT",
              s_other is None and "ChatGPT" in r_other, (s_other, r_other))

        # Seed clean Gemini DB and poisoned Gemini DB
        agy_convs = loam_agy_files.root() / "conversations"
        agy_convs.mkdir(parents=True)
        for cid, poisoned in (("conv-good", False), ("conv-poison", True)):
            con = sqlite3.connect(str(agy_convs / f"{cid}.db"))
            con.execute("CREATE TABLE steps (step_index INTEGER, step_type INTEGER, step_payload BLOB)")
            if poisoned:
                con.execute("INSERT INTO steps VALUES (1, ?, ?)",
                            (loam_agy_files.ERROR_STEP_TYPE, loam_agy_files._TERMINAL_ERROR_MARKER))
            con.commit()
            con.close()
        check("Gemini: clean conversation DB is resumable",
              lr.resumable({"caller": "wake", "caller_session": "conv-good"}, ws, "antigravity") == ("conv-good", ""),
              lr.resumable({"caller": "wake", "caller_session": "conv-good"}, ws, "antigravity"))
        s_pois, r_pois = lr.resumable({"caller": "wake", "caller_session": "conv-poison"}, ws, "antigravity")
        check("Gemini: poisoned conversation DB is not resumable and names Gemini",
              s_pois is None and "Gemini" in r_pois, (s_pois, r_pois))

        # Seed OpenCode sqlite DB (valid + wrong workspace)
        oc_db_dir = oc_mod.DATA_HOME / "opencode"
        oc_db_dir.mkdir(parents=True)
        con = sqlite3.connect(str(oc_db_dir / "opencode.db"))
        con.execute("CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT NOT NULL)")
        con.execute("INSERT INTO session VALUES ('ses_good', ?)", (str(ws),))
        con.execute("INSERT INTO session VALUES ('ses_other', ?)", (str(TMP / "other-ws"),))
        con.commit()
        con.close()
        check("OpenCode: intact session in same workspace is resumable",
              lr.resumable({"caller": "cron", "caller_session": "ses_good"}, ws, "opencode") == ("ses_good", ""),
              lr.resumable({"caller": "cron", "caller_session": "ses_good"}, ws, "opencode"))
        s_oco, r_oco = lr.resumable({"caller": "cron", "caller_session": "ses_other"}, ws, "opencode")
        check("OpenCode: session for another workspace is not resumable and names OpenCode",
              s_oco is None and "OpenCode" in r_oco, (s_oco, r_oco))

        # --- Delivery end-to-end (resumed + runtime-refusal fallback) for all 3 ---
        # A. ChatGPT (Codex)
        codex_calls: list[tuple[str | None, str]] = []

        def fake_codex_run(workspace, instructions_text, prompt_text, *,
                           model, effort, timeout=None, env=None, resume_id=None):
            codex_calls.append((resume_id, prompt_text))
            if resume_id == "thr-refuse":
                raise cw.CodexResumeError("thread not found on server")
            return cw.Outcome(ok=True, reply="codex ok", thread_id=resume_id or "thr-fresh")

        (roll_dir / "rollout-2026-12-04T09-00-00-thr-refuse.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "thr-refuse", "cwd": str(ws)}}) + "\n")
        job("20261204-100000-0000a001", "2026-12-04T18:00:00Z",
            {"caller": "cron", "caller_lane": "cron:watch", "caller_session": "thr-good"})
        job("20261204-100000-0000a002", "2026-12-04T18:01:00Z",
            {"caller": "cron", "caller_lane": "cron:watch", "caller_session": "thr-refuse"})
        with patch.object(loam_profile, "lane_choice", return_value={
            "provider": "codex", "model": "gpt-6-luna", "effort": "high", "note": ""}), \
             patch.object(cw, "run", side_effect=fake_codex_run), \
             patch.object(cw, "instructions", return_value="inst"):
            rc = wake.results_main(ws)
        check("ChatGPT delivery: first resumed with thr-good, second fell back to fresh naming ChatGPT",
              rc == 0 and len(codex_calls) == 3
              and codex_calls[0][0] == "thr-good" and "resumed your session" in codex_calls[0][1]
              and codex_calls[1][0] == "thr-refuse"
              and codex_calls[2][0] is None and "ChatGPT" in codex_calls[2][1],
              (rc, [(c[0], c[1][:120]) for c in codex_calls]))
        r_cx = rows()[-2:]
        check("...ChatGPT wake log records resumed=True then resumed=False with ChatGPT reason",
              r_cx[0]["resumed"] is True and r_cx[0].get("codex_thread") == "thr-good"
              and r_cx[1]["resumed"] is False and "ChatGPT" in (r_cx[1].get("not_resumed") or ""),
              r_cx)

        # B. Gemini (Antigravity)
        agy_calls: list[tuple[str | None, str]] = []

        def fake_agy_run(workspace, lane_label, lane_path, lane_text, prompt_text, *,
                         model, effort, timeout=None, env=None, vault=None, resume_id=None):
            agy_calls.append((resume_id, prompt_text))
            if resume_id == "conv-gone-late":
                return aw.Outcome(ok=False, error="NOT_FOUND: Requested entity was not found",
                                  conversation_id=resume_id)
            return aw.Outcome(ok=True, reply="gemini ok", conversation_id=resume_id or "conv-fresh")

        con = sqlite3.connect(str(agy_convs / "conv-gone-late.db"))
        con.execute("CREATE TABLE steps (step_index INTEGER, step_type INTEGER, step_payload BLOB)")
        con.commit()
        con.close()
        job("20261204-100000-0000b001", "2026-12-04T18:02:00Z",
            {"caller": "wake", "caller_lane": "reflection", "caller_session": "conv-good"})
        job("20261204-100000-0000b002", "2026-12-04T18:03:00Z",
            {"caller": "wake", "caller_lane": "reflection", "caller_session": "conv-poison"})
        job("20261204-100000-0000b003", "2026-12-04T18:04:00Z",
            {"caller": "wake", "caller_lane": "reflection", "caller_session": "conv-gone-late"})
        with patch.object(loam_profile, "lane_choice", return_value={
            "provider": "antigravity", "model": "gemini-4-carbon-low", "effort": None, "note": ""}), \
             patch.object(aw, "run", side_effect=fake_agy_run):
            rc = wake.results_main(ws)
        check("Gemini delivery: clean resumed, poisoned fell back directly, NOT_FOUND retried fresh",
              rc == 0 and len(agy_calls) == 4
              and agy_calls[0][0] == "conv-good" and "resumed your session" in agy_calls[0][1]
              and agy_calls[1][0] is None and "Gemini" in agy_calls[1][1]
              and agy_calls[2][0] == "conv-gone-late"
              and agy_calls[3][0] is None and "Gemini" in agy_calls[3][1],
              (rc, [(c[0], c[1][:140]) for c in agy_calls]))
        r_ag = rows()[-3:]
        check("...Gemini wake log records resumed=True, then two fresh fallbacks naming Gemini",
              r_ag[0]["resumed"] is True and r_ag[0].get("antigravity_conversation") == "conv-good"
              and r_ag[1]["resumed"] is False and "Gemini" in (r_ag[1].get("not_resumed") or "")
              and r_ag[2]["resumed"] is False and "Gemini" in (r_ag[2].get("not_resumed") or ""),
              r_ag)

        # C. OpenCode
        oc_calls: list[tuple[str | None, str]] = []

        def fake_oc_run(workspace, lane_label, lane_path, lane_text, prompt_text, *,
                        model, effort, timeout=None, env=None, resume_id=None):
            oc_calls.append((resume_id, prompt_text))
            if resume_id == "ses_refuse":
                raise ow.OpenCodeResumeError("session ses_refuse not available (HTTP 404)")
            return ow.Outcome(ok=True, reply="opencode ok", thread_id=resume_id or "ses_fresh")

        con = sqlite3.connect(str(oc_db_dir / "opencode.db"))
        con.execute("INSERT INTO session VALUES ('ses_refuse', ?)", (str(ws),))
        con.commit()
        con.close()
        job("20261204-100000-0000c001", "2026-12-04T18:05:00Z",
            {"caller": "cron", "caller_lane": "cron:watch", "caller_session": "ses_good"})
        job("20261204-100000-0000c002", "2026-12-04T18:06:00Z",
            {"caller": "cron", "caller_lane": "cron:watch", "caller_session": "ses_refuse"})
        with patch.object(loam_profile, "lane_choice", return_value={
            "provider": "opencode", "model": "fireworks-ai/test", "effort": None, "note": ""}), \
             patch.object(ow, "run", side_effect=fake_oc_run):
            rc = wake.results_main(ws)
        check("OpenCode delivery: first resumed with ses_good, second fell back to fresh naming OpenCode",
              rc == 0 and len(oc_calls) == 3
              and oc_calls[0][0] == "ses_good" and "resumed your session" in oc_calls[0][1]
              and oc_calls[1][0] == "ses_refuse"
              and oc_calls[2][0] is None and "OpenCode" in oc_calls[2][1],
              (rc, [(c[0], c[1][:140]) for c in oc_calls]))
        r_oc = rows()[-2:]
        check("...OpenCode wake log records resumed=True then resumed=False with OpenCode reason",
              r_oc[0]["resumed"] is True and r_oc[0].get("opencode_session") == "ses_good"
              and r_oc[1]["resumed"] is False and "OpenCode" in (r_oc[1].get("not_resumed") or ""),
              r_oc)
    finally:
        codex_mod.CODEX_HOME = orig_codex_home
        oc_mod.DATA_HOME = orig_oc_data
        if orig_agy_env is None:
            os.environ.pop("LOAM_AGY_CLI_HOME", None)
        else:
            os.environ["LOAM_AGY_CLI_HOME"] = orig_agy_env
    argv = wake.claude_argv(AGENT, "reflection", "p", None, session_id="abc")
    check("every Claude wake names its own session id",
          argv[argv.index("--session-id") + 1] == "abc" and "--resume" not in argv, argv)
    check("--results parses; a cron cannot be called that",
          (wake.parse_argv([str(ws), "--results"])[1] == wake.RESULTS), "")
    try:
        wake.parse_argv([str(ws), "--cron", wake.RESULTS])
        check("...refused", False)
    except ValueError:
        check("...refused", True)
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
