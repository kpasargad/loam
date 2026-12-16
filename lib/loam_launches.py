"""Browser launch timeline store and waterfall/summary formatter.

Every app open sends one compact JSON timeline to ``POST /v1/launches`` when
the list becomes tappable (or at 60 s / pagehide, whichever comes first).
Records stay on this box alone in Loam's state directory (``launches.jsonl``),
bounded to the last ``MAX_LAUNCHES`` opens, with zero message content, query
strings, headers, or credentials.

Stdlib only.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import loam_config as lc

SCHEMA_VERSION = 1
MAX_LAUNCHES = 200
MAX_RESOURCES = 500
MAX_IN_FLIGHT = 64
MAX_NAME_CHARS = 200
MAX_SHORT_CHARS = 48

VALID_DEVICES = frozenset({"phone", "desktop"})
VALID_REASONS = frozenset({"tappable", "timeout_60s", "pagehide"})
VALID_CACHE = frozenset({"hit", "revalidated", "miss", "unknown"})
VALID_KINDS = frozenset({"api", "script", "css", "font", "img", "plugin", "other"})
VALID_NAV_TYPES = frozenset({"navigate", "reload", "back_forward", "prerender"})

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_SHORT_RE = re.compile(r"[^A-Za-z0-9._:/ -]+")

STEP_DEFS = (
    ("ttfb_ms", "HTML TTFB", "navigation"),
    ("response_ms", "HTML response", "navigation"),
    ("dom_interactive_ms", "DOM interactive", "navigation"),
    ("first_contentful_paint_ms", "First contentful paint", "navigation"),
    ("boot_script_ms", "Boot script", "marks"),
    ("script_start_ms", "Script start (app.js)", "marks"),
    ("first_screen_drawn_ms", "First screen drawn", "marks"),
    ("making_room_gone_ms", '"Making room" gone', "marks"),
    ("chat_list_shown_ms", "Chat list shown", "marks"),
    ("list_tappable_ms", "List tappable", "marks"),
)


def store_path() -> Path:
    """Path to the local launch record ring buffer (JSONL)."""
    override = os.environ.get("LOAM_LAUNCHES_PATH")
    if override:
        return Path(override)
    return lc.STATE / "launches.jsonl"


def _now_iso_ms() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _ms(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f) or f < 0 or f > 3_600_000:
        return None
    return round(f, 1)


def _nonneg_int(value, *, cap: int = 1_000_000_000) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f) or f < 0 or f > cap:
        return None
    return int(round(f))


def _short(value, *, max_len: int = MAX_SHORT_CHARS) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = _SHORT_RE.sub("", _CTRL_RE.sub("", value)).strip()
    return cleaned[:max_len] if cleaned else None


def sanitize_path(raw) -> str:
    """Keep only a safe pathname (no query values, fragments, or control chars).

    Full URLs keep only their path (or ``external:<host><path>`` for other
    origins) so query parameters, file paths in ``?path=...``, and search text
    never reach the launch log.
    """
    if not isinstance(raw, str):
        return "/"
    text = _CTRL_RE.sub("", raw).strip()
    if not text:
        return "/"
    if text.startswith(("http://", "https://")):
        parts = urlsplit(text)
        path = parts.path or "/"
        out = path if not parts.netloc else f"external:{parts.netloc}{path}"
    else:
        path = text.split("?", 1)[0].split("#", 1)[0]
        out = path if path.startswith("/") else f"/{path}"
    if len(out) > MAX_NAME_CHARS:
        out = out[:MAX_NAME_CHARS]
    return out


def _sanitize_viewport(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    w = _nonneg_int(raw.get("w"), cap=20000)
    h = _nonneg_int(raw.get("h"), cap=20000)
    dpr_raw = raw.get("dpr")
    dpr = None
    if not isinstance(dpr_raw, bool) and isinstance(dpr_raw, (int, float)):
        f = float(dpr_raw)
        if math.isfinite(f) and 0 < f <= 16:
            dpr = round(f, 2)
    if w is None and h is None:
        return None
    return {"w": w, "h": h, "dpr": dpr}


def _sanitize_connection(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    out: dict = {}
    eff = _short(raw.get("effective_type"), max_len=16)
    if eff:
        out["effective_type"] = eff
    ctype = _short(raw.get("type"), max_len=24)
    if ctype:
        out["type"] = ctype
    rtt = _nonneg_int(raw.get("rtt_ms"), cap=120_000)
    if rtt is not None:
        out["rtt_ms"] = rtt
    dl = raw.get("downlink_mbps")
    if not isinstance(dl, bool) and isinstance(dl, (int, float)) and math.isfinite(dl) and 0 <= dl <= 100_000:
        out["downlink_mbps"] = round(float(dl), 2)
    if isinstance(raw.get("save_data"), bool):
        out["save_data"] = raw["save_data"]
    return out or None


def _sanitize_navigation(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    nav_type = raw.get("type")
    if isinstance(nav_type, str) and nav_type in VALID_NAV_TYPES:
        out["type"] = nav_type
    proto = _short(raw.get("protocol"), max_len=16)
    if proto:
        out["protocol"] = proto
    for key in (
        "redirect_ms",
        "dns_ms",
        "connect_ms",
        "tls_ms",
        "ttfb_ms",
        "response_ms",
        "dom_interactive_ms",
        "dom_content_loaded_ms",
        "load_event_ms",
        "first_paint_ms",
        "first_contentful_paint_ms",
    ):
        val = _ms(raw.get(key))
        if val is not None:
            out[key] = val
    for key in ("transfer_size", "decoded_size"):
        val = _nonneg_int(raw.get(key))
        if val is not None:
            out[key] = val
    if isinstance(raw.get("cached"), bool):
        out["cached"] = raw["cached"]
    return out


def _sanitize_marks(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for key in (
        "boot_script_ms",
        "script_start_ms",
        "first_screen_drawn_ms",
        "making_room_gone_ms",
        "chat_list_shown_ms",
        "list_tappable_ms",
        "sent_ms",
    ):
        val = _ms(raw.get(key))
        if val is not None:
            out[key] = val
    return out


def _sanitize_resource(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    name = sanitize_path(raw.get("name"))
    start_ms = _ms(raw.get("start_ms"))
    duration_ms = _ms(raw.get("duration_ms"))
    if start_ms is None or duration_ms is None:
        return None
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in VALID_KINDS:
        kind = "other"
    cache = raw.get("cache")
    if not isinstance(cache, str) or cache not in VALID_CACHE:
        cache = "hit" if raw.get("cached") is True else "unknown"
    cached = raw.get("cached") is True or cache == "hit"
    entry: dict = {
        "name": name,
        "kind": kind,
        "start_ms": start_ms,
        "duration_ms": duration_ms,
        "transfer_size": _nonneg_int(raw.get("transfer_size")) or 0,
        "decoded_size": _nonneg_int(raw.get("decoded_size")) or 0,
        "cached": cached,
        "cache": cache,
    }
    initiator = _short(raw.get("initiator"), max_len=24)
    if initiator:
        entry["initiator"] = initiator
    status = _nonneg_int(raw.get("status"), cap=999)
    if status is not None and status > 0:
        entry["status"] = status
    proto = _short(raw.get("protocol"), max_len=16)
    if proto:
        entry["protocol"] = proto
    return entry


def _sanitize_in_flight(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    start_ms = _ms(raw.get("start_ms"))
    if start_ms is None:
        return None
    out: dict = {
        "name": sanitize_path(raw.get("name")),
        "start_ms": start_ms,
    }
    elapsed = _ms(raw.get("elapsed_ms"))
    if elapsed is not None:
        out["elapsed_ms"] = elapsed
    return out


def sanitize_record(payload: dict) -> dict:
    """Validate and strip a browser launch payload to its strict schema."""
    if not isinstance(payload, dict):
        raise ValueError("launch payload must be a JSON object")
    reason = payload.get("reason")
    if not isinstance(reason, str) or reason not in VALID_REASONS:
        reason = "tappable"
    device = payload.get("device")
    if not isinstance(device, str) or device not in VALID_DEVICES:
        device = "desktop"
    raw_resources = payload.get("resources")
    resources: list[dict] = []
    if isinstance(raw_resources, list):
        for item in raw_resources[:MAX_RESOURCES]:
            clean = _sanitize_resource(item)
            if clean is not None:
                resources.append(clean)
    resources.sort(key=lambda r: (r["start_ms"], r["name"]))
    raw_in_flight = payload.get("in_flight")
    in_flight: list[dict] = []
    if isinstance(raw_in_flight, list):
        for item in raw_in_flight[:MAX_IN_FLIGHT]:
            clean = _sanitize_in_flight(item)
            if clean is not None:
                in_flight.append(clean)
    in_flight.sort(key=lambda r: (r["start_ms"], r["name"]))
    total = _nonneg_int(payload.get("resources_total"), cap=100_000)
    dropped = _nonneg_int(payload.get("resources_dropped"), cap=100_000) or 0
    if total is None or total < len(resources):
        total = len(resources) + dropped
    rec: dict = {
        "v": SCHEMA_VERSION,
        "id": f"ln-{secrets.token_hex(6)}",
        "at": _now_iso_ms(),
        "reason": reason,
        "device": device,
        "standalone": bool(payload.get("standalone")),
        "path": sanitize_path(payload.get("path")),
        "screen": _short(payload.get("screen"), max_len=32) or "unknown",
        "navigation": _sanitize_navigation(payload.get("navigation")),
        "marks": _sanitize_marks(payload.get("marks")),
        "resources": resources,
        "resources_total": total,
        "resources_dropped": dropped,
        "in_flight": in_flight,
    }
    vp = _sanitize_viewport(payload.get("viewport"))
    if vp is not None:
        rec["viewport"] = vp
    conn = _sanitize_connection(payload.get("connection"))
    if conn is not None:
        rec["connection"] = conn
    ver = _short(payload.get("app_version"), max_len=32)
    if ver:
        rec["app_version"] = ver
    return rec


def record(payload: dict, *, path: Path | None = None, limit: int = MAX_LAUNCHES) -> dict:
    """Append one sanitized launch record and keep at most ``limit`` recent ones."""
    rec = sanitize_record(payload)
    target = store_path() if path is None else Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_suffix(".lock")
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            lines: list[str] = []
            if target.is_file():
                try:
                    for raw_line in target.read_text(encoding="utf-8").splitlines():
                        raw_line = raw_line.strip()
                        if raw_line:
                            lines.append(raw_line)
                except OSError:
                    lines = []
            lines.append(json.dumps(rec, separators=(",", ":")))
            if limit > 0 and len(lines) > limit:
                lines = lines[-limit:]
            tmp = target.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            tmp.replace(target)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    return rec


def read_launches(
    *,
    path: Path | None = None,
    limit: int | None = None,
    device: str | None = None,
) -> list[dict]:
    """Read stored launches (oldest first), optionally filtered by device and tailed."""
    target = store_path() if path is None else Path(path)
    if not target.is_file():
        return []
    out: list[dict] = []
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict):
            continue
        if device and item.get("device") != device:
            continue
        out.append(item)
    if limit is not None and limit > 0:
        out = out[-limit:]
    return out


# -- summary & waterfall formatting -----------------------------------------


def percentile(values: list[float], p: float) -> float | None:
    """Linear-interpolated percentile (p in 0..100), or None when empty."""
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return round(float(s[0]), 1)
    rank = (p / 100.0) * (len(s) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return round(float(s[lo]), 1)
    frac = rank - lo
    return round(s[lo] + (s[hi] - s[lo]) * frac, 1)


def _fmt_ms(val: float | None) -> str:
    if val is None:
        return "-"
    if val >= 1000:
        return f"{val:,.0f}ms"
    return f"{val:.0f}ms"


def _fmt_bytes(n: int | float | None) -> str:
    if n is None:
        return "-"
    n = float(n)
    if n < 1024:
        return f"{int(round(n))}B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f}KB"
    return f"{n / (1024 * 1024):.2f}MB"


def _step_value(rec: dict, key: str, section: str) -> float | None:
    bucket = rec.get(section)
    if not isinstance(bucket, dict):
        return None
    val = bucket.get(key)
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    return None


def summarize(records: list[dict]) -> dict:
    """Compute median and p90 per launch step, key endpoints, and resource totals."""
    by_device: dict[str, int] = {}
    by_reason: dict[str, int] = {}
    for rec in records:
        dev = rec.get("device") or "unknown"
        by_device[dev] = by_device.get(dev, 0) + 1
        rsn = rec.get("reason") or "unknown"
        by_reason[rsn] = by_reason.get(rsn, 0) + 1

    steps = []
    for key, label, section in STEP_DEFS:
        vals = [v for r in records if (v := _step_value(r, key, section)) is not None]
        if vals:
            steps.append({
                "key": key,
                "label": label,
                "n": len(vals),
                "p50_ms": percentile(vals, 50),
                "p90_ms": percentile(vals, 90),
                "min_ms": round(min(vals), 1),
                "max_ms": round(max(vals), 1),
            })

    endpoint_durs: dict[str, list[float]] = {}
    res_counts: list[float] = []
    hit_counts: list[float] = []
    reval_counts: list[float] = []
    miss_counts: list[float] = []
    transfer_totals: list[float] = []
    last_ends: list[float] = []

    for rec in records:
        resources = rec.get("resources") or []
        res_counts.append(float(rec.get("resources_total", len(resources))))
        hits = revals = misses = xfer = 0
        max_end = 0.0
        for res in resources:
            cache = res.get("cache") or ("hit" if res.get("cached") else "miss")
            if cache == "hit":
                hits += 1
            elif cache == "revalidated":
                revals += 1
            else:
                misses += 1
            xfer += int(res.get("transfer_size") or 0)
            end = float(res.get("start_ms") or 0) + float(res.get("duration_ms") or 0)
            if end > max_end:
                max_end = end
            name = res.get("name") or ""
            is_key = (
                res.get("kind") == "api"
                or name.startswith("/api/")
                or name in ("/themes.css", "/appearance-state.js", "/manifest.webmanifest")
            )
            if is_key and not name.startswith("/api/plugins/") or name in ("/api/plugins",):
                endpoint_durs.setdefault(name, []).append(float(res.get("duration_ms") or 0))
        hit_counts.append(float(hits))
        reval_counts.append(float(revals))
        miss_counts.append(float(misses))
        transfer_totals.append(float(xfer))
        if max_end > 0:
            last_ends.append(max_end)

    endpoints = []
    for name, vals in endpoint_durs.items():
        endpoints.append({
            "name": name,
            "n": len(vals),
            "p50_ms": percentile(vals, 50),
            "p90_ms": percentile(vals, 90),
            "max_ms": round(max(vals), 1),
        })
    endpoints.sort(key=lambda e: (-(e["p90_ms"] or 0), e["name"]))

    return {
        "count": len(records),
        "by_device": by_device,
        "by_reason": by_reason,
        "steps": steps,
        "endpoints": endpoints,
        "resources": {
            "count_p50": percentile(res_counts, 50),
            "hit_p50": percentile(hit_counts, 50),
            "revalidated_p50": percentile(reval_counts, 50),
            "miss_p50": percentile(miss_counts, 50),
            "transfer_p50": percentile(transfer_totals, 50),
            "transfer_p90": percentile(transfer_totals, 90),
            "last_end_p50_ms": percentile(last_ends, 50),
            "last_end_p90_ms": percentile(last_ends, 90),
        },
    }


def format_summary(records: list[dict], *, label: str = "") -> str:
    """Render a compact summary table (median and p90 per step and endpoint)."""
    if not records:
        return "No launch records stored yet."
    s = summarize(records)
    devs = ", ".join(f"{k}={v}" for k, v in sorted(s["by_device"].items()))
    rsns = ", ".join(f"{k}={v}" for k, v in sorted(s["by_reason"].items()))
    title = f"Summary ({label}: {s['count']} launches" if label else f"Summary ({s['count']} launches"
    lines = [f"{title}; {devs}; {rsns})"]
    lines.append(f"  {'Step':<26s} {'p50':>8s} {'p90':>8s} {'min':>8s} {'max':>8s}   n")
    for st in s["steps"]:
        lines.append(
            f"  {st['label']:<26s} {_fmt_ms(st['p50_ms']):>8s} {_fmt_ms(st['p90_ms']):>8s} "
            f"{_fmt_ms(st['min_ms']):>8s} {_fmt_ms(st['max_ms']):>8s}  {st['n']:>2d}"
        )
    r = s["resources"]
    if r["count_p50"] is not None:
        lines.append(
            f"  Resources (median): {r['count_p50']:.0f} total "
            f"({(r['hit_p50'] or 0):.0f} hit, {(r['revalidated_p50'] or 0):.0f} 304, {(r['miss_p50'] or 0):.0f} net), "
            f"transfer p50 {_fmt_bytes(r['transfer_p50'])} / p90 {_fmt_bytes(r['transfer_p90'])}, "
            f"last done p50 {_fmt_ms(r['last_end_p50_ms'])} / p90 {_fmt_ms(r['last_end_p90_ms'])}"
        )
    if s["endpoints"]:
        lines.append("  Key endpoints (duration):")
        lines.append(f"  {'Path':<34s} {'p50':>8s} {'p90':>8s} {'max':>8s}   n")
        for ep in s["endpoints"][:12]:
            lines.append(
                f"  {ep['name'][:34]:<34s} {_fmt_ms(ep['p50_ms']):>8s} {_fmt_ms(ep['p90_ms']):>8s} "
                f"{_fmt_ms(ep['max_ms']):>8s}  {ep['n']:>2d}"
            )
    return "\n".join(lines)


def _bar(start: float, dur: float, scale_max: float, width: int, ch: str = "=") -> str:
    if scale_max <= 0:
        return " " * width
    i0 = int(round((start / scale_max) * (width - 1)))
    i1 = int(round(((start + max(dur, 0.0)) / scale_max) * (width - 1)))
    i0 = max(0, min(width - 1, i0))
    i1 = max(i0, min(width - 1, i1))
    buf = [" "] * width
    if i0 == i1:
        buf[i0] = ch if dur > 0 else "|"
    else:
        for i in range(i0, i1 + 1):
            buf[i] = ch
    return "".join(buf)


def format_waterfall(rec: dict, *, all_resources: bool = False, width: int = 36) -> str:
    """Render one launch as an ASCII timeline waterfall."""
    at = rec.get("at") or "?"
    device = rec.get("device") or "?"
    vp = rec.get("viewport") or {}
    vp_s = f" {vp.get('w')}x{vp.get('h')}" if vp.get("w") and vp.get("h") else ""
    conn = rec.get("connection") or {}
    conn_parts = [p for p in (conn.get("effective_type"), conn.get("type")) if p]
    if conn.get("rtt_ms") is not None:
        conn_parts.append(f"rtt={conn['rtt_ms']}ms")
    conn_s = " ".join(conn_parts) if conn_parts else "conn=?"
    nav = rec.get("navigation") or {}
    marks = rec.get("marks") or {}
    resources = rec.get("resources") or []
    in_flight = rec.get("in_flight") or []

    hits = sum(1 for r in resources if (r.get("cache") or ("hit" if r.get("cached") else "miss")) == "hit")
    revals = sum(1 for r in resources if r.get("cache") == "revalidated")
    misses = len(resources) - hits - revals
    xfer = sum(int(r.get("transfer_size") or 0) for r in resources)

    tappable = marks.get("list_tappable_ms")
    sent = marks.get("sent_ms")
    headline_ms = tappable if tappable is not None else sent

    scale_max = max(
        [100.0]
        + [float(v) for v in marks.values() if isinstance(v, (int, float))]
        + [float(v) for k, v in nav.items() if k.endswith("_ms") and isinstance(v, (int, float))]
        + [float(r.get("start_ms", 0)) + float(r.get("duration_ms", 0)) for r in resources]
        + [float(f.get("start_ms", 0)) + float(f.get("elapsed_ms", 0)) for f in in_flight]
    )

    lines = [
        f"Launch {at}  {device}{vp_s}  {conn_s}  {nav.get('type', 'nav')} {rec.get('path', '/')} -> {rec.get('screen', '?')}  [{rec.get('reason', '?')}]",
        f"  tappable {_fmt_ms(headline_ms)} · {rec.get('resources_total', len(resources))} resources ({hits} hit, {revals} 304, {misses} net) · {_fmt_bytes(xfer)}"
        + (f" · +{rec.get('resources_dropped')} trimmed" if rec.get("resources_dropped") else ""),
    ]

    # Milestones
    milestone_rows = []
    if nav.get("ttfb_ms") is not None:
        milestone_rows.append(("nav:ttfb", 0.0, float(nav["ttfb_ms"]), f"proto={nav.get('protocol', '?')} {_fmt_bytes(nav.get('transfer_size'))}"))
    if nav.get("first_contentful_paint_ms") is not None:
        milestone_rows.append(("paint:fcp", float(nav["first_contentful_paint_ms"]), 0.0, ""))
    for key, label in (
        ("boot_script_ms", "mark:boot_script"),
        ("script_start_ms", "mark:script_start"),
        ("first_screen_drawn_ms", "mark:first_screen"),
        ("making_room_gone_ms", "mark:making_room_gone"),
        ("chat_list_shown_ms", "mark:chat_list_shown"),
        ("list_tappable_ms", "mark:list_tappable"),
    ):
        val = marks.get(key)
        if isinstance(val, (int, float)):
            milestone_rows.append((label, float(val), 0.0, ""))

    for label, start, dur, note in milestone_rows:
        bar = _bar(start, dur, scale_max, width, ch="#" if dur > 0 else "|")
        ts = _fmt_ms(dur if dur > 0 else start)
        extra = f"  {note}" if note else ""
        lines.append(f"  {label:<28s} {ts:>7s}          [{bar}]{extra}")

    # Select resources to show
    if all_resources:
        shown = list(resources)
    else:
        important = []
        static_rest = []
        for r in resources:
            name = r.get("name") or ""
            is_api = r.get("kind") == "api" or name.startswith("/api/")
            is_dyn = name in ("/themes.css", "/appearance-state.js", "/manifest.webmanifest")
            if (is_api and not name.startswith("/api/plugins/")) or is_dyn or float(r.get("duration_ms") or 0) >= 100.0:
                important.append(r)
            else:
                static_rest.append(r)
        # Keep top 10 slowest remaining static files if we have room, then sort by start_ms.
        static_rest.sort(key=lambda r: -float(r.get("duration_ms") or 0))
        shown = important + static_rest[:10]
        shown.sort(key=lambda r: (float(r.get("start_ms") or 0), r.get("name") or ""))

    for r in shown:
        name = (r.get("name") or "")
        if len(name) > 28:
            name = "…" + name[-27:]
        start = float(r.get("start_ms") or 0)
        dur = float(r.get("duration_ms") or 0)
        cache = r.get("cache") or ("hit" if r.get("cached") else "miss")
        tag = {"hit": "hit", "revalidated": "304", "miss": "net", "unknown": " ? "}.get(cache, " ? ")
        ch = "." if cache == "hit" else ("-" if cache == "revalidated" else "=")
        bar = _bar(start, dur, scale_max, width, ch=ch)
        size = _fmt_bytes(r.get("transfer_size") if cache != "hit" else r.get("decoded_size"))
        lines.append(f"  {name:<28s} {_fmt_ms(start):>7s} {_fmt_ms(dur):>7s} [{bar}] {tag} {size}")

    omitted = len(resources) - len(shown)
    if omitted > 0:
        lines.append(f"  … {omitted} faster static files omitted (pass --all-resources to show every file)")

    for f in in_flight:
        name = f.get("name") or ""
        if len(name) > 28:
            name = "…" + name[-27:]
        start = float(f.get("start_ms") or 0)
        elapsed = float(f.get("elapsed_ms") or 0)
        bar = _bar(start, elapsed, scale_max, width, ch="~")
        lines.append(f"  {name:<28s} {_fmt_ms(start):>7s} {_fmt_ms(elapsed):>7s} [{bar}] in-flight")

    return "\n".join(lines)


def format_report(
    records: list[dict],
    *,
    last: int = 5,
    all_resources: bool = False,
    summary_only: bool = False,
    waterfall_only: bool = False,
) -> str:
    """Format the full `loam launches` output: summary (split by device if mixed) + waterfalls."""
    if not records:
        return "No launch records stored yet."
    blocks: list[str] = []
    if not waterfall_only:
        devices = sorted({r.get("device") for r in records if r.get("device") in VALID_DEVICES})
        if len(devices) > 1:
            blocks.append(format_summary(records, label="all"))
            for dev in devices:
                blocks.append(format_summary([r for r in records if r.get("device") == dev], label=dev))
        else:
            blocks.append(format_summary(records))
    if not summary_only:
        tail = records[-last:] if last > 0 else records
        for rec in reversed(tail):
            blocks.append(format_waterfall(rec, all_resources=all_resources))
    return "\n\n".join(blocks)
