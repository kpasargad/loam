#!/usr/bin/env python3
"""Offline tests for the OpenCode provider and shared Fireworks AI key.

Covers:
  - Shared Fireworks AI key in lib/loam_keys.py (fw_... and Fire Pass fpk_...,
    shared with OpenCode and third-party plugins via PLUGIN.md / LOAM_PLUGIN_KEYS,
    never echoed back)
  - OpenCode backends (Fireworks AI shared key + OpenCode Go API key + both at once,
    live model discovery, dynamic default choice, disconnected when neither backend
    is usable even if CLI is installed)
  - Broker routes: GET /v1/providers, PUT/DELETE /v1/providers/opencode/backends/opencode-go,
    busy 409 guard on disconnect, cache invalidation on PUT/DELETE /v1/keys/fireworks
  - Environment isolation (strips foreign LLM keys, injects only connected backend
    keys, disables auto-update, raw CLAUDE.md, default plugins, and LSP downloads)
  - Translator (streams text deltas, never leaks reasoning deltas, isolates child
    subagent text under parent_tool_use_id, attaches step-finish token usage, tracks
    Fireworks spend honestly without inventing a quota bar)
  - Automatic provider order (claude-code -> codex -> antigravity -> opencode only
    when sole connected provider)
  - Wake & cron adapter (lib/loam_opencode_wake.py) against a mock HTTP+SSE server
  - Provisioning (`bin/provision --opencode`) and pin archive extraction
"""

from __future__ import annotations

import asyncio
import subprocess
import base64
import http.server
import io
import json
import os
import shutil
import socket
import stat
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

AGENTS = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="loam-opencode-test-"))
HOME = TMP / "home"
VAULT = HOME / "vault"
WORKSPACES = HOME / "ai-labs"
PLUGINS = HOME / "plugins"
STATE = HOME / ".local" / "state" / "loam"
BIN_DIR = HOME / ".local" / "bin"
for d in (HOME, VAULT, WORKSPACES, PLUGINS, STATE / "broker", BIN_DIR):
    d.mkdir(parents=True, exist_ok=True)

# Fake opencode binary so shutil.which / os.access sees it as installed.
FAKE_OC = BIN_DIR / "opencode"
FAKE_OC.write_text("#!/bin/sh\necho 'opencode v2.5.1'\n", encoding="utf-8")
FAKE_OC.chmod(0o755)

CFG_TOML = TMP / "loam.toml"
CFG_TOML.write_text(
    f'[install]\nhome = "{HOME}"\n'
    f'[paths]\nhome = "{HOME}"\nvault = "{VAULT}"\nworkspaces = "{WORKSPACES}"\n'
    f'plugins = "{PLUGINS}"\nstate = "{STATE}"\n'
    f'[bin]\nopencode = "{FAKE_OC}"\n',
    encoding="utf-8",
)
os.environ["LOAM_CONFIG"] = str(CFG_TOML)
os.environ["LOAM_USAGE_READS"] = "off"
os.environ.pop("LOAM_OPENCODE_ALLOW_FREE", None)
os.environ.pop("FIREWORKS_API_KEY", None)
os.environ.pop("OPENCODE_API_KEY", None)

sys.path.insert(0, str(AGENTS / "lib"))

import loam_broker as cfg  # noqa: E402
import loam_keys as keys  # noqa: E402
import loam_opencode as oc  # noqa: E402
import loam_opencode_wake as oc_wake  # noqa: E402
import loam_pins as pins  # noqa: E402
import loam_provider_defaults as pdef  # noqa: E402
import loam_questions as qfmt  # noqa: E402

FAILS: list[str] = []


def check(label: str, got, want=True) -> None:
    ok = (got == want)
    if ok:
        print(f"PASS  {label}")
    else:
        print(f"FAIL  {label}\n      got:  {got!r}\n      want: {want!r}")
        FAILS.append(label)


# -- Mock Fireworks + OpenCode Go HTTP servers --------------------------------

FW_MODELS = [
    {"id": "accounts/fireworks/models/kimi-k3p1-pro", "supports_chat": True, "supports_tools": True, "context_length": 262144},
    {"id": "accounts/fireworks/models/deepseek-v4p1-flash", "supports_chat": True, "supports_tools": True, "context_length": 131072},
    {"id": "accounts/fireworks/routers/kimi-fast-latest", "supports_chat": True, "supports_tools": True, "context_length": 262144},
    {"id": "accounts/fireworks/models/whisper-v3", "supports_chat": False, "supports_tools": False},
    {"id": "accounts/fireworks/models/nomic-embed-text-v1.5", "supports_chat": False, "supports_tools": False},
]

GO_MODELS = [
    {"id": "glm-5.3", "name": "GLM 5.3", "type": "chat", "open_weights": True, "featured": True,
     "context_window": 204800, "tools": {"supported": True}, "reasoning": {"supported": True}},
    {"id": "kimi-k3.1-pro", "name": "Kimi K3.1 Pro", "type": "chat", "open_weights": True, "featured": True,
     "context_window": 262144, "tools": {"supported": True}, "reasoning": {"supported": False}},
    {"id": "qwen-restricted", "name": "Qwen Restricted", "type": "chat", "open_weights": True,
     "limited_regions": ["us"], "training": True, "tools": {"supported": True}},
    {"id": "embed-only", "name": "Embed", "type": "embedding", "tools": {"supported": False}},
]

GO_USAGE_BODY = {
    "usage": {
        "rolling": {"usagePercent": 14, "resetInSec": 7200},
        "weekly": {"usagePercent": 22, "resetInSec": 345600},
        "monthly": {"usagePercent": 8, "resetInSec": 1200000},
    }
}

MOCK_STATE = {"fw_keys": {"fw_good_key_1234", "fpk_firepass_9876"}, "go_keys": {"oc_go_good_5678"}}


class MockAPI(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code: int, body: dict):
        raw = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        auth = self.headers.get("Authorization", "")
        token = auth[7:].strip() if auth.startswith("Bearer ") else ""
        if self.path.startswith("/fw/inference/v1/models"):
            if token not in MOCK_STATE["fw_keys"]:
                return self._send(401, {"error": {"message": "Invalid API key"}})
            if token.startswith("fpk_"):
                # Fire Pass key returns routers enabled for Fire Pass.
                return self._send(200, {"data": [FW_MODELS[2]]})
            return self._send(200, {"data": FW_MODELS})
        if self.path.startswith("/go/inference/go/v1/usage"):
            if token == "oc_go_no_plan":
                return self._send(403, {"error": {"type": "EntitlementError", "message": "No active Go subscription"}})
            if token not in MOCK_STATE["go_keys"]:
                return self._send(401, {"error": {"message": "Unauthorized"}})
            return self._send(200, GO_USAGE_BODY)
        if self.path.startswith("/go/inference/go/v1/models"):
            return self._send(200, {"data": GO_MODELS})
        return self._send(404, {"error": "not found"})


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockAPI)
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_port}"
os.environ["LOAM_FIREWORKS_URL"] = f"{BASE}/fw/inference/v1"
os.environ["LOAM_OPENCODE_GO_URL"] = f"{BASE}/go/inference/go/v1"

# Seed a synthetic cached catalog so Fireworks models get variants/names/costs offline.
oc.CACHE_HOME.mkdir(parents=True, exist_ok=True)
(oc.CACHE_HOME / "opencode").mkdir(parents=True, exist_ok=True)
(oc.CACHE_HOME / "opencode" / "models.json").write_text(json.dumps({
    "fireworks-ai": {
        "models": {
            "accounts/fireworks/models/kimi-k3p1-pro": {
                "name": "Kimi K3.1 Pro",
                "tool_call": True,
                "limit": {"context": 262144},
                "variants": {"low": {}, "medium": {}, "high": {}},
                "cost": {"input": 0.6, "output": 2.4, "cache_read": 0.1},
            },
            "accounts/fireworks/models/deepseek-v4p1-flash": {
                "name": "DeepSeek V4.1 Flash",
                "tool_call": True,
                "limit": {"context": 131072},
                "cost": {"input": 0.2, "output": 0.8},
            },
        }
    },
    "opencode-go": {
        "models": {
            "glm-5.3": {"name": "GLM 5.3", "variants": {"low": {}, "high": {}}, "limit": {"context": 204800}},
            "kimi-k3.1-pro": {"name": "Kimi K3.1 Pro", "limit": {"context": 262144}},
        }
    },
}), encoding="utf-8")


# -- 1. Shared Fireworks key & plugin sharing ---------------------------------

listed_ids = [p["id"] for p in keys.listing()["providers"]]
check("Fireworks AI appears as a stock first-party API key row",
      "fireworks" in listed_ids, True)
fw_row = keys.one("fireworks")
check("Fireworks AI row declares OpenCode in core_users",
      [u["id"] for u in fw_row.get("core_users") or []], ["opencode"])

# Bad key is refused cleanly.
try:
    keys.set_shared("fireworks", {"values": {"FIREWORKS_API_KEY": "fw_bad"}})
    check("bad Fireworks key refused", False, True)
except keys.KeyError_ as exc:
    check("bad Fireworks key refused with 422", exc.status, 422)

# Standard fw_... key accepted and never echoed back.
saved_fw = keys.set_shared("fireworks", {"values": {"FIREWORKS_API_KEY": "fw_good_key_1234"}})
check("fw_... key accepted", saved_fw["set"] and saved_fw["checked"]["ok"], True)
check("fw_... key masked and never echoed",
      "fw_good_key_1234" not in json.dumps(saved_fw)
      and saved_fw["shown"]["FIREWORKS_API_KEY"] == "…1234", True)

# Fire Pass fpk_... key also accepted!
saved_fpk = keys.set_shared("fireworks", {"values": {"FIREWORKS_API_KEY": "fpk_firepass_9876"}})
check("Fire Pass fpk_... key accepted", saved_fpk["set"] and saved_fpk["checked"]["ok"], True)
check("Fire Pass fpk_... key masked", saved_fpk["shown"]["FIREWORKS_API_KEY"], "…9876")

# Restore standard fw_ key and test third-party plugin sharing via PLUGIN.md!
keys.set_shared("fireworks", {"values": {"FIREWORKS_API_KEY": "fw_good_key_1234"}})
plug_dir = PLUGINS / "custom-fw"
plug_dir.mkdir(parents=True, exist_ok=True)
(plug_dir / "PLUGIN.md").write_text(
    "---\n"
    "id: custom-fw\n"
    "name: Custom FW\n"
    "version: 0.1.0\n"
    "api: 0\n"
    "kind: [extension]\n"
    "keys:\n"
    "  - provider: fireworks\n"
    "    why: Runs custom Fireworks calls\n"
    "---\n",
    encoding="utf-8",
)
fw_with_plugin = keys.one("fireworks")
check("third-party plugin declaring fireworks shares the stock Fireworks key",
      any(u["id"] == "custom-fw" and u["uses"] == "shared" and u["has_key"]
          for u in fw_with_plugin["plugins"]), True)
check("secret_for gives third-party plugin the shared Fireworks key",
      keys.secret_for("custom-fw", "FIREWORKS_API_KEY"), "fw_good_key_1234")
shutil.rmtree(plug_dir)


# -- 2. OpenCode connection state & live models -------------------------------

# Start clean: forget Fireworks key -> OpenCode must be disconnected!
keys.forget_shared("fireworks")
oc.invalidate_cache()
st_none = oc.login_state(fresh=True)
check("OpenCode disconnected when neither Fireworks nor Go is configured",
      st_none["connected"], False)
check("...even though CLI is installed, no free models sneak into connected state",
      st_none["models"], [])
check("...and both backends are reported cleanly",
      [b["id"] for b in st_none["backends"]], ["fireworks", "opencode-go"])

# Proof-only LOAM_OPENCODE_ALLOW_FREE=1 works without recursion even with no models.json cache.
saved_cache = (oc.CACHE_HOME / "opencode" / "models.json").read_text(encoding="utf-8")
(oc.CACHE_HOME / "opencode" / "models.json").unlink()
os.environ["LOAM_OPENCODE_ALLOW_FREE"] = "1"
try:
    oc.invalidate_cache()
    st_free = oc.login_state(fresh=True)
    check("LOAM_OPENCODE_ALLOW_FREE=1 probes cleanly without recursion",
          isinstance(st_free, dict) and "backends" in st_free, True)
finally:
    os.environ.pop("LOAM_OPENCODE_ALLOW_FREE", None)
    (oc.CACHE_HOME / "opencode" / "models.json").write_text(saved_cache, encoding="utf-8")
    oc.invalidate_cache()

# Save Fireworks shared key -> OpenCode immediately ready with live Fireworks models!
keys.set_shared("fireworks", {"values": {"FIREWORKS_API_KEY": "fw_good_key_1234"}})
oc.invalidate_cache()
st_fw = oc.login_state(fresh=True)
check("OpenCode becomes connected as soon as shared Fireworks key is saved",
      st_fw["connected"], True)
fw_ids = [m["id"] for m in st_fw["models"]]
check("Fireworks chat/tool models listed, non-chat (whisper/embed) excluded",
      ("fireworks-ai/accounts/fireworks/models/kimi-k3p1-pro" in fw_ids
       and "fireworks-ai/accounts/fireworks/models/deepseek-v4p1-flash" in fw_ids
       and not any("whisper" in i or "embed" in i for i in fw_ids)), True)
check("dynamic default chosen from live Fireworks models",
      st_fw["default_model"], "fireworks-ai/accounts/fireworks/models/kimi-k3p1-pro")
check("thinking levels reported ONLY for models that support them",
      (oc.efforts_for("fireworks-ai/accounts/fireworks/models/kimi-k3p1-pro"),
       oc.efforts_for("fireworks-ai/accounts/fireworks/models/deepseek-v4p1-flash")),
      (["low", "medium", "high"], []))

# Connect OpenCode Go: bad key & no-plan 403 refused; valid key succeeds!
try:
    oc.save_go_key("oc_go_bad")
    check("bad OpenCode Go key refused", False, True)
except ValueError:
    check("bad OpenCode Go key refused", True, True)
try:
    oc.save_go_key("oc_go_no_plan")
    check("OpenCode Go key without active subscription refused", False, True)
except ValueError as exc:
    check("OpenCode Go key without active subscription refused",
          "subscription" in str(exc).lower(), True)

saved_go = oc.save_go_key("oc_go_good_5678")
check("valid OpenCode Go key accepted and saved", saved_go["ok"], True)
st_both = oc.login_state(fresh=True)
sources = {m["source"] for m in st_both["models"]}
check("both backends connected -> models labeled Fireworks and OpenCode Go",
      sources, {"Fireworks", "OpenCode Go"})
check("OpenCode Go non-chat embedding model excluded",
      not any("embed-only" in m["id"] for m in st_both["models"]), True)
check("Go live usage windows parsed (rolling -> five_hour, weekly -> seven_day, monthly)",
      (oc.row_usage()["five_hour"]["utilization"],
       oc.row_usage()["seven_day"]["utilization"],
       oc.row_usage()["monthly"]["utilization"]),
      (0.14, 0.22, 0.08))

# Dynamic default never picks restricted/training Go model over safe flagship!
go_only_models = [m for m in st_both["models"] if m["backend"] == "opencode-go"]
check("dynamic default skips limited_regions/training models",
      oc.choose_default_model(go_only_models) != "opencode-go/qwen-restricted", True)


# -- 3. Environment isolation -------------------------------------------------

dirty_env = {
    "PATH": os.environ.get("PATH", ""),
    "OPENAI_API_KEY": "sk-foreign-leak",
    "ANTHROPIC_API_KEY": "sk-ant-foreign",
    "GOOGLE_API_KEY": "AIza-foreign",
    "GROQ_API_KEY": "gsk-foreign",
}
clean_env = oc.env(dirty_env)
check("foreign provider API keys stripped from OpenCode env",
      all(k not in clean_env for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY")),
      True)
check("connected Fireworks and OpenCode Go keys injected",
      (clean_env.get("FIREWORKS_API_KEY"), clean_env.get("OPENCODE_API_KEY")),
      ("fw_good_key_1234", "oc_go_good_5678"))
check("auto-update, raw CLAUDE.md, .claude/skills, and filewatcher disabled",
      (clean_env.get("OPENCODE_DISABLE_AUTOUPDATE"),
       clean_env.get("OPENCODE_DISABLE_CLAUDE_CODE_PROMPT"),
       clean_env.get("OPENCODE_DISABLE_CLAUDE_CODE_SKILLS"),
       clean_env.get("OPENCODE_DISABLE_FILEWATCHER")),
      ("1", "1", "1", "1"))
inline_cfg = json.loads(clean_env["OPENCODE_CONFIG_CONTENT"])
allowed_provs = sorted(
    r["resource"] for r in inline_cfg["policies"]
    if r.get("action") == "provider.use" and r.get("effect") == "allow"
)
check("OPENCODE_CONFIG_CONTENT enables only connected backends via policies",
      (allowed_provs,
       inline_cfg.get("automations"),
       inline_cfg.get("update"),
       {"action": "plugin.use", "resource": "*", "effect": "deny"} in inline_cfg["policies"],
       {"action": "tool.use", "resource": "generate_image:*", "effect": "deny"} in inline_cfg["policies"]),
      (["fireworks-ai", "opencode-go"], False, "disable", True, True))


# -- 4. Translator: V2 streaming, reasoning filter, subagents, bg tasks, spend -

tr = oc.Translator("loam-sess-1", "ses_root")
evs = tr.reset_turn(model="fireworks-ai/accounts/fireworks/models/kimi-k3p1-pro")
check("reset_turn emits system/init for opencode",
      (evs[0]["type"], evs[0]["subtype"], evs[0]["provider"]), ("system", "init", "opencode"))

# Reasoning events are completely separate from session.text.* and ignored!
assert tr.feed({"type": "session.reasoning.started", "data": {"sessionID": "ses_root", "assistantMessageID": "m1", "ordinal": 0}}) == []
reason_out = tr.feed({"type": "session.reasoning.delta", "data": {"sessionID": "ses_root", "assistantMessageID": "m1", "ordinal": 0, "delta": "SECRET_CHAIN_OF_THOUGHT"}})
check("reasoning deltas strictly filtered out", reason_out, [])

# Tool call spawning a child subagent session: subagent text MUST NOT leak to root!
assert tr.feed({"type": "session.tool.input.started", "data": {"sessionID": "ses_root", "assistantMessageID": "m1", "id": "call_sub_1", "name": "subagent"}}) == []
task_out = tr.feed({"type": "session.tool.called", "data": {
    "sessionID": "ses_root", "assistantMessageID": "m1", "id": "call_sub_1",
    "input": {"prompt": "check"}, "executed": False,
}})
check("subagent tool mapped to Agent tool_use",
      task_out[0]["message"]["content"][0]["name"], "Agent")
tr.feed({"type": "session.tool.progress", "data": {
    "sessionID": "ses_root", "assistantMessageID": "m1", "id": "call_sub_1",
    "metadata": {"sessionID": "ses_child"},
}})
tr.feed({"type": "session.created", "data": {"sessionID": "ses_child", "parentID": "ses_root"}})
bg_start = tr.feed({"type": "experimental.job.updated", "data": {"info": {
    "kind": "subagent", "id": "job_sub_1", "sessionID": "ses_root",
    "childSessionID": "ses_child", "status": "running", "description": "Check repo",
}}})
check("running subagent job emits background_tasks_changed",
      (bg_start[0]["type"], bg_start[0]["subtype"], bg_start[0]["tasks"][0]["task_id"]),
      ("system", "background_tasks_changed", "job_sub_1"))
sub_delta = tr.feed({"type": "session.text.delta", "data": {"sessionID": "ses_child", "assistantMessageID": "m_sub", "ordinal": 0, "delta": "SUBAGENT_PRIVATE"}})
check("subagent deltas never streamed to root", sub_delta, [])
sub_done = tr.feed({"type": "session.text.ended", "data": {"sessionID": "ses_child", "assistantMessageID": "m_sub", "ordinal": 0, "text": "SUBAGENT_PRIVATE"}})
check("subagent final text nested under parent_tool_use_id",
      sub_done[0]["parent_tool_use_id"], "call_sub_1")

# Root assistant text streams token-by-token and closes on session.step.ended with accurate usage!
tr.feed({"type": "session.text.started", "data": {"sessionID": "ses_root", "assistantMessageID": "m1", "ordinal": 0}})
d1 = tr.feed({"type": "session.text.delta", "data": {"sessionID": "ses_root", "assistantMessageID": "m1", "ordinal": 0, "delta": "Hello "}})
d2 = tr.feed({"type": "session.text.delta", "data": {"sessionID": "ses_root", "assistantMessageID": "m1", "ordinal": 0, "delta": "world!"}})
check("root text streams content_block_delta",
      (d1[-1]["event"]["delta"]["text"], d2[0]["event"]["delta"]["text"]), ("Hello ", "world!"))
tr.feed({"type": "session.text.ended", "data": {"sessionID": "ses_root", "assistantMessageID": "m1", "ordinal": 0, "text": "Hello world!"}})
step_evs = tr.feed({"type": "session.step.ended", "data": {
    "sessionID": "ses_root", "assistantMessageID": "m1", "finish": "stop",
    "cost": 0, "tokens": {"input": 1000, "output": 500, "reasoning": 0, "cache": {"read": 2000, "write": 0}},
}})
asst = next(e for e in step_evs if e["type"] == "assistant")
check("session.step.ended closes root text with accurate step usage",
      (asst["parent_tool_use_id"], asst["message"]["content"][0]["text"],
       asst["message"]["usage"]["input_tokens"], asst["message"]["usage"]["cache_read_input_tokens"]),
      (None, "Hello world!", 1000, 2000))
fin = tr.feed({"type": "session.execution.succeeded", "data": {"sessionID": "ses_root"}})
res = fin[-1]
check("session.execution.succeeded finishes turn with estimated Fireworks USD cost and contextWindow",
      (res["type"], res["subtype"], res["result"], res["total_cost_usd"] > 0,
       res["modelUsage"]["fireworks-ai/accounts/fireworks/models/kimi-k3p1-pro"]["contextWindow"]),
      ("result", "success", "Hello world!", True, 262144))

# Background subagent completion clears background_tasks, notifies, and root auto-opens follow-up turn!
bg_end = tr.feed({"type": "experimental.job.updated", "data": {"info": {
    "kind": "subagent", "id": "job_sub_1", "sessionID": "ses_root",
    "childSessionID": "ses_child", "status": "completed", "description": "Check repo",
}}})
check("completed subagent emits empty background_tasks_changed + task_notification",
      ([e["subtype"] for e in bg_end], bg_end[0]["tasks"], bg_end[1]["task_id"]),
      (["background_tasks_changed", "task_notification"], [], "job_sub_1"))
wake_init = tr.feed({"type": "session.execution.started", "data": {"sessionID": "ses_root"}})
check("parent follow-up execution auto-opens a fresh turn",
      (wake_init[0]["type"], wake_init[0]["subtype"], tr.done), ("system", "init", False))
tr.feed({"type": "session.text.ended", "data": {"sessionID": "ses_root", "assistantMessageID": "m2", "ordinal": 0, "text": "Subagent done."}})
wake_fin = tr.feed({"type": "session.execution.succeeded", "data": {"sessionID": "ses_root"}})
check("follow-up turn finishes cleanly with result",
      (wake_fin[-1]["type"], wake_fin[-1]["result"], tr.done), ("result", "Subagent done.", True))

# Honest Fireworks spend ledger (no invented quota bar when Go is disconnected).
oc.record_spend("fireworks-ai/accounts/fireworks/models/kimi-k3p1-pro", res["total_cost_usd"], res["usage"], session_id="s1")
oc.sign_out_go()
oc.invalidate_cache()
fw_only_usage = oc.read_usage()
check("Fireworks-only usage has spend figure and zero invented quota bars",
      (fw_only_usage is not None and "spend" in fw_only_usage
       and fw_only_usage["spend"]["turns_30d"] == 1
       and "five_hour" not in fw_only_usage and "seven_day" not in fw_only_usage),
      True)


# -- 5. Automatic provider preference order -----------------------------------

orig_avail = pdef.available
try:
    pdef.available = lambda p, login=None: (p in ("claude-code", "opencode"), None)
    check("auto prefers claude-code over opencode", pdef.automatic(), "claude-code")
    pdef.available = lambda p, login=None: (p in ("codex", "opencode"), None)
    check("auto prefers codex over opencode", pdef.automatic(), "codex")
    pdef.available = lambda p, login=None: (p in ("antigravity", "opencode"), None)
    check("auto prefers antigravity over opencode", pdef.automatic(), "antigravity")
    pdef.available = lambda p, login=None: (p == "opencode", None)
    check("auto picks opencode ONLY when sole connected provider", pdef.automatic(), "opencode")
finally:
    pdef.available = orig_avail


# -- 6. OpenCode 2.x form card translation ------------------------------------

v2_form = {
    "id": "frm_1",
    "sessionID": "ses_root",
    "title": "Pick scope",
    "fields": [
        {
            "key": "branch",
            "type": "string",
            "title": "Which branch?",
            "options": [
                {"value": "main", "label": "Main branch"},
                {"value": "dev", "label": "Dev branch"},
            ],
            "required": True,
        },
        {
            "key": "tags",
            "type": "multiselect",
            "title": "Tags",
            "options": [
                {"value": "a", "label": "Alpha"},
                {"value": "b", "label": "Beta"},
            ],
            "required": False,
        },
    ],
}
asked = qfmt.from_opencode(v2_form)
check("from_opencode parses V2 Form.Info fields",
      (asked[0]["id"], asked[0]["question"], asked[1]["multi"]),
      ("branch", "Which branch?", True))
checked = qfmt.check(asked, {"branch": ["Dev branch"], "tags": ["Alpha", "Beta"]})
check("to_opencode formats V2 Form.Reply answer object using option values",
      qfmt.to_opencode(asked, checked, form=v2_form),
      {"answer": {"branch": "dev", "tags": ["a", "b"]}})


# -- 7. Broker backend routes (PUT/DELETE /v1/providers/opencode/backends/opencode-go) --

import importlib.machinery  # noqa: E402
import importlib.util  # noqa: E402

loader = importlib.machinery.SourceFileLoader("session_broker", str(AGENTS / "bin" / "session-broker"))
spec = importlib.util.spec_from_loader(loader.name, loader)
broker_mod = importlib.util.module_from_spec(spec)
loader.exec_module(broker_mod)


class FakeWriter:
    def __init__(self):
        self.buf = bytearray()

    def write(self, data: bytes):
        self.buf.extend(data)

    async def drain(self):
        pass


class FakeBusyOpenCode:
    provider = "opencode"

    def is_live(self):
        return True

    def busy(self):
        return "working"


async def test_broker_routes():
    b = broker_mod.Broker()
    server = broker_mod.Server(b)

    async def req(method, path, payload=None):
        w = FakeWriter()
        try:
            await server.route(method, path, {}, payload or {}, w)
        except broker_mod.BrokerError as exc:
            return exc.status, {"error": exc.message}
        raw = w.buf.decode("utf-8", errors="replace")
        head, _, body = raw.partition("\r\n\r\n")
        status = int(head.splitlines()[0].split()[1])
        return status, json.loads(body) if body.strip() else None

    st, body = await req("PUT", "/v1/providers/opencode/backends/opencode-go", {"key": "oc_go_good_5678"})
    check("PUT /v1/providers/opencode/backends/opencode-go connects Go",
          (st, body["ok"], "oc_go_good_5678" not in json.dumps(body)), (200, True, True))
    st_row, provs = await req("GET", "/v1/providers")
    oc_row = next(p for p in provs["providers"] if p["id"] == "opencode")
    check("GET /v1/providers shows OpenCode connected with Fireworks & OpenCode Go models",
          (oc_row["connected"], {m["source"] for m in oc_row["models"]}),
          (True, {"Fireworks", "OpenCode Go"}))
    caps = {p["id"]: p.get("capabilities") for p in provs["providers"]}
    check("GET /v1/providers advertises video capability per provider",
          caps,
          {"claude-code": {"video": False}, "codex": {"video": False},
           "antigravity": {"video": True}, "opencode": {"video": False}})
    fw_backend = next(b for b in oc_row["backends"] if b["id"] == "fireworks")
    check("OpenCode Fireworks backend declares key_field for onboarding",
          fw_backend.get("key_field"), "FIREWORKS_API_KEY")
    check("OpenCode Fireworks backend description is plain (no 'shared' jargon)",
          fw_backend.get("description"),
          "Pay-per-token open models, using your own Fireworks AI key.")

    # Disconnect refused with 409 while an OpenCode session is busy.
    b.sessions["busy-oc"] = FakeBusyOpenCode()
    st_busy, _ = await req("DELETE", "/v1/providers/opencode/backends/opencode-go")
    check("DELETE backend refused with 409 while OpenCode session is busy", st_busy, 409)
    b.sessions.pop("busy-oc", None)

    st_del, body_del = await req("DELETE", "/v1/providers/opencode/backends/opencode-go")
    check("DELETE /v1/providers/opencode/backends/opencode-go disconnects Go while keeping Fireworks",
          (st_del, body_del["provider"]["connected"],
           {m["source"] for m in body_del["provider"]["models"]}),
          (200, True, {"Fireworks"}))

    # Forgetting Fireworks key via /v1/keys/fireworks invalidates OpenCode cache immediately.
    st_fk, _ = await req("DELETE", "/v1/keys/fireworks")
    _, provs_after = await req("GET", "/v1/providers")
    oc_after = next(p for p in provs_after["providers"] if p["id"] == "opencode")
    check("DELETE /v1/keys/fireworks disconnects OpenCode immediately",
          (st_fk, oc_after["connected"]), (200, False))


asyncio.run(test_broker_routes())


# -- 8. Provisioning & pin extraction -----------------------------------------

ws = WORKSPACES / "iris"
ws.mkdir(parents=True, exist_ok=True)
(ws / "agent.json").write_text(json.dumps({"name": "iris", "workspace": str(ws), "vault": str(VAULT)}), encoding="utf-8")
(ws / "soul.md").write_text("You are Iris.\n", encoding="utf-8")
(ws / "CLAUDE.md").write_text("You are Iris.\n@soul.md\n", encoding="utf-8")
prov_loader = importlib.machinery.SourceFileLoader("provision_mod", str(AGENTS / "bin" / "provision"))
prov_spec = importlib.util.spec_from_loader(prov_loader.name, prov_loader)
prov_mod = importlib.util.module_from_spec(prov_spec)
prov_loader.exec_module(prov_mod)
prov_mod.provision_opencode(["iris"])
oc_cfg_file = ws / ".opencode" / "opencode.json"
check("bin/provision --opencode writes .opencode/opencode.json", oc_cfg_file.is_file(), True)
oc_cfg = json.loads(oc_cfg_file.read_text(encoding="utf-8"))
check(".opencode/opencode.json points at rendered instructions (never AGENTS.md)",
      (oc_cfg["instructions"] == [str(oc.instructions_path("iris"))]
       and not (ws / "AGENTS.md").exists()
       and oc.instructions_path("iris").is_file()
       and "You are Iris." in oc.instructions_path("iris").read_text(encoding="utf-8")),
      True)
check(".opencode/opencode.json sets V2 neutral persona agent, automations off, direct MCPs, and denied built-in media/browser",
      (oc_cfg.get("default_agent") == oc.PERSONA_AGENT
       and oc_cfg.get("automations") is False
       and oc_cfg.get("update") == "disable"
       and oc_cfg.get("agents", {}).get(oc.PERSONA_AGENT, {}).get("mode") == "primary"
       and oc_cfg.get("agents", {}).get(oc.PERSONA_AGENT, {}).get("system") == oc.PERSONA_PROMPT
       and isinstance(oc_cfg.get("mcp", {}).get("servers"), dict)
       and all(s.get("codemode") is False and s.get("protocol") == "legacy"
               for s in oc_cfg["mcp"]["servers"].values())
       and {"action": "generate_image", "resource": "*", "effect": "deny"} in oc_cfg.get("permissions", [])),
      True)

oc_pin = pins.OpenCode()
check("loam_pins.OpenCode pin & version_of work cleanly",
      (oc_pin.name, oc_pin.pin, oc_pin.version_of(FAKE_OC)),
      ("opencode", "2.5.1", "2.5.1"))


if shutil.which("ffmpeg"):
    photo = TMP / "tall.jpg"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:size=400x2500",
         "-frames:v", "1", "-threads", "1", str(photo)], check=True,
    )
    incomplete = photo.read_bytes()[:-2]
    photo.write_bytes(incomplete)
    repaired = oc.inline_image({"name": photo.name, "path": str(photo), "type": "image/jpeg"})
    output = base64.b64decode(repaired["uri"].split(",", 1)[1]) if repaired else b""
    check("a tall JPEG missing its end marker becomes a complete viewing copy",
          (output.startswith(b"\xff\xd8"), output.endswith(b"\xff\xd9"),
           photo.read_bytes() == incomplete), (True, True, True))

    png = TMP / "example.png"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:size=64x64",
         "-frames:v", "1", "-threads", "1", str(png)], check=True,
    )
    image = oc.inline_image({"name": png.name, "path": str(png), "type": "image/png"})
    check("PNG is sent as a fresh PNG with the original name",
          (image["uri"].startswith("data:image/png;base64,"), image["name"]) if image else None,
          (True, "example.png"))
    png.write_bytes(b"an unreadable image")
    check("an unreadable image is omitted",
          oc.inline_image({"path": str(png), "type": "image/png"}), None)


# -- 9. Wake adapter against mock V2 HTTP+SSE OpenCode server -----------------

class MockOpenCodeWakeServer:
    def __init__(self, events_to_send):
        self.events = events_to_send
        self.requests = []
        self.proc = type("P", (), {"poll": lambda self_: None})()
        self._idx = 0

    def request(self, method, path, body=None, timeout=90.0):
        self.requests.append((method, path, body))
        if method == "POST" and path == "/api/session":
            return {"id": "ses_wake_1"}
        return {}

    def http(self, method, path, body=None, timeout=10.0):
        self.requests.append((method, path, body))
        if path.startswith("/api/experimental/job") or path.endswith("/inbox"):
            return 200, {"data": []}
        return 200, {"data": {}}

    def next_event(self, timeout=2.0):
        if self._idx < len(self.events):
            ev = self.events[self._idx]
            self._idx += 1
            return ev
        return None


wake_events = [
    {"type": "session.execution.started", "data": {"sessionID": "ses_wake_1"}},
    {"type": "permission.asked", "data": {"id": "per_1", "sessionID": "ses_wake_1", "action": "shell", "resources": ["ls"]}},
    {"type": "form.created", "data": {"form": {"id": "frm_1", "sessionID": "ses_wake_1", "fields": []}}},
    {"type": "session.created", "data": {"sessionID": "ses_sub_1", "parentID": "ses_wake_1"}},
    {"type": "session.text.ended", "data": {"sessionID": "ses_sub_1", "assistantMessageID": "m_sub", "ordinal": 0, "text": "SUBAGENT_SHOULD_NOT_BE_REPLY"}},
    {"type": "session.step.started", "data": {"sessionID": "ses_wake_1", "assistantMessageID": "m_root", "model": {"providerID": "opencode-go", "id": "glm-5.3"}}},
    {"type": "session.text.ended", "data": {"sessionID": "ses_wake_1", "assistantMessageID": "m_root", "ordinal": 0, "text": "Wake done cleanly."}},
    {"type": "session.step.ended", "data": {"sessionID": "ses_wake_1", "assistantMessageID": "m_root", "finish": "stop", "cost": 0, "tokens": {"input": 400, "output": 50, "reasoning": 0, "cache": {"read": 100, "write": 0}}}},
    {"type": "session.execution.succeeded", "data": {"sessionID": "ses_wake_1"}},
]
mock_srv = MockOpenCodeWakeServer(wake_events)
out = oc_wake.drive(mock_srv, "ses_wake_1", "Reflect.", model="opencode-go/glm-5.3")
check("wake drive succeeds with root reply (subagent text excluded)",
      (out.ok, out.reply, out.subagents, out.model),
      (True, "Wake done cleanly.", 1, "opencode-go/glm-5.3"))
check("wake drive auto-approves permission and cancels form unattended",
      (any(p == "/api/session/ses_wake_1/permission/per_1/reply" and b == {"decision": "once"} for _, p, b in mock_srv.requests),
       any(m == "DELETE" and p == "/api/session/ses_wake_1/form/frm_1" for m, p, _ in mock_srv.requests)),
      (True, True))

# Non-transient retry (e.g., provider.go-access / quota) interrupts immediately instead of spinning.
retry_events = [
    {"type": "session.execution.started", "data": {"sessionID": "ses_retry_1"}},
    {"type": "session.retry.scheduled", "data": {
        "sessionID": "ses_retry_1", "assistantMessageID": "m_r1", "attempt": 1, "at": 1000,
        "error": {"type": "provider.go-access", "message": "OpenCode Go subscription required", "status": 403},
    }},
]
retry_srv = MockOpenCodeWakeServer(retry_events)
retry_out = oc_wake.drive(retry_srv, "ses_retry_1", "Hi", model="opencode-go/glm-5.3")
check("wake drive interrupts immediately on provider.go-access / non-transient retry",
      (retry_out.ok, "subscription required" in (retry_out.error or "").lower(),
       oc_wake.account_refusal(retry_out) is not None,
       any(p == "/api/session/ses_retry_1/interrupt" for _, p, _ in retry_srv.requests)),
      (False, True, True, True))

srv.shutdown()
shutil.rmtree(TMP, ignore_errors=True)

if FAILS:
    print(f"\nFAILED ({len(FAILS)}): {', '.join(FAILS)}")
    sys.exit(1)
print("\nALL PASSED")
