"""OpenCode provider integration: shared Fireworks AI key, OpenCode Go sign-in,
live model discovery, usage/spend reading, workspace instructions, and SSE
event translation for ``opencode serve``.

Backends are registered in ``BACKENDS`` so a third inference provider can be
added without changing the broker's routes or the web app's Connections page.
OpenCode reads as connected only when at least one backend has a usable
credential (or when ``LOAM_OPENCODE_ALLOW_FREE=1`` is explicitly enabled for
offline/scratch proof runs).

Stdlib only. Never prints or returns secret values.
"""

from __future__ import annotations

import base64
import gzip
import http.client
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import loam_broker as cfg
import loam_config as lc
import loam_keys as keys
import loam_provider_usage as usage_store

# The official binary, pinned by lib/loam_pins.py (installed under
# ~/.local/share/opencode/versions/<ver>/opencode and linked from ~/.local/bin/opencode).
OPENCODE = str(lc.OPENCODE_BIN)

# Durable OpenCode state lives under Loam's state dir so it stays on the
# person's data disk (`install.sh --data-dir`) and stays isolated from any
# interactive OpenCode config in the user's home directory.
HOME = cfg.STATE_DIR / "opencode"
DATA_HOME = HOME / "data"
CONFIG_HOME = HOME / "config"
STATE_HOME = HOME / "state"
CACHE_HOME = lc.HOME / ".cache" / "loam" / "opencode"
INSTRUCTIONS_DIR = HOME / "instructions"
GO_AUTH_FILE = HOME / "go-auth.json"
MODELS_FILE = HOME / "models.json"
USAGE_FILE = HOME / "usage.json"
SPEND_FILE = HOME / "spend.json"

# Per-persona workspace config rendered by `bin/provision --opencode`.
CONFIG_FILE = Path(".opencode") / "opencode.json"

PROVIDER_LINE = (
    "You are running on OpenCode through Loam's broker: the box's shell and "
    "OpenCode's own tools, and the MCP tools below; Claude Code's Read, Edit, "
    "Grep, Agent, ToolSearch and Skill are not here under those names."
)

# Custom primary agent declared in each persona's `.opencode/opencode.json` so
# persona conversations, wakes and crons run under a short neutral base prompt
# plus Loam's loaded instructions instead of OpenCode's built-in CLI coding
# prompt. Engineer jobs disable project config and keep OpenCode's coding prompt.
PERSONA_AGENT = "loam-persona"
PERSONA_PROMPT = (
    "You are an AI persona running in Loam. Follow your loaded instructions "
    "and use the tools available to you to help the user."
)

# Foreign LLM keys that OpenCode auto-detects from the process environment.
# Stripped before launching OpenCode so a persona only sees the backends the
# owner explicitly connected for OpenCode.
STRIPPED_ENV = (
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
    "GOOGLE_GENERATIVE_AI_API_KEY", "CLOUDFLARE_API_KEY", "GROQ_API_KEY",
    "XAI_API_KEY", "OPENROUTER_API_KEY", "TOGETHER_API_KEY", "DEEPINFRA_API_KEY",
    "MISTRAL_API_KEY", "COHERE_API_KEY", "PERPLEXITY_API_KEY", "CEREBRAS_API_KEY",
    "FIREWORKS_API_KEY", "OPENCODE_API_KEY", "OPENCODE_ZEN_API_KEY",
    "OPENCODE_CONSOLE_TOKEN",
)

# Declarative backend registry. Adding a third inference provider later is one
# entry here plus its live model fetcher; the broker row and Connections page
# render dynamically from this list.
BACKENDS: tuple[dict, ...] = (
    {
        "id": "fireworks",
        "opencode_id": "fireworks-ai",
        "name": "Fireworks AI",
        "short_name": "Fireworks",
        "kind": "shared-key",
        "key_provider": "fireworks",
        "key_field": "FIREWORKS_API_KEY",
        "where": "https://app.fireworks.ai/settings/users/api-keys",
        "description": "Pay-per-token open models, using your own Fireworks AI key.",
    },
    {
        "id": "opencode-go",
        "opencode_id": "opencode-go",
        "name": "OpenCode Go",
        "short_name": "OpenCode Go",
        "kind": "api-key",
        "where": "https://opencode.ai/console",
        "description": "OpenCode’s $10/month plan for open coding models.",
    },
)

BACKENDS_BY_ID = {b["id"]: b for b in BACKENDS}

LOGIN_CACHE_S = 60
MODELS_CACHE_S = 300
HTTP_TIMEOUT_S = 20
SPEND_RETENTION_DAYS = 90
USER_AGENT = "Loam/1.0"

# Non-chat / non-tool model slug patterns on Fireworks to exclude from agent pickers.
_NON_CHAT_RE = re.compile(
    r"(embed|embedding|whisper|flux|stable-diffusion|sdxl|sd3|rerank|guard|"
    r"shield|audio|tts|stt|speech|vision-encoder|clip|ocr|nomic-embed|bge-)",
    re.I,
)

# Dynamic default preference order over normalized model slugs (best open-weight
# agentic coding models with strong tool calling and large context first).
_DEFAULT_PREFERENCE = (
    "kimi-k3.1-pro",
    "kimi-k3p1-pro",
    "kimi-latest",
    "glm-5.3",
    "glm-5p3",
    "glm-latest",
    "deepseek-v4.1-flash",
    "deepseek-v4p1-flash-1017",
    "deepseek-v4p1-flash",
    "deepseek-flash-latest",
    "deepseek-v4-pro",
    "qwen4-max",
    "qwen3.8-max",
    "qwen3p8-max",
    "kimi-k3",
    "glm-5.3-flash",
    "glm-5p3-flash",
    "glm-flash-latest",
    "kimi-fast-latest",
)
_SECONDARY_TIER_RE = re.compile(r"-(priority|spot|flex|ultrafast|fast|preview|us)$", re.I)


def _fireworks_base() -> str:
    return (os.environ.get("LOAM_FIREWORKS_URL")
            or "https://api.fireworks.ai/inference/v1").rstrip("/")


def _fireworks_mgmt_base() -> str:
    return (os.environ.get("LOAM_FIREWORKS_MGMT_URL")
            or "https://api.fireworks.ai").rstrip("/")


def _go_base() -> str:
    return (os.environ.get("LOAM_OPENCODE_GO_URL")
            or "https://opencode.ai/inference/go/v1").rstrip("/")


def _allow_free() -> bool:
    return os.environ.get("LOAM_OPENCODE_ALLOW_FREE") == "1"


def _write_private_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _mask(secret: str | None) -> str | None:
    if not secret:
        return None
    return f"…{secret[-4:]}" if len(secret) >= 16 else "set"


def _http_json(url: str, headers: dict[str, str] | None = None,
               who: str = "provider", timeout: float = HTTP_TIMEOUT_S) -> tuple[int | None, dict, str]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                body = {}
            return r.status, body if isinstance(body, dict) else {}, ""
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read() or b"{}")
        except ValueError:
            body = {}
        return exc.code, body if isinstance(body, dict) else {}, ""
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return None, {}, f"Could not reach {who} ({reason}); try again."


# -- credentials --------------------------------------------------------------

def fireworks_key() -> tuple[str | None, str | None]:
    """The shared Fireworks key from Settings › Connections › API keys."""
    return keys.shared_secret("fireworks", "FIREWORKS_API_KEY")


def _fireworks_key_refused() -> str | None:
    """If the saved Fireworks key failed its last recheck, return why."""
    checks = keys._checks()
    rec = checks.get("fireworks")
    if isinstance(rec, dict) and rec.get("ok") is False:
        return rec.get("why") or "The shared Fireworks API key failed its last check."
    return None


def go_auth_record() -> dict | None:
    return _read_json(GO_AUTH_FILE)


def go_key() -> str | None:
    rec = go_auth_record()
    val = rec.get("api_key") if isinstance(rec, dict) else None
    return val if isinstance(val, str) and val.strip() else None


def check_go_key(api_key: str) -> tuple[bool, str, dict | None]:
    """Validate an OpenCode Go API key live against the Go usage endpoint.
    Returns ``(ok, sentence, raw_usage_payload)``. Proves both key validity and
    an active Go subscription (403 returns ``EntitlementError``)."""
    code, body, down = _http_json(
        f"{_go_base()}/usage",
        {"Authorization": f"Bearer {api_key}"},
        "OpenCode Go",
    )
    if code is None:
        return False, down, None
    if code < 300:
        return True, "OpenCode Go accepted the key.", body
    err = body.get("error") if isinstance(body.get("error"), dict) else {}
    msg = str(err.get("message") or body.get("message") or "").split("\n")[0][:220]
    if code == 401:
        return False, "OpenCode says this is not a valid API key. Check that it was pasted whole.", None
    if code == 403:
        if msg:
            return False, msg, None
        return False, "This OpenCode key does not have an active OpenCode Go subscription.", None
    if code == 429:
        return True, "OpenCode Go accepted the key, and says it is at its rate limit for now.", None
    return False, f"OpenCode Go answered {code} when checking the key; try again.", None


def save_go_key(raw_key: str) -> dict:
    """Check and save an OpenCode Go API key. Raises ValueError on refusal."""
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise ValueError("Paste your OpenCode Go API key first.")
    key = raw_key.strip()
    if len(key) > keys.VALUE_MAX or any(ord(c) < 32 or c in "\"'" for c in key):
        raise ValueError("That does not look like an API key: it is too long or has an invalid character.")
    ok, why, raw_usage = check_go_key(key)
    if not ok:
        raise ValueError(why)
    rec = {
        "api_key": key,
        "saved_at": cfg.now_iso(),
        "checked": {"at": cfg.now_iso(), "ok": True, "why": why},
    }
    _write_private_json(GO_AUTH_FILE, rec)
    if isinstance(raw_usage, dict):
        parsed = usage_from_go_payload(raw_usage)
        if parsed:
            _save_combined_usage(go_usage=parsed)
    invalidate_cache()
    state = login_state(fresh=True)
    return {"ok": True, "message": why, "state": state}


def sign_out_go() -> dict:
    """Remove the OpenCode Go credential from the box. Never touches the shared
    Fireworks key (which belongs to API keys)."""
    removed = False
    try:
        GO_AUTH_FILE.unlink()
        removed = True
    except FileNotFoundError:
        pass
    # Drop Go windows from cached usage while preserving Fireworks spend if any.
    existing = read_usage()
    if existing:
        if existing.get("spend") and fireworks_key()[0]:
            cleaned = {
                "provider": "opencode",
                "seen_at": cfg.now_iso(),
                "source": existing.get("source") or "event",
                "spend": existing["spend"],
            }
            usage_store.write_json(USAGE_FILE, cleaned)
        else:
            try:
                USAGE_FILE.unlink()
            except FileNotFoundError:
                pass
    invalidate_cache()
    state = login_state(fresh=True)
    return {"removed": removed, "login": row_login(state)}


# -- OpenCode built-in catalog enrichment -------------------------------------

def _normalize_catalog_model(info: dict) -> dict:
    """Normalize a V2 (or V1) models.dev model record into a uniform lookup dict."""
    if not isinstance(info, dict):
        return {}
    out = dict(info)
    # V2 capabilities.tools -> tool_call compatibility
    caps = info.get("capabilities")
    if isinstance(caps, dict) and "tools" in caps and "tool_call" not in out:
        out["tool_call"] = bool(caps.get("tools"))
    if info.get("disabled") is True and "status" not in out:
        out["status"] = "deprecated"
    # V2 variants is a list of {id, ...}; V1 is a dict {id: {...}}
    variants = info.get("variants")
    if isinstance(variants, list):
        vdict: dict = {}
        for v in variants:
            if isinstance(v, dict) and isinstance(v.get("id"), str) and v["id"]:
                vdict[v["id"]] = v
        out["variants"] = vdict
    # V2 cost may be a list of tier objects [{input, output, cache: {read, write}}]
    cost = info.get("cost")
    if isinstance(cost, list) and cost and isinstance(cost[0], dict):
        out["cost"] = cost[0]
    return out


def _catalog_from_db() -> dict:
    """Read OpenCode 2.x's cached models.dev catalog from ``opencode.db`` ``kv``
    (stored base64+gzip under ``models-dev:*:catalog``)."""
    db = DATA_HOME / "opencode" / "opencode.db"
    if not db.is_file():
        return {}
    con = None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        row = con.execute(
            "SELECT value FROM kv WHERE key LIKE 'models-dev:%:catalog' ORDER BY key DESC LIMIT 1"
        ).fetchone()
    except (OSError, sqlite3.Error):
        return {}
    finally:
        if con is not None:
            con.close()
    if not row or not isinstance(row[0], str):
        return {}
    try:
        wrapper = json.loads(row[0])
        raw_base = wrapper.get("base") if isinstance(wrapper, dict) else None
        if not isinstance(raw_base, str) or not raw_base:
            return {}
        decoded = gzip.decompress(base64.b64decode(raw_base))
        entries = json.loads(decoded)
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(entries, list):
        return {}
    out: dict = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        pid = (item.get("info") or {}).get("id") if isinstance(item.get("info"), dict) else item.get("id")
        if not isinstance(pid, str) or not pid:
            continue
        raw_models = item.get("models")
        models_map: dict[str, dict] = {}
        if isinstance(raw_models, list):
            for m in raw_models:
                if isinstance(m, dict):
                    mid = m.get("id") or m.get("modelID")
                    if isinstance(mid, str) and mid:
                        models_map[mid] = _normalize_catalog_model(m)
        elif isinstance(raw_models, dict):
            for mid, m in raw_models.items():
                if isinstance(mid, str) and isinstance(m, dict):
                    models_map[mid] = _normalize_catalog_model(m)
        if models_map:
            out[pid] = {"models": models_map}
    return out


def _opencode_models_cache() -> dict:
    """Read OpenCode's local models.dev catalog (V2 SQLite ``kv`` first, then
    legacy ``models.json``) to enrich live Fireworks model names, reasoning
    variants, and per-token pricing."""
    from_db = _catalog_from_db()
    if from_db:
        return from_db
    candidates = [
        CACHE_HOME / "opencode" / "models.json",
        lc.HOME / ".cache" / "opencode" / "models.json",
    ]
    for path in candidates:
        data = _read_json(path)
        if data:
            normalized: dict = {}
            for pid, pval in data.items():
                if isinstance(pval, dict) and isinstance(pval.get("models"), dict):
                    normalized[pid] = {
                        "models": {
                            mid: _normalize_catalog_model(m)
                            for mid, m in pval["models"].items()
                            if isinstance(m, dict)
                        }
                    }
            if normalized:
                return normalized
    return {}


def _slug_to_name(raw_id: str) -> str:
    """Turn a Fireworks slug like ``accounts/fireworks/models/deepseek-v4p1-flash``
    into a readable label when OpenCode's catalog does not name it."""
    tail = raw_id.rsplit("/", 1)[-1]
    tail = re.sub(r"(\d)p(\d)", r"\1.\2", tail)
    parts = [p for p in re.split(r"[-_]+", tail) if p]
    out = []
    upper = {"glm", "us", "vl", "ai", "oss", "gpt", "fp8", "nvfp4"}
    for p in parts:
        low = p.lower()
        if low in upper:
            out.append(low.upper())
        elif low == "deepseek":
            out.append("DeepSeek")
        elif low == "qwen":
            out.append("Qwen")
        elif low == "minimax":
            out.append("MiniMax")
        elif low == "mimo":
            out.append("MiMo")
        elif re.match(r"^v\d", low):
            out.append("V" + p[1:])
        else:
            out.append(p[:1].upper() + p[1:])
    return " ".join(out) or raw_id


# -- live model discovery -----------------------------------------------------

def _fetch_fireworks_models(api_key: str) -> tuple[list[dict], str | None]:
    """Read live models from Fireworks ``GET /inference/v1/models`` and enrich
    with OpenCode's catalog metadata (display name, variants, pricing)."""
    code, body, down = _http_json(
        f"{_fireworks_base()}/models",
        {"Authorization": f"Bearer {api_key}"},
        "Fireworks",
    )
    if code is None:
        return [], down
    if code == 401:
        return [], "Fireworks says the shared API key is not valid."
    if code == 403:
        err = body.get("error") if isinstance(body.get("error"), dict) else {}
        msg = str(err.get("message") or body.get("message") or "")[:200]
        return [], f"Fireworks refused the shared API key{': ' + msg if msg else '.'}"
    if code >= 300:
        return [], f"Fireworks answered {code} when listing models."

    raw_list = body.get("data") if isinstance(body.get("data"), list) else []
    catalog = (_opencode_models_cache().get("fireworks-ai") or {}).get("models") or {}

    models: list[dict] = []
    seen: set[str] = set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        raw_id = raw_id.strip()
        if raw_id in seen:
            continue
        # Respect explicit capability flags from Fireworks when present.
        if item.get("supports_tools") is False:
            continue
        kind = str(item.get("kind") or "").lower()
        if kind and any(w in kind for w in ("embed", "image", "audio", "whisper", "rerank")):
            continue
        if item.get("supports_tools") is not True and _NON_CHAT_RE.search(raw_id):
            continue

        cat = catalog.get(raw_id) if isinstance(catalog, dict) else None
        if isinstance(cat, dict) and cat.get("status") == "deprecated":
            continue
        if isinstance(cat, dict) and cat.get("tool_call") is False:
            continue

        seen.add(raw_id)
        name = (cat.get("name") if isinstance(cat, dict) and isinstance(cat.get("name"), str)
                else None) or _slug_to_name(raw_id)
        ctx = item.get("context_length")
        if not isinstance(ctx, int) or ctx <= 0:
            ctx = ((cat.get("limit") or {}).get("context") if isinstance(cat, dict) else None)
            if not isinstance(ctx, int) or ctx <= 0:
                ctx = None
        variants = list((cat.get("variants") or {}).keys()) if isinstance(cat, dict) and isinstance(cat.get("variants"), dict) else []
        cost = cat.get("cost") if isinstance(cat, dict) and isinstance(cat.get("cost"), dict) else None
        models.append({
            "id": f"fireworks-ai/{raw_id}",
            "raw_id": raw_id,
            "name": name,
            "backend": "fireworks",
            "opencode_provider": "fireworks-ai",
            "source": "Fireworks",
            "efforts": variants,
            "context_window": ctx,
            "open_weights": True,
            **({"cost": cost} if cost else {}),
            "in_catalog": isinstance(cat, dict),
        })

    models.sort(key=_model_sort_key)
    return models, None


def _fetch_go_models() -> tuple[list[dict], str | None]:
    """Read live chat models from OpenCode Go ``GET /inference/go/v1/models``."""
    code, body, down = _http_json(f"{_go_base()}/models", {}, "OpenCode Go")
    if code is None:
        return [], down
    if code >= 300:
        return [], f"OpenCode Go answered {code} when listing models."
    raw_list = body.get("data") if isinstance(body.get("data"), list) else []
    models: list[dict] = []
    seen: set[str] = set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip() or raw_id in seen:
            continue
        if item.get("type") and item.get("type") != "chat":
            continue
        caps = item.get("capabilities") if isinstance(item.get("capabilities"), dict) else {}
        tools_cap = caps.get("tools")
        if isinstance(tools_cap, dict) and tools_cap.get("supported") is False:
            continue
        seen.add(raw_id)
        reasoning = caps.get("reasoning") if isinstance(caps.get("reasoning"), dict) else {}
        efforts = reasoning.get("effort")
        efforts = [str(e) for e in efforts if isinstance(e, str) and e] if isinstance(efforts, list) else []
        limit = item.get("limit") if isinstance(item.get("limit"), dict) else {}
        ctx = limit.get("context")
        ctx = int(ctx) if isinstance(ctx, (int, float)) and not isinstance(ctx, bool) and ctx > 0 else None
        go_meta = item.get("go") if isinstance(item.get("go"), dict) else {}
        models.append({
            "id": f"opencode-go/{raw_id}",
            "raw_id": raw_id,
            "name": item.get("name") or raw_id,
            "backend": "opencode-go",
            "opencode_provider": "opencode-go",
            "source": "OpenCode Go",
            "efforts": efforts,
            "context_window": ctx,
            "featured": bool(go_meta.get("featured")),
            "open_weights": bool(item.get("open_weights")),
            "limited_regions": bool(go_meta.get("limited_regions")),
            "training": bool(go_meta.get("training")),
            "in_catalog": True,
        })
    models.sort(key=_model_sort_key)
    return models, None


def _fetch_free_models() -> list[dict]:
    """Proof-only free models from OpenCode's built-in ``opencode`` provider
    (only active when ``LOAM_OPENCODE_ALLOW_FREE=1``)."""
    def _from_cache() -> list[dict]:
        cat = (_opencode_models_cache().get("opencode") or {}).get("models") or {}
        found: list[dict] = []
        if not isinstance(cat, dict):
            return found
        for raw_id, info in cat.items():
            if not isinstance(info, dict):
                continue
            cost = info.get("cost") if isinstance(info.get("cost"), dict) else {}
            if (cost.get("input") or 0) > 0 or (cost.get("output") or 0) > 0:
                continue
            if info.get("tool_call") is False or info.get("status") == "deprecated":
                continue
            variants = list((info.get("variants") or {}).keys()) if isinstance(info.get("variants"), dict) else []
            ctx = (info.get("limit") or {}).get("context") if isinstance(info.get("limit"), dict) else None
            found.append({
                "id": f"opencode/{raw_id}",
                "raw_id": raw_id,
                "name": info.get("name") or raw_id,
                "backend": "opencode-free",
                "opencode_provider": "opencode",
                "source": "OpenCode Free",
                "efforts": variants,
                "context_window": int(ctx) if isinstance(ctx, int) and ctx > 0 else None,
                "open_weights": True,
                "in_catalog": True,
            })
        return found

    models = _from_cache()
    if not models and os.access(OPENCODE, os.X_OK):
        # Never call env() here: env() calls login_state() -> _probe() -> here.
        # OpenCode 2.x `opencode models <provider>` fails (#68364); query
        # `GET /api/model` from a short-lived `opencode serve` instead.
        port = pick_port()
        pw = secrets.token_urlsafe(16)
        auth = basic_auth_header(pw)
        for d in (DATA_HOME, CONFIG_HOME, STATE_HOME, CACHE_HOME):
            d.mkdir(parents=True, exist_ok=True)
        probe_env = {k: v for k, v in os.environ.items() if k not in STRIPPED_ENV}
        probe_env.update({
            "XDG_DATA_HOME": str(DATA_HOME),
            "XDG_CONFIG_HOME": str(CONFIG_HOME),
            "XDG_STATE_HOME": str(STATE_HOME),
            "XDG_CACHE_HOME": str(CACHE_HOME),
            "OPENCODE_PASSWORD": pw,
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_FILEWATCHER": "1",
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            "OPENCODE_CONFIG_CONTENT": json.dumps({
                "update": "disable",
                "automations": False,
                "share": "disabled",
                "snapshots": False,
                "policies": [
                    {"action": "plugin.use", "resource": "*", "effect": "deny"},
                    {"action": "mcp.use", "resource": "*", "effect": "deny"},
                    {"action": "provider.use", "resource": "*", "effect": "deny"},
                    {"action": "provider.use", "resource": "opencode", "effect": "allow"},
                ],
            }),
        })
        proc = None
        try:
            proc = subprocess.Popen(
                serve_argv(port),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, env=probe_env, start_new_session=True,
            )
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and proc.poll() is None:
                try:
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
                    c.request("GET", "/api/info", headers={"Authorization": auth})
                    r = c.getresponse()
                    r.read()
                    c.close()
                    if r.status == 200:
                        break
                except OSError:
                    time.sleep(0.1)
            # Trigger location boot & query /api/model
            for _ in range(20):
                if proc.poll() is not None:
                    break
                try:
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                    c.request("GET", "/api/model", headers={"Authorization": auth, "Accept": "application/json"})
                    r = c.getresponse()
                    raw = r.read().decode("utf-8", errors="replace")
                    c.close()
                    if r.status == 200:
                        payload = unwrap_data(json.loads(raw))
                        if isinstance(payload, list) and payload:
                            for m in payload:
                                if not isinstance(m, dict) or m.get("providerID") != "opencode":
                                    continue
                                norm = _normalize_catalog_model(m)
                                cost = norm.get("cost") if isinstance(norm.get("cost"), dict) else {}
                                if (cost.get("input") or 0) > 0 or (cost.get("output") or 0) > 0:
                                    continue
                                if norm.get("tool_call") is False or norm.get("status") == "deprecated":
                                    continue
                                raw_id = m.get("id") or m.get("modelID")
                                if not isinstance(raw_id, str) or not raw_id:
                                    continue
                                variants = list((norm.get("variants") or {}).keys()) if isinstance(norm.get("variants"), dict) else []
                                ctx = (norm.get("limit") or {}).get("context") if isinstance(norm.get("limit"), dict) else None
                                models.append({
                                    "id": f"opencode/{raw_id}",
                                    "raw_id": raw_id,
                                    "name": norm.get("name") or _slug_to_name(raw_id),
                                    "backend": "opencode-free",
                                    "opencode_provider": "opencode",
                                    "source": "OpenCode Free",
                                    "efforts": variants,
                                    "context_window": int(ctx) if isinstance(ctx, int) and ctx > 0 else None,
                                    "open_weights": True,
                                    "in_catalog": True,
                                })
                            break
                except (OSError, ValueError):
                    pass
                time.sleep(0.25)
            if not models:
                models = _from_cache()
        except OSError:
            pass
        finally:
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
    models.sort(key=_model_sort_key)
    return models


def _pref_rank(raw_id: str) -> int:
    slug = raw_id.rsplit("/", 1)[-1].lower()
    for idx, token in enumerate(_DEFAULT_PREFERENCE):
        if slug == token:
            return idx
    for idx, token in enumerate(_DEFAULT_PREFERENCE):
        if token in slug and not _SECONDARY_TIER_RE.search(slug):
            return idx + len(_DEFAULT_PREFERENCE)
    for idx, token in enumerate(_DEFAULT_PREFERENCE):
        if token in slug:
            return idx + 2 * len(_DEFAULT_PREFERENCE)
    return 9999


def _model_sort_key(m: dict) -> tuple:
    raw_id = m.get("raw_id") or m.get("id") or ""
    slug = raw_id.rsplit("/", 1)[-1].lower()
    secondary = 1 if _SECONDARY_TIER_RE.search(slug) else 0
    return (
        _pref_rank(raw_id),
        0 if m.get("featured") else 1,
        0 if m.get("open_weights") else 1,
        secondary,
        (m.get("name") or raw_id).lower(),
    )


def choose_default_model(models: list[dict]) -> str | None:
    """Choose a sensible default dynamically from whatever live models the
    connected backend(s) offer. Never returns an ID not present in ``models``."""
    if not models:
        return None
    # Prefer open-weight models that do not require opt-in privacy/region settings.
    safe = [m for m in models if not m.get("limited_regions") and not m.get("training")]
    pool = safe or models
    best = min(pool, key=lambda m: (
        _pref_rank(m.get("raw_id") or m["id"]),
        0 if m.get("open_weights") else 1,
        0 if m.get("featured") else 1,
        1 if _SECONDARY_TIER_RE.search((m.get("raw_id") or m["id"]).rsplit("/", 1)[-1]) else 0,
        -(m.get("context_window") or 0),
    ))
    return best["id"]


def keep_models(models: list[dict], default_id: str | None) -> None:
    try:
        payload = {"at": cfg.now_iso(), "default_model": default_id, "models": models}
        existing = _read_json(MODELS_FILE)
        if existing and existing.get("models") == models and existing.get("default_model") == default_id:
            return
        MODELS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = MODELS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(MODELS_FILE)
    except (OSError, ValueError):
        pass


def read_models() -> list[dict]:
    data = _read_json(MODELS_FILE)
    models = data.get("models") if isinstance(data, dict) else None
    return models if isinstance(models, list) else []


def default_model() -> str | None:
    state = login_state()
    if state.get("default_model"):
        return state["default_model"]
    data = _read_json(MODELS_FILE)
    if isinstance(data, dict) and isinstance(data.get("default_model"), str):
        return data["default_model"]
    models = read_models()
    return choose_default_model(models)


def model_ok(model: str) -> bool:
    """Accept any model currently listed by connected backends, or a well-formed
    ``<provider>/<model>`` for a connected backend."""
    if not isinstance(model, str) or not model.strip():
        return False
    models = login_state().get("models") or read_models()
    if any(m.get("id") == model for m in models):
        return True
    # Allow explicit Fireworks/Go model IDs when the live cache hasn't refreshed yet.
    if "/" in model:
        prov, rest = model.split("/", 1)
        if prov in connected_opencode_providers() and bool(rest.strip()):
            return True
    return False


def efforts_for(model: str | None = None) -> list[str]:
    models = login_state().get("models") or read_models()
    if model:
        entry = next((m for m in models if m.get("id") == model), None)
        if entry is not None:
            return list(entry.get("efforts") or [])
    seen: list[str] = []
    for m in models:
        for e in m.get("efforts") or ():
            if e not in seen:
                seen.append(e)
    return seen


def split_model(model: str | None) -> tuple[str, str] | None:
    """Split ``providerID/modelID`` into ``(providerID, modelID)``. A modelID
    may itself contain slashes (``accounts/fireworks/models/...``)."""
    chosen = model or default_model()
    if not chosen or "/" not in chosen:
        return None
    prov, mid = chosen.split("/", 1)
    if not prov.strip() or not mid.strip():
        return None
    return prov.strip(), mid.strip()


# -- login state & probing ----------------------------------------------------

_login_cache: tuple[float, tuple, dict] | None = None
_refreshing = threading.Lock()


def invalidate_cache() -> None:
    global _login_cache
    _login_cache = None


def _sig(path: Path):
    try:
        st = path.stat()
        return st.st_ino, st.st_mtime_ns, st.st_size
    except OSError:
        return None


def _login_key() -> tuple:
    return (
        _sig(keys.keys_dir() / "fireworks.env"),
        _sig(keys.keys_dir() / "checks.json"),
        _sig(keys._secrets_env()),
        _sig(GO_AUTH_FILE),
        _allow_free(),
        os.environ.get("LOAM_FIREWORKS_URL", ""),
        os.environ.get("LOAM_OPENCODE_GO_URL", ""),
    )


def _probe() -> dict:
    cli_ok = os.access(OPENCODE, os.X_OK)
    fw_key, fw_source = fireworks_key()
    go_secret = go_key()
    go_rec = go_auth_record() or {}

    backends: list[dict] = []
    all_models: list[dict] = []
    connected_names: list[str] = []
    connected_oc_ids: list[str] = []

    # 1. Fireworks AI (shared Loam key)
    fw_spec = BACKENDS_BY_ID["fireworks"]
    fw_models: list[dict] = []
    fw_connected = False
    fw_reason: str | None = None
    if not cli_ok:
        fw_reason = "opencode is not installed on the box"
    elif not fw_key:
        fw_reason = "Add a Fireworks API key in API keys to use Fireworks models."
    else:
        refused = _fireworks_key_refused()
        if refused:
            fw_reason = refused
        else:
            fetched, err = _fetch_fireworks_models(fw_key)
            if err:
                # Fall back to cached Fireworks models only on transient network error
                cached_fw = [m for m in read_models() if m.get("backend") == "fireworks"]
                if "Could not reach" in err and cached_fw:
                    fw_models = cached_fw
                    fw_connected = True
                else:
                    fw_reason = err
            else:
                fw_models = fetched
                fw_connected = True
    if fw_connected:
        connected_names.append("Fireworks")
        connected_oc_ids.append("fireworks-ai")
        all_models.extend(fw_models)
    backends.append({
        "id": fw_spec["id"],
        "opencode_id": fw_spec["opencode_id"],
        "name": fw_spec["name"],
        "short_name": fw_spec["short_name"],
        "kind": fw_spec["kind"],
        "key_provider": fw_spec["key_provider"],
        "key_field": fw_spec["key_field"],
        "where": fw_spec["where"],
        "description": fw_spec["description"],
        "connected": fw_connected,
        "reason": fw_reason,
        "source": fw_source,
        "shown": _mask(fw_key) if fw_key else None,
        "fire_pass": bool(fw_key and fw_key.startswith("fpk_")),
        "models_count": len(fw_models),
    })

    # 2. OpenCode Go (its own API key)
    go_spec = BACKENDS_BY_ID["opencode-go"]
    go_models: list[dict] = []
    go_connected = False
    go_reason: str | None = None
    if not cli_ok:
        go_reason = "opencode is not installed on the box"
    elif not go_secret:
        go_reason = "Connect OpenCode Go with your OpenCode API key."
    else:
        ok, why, raw_usage = check_go_key(go_secret)
        if not ok:
            if "Could not reach" in why:
                cached_go = [m for m in read_models() if m.get("backend") == "opencode-go"]
                if cached_go:
                    go_models = cached_go
                    go_connected = True
                else:
                    go_reason = why
            else:
                go_reason = why
        else:
            if isinstance(raw_usage, dict):
                parsed = usage_from_go_payload(raw_usage)
                if parsed:
                    _save_combined_usage(go_usage=parsed)
            fetched, err = _fetch_go_models()
            if err:
                cached_go = [m for m in read_models() if m.get("backend") == "opencode-go"]
                if cached_go:
                    go_models = cached_go
                    go_connected = True
                else:
                    go_reason = err
            else:
                go_models = fetched
                go_connected = True
    if go_connected:
        connected_names.append("OpenCode Go")
        connected_oc_ids.append("opencode-go")
        all_models.extend(go_models)
    backends.append({
        "id": go_spec["id"],
        "opencode_id": go_spec["opencode_id"],
        "name": go_spec["name"],
        "short_name": go_spec["short_name"],
        "kind": go_spec["kind"],
        "where": go_spec["where"],
        "description": go_spec["description"],
        "connected": go_connected,
        "reason": go_reason,
        "shown": _mask(go_secret) if go_secret else None,
        "checked": go_rec.get("checked") if go_secret else None,
        "models_count": len(go_models),
    })

    # Proof-only free tier when explicitly enabled via LOAM_OPENCODE_ALLOW_FREE=1.
    if cli_ok and _allow_free() and not connected_oc_ids:
        free_models = _fetch_free_models()
        if free_models:
            connected_names.append("OpenCode Free")
            connected_oc_ids.append("opencode")
            all_models.extend(free_models)

    connected = bool(cli_ok and connected_oc_ids)
    default_id = choose_default_model(all_models) if connected else None
    for m in all_models:
        m["default"] = (m["id"] == default_id)
    if connected:
        keep_models(all_models, default_id)

    if not cli_ok:
        reason = "opencode is not installed on the box"
    elif connected:
        reason = None
    else:
        # Surface an invalid key reason if the user attempted one, else calm guidance.
        bad = [b["reason"] for b in backends if b.get("shown") and b.get("reason")]
        reason = bad[0] if bad else "Add a Fireworks API key or connect OpenCode Go"

    source = (
        "+".join(b["id"] for b in backends if b["connected"])
        or ("opencode-free" if connected else "none")
    )
    account = " & ".join(connected_names) if connected_names else None
    plan = " & ".join(connected_names) if connected_names else None

    return {
        "source": source,
        "connected": connected,
        "reason": reason,
        "account": account,
        "plan": plan,
        "expires_at": None,
        "days_left": None,
        "backends": backends,
        "opencode_providers": connected_oc_ids,
        "models": all_models,
        "default_model": default_id,
    }


def _refresh() -> dict:
    global _login_cache
    key = _login_key()
    state = _probe()
    _login_cache = (time.monotonic(), key, state)
    return state


def login_state(fresh: bool = False) -> dict:
    """Probe connected backends on first read or credential change; refresh in
    background after ``LOGIN_CACHE_S`` so ``GET /v1/providers`` stays fast."""
    now = time.monotonic()
    if fresh or not _login_cache or _login_cache[1] != _login_key():
        return _refresh()
    if now - _login_cache[0] >= LOGIN_CACHE_S and _refreshing.acquire(blocking=False):
        def run():
            try:
                _refresh()
            finally:
                _refreshing.release()
        threading.Thread(target=run, name="opencode-login", daemon=True).start()
    return _login_cache[2]


def connected_opencode_providers() -> list[str]:
    return list(login_state().get("opencode_providers") or [])


def row_login(state: dict | None = None) -> dict:
    state = login_state() if state is None else state
    return {
        "expires_at": None,
        "days_left": None,
        "source": state.get("source"),
        "account": state.get("account"),
        "plan": state.get("plan"),
        "status": None,
    }


# -- usage & spend ------------------------------------------------------------

def usage_from_go_payload(body: dict) -> dict | None:
    """Translate ``GET /inference/go/v1/usage`` into Loam's standard windows
    shape: ``rolling`` -> ``five_hour``, ``weekly`` -> ``seven_day``,
    ``monthly`` -> ``monthly``."""
    raw = body.get("usage") if isinstance(body.get("usage"), dict) else None
    if not raw:
        return None
    mapping = (("rolling", "five_hour"), ("weekly", "seven_day"), ("monthly", "monthly"))
    out: dict = {
        "provider": "opencode",
        "seen_at": cfg.now_iso(),
        "source": "read",
        "session_id": None,
        "status": "ok",
        "is_using_overage": False,
        "planType": "OpenCode Go",
        "credits": None,
    }
    any_window = False
    for src_key, dst_key in mapping:
        w = raw.get(src_key)
        if not isinstance(w, dict):
            continue
        pct = w.get("percent")
        if pct is None:
            pct = w.get("usagePercent")
        util = None
        if isinstance(pct, (int, float)) and not isinstance(pct, bool):
            util = round(min(1.0, max(0.0, float(pct) / 100.0)), 6)
        resets_at = w.get("resetsAt")
        if resets_at is None and isinstance(w.get("resetInSec"), (int, float)) and not isinstance(w.get("resetInSec"), bool):
            resets_at = int(time.time() + float(w["resetInSec"]))
        iso, epoch = cfg._iso_epoch(resets_at)
        st = w.get("status") if isinstance(w.get("status"), str) else None
        if st == "rate-limited":
            out["status"] = "rate-limited"
        out[dst_key] = {
            "utilization": util,
            "resets_at": iso,
            "resets_at_epoch": epoch,
            **({"status": st} if st else {}),
        }
        any_window = True
    return out if any_window else None


def _parse_google_money(obj) -> float | None:
    if not isinstance(obj, dict):
        return None
    units = obj.get("units")
    nanos = obj.get("nanos")
    try:
        u = float(units or 0)
        n = float(nanos or 0) / 1e9
        return round(u + n, 6)
    except (TypeError, ValueError):
        return None


def read_fireworks_billing(api_key: str) -> dict | None:
    """Best-effort read of rated Fireworks account spend when the key has
    management/billing permissions. Returns None silently for inference-only
    keys (such as Fire Pass ``fpk_...`` or restricted keys)."""
    if api_key.startswith("fpk_"):
        return None
    base = _fireworks_mgmt_base()
    code, body, _ = _http_json(
        f"{base}/v1/accounts",
        {"Authorization": f"Bearer {api_key}"},
        "Fireworks",
        timeout=10,
    )
    if code is None or code >= 300:
        return None
    accounts = body.get("accounts") if isinstance(body.get("accounts"), list) else []
    if not accounts:
        return None
    first = accounts[0] if isinstance(accounts[0], dict) else {}
    name = first.get("name") or first.get("accountId") or first.get("id")
    if not isinstance(name, str) or not name:
        return None
    account_id = name.rsplit("/", 1)[-1]
    code2, summary, _ = _http_json(
        f"{base}/v1/accounts/{account_id}/billing/summary",
        {"Authorization": f"Bearer {api_key}"},
        "Fireworks",
        timeout=10,
    )
    if code2 is None or code2 >= 300:
        return None
    total = _parse_google_money(summary.get("totalCost"))
    if total is None and isinstance(summary.get("lineItems"), list):
        vals = [_parse_google_money(li.get("totalCost")) for li in summary["lineItems"] if isinstance(li, dict)]
        vals = [v for v in vals if v is not None]
        if vals:
            total = round(sum(vals), 6)
    if total is None:
        return None
    return {
        "provider": "fireworks",
        "source": "fireworks-billing",
        "label": "Fireworks spend",
        "period": "Current billing period",
        "amount_usd": round(total, 4),
        "current_month_usd": round(total, 4),
    }


def _estimate_cost_usd(model_id: str | None, usage: dict | None) -> float | None:
    if not model_id or not isinstance(usage, dict):
        return None
    models = read_models()
    entry = next((m for m in models if m.get("id") == model_id), None)
    cost = entry.get("cost") if isinstance(entry, dict) else None
    if not isinstance(cost, dict):
        return None
    inp = float(usage.get("input_tokens") or 0)
    out = float(usage.get("output_tokens") or 0)
    cache_read = float(usage.get("cache_read_input_tokens") or 0)
    cache_write = float(usage.get("cache_creation_input_tokens") or 0)
    cache_cfg = cost.get("cache") if isinstance(cost.get("cache"), dict) else {}
    cache_r_rate = float(cache_cfg.get("read") if cache_cfg.get("read") is not None else (cost.get("cache_read") or 0))
    cache_w_rate = float(cache_cfg.get("write") if cache_cfg.get("write") is not None else (cost.get("cache_write") or 0))
    total = (
        inp * float(cost.get("input") or 0)
        + out * float(cost.get("output") or 0)
        + cache_read * cache_r_rate
        + cache_write * cache_w_rate
    ) / 1_000_000.0
    return round(total, 6) if total > 0 else 0.0


def record_spend(model_id: str | None, cost_usd: float | None,
                 usage: dict | None = None, *,
                 session_id: str | None = None) -> None:
    """Append a completed Fireworks turn's USD cost to the bounded local ledger
    so pay-per-token spend can be shown honestly without inventing a quota bar."""
    if not model_id or not model_id.startswith("fireworks-ai/"):
        return
    amount = cost_usd if isinstance(cost_usd, (int, float)) and not isinstance(cost_usd, bool) and cost_usd > 0 else None
    if amount is None:
        amount = _estimate_cost_usd(model_id, usage)
    if amount is None:
        return
    data = _read_json(SPEND_FILE) or {}
    entries = data.get("entries") if isinstance(data.get("entries"), list) else []
    cutoff = (datetime.now(timezone.utc) - timedelta(days=SPEND_RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    entries = [e for e in entries if isinstance(e, dict) and str(e.get("at") or "") >= cutoff]
    entry = {
        "at": cfg.now_iso(),
        "model": model_id,
        "cost_usd": round(float(amount), 6),
        "input_tokens": int((usage or {}).get("input_tokens") or 0),
        "output_tokens": int((usage or {}).get("output_tokens") or 0),
    }
    if session_id:
        entry["session_id"] = session_id
    entries.append(entry)
    usage_store.write_json(SPEND_FILE, {"entries": entries})
    _save_combined_usage()


def spend_summary() -> dict | None:
    """Summarize locally tracked Fireworks spend from turns run on Loam."""
    data = _read_json(SPEND_FILE)
    entries = data.get("entries") if isinstance(data, dict) and isinstance(data.get("entries"), list) else []
    if not entries:
        return None
    now = datetime.now(timezone.utc)
    today_prefix = now.strftime("%Y-%m-%d")
    cut_7d = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cut_30d = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    today = sum(float(e.get("cost_usd") or 0) for e in entries if str(e.get("at") or "").startswith(today_prefix))
    d7 = sum(float(e.get("cost_usd") or 0) for e in entries if str(e.get("at") or "") >= cut_7d)
    d30 = sum(float(e.get("cost_usd") or 0) for e in entries if str(e.get("at") or "") >= cut_30d)
    turns_30d = sum(1 for e in entries if str(e.get("at") or "") >= cut_30d)
    return {
        "provider": "fireworks",
        "source": "loam-turns",
        "label": "Fireworks spend",
        "period": "Last 30 days",
        "amount_usd": round(d30, 4),
        "last_30d_usd": round(d30, 4),
        "today_usd": round(today, 4),
        "seven_day_usd": round(d7, 4),
        "turns": turns_30d,
        "turns_30d": turns_30d,
        "note": "Estimated from OpenCode turns run on this Loam.",
    }


def read_usage() -> dict | None:
    return _read_json(USAGE_FILE)


def _save_combined_usage(go_usage: dict | None = None,
                         fw_billing: dict | None = None) -> dict | None:
    existing = read_usage() or {}
    out: dict = {
        "provider": "opencode",
        "seen_at": cfg.now_iso(),
        "source": "read",
    }
    if go_usage is not None:
        out.update(go_usage)
    elif go_key():
        for k in ("five_hour", "seven_day", "monthly", "status", "is_using_overage", "planType"):
            if k in existing:
                out[k] = existing[k]
        if existing.get("seen_at"):
            out["seen_at"] = existing["seen_at"]
    spend = fw_billing or spend_summary()
    if spend and fireworks_key()[0]:
        out["spend"] = spend
    elif not go_key() and not spend:
        return None
    if not any(k in out for k in ("five_hour", "seven_day", "monthly", "spend")):
        return None
    usage_store.write_json(USAGE_FILE, out)
    return out


def read_usage_live() -> dict | None:
    """On-demand usage refresh: OpenCode Go quota windows and/or Fireworks
    billing spend."""
    state = login_state()
    if not state.get("connected"):
        return None
    go_usage = None
    gkey = go_key()
    if gkey:
        ok, _, raw = check_go_key(gkey)
        if ok and isinstance(raw, dict):
            go_usage = usage_from_go_payload(raw)
    fw_billing = None
    fkey, _ = fireworks_key()
    if fkey:
        fw_billing = read_fireworks_billing(fkey)
    return _save_combined_usage(go_usage=go_usage, fw_billing=fw_billing)


def row_usage() -> dict | None:
    state = login_state()
    if not state.get("connected"):
        return None
    usage = read_usage()
    spend = spend_summary() if fireworks_key()[0] else None
    if usage is None:
        if spend:
            return {"provider": "opencode", "seen_at": cfg.now_iso(), "source": "event", "spend": spend}
        return None
    # Strip Go windows if Go is no longer connected.
    if not go_key():
        cleaned = {k: v for k, v in usage.items()
                   if k not in ("five_hour", "seven_day", "monthly", "planType", "is_using_overage")}
        if spend and "spend" not in cleaned:
            cleaned["spend"] = spend
        return cleaned if cleaned.get("spend") else None
    if spend and "spend" not in usage:
        return {**usage, "spend": spend}
    return usage


def reader() -> usage_store.Reader:
    return usage_store.Reader(
        "opencode",
        observe=lambda _event: None,
        kept=row_usage,
        read=read_usage_live,
    )


# -- runtime environment & config overlay -------------------------------------

_MCP_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_-]")


def sanitize_mcp_prefix(name: str) -> str:
    """Match OpenCode's MCP tool-name prefix sanitization."""
    return _MCP_SANITIZE_RE.sub("_", name)


def mcp_servers_v2(mcp_servers: dict | None, *, timeout_ms: int = 30000) -> dict:
    """Translate a Claude/Loam ``mcpServers`` map into OpenCode 2.x
    ``mcp.servers`` entries with direct tool listing (``codemode: false``) and
    ``protocol: "legacy"`` so every MCP tool stays directly callable."""
    out: dict = {}
    for name, spec in (mcp_servers or {}).items():
        if not isinstance(spec, dict):
            continue
        timeouts = {"startup": timeout_ms, "catalog": timeout_ms}
        if spec.get("type") == "http" or spec.get("url"):
            url = spec.get("url")
            if not url:
                continue
            entry: dict = {
                "type": "remote",
                "url": str(url),
                "codemode": False,
                "protocol": "legacy",
                "timeout": timeouts,
            }
            headers = spec.get("headers")
            if isinstance(headers, dict) and headers:
                entry["headers"] = {str(k): str(v) for k, v in headers.items()}
            out[name] = entry
            continue
        cmd_raw = spec.get("command")
        if isinstance(cmd_raw, list):
            cmd = [str(c) for c in cmd_raw]
        elif isinstance(cmd_raw, str) and cmd_raw:
            cmd = [cmd_raw] + [str(a) for a in (spec.get("args") or [])]
        else:
            continue
        entry = {
            "type": "local",
            "command": cmd,
            "codemode": False,
            "protocol": "legacy",
            "timeout": timeouts,
        }
        if isinstance(spec.get("cwd"), str) and spec["cwd"]:
            entry["cwd"] = spec["cwd"]
        env_map = spec.get("env") or spec.get("environment")
        if isinstance(env_map, dict) and env_map:
            entry["environment"] = {str(k): str(v) for k, v in env_map.items()}
        out[name] = entry
    return out


def persona_permissions_v2(*, deny_question: bool = False,
                           deny_tools: tuple[str, ...] | list[str] = ()) -> list[dict]:
    """Ordered OpenCode 2.x ``permissions`` ruleset for Loam lanes.

    Matches Claude Code's ``bypassPermissions`` and Codex's
    ``danger-full-access`` (including reading the vault and shared commons
    outside the workspace directory), while explicitly denying OpenCode's
    built-in media generation and desktop browser tools (leaving Loam's own
    ``images_*`` and ``browser_*`` MCP tools untouched).
    """
    rules: list[dict] = [
        {"action": "*", "resource": "*", "effect": "allow"},
        {"action": "generate_image", "resource": "*", "effect": "deny"},
        {"action": "generate_video", "resource": "*", "effect": "deny"},
        {"action": "browser", "resource": "*", "effect": "deny"},
    ]
    if deny_question:
        rules.append({"action": "question", "resource": "*", "effect": "deny"})
    seen: set[str] = set()
    for tool in deny_tools:
        if isinstance(tool, str) and tool and tool not in seen:
            seen.add(tool)
            rules.append({"action": tool, "resource": "*", "effect": "deny"})
    return rules


def unwrap_data(payload):
    """Unwrap OpenCode 2.x ``{"data": ...}`` REST envelopes."""
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def error_details(err) -> tuple[str, str]:
    """Extract ``(error_type, error_message)`` from an OpenCode 2.x
    ``Session.StructuredError`` (or V1 error dict / string)."""
    if isinstance(err, str):
        return ("", err.strip())
    if not isinstance(err, dict):
        return ("", "")
    err_type = str(err.get("type") or err.get("name") or "")
    msg = err.get("message")
    if not msg and isinstance(err.get("data"), dict):
        msg = err["data"].get("message")
    resp = err.get("response")
    body = resp.get("body") if isinstance(resp, dict) else None
    if not msg and isinstance(body, str) and body.strip():
        msg = body.strip()[:300]
    return (err_type, str(msg or err_type or "").strip())


def model_ref(model: str | None, *, variant: str | None = None) -> dict | None:
    """Convert ``"provider/model"`` (plus optional variant) into OpenCode 2.x
    ``Model.Ref`` (``{"providerID": ..., "id": ..., "variant"?: ...}``)."""
    split = split_model(model)
    if split is None:
        return None
    ref: dict = {"providerID": split[0], "id": split[1]}
    if variant:
        ref["variant"] = variant
    return ref


def format_tool_content(content) -> str:
    """Flatten OpenCode 2.x ``Tool.Content[]`` into a single string for Loam's
    ``tool_result.content``."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                if item:
                    parts.append(item)
            elif isinstance(item, dict):
                kind = item.get("type")
                if kind == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif kind == "file":
                    name = item.get("name") or item.get("uri") or "file"
                    mime = item.get("mime") or ""
                    parts.append(f"[{name} ({mime})]" if mime else f"[{name}]")
                else:
                    parts.append(json.dumps(item))
        return "\n".join(parts)
    return json.dumps(content)


def directory_header(directory: Path | str) -> str:
    """Encode a workspace directory for the ``x-opencode-directory`` header."""
    return urllib.parse.quote(str(directory), safe="/")


def session_db() -> Path:
    return DATA_HOME / "opencode" / "opencode.db"


def session_exists_in_db(session_id: str | None) -> bool:
    """Check whether ``session_id`` exists in OpenCode's SQLite store, checking
    2.x ``session_v2`` first and falling back to 1.x ``session`` (pre-migration)."""
    if not session_id:
        return False
    db = session_db()
    if not db.is_file():
        return False
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
        for table in ("session_v2", "session"):
            try:
                row = conn.execute(
                    f"SELECT 1 FROM {table} WHERE id = ? LIMIT 1", (session_id,),
                ).fetchone()
                if row is not None:
                    return True
            except sqlite3.OperationalError:
                continue
        return False
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            conn.close()


def wait_location_ready_sync(req_fn, *, expected_agent: str | None = None,
                             wait_mcp: bool = False,
                             timeout: float = 15.0) -> None:
    """Wait after ``/api/info`` for OpenCode 2.x's asynchronous location boot
    (project config, custom agents, and MCP servers) to finish loading."""
    deadline = time.monotonic() + timeout
    agent_ok = expected_agent is None
    mcp_ok = not wait_mcp
    while time.monotonic() < deadline and not (agent_ok and mcp_ok):
        if not agent_ok:
            try:
                st, payload = req_fn("GET", "/api/agent", timeout=2.0)
                if st == 200:
                    agents = unwrap_data(payload)
                    if isinstance(agents, list) and any(
                        isinstance(a, dict) and a.get("id") == expected_agent
                        for a in agents
                    ):
                        agent_ok = True
            except OSError:
                pass
        if agent_ok and not mcp_ok:
            try:
                st, payload = req_fn("GET", "/api/mcp", timeout=2.0)
                if st == 200:
                    mcps = unwrap_data(payload)
                    if isinstance(mcps, list):
                        still_booting = False
                        for item in mcps:
                            if not isinstance(item, dict):
                                continue
                            status_obj = item.get("status")
                            st_val = (status_obj.get("status")
                                      if isinstance(status_obj, dict) else status_obj)
                            if st_val in ("connecting", "pending"):
                                still_booting = True
                                break
                        if not still_booting:
                            mcp_ok = True
            except OSError:
                pass
        if not (agent_ok and mcp_ok):
            time.sleep(0.1)


def wait_v1_migration_sync(req_fn, *, timeout: float = 30.0) -> dict | None:
    """Poll ``/api/experimental/migration/v1`` while OpenCode 2.x migrates 1.x
    sessions in the background after boot."""
    deadline = time.monotonic() + timeout
    last: dict | None = None
    while time.monotonic() < deadline:
        try:
            st, payload = req_fn("GET", "/api/experimental/migration/v1", timeout=3.0)
        except OSError:
            return last
        if st != 200:
            return last
        data = unwrap_data(payload)
        if not isinstance(data, dict):
            return last
        last = data
        if data.get("status") not in ("required", "running"):
            return data
        time.sleep(0.15)
    return last


def _runtime_config_overlay(extra_config: dict | None = None) -> dict:
    """Build native OpenCode 2.x ``OPENCODE_CONFIG_CONTENT`` for a launched
    ``opencode`` process: disable auto-updates, automations, sharing, snapshots,
    and built-in media/browser tools; restrict active providers via ``policies``;
    and register any live Fireworks models missing from OpenCode's catalog."""
    state = login_state()
    enabled = list(state.get("opencode_providers") or [])
    if _allow_free() and "opencode" not in enabled:
        enabled.append("opencode")

    policies: list[dict] = [
        {"action": "plugin.use", "resource": "*", "effect": "deny"},
        {"action": "experimental.server.pair", "resource": "*", "effect": "deny"},
        {"action": "tool.use", "resource": "generate_image:*", "effect": "deny"},
        {"action": "tool.use", "resource": "generate_video:*", "effect": "deny"},
        {"action": "tool.use", "resource": "browser:*", "effect": "deny"},
    ]
    if enabled:
        policies.append({"action": "provider.use", "resource": "*", "effect": "deny"})
        for pid in enabled:
            policies.append({"action": "provider.use", "resource": pid, "effect": "allow"})

    overlay: dict = {
        "update": "disable",
        "automations": False,
        "share": "disabled",
        "snapshots": False,
        "policies": policies,
    }

    providers_cfg: dict = {}
    fw_custom_models: dict = {}
    for m in state.get("models") or []:
        if m.get("opencode_provider") == "fireworks-ai" and not m.get("in_catalog"):
            raw_id = m.get("raw_id") or m["id"].split("/", 1)[1]
            spec: dict = {
                "name": m.get("name") or raw_id,
                "capabilities": {"tools": True},
            }
            if m.get("context_window"):
                spec["limit"] = {"context": m["context_window"], "output": 32768}
            fw_custom_models[raw_id] = spec

    fw_override = os.environ.get("LOAM_FIREWORKS_URL")
    if fw_custom_models or fw_override:
        fw_entry: dict = {}
        if fw_override:
            fw_entry["settings"] = {"baseURL": _fireworks_base()}
        if fw_custom_models:
            fw_entry["models"] = fw_custom_models
        providers_cfg["fireworks-ai"] = fw_entry

    go_override = os.environ.get("LOAM_OPENCODE_GO_URL")
    if go_override:
        providers_cfg["opencode-go"] = {"settings": {"baseURL": _go_base()}}

    if providers_cfg:
        overlay["providers"] = providers_cfg

    if isinstance(extra_config, dict):
        for k, v in extra_config.items():
            if k == "policies" and isinstance(v, list):
                overlay["policies"] = [*overlay["policies"], *v]
            elif isinstance(v, dict) and isinstance(overlay.get(k), dict):
                overlay[k] = {**overlay[k], **v}
            else:
                overlay[k] = v
    return overlay


def env(base: dict | None = None, *, extra_config: dict | None = None,
        server_password: str | None = None) -> dict:
    """Environment for an ``opencode`` 2.x child process. Strips foreign LLM
    keys, injects only connected Loam backend keys, isolates XDG paths under
    Loam's state directory, and disables auto-update, filewatcher, and raw
    CLAUDE.md loading."""
    out = dict(os.environ if base is None else base)
    for name in STRIPPED_ENV:
        out.pop(name, None)
    # OpenCode's CLI prefers $PWD over process.cwd() when --dir is omitted.
    out.pop("PWD", None)

    fkey, _ = fireworks_key()
    if fkey and not _fireworks_key_refused():
        out["FIREWORKS_API_KEY"] = fkey
    gkey = go_key()
    if gkey:
        out["OPENCODE_API_KEY"] = gkey

    for d in (DATA_HOME, CONFIG_HOME, STATE_HOME, CACHE_HOME):
        d.mkdir(parents=True, exist_ok=True)
    out["XDG_DATA_HOME"] = str(DATA_HOME)
    out["XDG_CONFIG_HOME"] = str(CONFIG_HOME)
    out["XDG_STATE_HOME"] = str(STATE_HOME)
    out["XDG_CACHE_HOME"] = str(CACHE_HOME)
    out["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
    out["OPENCODE_DISABLE_CLAUDE_CODE_PROMPT"] = "1"
    out["OPENCODE_DISABLE_CLAUDE_CODE_SKILLS"] = "1"
    out["OPENCODE_DISABLE_FILEWATCHER"] = "1"
    if server_password:
        out["OPENCODE_PASSWORD"] = server_password
    out["OPENCODE_CONFIG_CONTENT"] = json.dumps(_runtime_config_overlay(extra_config))
    return out


def basic_auth_header(password: str, username: str = "opencode") -> str:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def pick_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def serve_argv(port: int) -> list[str]:
    return [OPENCODE, "serve", "--hostname", "127.0.0.1", "--port", str(port)]


# Keep the encoded image bounded and repair JPEGs missing their end marker
# before submitting to OpenCode. Loam already installs ffmpeg.
_IMAGE_EDGE = 2000
_IMAGE_RAW_LIMIT = 5 * 1024 * 1024 // 4 * 3
_IMAGE_CODECS = {"image/jpeg": ("jpeg_pipe", "mjpeg"), "image/png": ("png_pipe", "png")}


def inline_image(item: dict) -> dict | None:
    path = Path(item["path"])
    mime = item["type"]
    try:
        if mime in _IMAGE_CODECS:
            demuxer, encoder = _IMAGE_CODECS[mime]
            cmd = [
                "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                "-f", demuxer, "-max_pixels", "64000000", "-threads", "1", "-i", str(path),
                "-map_metadata", "-1", "-filter_threads", "1",
                "-vf", (f"scale=w='min(iw,{_IMAGE_EDGE})':h='min(ih,{_IMAGE_EDGE})'"
                        ":force_original_aspect_ratio=decrease"),
                "-frames:v", "1", "-threads", "1", "-f", "image2pipe",
            ]
            codecs = [(mime, encoder)] + ([("image/jpeg", "mjpeg")] if encoder == "png" else [])
            for mime, encoder in codecs:
                quality = ["-q:v", "3", "-pix_fmt", "yuvj444p"] if encoder == "mjpeg" else []
                raw = subprocess.run(
                    [*cmd, "-c:v", encoder, *quality, "pipe:1"], stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, check=True, timeout=10,
                ).stdout
                if 0 < len(raw) <= _IMAGE_RAW_LIMIT:
                    break
        else:
            with path.open("rb") as image:
                raw = image.read(_IMAGE_RAW_LIMIT + 1)
    except (OSError, subprocess.SubprocessError):
        return None
    if 0 < len(raw) <= _IMAGE_RAW_LIMIT:
        encoded = base64.b64encode(raw).decode("ascii")
        return {"name": item.get("name") or path.name,
                "uri": f"data:{mime};base64,{encoded}"}
    return None


# -- persona instructions -----------------------------------------------------

def instructions(workspace: Path, provider_line: str = PROVIDER_LINE) -> str:
    """The same loading files Codex and Antigravity receive, under OpenCode's
    provider line."""
    import loam_codex as codex  # noqa: PLC0415
    return codex.instructions(workspace, provider_line)


def instructions_path(agent: str) -> Path:
    return INSTRUCTIONS_DIR / f"{agent}.md"


def has_instructions(agent: str) -> bool:
    return instructions_path(agent).is_file()


def write_instructions(agent: str, workspace: Path) -> Path:
    path = instructions_path(agent)
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = instructions(workspace)
    try:
        if path.read_text(encoding="utf-8") == rendered:
            return path
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return path


# -- SSE event translation ----------------------------------------------------

def _usage_from_tokens(tokens) -> dict | None:
    if not isinstance(tokens, dict):
        return None
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    inp = int(tokens.get("input") or 0)
    out = int(tokens.get("output") or 0)
    reasoning = int(tokens.get("reasoning") or 0)
    cache_read = int(cache.get("read") or 0)
    cache_write = int(cache.get("write") or 0)
    if not any((inp, out, reasoning, cache_read, cache_write)):
        return None
    return {
        "input_tokens": inp,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_write,
        "output_tokens": out + reasoning,
    }


def _add_usage(total: dict, step: dict | None) -> None:
    if not isinstance(step, dict):
        return
    for key in ("input_tokens", "cache_read_input_tokens",
                "cache_creation_input_tokens", "output_tokens"):
        total[key] = total.get(key, 0) + int(step.get(key) or 0)


def _model_context_window(model_id: str | None) -> int | None:
    if not model_id:
        return None
    for m in read_models():
        if m.get("id") == model_id and isinstance(m.get("context_window"), int):
            return m["context_window"]
    return None


class Translator:
    """Translate OpenCode 2.x ``opencode serve`` SSE events (``/api/event``)
    into Loam's broker event stream.

    Subagent isolation: child sessions (``sessionID != root_session_id``) are
    tracked via ``session.created``, ``experimental.job.updated``, and
    ``session.tool.progress`` / ``session.tool.success`` metadata. Child events
    never emit root ``stream_event`` deltas and carry ``parent_tool_use_id`` so
    a subagent's text never posts as the persona's reply while its tool
    activity nests under the spawning ``Agent`` step.

    Background subagents: when a child subagent continues running after the
    root turn ends, ``experimental.job.updated`` drives
    ``system/background_tasks_changed`` and ``system/task_notification``, and
    OpenCode's automatic parent follow-up (``session.execution.started`` on the
    root session) opens a fresh turn cleanly.
    """

    def __init__(self, session_id: str, root_session_id: str | None = None) -> None:
        self.session_id = session_id
        self.root_session_id = root_session_id
        self.model: str | None = None
        self.done = False
        self.turn_started = False
        self._had_turn = False
        self._started_at: float | None = None
        self._init_emitted = False
        self._part_text: dict[str, str] = {}           # part_key -> text streamed so far
        self._part_open: set[str] = set()              # open root text part keys
        self._part_closed: set[str] = set()            # closed part keys
        self._tool_names: dict[str, str] = {}          # callID -> tool name
        self._tool_started: set[str] = set()           # callIDs whose tool_use was emitted
        self._tool_done: set[str] = set()              # callIDs whose tool_result was emitted
        self._child_parents: dict[str, str] = {}       # child_sid -> parent_sid
        self._child_calls: dict[str, str] = {}         # child_sid -> spawning subagent callID
        self._last_task_call: str | None = None
        self._bg_jobs: dict[str, dict] = {}            # jobID -> running background job info
        self._usage_total: dict = {
            "input_tokens": 0, "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0, "output_tokens": 0,
        }
        self._last_step_usage: dict | None = None
        self._cost_total: float = 0.0
        self._seen_step_finishes: set[str] = set()
        self._num_steps: int = 0
        self._last_text: str = ""
        self._error: str | None = None
        self._aborted: bool = False

    @property
    def has_background_jobs(self) -> bool:
        return bool(self._bg_jobs)

    @property
    def background_child_sessions(self) -> list[str]:
        return [
            j["child_session_id"] for j in self._bg_jobs.values()
            if isinstance(j.get("child_session_id"), str) and j["child_session_id"]
        ]

    def reset_turn(self, model: str | None = None) -> list[dict]:
        """Begin a new root turn on the same OpenCode session."""
        if model:
            self.model = model
        self.done = False
        self.turn_started = True
        self._had_turn = True
        self._started_at = time.monotonic()
        self._init_emitted = True
        self._part_text.clear()
        self._part_open.clear()
        self._part_closed.clear()
        self._tool_started.clear()
        self._tool_done.clear()
        self._usage_total = {
            "input_tokens": 0, "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0, "output_tokens": 0,
        }
        self._last_step_usage = None
        self._cost_total = 0.0
        self._seen_step_finishes.clear()
        self._num_steps = 0
        self._last_text = ""
        self._error = None
        self._aborted = False
        return [self._base("system", subtype="init", provider="opencode",
                           model=self.model)]

    def _base(self, kind: str, **rest) -> dict:
        return {"type": kind, "session_id": self.session_id, **rest}

    def _stream(self, event: dict) -> dict:
        return self._base("stream_event", event=event, parent_tool_use_id=None)

    def _belongs_to_tree(self, sid: str | None) -> bool:
        if not sid or not self.root_session_id:
            return False
        cur = sid
        seen = set()
        while cur and cur not in seen:
            if cur == self.root_session_id:
                return True
            seen.add(cur)
            cur = self._child_parents.get(cur)
        return False

    def _parent_for(self, sid: str | None) -> str | None:
        if not sid or sid == self.root_session_id:
            return None
        cur = sid
        seen = set()
        while cur and cur not in seen:
            if cur in self._child_calls:
                return self._child_calls[cur]
            seen.add(cur)
            parent = self._child_parents.get(cur)
            if parent == self.root_session_id:
                return self._child_calls.get(cur) or self._last_task_call or f"opencode-sub-{cur}"
            cur = parent
        return f"opencode-sub-{sid}"

    def _open_root_part(self, pid: str) -> list[dict]:
        out: list[dict] = []
        if self._part_open:
            out.extend(self._close_open_root_parts())
        self._part_open.add(pid)
        self._part_text.setdefault(pid, "")
        out += [
            self._stream({"type": "message_start",
                          "message": {"id": pid, "role": "assistant",
                                      "model": self.model, "content": []}}),
            self._stream({"type": "content_block_start", "index": 0,
                          "content_block": {"type": "text", "text": ""}}),
        ]
        return out

    def _close_open_root_parts(self) -> list[dict]:
        out: list[dict] = []
        for pid in list(self._part_open):
            self._part_open.discard(pid)
            self._part_closed.add(pid)
            text = self._part_text.get(pid, "")
            if text:
                self._last_text = text
            out += [
                self._stream({"type": "content_block_stop", "index": 0}),
                self._stream({"type": "message_stop"}),
                self._base("assistant", parent_tool_use_id=None,
                           message={"id": pid, "role": "assistant", "model": self.model,
                                    "content": [{"type": "text", "text": text}],
                                    "usage": self._last_step_usage}),
            ]
        return out

    def _bg_tasks_payload(self) -> list[dict]:
        return [
            {
                "task_id": j["task_id"],
                "task_type": j["task_type"],
                "description": j["description"],
            }
            for j in self._bg_jobs.values()
        ]

    def feed(self, obj: dict) -> list[dict]:
        if not isinstance(obj, dict):
            return []
        kind = obj.get("type")
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}

        if kind == "session.created":
            sid = data.get("sessionID")
            parent_id = data.get("parentID")
            if isinstance(sid, str) and isinstance(parent_id, str) and parent_id:
                self._child_parents[sid] = parent_id
                if parent_id == self.root_session_id and self._last_task_call and sid not in self._child_calls:
                    self._child_calls[sid] = self._last_task_call
            return []

        if kind == "experimental.job.updated":
            info = data.get("info") if isinstance(data.get("info"), dict) else {}
            jkind = info.get("kind")
            jid = info.get("id")
            status = info.get("status")
            owner_sid = info.get("sessionID")
            if jkind == "subagent":
                child_sid = info.get("childSessionID")
                if isinstance(child_sid, str) and isinstance(owner_sid, str) and owner_sid:
                    self._child_parents[child_sid] = owner_sid
                    if (owner_sid == self.root_session_id
                            and self._last_task_call
                            and child_sid not in self._child_calls):
                        self._child_calls[child_sid] = self._last_task_call
            if (not isinstance(jid, str) or jkind not in ("subagent", "shell")
                    or not self._belongs_to_tree(owner_sid)):
                return []
            if status == "running":
                desc = info.get("description") or info.get("title") or info.get("command") or jkind
                self._bg_jobs[jid] = {
                    "task_id": jid,
                    "task_type": jkind,
                    "description": str(desc),
                    "owner_session_id": owner_sid,
                    "child_session_id": info.get("childSessionID"),
                }
                return [self._base("system", subtype="background_tasks_changed",
                                   tasks=self._bg_tasks_payload())]
            if status in ("completed", "error", "cancelled") and jid in self._bg_jobs:
                job = self._bg_jobs.pop(jid)
                out = [self._base("system", subtype="background_tasks_changed",
                                  tasks=self._bg_tasks_payload())]
                # OpenCode wakes the root session automatically when a direct
                # child subagent finishes (completed/error). Emit
                # task_notification so Session holds `working` smoothly across
                # the millisecond gap before `session.execution.started`.
                if (jkind == "subagent"
                        and owner_sid == self.root_session_id
                        and status in ("completed", "error")
                        and not self._aborted):
                    out.append(self._base(
                        "system", subtype="task_notification",
                        task_id=jid,
                        status="completed" if status == "completed" else "failed",
                        summary=job.get("description") or "",
                    ))
                return out
            return []

        if kind == "session.execution.started":
            sid = data.get("sessionID")
            if sid == self.root_session_id and self._had_turn and (self.done or not self.turn_started):
                return self.reset_turn()
            return []

        sid = data.get("sessionID")
        if not self._belongs_to_tree(sid):
            return []
        is_root = (sid == self.root_session_id)
        if is_root and (not self.turn_started or self.done):
            return []
        if not is_root and not (self.turn_started or self._bg_jobs):
            return []
        parent = self._parent_for(sid)

        if kind == "session.step.started":
            if is_root:
                mref = data.get("model")
                if isinstance(mref, dict):
                    prov_id = mref.get("providerID")
                    mod_id = mref.get("id")
                    if isinstance(prov_id, str) and isinstance(mod_id, str) and prov_id and mod_id:
                        self.model = f"{prov_id}/{mod_id}"
            return []

        if kind == "session.text.started":
            if not is_root:
                return []
            mid = data.get("assistantMessageID") or ""
            ordinal = data.get("ordinal", 0)
            pid = f"{mid}:{ordinal}"
            if pid not in self._part_open and pid not in self._part_closed:
                return self._open_root_part(pid)
            return []

        if kind == "session.text.delta":
            if not is_root:
                return []
            delta = data.get("delta")
            if not isinstance(delta, str) or not delta:
                return []
            mid = data.get("assistantMessageID") or ""
            ordinal = data.get("ordinal", 0)
            pid = f"{mid}:{ordinal}"
            out: list[dict] = []
            if pid not in self._part_open and pid not in self._part_closed:
                out.extend(self._open_root_part(pid))
            self._part_text[pid] = self._part_text.get(pid, "") + delta
            out.append(self._stream({"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "text_delta", "text": delta}}))
            return out

        if kind == "session.text.ended":
            mid = data.get("assistantMessageID") or ""
            ordinal = data.get("ordinal", 0)
            pid = f"{mid}:{ordinal}"
            text = data.get("text") if isinstance(data.get("text"), str) else ""
            if is_root:
                out = []
                if text and pid not in self._part_open and pid not in self._part_closed:
                    out.extend(self._open_root_part(pid))
                prev = self._part_text.get(pid, "")
                if text and len(text) > len(prev):
                    if text.startswith(prev):
                        extra = text[len(prev):]
                        self._part_text[pid] = text
                        if extra and pid in self._part_open:
                            out.append(self._stream({"type": "content_block_delta", "index": 0,
                                                     "delta": {"type": "text_delta", "text": extra}}))
                    else:
                        self._part_text[pid] = text
                if text:
                    self._last_text = text
                # Hold closing until session.step.ended (which carries this
                # step's token usage) or the next tool call / turn finish.
                return out
            # Child subagent text: never streamed to root, only logged nested.
            if text and pid not in self._part_closed:
                self._part_closed.add(pid)
                return [self._base("assistant", parent_tool_use_id=parent,
                                   message={"id": pid, "role": "assistant",
                                            "model": self.model,
                                            "content": [{"type": "text", "text": text}]})]
            return []

        if kind == "session.tool.input.started":
            call_id = data.get("id")
            name = data.get("name")
            if isinstance(call_id, str) and isinstance(name, str) and name:
                self._tool_names[call_id] = name
                if is_root and name in ("subagent", "task"):
                    self._last_task_call = call_id
            return []

        if kind == "session.tool.called":
            call_id = data.get("id") or f"oc-tool-{len(self._tool_started)}"
            tool_name = self._tool_names.get(call_id) or "tool"
            tool_input = data.get("input") if isinstance(data.get("input"), dict) else {}
            display_name = "Agent" if tool_name in ("subagent", "task") else tool_name
            if is_root and tool_name in ("subagent", "task"):
                self._last_task_call = call_id
            out = []
            if is_root and self._part_open:
                out.extend(self._close_open_root_parts())
            if call_id not in self._tool_started:
                self._tool_started.add(call_id)
                out.append(self._base(
                    "assistant", parent_tool_use_id=parent,
                    message={"id": call_id, "role": "assistant", "model": self.model,
                             "content": [{"type": "tool_use", "id": call_id,
                                          "name": display_name, "input": tool_input}]}))
            return out

        if kind == "session.tool.progress":
            call_id = data.get("id")
            meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
            if is_root and isinstance(call_id, str):
                child_sid = meta.get("sessionID") or meta.get("sessionId")
                if isinstance(child_sid, str) and child_sid:
                    self._child_calls[child_sid] = call_id
                    if self.root_session_id:
                        self._child_parents[child_sid] = self.root_session_id
            return []

        if kind in ("session.tool.success", "session.tool.failed"):
            call_id = data.get("id") or f"oc-tool-{len(self._tool_done)}"
            tool_name = self._tool_names.get(call_id) or "tool"
            display_name = "Agent" if tool_name in ("subagent", "task") else tool_name
            meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
            if is_root and isinstance(call_id, str):
                child_sid = meta.get("sessionID") or meta.get("sessionId")
                if isinstance(child_sid, str) and child_sid:
                    self._child_calls[child_sid] = call_id
                    if self.root_session_id:
                        self._child_parents[child_sid] = self.root_session_id
            out = []
            if is_root and self._part_open:
                out.extend(self._close_open_root_parts())
            if call_id not in self._tool_started:
                self._tool_started.add(call_id)
                out.append(self._base(
                    "assistant", parent_tool_use_id=parent,
                    message={"id": call_id, "role": "assistant", "model": self.model,
                             "content": [{"type": "tool_use", "id": call_id,
                                          "name": display_name, "input": {}}]}))
            if call_id not in self._tool_done:
                self._tool_done.add(call_id)
                is_err = (kind == "session.tool.failed")
                if is_err:
                    _, err_msg = error_details(data.get("error"))
                    content = err_msg or format_tool_content(data.get("content"))
                else:
                    content = format_tool_content(data.get("content"))
                out.append(self._base(
                    "user", parent_tool_use_id=parent,
                    message={"role": "user", "content": [{
                        "type": "tool_result", "tool_use_id": call_id,
                        "content": content,
                        **({"is_error": True} if is_err else {}),
                    }]}))
            return out

        if kind in ("session.step.ended", "session.step.failed"):
            mid = data.get("assistantMessageID")
            if not (isinstance(mid, str) and mid in self._seen_step_finishes):
                if isinstance(mid, str):
                    self._seen_step_finishes.add(mid)
                step_usage = _usage_from_tokens(data.get("tokens"))
                _add_usage(self._usage_total, step_usage)
                if is_root and step_usage:
                    self._last_step_usage = step_usage
                    self._num_steps += 1
                step_cost = data.get("cost")
                if isinstance(step_cost, (int, float)) and not isinstance(step_cost, bool):
                    self._cost_total += float(step_cost)
            if kind == "session.step.failed" and is_root:
                err_type, err_msg = error_details(data.get("error"))
                if "abort" in err_type.lower() or "interrupt" in err_type.lower():
                    self._aborted = True
                elif err_msg:
                    self._error = err_msg
            if is_root and self._part_open:
                return self._close_open_root_parts()
            return []

        if kind == "session.execution.succeeded":
            if is_root:
                return self.finish()
            return []

        if kind == "session.execution.failed":
            if is_root:
                err_type, err_msg = error_details(data.get("error"))
                if "abort" in err_type.lower() or "interrupt" in err_type.lower():
                    return self.finish(interrupted=True)
                return self.finish(error=err_msg or "OpenCode turn failed")
            return []

        if kind == "session.execution.interrupted":
            if is_root:
                return self.finish(interrupted=True)
            return []

        return []

    def finish(self, *, error: str | None = None, interrupted: bool = False) -> list[dict]:
        """Close the open turn and return its final broker events including
        ``result``."""
        if self.done:
            return []
        self.done = True
        self.turn_started = False
        out = self._close_open_root_parts()
        if error:
            self._error = error
        if interrupted:
            self._aborted = True
        ok = not self._error and not self._aborted
        subtype = "success" if ok else (
            "error_interrupted" if self._aborted else "error_during_execution"
        )
        dur_ms = int((time.monotonic() - self._started_at) * 1000) if self._started_at else None
        usage = dict(self._usage_total) if any(self._usage_total.values()) else None
        cost = round(self._cost_total, 6) if self._cost_total > 0 else None
        if cost is None and self.model and self.model.startswith("fireworks-ai/") and usage:
            est = _estimate_cost_usd(self.model, usage)
            if est is not None and est > 0:
                cost = est
        ctx_win = _model_context_window(self.model)
        model_usage = ({self.model: {"contextWindow": ctx_win}}
                       if self.model and ctx_win else {})
        out.append(self._base(
            "result",
            subtype=subtype,
            is_error=not ok,
            duration_ms=dur_ms,
            num_turns=self._num_steps or 1,
            total_cost_usd=cost,
            usage=usage,
            modelUsage=model_usage,
            result=self._last_text if ok else (self._error or "Interrupted"),
            provider="opencode",
            opencode_session_id=self.root_session_id,
        ))
        return out


_TERMINAL_RETRY_WORDS = (
    "usage exceeded", "subscribe", "entitlement", "insufficient_quota",
    "credit balance", "billing", "invalid api key", "incorrect api key",
    "unauthorized", "authentication", "forbidden", "401", "403",
    "go-access",
)


def is_terminal_retry(payload: dict | None) -> str | None:
    """When OpenCode schedules a retry (2.x ``session.retry.scheduled`` data
    or 1.x ``session.status`` ``type == 'retry'``) on a non-transient
    account/quota/entitlement error (or after repeated failed retries), return
    its message so Loam interrupts instead of spinning in backoff."""
    if not isinstance(payload, dict):
        return None
    attempt = payload.get("attempt")
    if isinstance(payload.get("error"), dict):
        err = payload["error"]
        err_type, msg = error_details(err)
        status = err.get("status")
        flat = f"{err_type} {msg}".lower()
        if err_type == "provider.go-access" or status in (401, 403):
            return msg or "Provider quota or authentication error"
        if any(w in flat for w in _TERMINAL_RETRY_WORDS):
            return msg or "Provider quota or authentication error"
        if isinstance(attempt, int) and attempt >= 4:
            return msg or f"OpenCode failed after {attempt} retries"
        return None
    if payload.get("type") != "retry":
        return None
    msg = str(payload.get("message") or "").strip()
    flat = msg.lower()
    if any(w in flat for w in _TERMINAL_RETRY_WORDS):
        return msg or "Provider quota or authentication error"
    if isinstance(attempt, int) and attempt >= 4:
        return msg or f"OpenCode failed after {attempt} retries"
    return None
