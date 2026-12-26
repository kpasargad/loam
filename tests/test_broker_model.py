#!/usr/bin/env python3
"""Check session model and effort choices at creation, during a turn and on resume."""

import asyncio
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

AGENTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(AGENTS / "lib"))
os.environ["LOAM_USAGE_READS"] = "off"  # no real CLI reads; see loam_provider_usage
import loam_broker as cfg  # noqa: E402
# Use fixture memory to isolate the broker from machine load.
cfg.memory = lambda: {"available": None, "cgroup_room": None,
                      "reserve": cfg.MEMORY_RESERVE_MB}

# Use fixture memory to isolate the broker from machine load.
cfg.memory = lambda: {"available": None, "cgroup_room": None,
                      "reserve": cfg.MEMORY_RESERVE_MB}

loader = importlib.machinery.SourceFileLoader(
    "session_broker", str(AGENTS / "bin" / "session-broker"))
spec = importlib.util.spec_from_loader(loader.name, loader)
broker_mod = importlib.util.module_from_spec(spec)
loader.exec_module(broker_mod)

results = []


def check(label: str, got, want) -> None:
    ok = got == want
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'}  {label:64} got={got!r}")
    if not ok:
        print(f"      wanted {want!r}")


class FakeStdin:
    def __init__(self) -> None:
        self.lines: list[dict] = []

    def write(self, data: bytes) -> None:
        self.lines.append(json.loads(data.decode()))

    async def drain(self) -> None:
        return None


class FakeStream:
    """A pipe that is already at end of file, which is what the pumps read
    when the process behind them is a stand-in."""

    async def readline(self) -> bytes:
        return b""


class FakeProc:
    def __init__(self) -> None:
        self.stdin = FakeStdin()
        self.stdout = FakeStream()
        self.stderr = FakeStream()
        self.returncode = None

    def terminate(self) -> None:
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int:
        return self.returncode if self.returncode is not None else 0


class FakeWriter:
    def __init__(self) -> None:
        self.chunks: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.chunks.append(data)

    async def drain(self) -> None:
        return None

    def body(self):
        head, _, payload = b"".join(self.chunks).decode().partition("\r\n\r\n")
        return int(head.split()[1]), json.loads(payload)


def running(broker, agent="probe", model=None, effort=None):
    session = broker.adopt(broker_mod.Session(agent, model=model,
                                              effort=effort))
    session.state = "running"
    session.proc = FakeProc()
    broker.sessions[session.id] = session
    return session


def ended(broker, agent="probe", model=None, effort=None):
    """A record with no process behind it, which is most of a home screen."""
    session = broker.adopt(broker_mod.Session(agent, model=model,
                                             effort=effort))
    session.save()
    return session


async def route(server, method, path, params=None, payload=None):
    writer = FakeWriter()
    try:
        await server.route(method, path, params or {}, payload or {}, writer)
    except broker_mod.BrokerError as exc:
        return exc.status, {"error": exc.message}
    return writer.body()


def commands(session) -> list[str]:
    """The text of every user message written to this process's stdin."""
    return [line["message"]["content"] for line in session.proc.stdin.lines
            if line.get("type") == "user"]


async def main() -> None:
    broker = broker_mod.Broker()
    server = broker_mod.Server(broker)

    # -- 1. the launch line ------------------------------------------------
    plain = broker_mod.Session("probe")
    check("a session nobody chose for passes no --model",
          "--model" in plain.argv(resume=False), False)
    check("...and no --effort, so the persona's settings answer both",
          "--effort" in plain.argv(resume=False), False)
    check("...and its record says null rather than a guess",
          (plain.meta()["model"], plain.meta()["effort"]), (None, None))

    picked = broker_mod.Session("probe", model="opus", effort="high")
    argv = picked.argv(resume=False)
    check("a session started on a model carries it as --model",
          argv[argv.index("--model") + 1], "opus")
    check("...and its effort as --effort",
          argv[argv.index("--effort") + 1], "high")
    check("...and both are on the record",
          (picked.meta()["model"], picked.meta()["effort"]), ("opus", "high"))

    picked.save()
    again = broker_mod.Session("probe", picked.id)
    check("...and both survive the process, read back off the record",
          (again.model, again.effort), ("opus", "high"))
    check("...which is what puts them on the resumed launch line",
          "--model" in again.argv(resume=True), True)

    # Change the active session through its model-choice API.
    live = running(broker, model="sonnet")
    sent = await live.set_choices({"model": "opus"})
    check("a running session takes a model change", live.model, "opus")
    check("...and the CLI was told, in its own command, with the value",
          commands(live), ["/model opus"])
    check("...and says what it sent", sent, ["/model opus"])

    await live.set_choices({"effort": "max"})
    check("effort goes the same way", commands(live)[-1], "/effort max")
    check("...and lands on the record beside the model",
          (live.meta()["model"], live.meta()["effort"]), ("opus", "max"))

    sent = await live.set_choices({"model": None})
    check("null puts the session back on the persona's setting",
          live.model, None)
    check("...without sending /model with no value into a picker "
          "nobody can answer", (commands(live)[-1], sent), ("/effort max", []))

    cold = ended(broker, model=None)
    sent = await cold.set_choices({"model": "haiku", "effort": "low"})
    check("an ended session takes the change on its record, sending nothing",
          (cold.model, cold.effort, sent), ("haiku", "low", []))
    stored = json.loads((cfg.SESSION_DIR / f"{cold.id}.json")
                        .read_text(encoding="utf-8"))
    check("...and the record on disk agrees",
          (stored["model"], stored["effort"]), ("haiku", "low"))

    # Old journals must retain every sequence on the host socket. A genuine
    # CLI error can also have model <synthetic> and still closes a turn.
    legacy = ended(broker)
    synthetic = {"type": "assistant", "message": {"model": "<synthetic>"}}
    events = [{**synthetic, "local_command_source": "<local-command-stdout>High</local-command-stdout>"},
              {"type": "result", "local_command": "effort"},
              {**synthetic, "error": "authentication_failed"},
              {"type": "result", "is_error": True}]
    for event in events:
        await legacy.emit(event)
    check("replay keeps command positions and the genuine error boundary",
          [(e["seq"], e["type"]) for e in legacy.replay(0)],
          [(1, "broker.local_command"), (2, "broker.local_command"),
           (3, "assistant"), (4, "result")])

    # -- 3. what is refused ------------------------------------------------
    def refused(payload):
        try:
            broker_mod.choices(payload)
        except broker_mod.BrokerError as exc:
            return exc.status, exc.message
        return None, ""
    status, error = refused({"model": "gpt-5"})
    check("a model this CLI does not take is a 400", status, 400)
    check("...whose message says what it does take",
          "claude-fable-5" in error, True)
    check("ultracode is not on offer: the CLI pins it behind a terminal",
          refused({"effort": "ultracode"})[0], 400)
    status, error = refused({"effort": "mild"})
    check("an effort that is not a level is a 400", status, 400)
    check("...and names the five", "xhigh" in error, True)

    check("a full model id is accepted, as the CLI's help says it is",
          broker_mod.choices({"model": "claude-fable-5-1"}),
          {"model": "claude-fable-5-1"})

    # -- 4. GET /v1/providers ----------------------------------------------
    status, answer = await route(server, "GET", "/v1/providers",
                                 params={"agent": "probe"})
    rows = {row["id"]: row for row in answer["providers"]}
    wired = rows["claude-code"]
    check("the wired provider lists the aliases this CLI takes",
          [m["id"] for m in wired["models"] if not m["id"].startswith("claude-")],
          [alias for alias, _ in cfg.CLAUDE_CODE_MODELS])
    check("...each with a display name", wired["models"][0]["name"], "Fable")
    check("...and the five effort levels",
          wired["efforts"], ["low", "medium", "high", "xhigh", "max"])
    check("...with ultracode kept off the list",
          "ultracode" in wired["efforts"], False)
    check("the persona's own model is the one marked default",
          [m["id"] for m in wired["models"] if m["default"]], ["fable"])
    check("...read off that persona's profile, not stated here",
          cfg.persona_model("probe"), "fable")

    # Model aliases resolve by querying the installed CLI build via its
    # stream-json control protocol (no binary scraping, no paid model call).
    builds = root / "cli-versions"
    builds.mkdir(exist_ok=True)
    probe_log = root / "probe-calls.log"

    def build_cli(
        version: str,
        init_models: list[dict],
        set_model_map: dict[str, str],
        *,
        cli_version: str | None = None,
        extra_error_aliases: set[str] | None = None,
    ) -> Path:
        path = builds / version
        payload = json.dumps({
            "version": cli_version if cli_version is not None else version,
            "init_models": init_models,
            "set_model_map": set_model_map,
            "errors": sorted(extra_error_aliases or ()),
            "log": str(probe_log),
        })
        script = (
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"CFG = json.loads({payload!r})\n"
            "with open(CFG['log'], 'a', encoding='utf-8') as fh:\n"
            "    fh.write(CFG['version'] + '\\n')\n"
            "for line in sys.stdin:\n"
            "    line = line.strip()\n"
            "    if not line:\n"
            "        continue\n"
            "    msg = json.loads(line)\n"
            "    if msg.get('type') != 'control_request':\n"
            "        continue\n"
            "    rid = msg.get('request_id')\n"
            "    req = msg.get('request') or {}\n"
            "    sub = req.get('subtype')\n"
            "    if sub == 'initialize':\n"
            "        out = {'type': 'control_response', 'response': {\n"
            "            'subtype': 'success', 'request_id': rid,\n"
            "            'response': {\n"
            "                'claude_code_version': CFG['version'],\n"
            "                'models': CFG['init_models'],\n"
            "            }}}\n"
            "    elif sub == 'set_model':\n"
            "        alias = req.get('model')\n"
            "        if alias in CFG['errors'] or alias not in CFG['set_model_map']:\n"
            "            out = {'type': 'control_response', 'response': {\n"
            "                'subtype': 'error', 'request_id': rid,\n"
            "                'error': 'Unable to validate model',\n"
            "                'model': 'claude-wrong-fallback-9-9'}}\n"
            "        else:\n"
            "            out = {'type': 'control_response', 'response': {\n"
            "                'subtype': 'success', 'request_id': rid,\n"
            "                'response': {'model': CFG['set_model_map'][alias]}}}\n"
            "    else:\n"
            "        continue\n"
            "    sys.stdout.write(json.dumps(out) + '\\n')\n"
            "    sys.stdout.flush()\n"
        )
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
        return path

    link = root / "claude-link"
    cli_358 = build_cli(
        "2.1.358",
        init_models=[
            {"value": "default", "resolvedModel": "claude-opus-5-5"},
            {"value": "opus", "resolvedModel": "claude-opus-5-6"},
            {"value": "fable", "resolvedModel": "claude-fable-5-2"},
            {"value": "sonnet", "resolvedModel": "claude-sonnet-5-6"},
            {"value": "haiku", "resolvedModel": "claude-haiku-5-5"},
            {"value": "claude-opus-5-5", "resolvedModel": "claude-opus-5-5"},
        ],
        set_model_map={
            "best": "claude-opus-5-6",
            "opus": "claude-opus-5-6",
            "sonnet": "claude-sonnet-5-6",
            "haiku": "claude-haiku-5-5",
            "fable": "claude-fable-5-2",
        },
    )
    link.symlink_to(cli_358)
    saved_claude = cfg.CLAUDE
    cfg.CLAUDE = str(link)
    try:
        status, answer = await route(server, "GET", "/v1/providers",
                                     params={"agent": "probe"})
        wired = {row["id"]: row for row in answer["providers"]}["claude-code"]
        by_id = {m["id"]: m for m in wired["models"]}
        check("resolves_to: build with no scrapeable binary table answers from CLI protocol",
              (by_id["fable"]["resolves_to"], by_id["opus"]["resolves_to"],
               by_id["sonnet"]["resolves_to"], by_id["haiku"]["resolves_to"],
               wired["cli_version"]),
              ("claude-fable-5-2", "claude-opus-5-6", "claude-sonnet-5-6",
               "claude-haiku-5-5", "2.1.358"))
        check("...[1m] is the same model, best follows the build's choice",
              (by_id["fable[1m]"]["resolves_to"], by_id["opus[1m]"]["resolves_to"],
               by_id["sonnet[1m]"]["resolves_to"], by_id["best"]["resolves_to"]),
              ("claude-fable-5-2", "claude-opus-5-6", "claude-sonnet-5-6",
               "claude-opus-5-6"))
        check("...opusplan names both halves",
              (by_id["opusplan"]["resolves_to"],
               by_id["opusplan"]["resolves_to_after_plan"]),
              ("claude-opus-5-6", "claude-sonnet-5-6"))
        check("...both concrete 5.6 models are selectable under their own names",
              [(m["id"], m["name"], m["resolves_to"]) for m in wired["models"]
               if m["id"].startswith("claude-")],
              [("claude-opus-5-6", "Opus 5.6", "claude-opus-5-6"),
               ("claude-sonnet-5-6", "Sonnet 5.6", "claude-sonnet-5-6")])

        # Repeat read against the same unchanged build reuses the cache.
        await route(server, "GET", "/v1/providers", params={"agent": "probe"})
        calls = probe_log.read_text(encoding="utf-8").splitlines() if probe_log.exists() else []
        check("...cached per build: repeat read does not re-probe the same binary",
              calls, ["2.1.358"])

        # Moving the symlink to another CLI version refreshes and never reuses the old answer.
        link.unlink()
        link.symlink_to(build_cli(
            "2.1.319",
            init_models=[
                {"value": "opus", "resolvedModel": "claude-opus-5-5"},
                {"value": "fable", "resolvedModel": "claude-fable-5-1"},
                {"value": "sonnet", "resolvedModel": "claude-sonnet-5-5"},
            ],
            set_model_map={
                "haiku": "claude-haiku-5-4",
                "best": "claude-fable-5-1",
            },
        ))
        status, answer = await route(server, "GET", "/v1/providers",
                                     params={"agent": "probe"})
        wired = {row["id"]: row for row in answer["providers"]}["claude-code"]
        by_id = {m["id"]: m for m in wired["models"]}
        check("...the symlink moved: changed CLI version refreshes and never reuses old answer",
              (by_id["fable"]["resolves_to"], by_id["opus"]["resolves_to"],
               by_id["haiku"]["resolves_to"], by_id["best"]["resolves_to"],
               wired["cli_version"]),
              ("claude-fable-5-1", "claude-opus-5-5", "claude-haiku-5-4",
               "claude-fable-5-1", "2.1.319"))
        check("...the older CLI offers neither fixed 5.6 choice",
              [model for model in by_id if model.startswith("claude-")], [])

        # best resolving to a concrete id distinct from any family, and error responses ignored.
        link.unlink()
        link.symlink_to(build_cli(
            "2.1.360",
            init_models=[
                {"value": "opus", "resolvedModel": "claude-opus-5-7"},
                {"value": "sonnet", "resolvedModel": "claude-sonnet-5-7"},
                {"value": "claude-opus-5-6", "resolvedModel": "claude-opus-5-6"},
            ],
            set_model_map={"best": "claude-opus-5-6"},
            extra_error_aliases={"fable", "haiku"},
        ))
        status, answer = await route(server, "GET", "/v1/providers",
                                     params={"agent": "probe"})
        wired = {row["id"]: row for row in answer["providers"]}["claude-code"]
        by_id = {m["id"]: m for m in wired["models"]}
        check("...best keeps a distinct concrete id; errored aliases stay null (never fallback)",
              (by_id["best"]["resolves_to"], by_id["opus"]["resolves_to"],
               by_id["fable"]["resolves_to"], by_id["haiku"]["resolves_to"]),
              ("claude-opus-5-6", "claude-opus-5-7", None, None))
        check("...a listed fixed ID stays available after the family moves on",
              by_id.get("claude-opus-5-6", {}).get("resolves_to"), "claude-opus-5-6")

        # A build that cannot be probed (non-executable or unresponsive) says null, not old cache.
        (builds / "2.1.400").write_bytes(b"no table and not executable")
        link.unlink()
        link.symlink_to(builds / "2.1.400")
        status, answer = await route(server, "GET", "/v1/providers",
                                     params={"agent": "probe"})
        wired = {row["id"]: row for row in answer["providers"]}["claude-code"]
        check("...a build that does not answer says null, never reusing a previous version",
              ({m["resolves_to"] for m in wired["models"]}, wired["cli_version"]),
              ({None}, "2.1.400"))
    finally:
        cfg.CLAUDE = saved_claude

    status, answer = await route(server, "GET", "/v1/providers",
                                 params={"agent": "other"})
    rows = {row["id"]: row for row in answer["providers"]}
    check("a persona on another model has another default ticked",
          [m["id"] for m in rows["claude-code"]["models"] if m["default"]],
          ["sonnet"])
    check("an unwired provider offers an empty list, not a missing key",
          (rows["opencode"]["models"], rows["opencode"]["efforts"]), ([], []))

    status, answer = await route(server, "GET", "/v1/providers")
    rows = {row["id"]: row for row in answer["providers"]}
    check("with no agent named and the fleet split, nothing is ticked",
          [m["id"] for m in rows["claude-code"]["models"] if m["default"]], [])

    # A start on a chosen model and effort, as a thread turn starts one.
    session = await broker.start_session("probe", provider="claude-code", model="sonnet", effort="high")
    check("a started session's record carries what it was started on",
          (session.meta()["model"], session.meta()["effort"]), ("sonnet", "high"))
    await session.stop()


root = Path(tempfile.mkdtemp(prefix="loam-broker-model-test-"))
saved = {name: getattr(cfg, name) for name in
         ("STATE_DIR", "SESSION_DIR", "TOKEN_PATH", "USAGE_PATH", "AI_LABS",
          "CREDENTIALS_PATH")}
try:
    cfg.STATE_DIR = root / "state"
    cfg.SESSION_DIR = cfg.STATE_DIR / "sessions"
    cfg.TOKEN_PATH = cfg.STATE_DIR / "token"
    cfg.USAGE_PATH = cfg.STATE_DIR / "provider-usage.json"
    cfg.AI_LABS = root / "agents"
    cfg.CREDENTIALS_PATH = root / "credentials.json"
    # Resolve each member’s model from its own profile.
    for name, model in (("probe", None), ("other", "sonnet")):
        (cfg.AI_LABS / name / ".claude").mkdir(parents=True)
        (cfg.AI_LABS / name / "agent.json").write_text(
            json.dumps({"model": model} if model else {}), encoding="utf-8")
        (cfg.AI_LABS / name / ".claude" / "settings.json").write_text(
            json.dumps({"model": model or "fable"}), encoding="utf-8")

    # The launch itself is never made: what this test proves is the argv and
    # the stdin, and a real `claude` here would cost a model call per case.
    async def no_process(*argv, **kwargs):
        return FakeProc()
    asyncio.subprocess.create_subprocess_exec = no_process
    asyncio.create_subprocess_exec = no_process

    asyncio.run(main())
finally:
    for name, value in saved.items():
        setattr(cfg, name, value)
    shutil.rmtree(root, ignore_errors=True)

print()
print("FAILURES:", results.count(False))
sys.exit(1 if False in results else 0)
