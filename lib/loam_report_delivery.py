"""Saved previews, single offers, confirmed issue links and nightly follow-up."""

import fcntl
import json
import re
import secrets
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing

import loam_config as lc
import loam_feedback as fb
import loam_install
import loam_offline

FORMAT = "loam-report/1"
MAX_BYTES = 64 * 1024
DEFAULT_RELAY = f"https://report.{loam_install.BASE_DOMAIN}/v1/reports"


_SENT_EXTRA_COLUMNS = (
    ("kind", "TEXT DEFAULT 'issue'"),
    ("pr_state", "TEXT"),
    ("fork_repo", "TEXT"),
    ("head_branch", "TEXT"),
    ("base_branch", "TEXT"),
    ("head_sha", "TEXT"),
    ("source_commits", "TEXT"),
    ("patch_ids", "TEXT"),
    ("pr_base_sha", "TEXT"),
    ("pr_tip_sha", "TEXT"),
    ("last_review", "INTEGER DEFAULT 0"),
    ("last_review_comment", "INTEGER DEFAULT 0"),
    ("compare_url", "TEXT"),
    ("merge_commit_sha", "TEXT"),
    ("dissolved_in", "TEXT"),
)


def _ensure_sent_columns(db):
    existing = {row[1] for row in db.execute("PRAGMA table_info(sent)").fetchall()}
    for name, col_def in _SENT_EXTRA_COLUMNS:
        if name not in existing:
            db.execute(f"ALTER TABLE sent ADD COLUMN {name} {col_def}")


def database():
    folder = lc.STATE / "reports"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(folder / "reports.sqlite3", timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS drafts (id TEXT PRIMARY KEY, preview TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS offers (topic TEXT PRIMARY KEY, decision TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sent (
            id TEXT PRIMARY KEY, repo TEXT NOT NULL, number INTEGER NOT NULL,
            title TEXT NOT NULL, last_comment INTEGER DEFAULT 0, fixed TEXT);
    """)
    _ensure_sent_columns(db)
    return db


def relay_url():
    value = lc.get("feedback.relay")
    if value is None:
        value = DEFAULT_RELAY if fb.repo() == fb.DEFAULT_REPO else None
    if not value:
        return None
    url = urllib.parse.urlsplit(value)
    if (not url.hostname or url.username or url.password or url.query or url.fragment
            or not (url.scheme == "https" or
                    (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}))):
        raise ValueError("feedback.relay needs an HTTPS URL (HTTP is allowed on loopback)")
    return value


def relay_host_of(url):
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(str(url))
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return ""
    try:
        port = parsed.port
    except ValueError:
        port = None
    default = port is None or (parsed.scheme == "https" and port == 443) or (parsed.scheme == "http" and port == 80)
    formatted = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return formatted if default else f"{formatted}:{port}"


def save(preview, *, topic=None):
    if preview.get("kind") == "pr":
        preview["relay"] = None
    else:
        preview["relay"] = relay_url()
        if preview["relay"]:
            import hashlib
            preview["id"] = hashlib.sha256((preview["id"] + "\0" + preview["relay"]).encode()).hexdigest()[:16]
    clean_topic = str(topic).strip() if topic else ""
    if clean_topic:
        preview["card"] = fb.card_fence(preview["id"], clean_topic)
        preview["topic"] = clean_topic
    else:
        preview["card"] = fb.card_fence(preview["id"])
    with closing(database()) as db, db:
        db.execute("INSERT OR IGNORE INTO drafts VALUES (?,?)", (preview["id"], json.dumps(preview)))
    return preview


def offer(topic, decline=False):
    if not topic.strip() or len(topic) > 200:
        raise ValueError("provide a short stable topic for this offer")
    if not decline and fb.is_maker() and not topic.startswith("market:"):
        return "Maker's install. Stay quiet unless the owner asks to file a report."
    with closing(database()) as db, db:
        if decline:
            db.execute("INSERT OR REPLACE INTO offers VALUES (?, 'declined')", (topic,))
            return "Decline remembered."
        added = db.execute("INSERT OR IGNORE INTO offers VALUES (?, 'offered')", (topic,))
        return "Offer once." if added.rowcount else "Already offered. Stay quiet."


def _local_github_login():
    """Read the locally stored personal GitHub login without hitting the network."""
    try:
        import loam_github_app as gh  # noqa: PLC0415
        data = gh.load()
        user = data.get("user") if isinstance(data, dict) else None
        if data.get("app") and isinstance(user, dict) and user.get("token") and user.get("login"):
            return str(user["login"])
    except Exception:  # noqa: BLE001
        pass
    return None


def status_for_card(ident, topic=None):
    """Return the saved frozen preview and live sent/pushed/declined/open state
    for a built-in thread report or pull-request card. Never modifies the database."""
    clean_id = str(ident or "").strip().lower()
    clean_topic = str(topic or "").strip()
    try:
        cur_relay = relay_url()
    except ValueError:
        cur_relay = None
    try:
        cur_repo = fb.repo()
    except ValueError:
        cur_repo = fb.DEFAULT_REPO
    with closing(database()) as db:
        row = db.execute("SELECT preview FROM drafts WHERE id=?", (clean_id,)).fetchone()
        report = json.loads(row[0]) if row else None
        sent_row = db.execute("SELECT * FROM sent WHERE id=?", (clean_id,)).fetchone()
        eff_topic = clean_topic or (str(report.get("topic") or "").strip() if report else "")
        declined = False
        if eff_topic:
            off = db.execute("SELECT decision FROM offers WHERE topic=?", (eff_topic,)).fetchone()
            declined = bool(off and off[0] == "declined")
    is_pr = bool(
        (report and report.get("kind") == "pr")
        or (sent_row and (sent_row["kind"] or "issue") == "pr")
    )
    if sent_row:
        sdict = dict(sent_row)
        if is_pr:
            import loam_github_app as gh  # noqa: PLC0415
            import loam_pr_contribution as prc  # noqa: PLC0415
            agr = prc.agreement_info(
                sdict["repo"],
                sdict.get("base_branch") or (report.get("base_branch") if isinstance(report, dict) else None) or "main",
                report,
            )
            live_login = _local_github_login()
            gstate = prc.upstream_grant_state(sdict["repo"], live_login or (report.get("account") if isinstance(report, dict) else None))
            num = int(sdict["number"] or 0)
            pstate = sdict.get("pr_state") or ("open" if num > 0 else "pushed")
            if pstate == "pushed" and num == 0:
                curl = sdict.get("compare_url") or ""
                active_flow = gh.active_device_flow(
                    gstate.get("client_id"),
                    report_id=clean_id,
                    expected_login=live_login or (report.get("account") if isinstance(report, dict) else None),
                    purpose="pr",
                )
                return {
                    "report_id": clean_id,
                    "topic": eff_topic,
                    "state": "pushed",
                    "issue_url": None,
                    "issue_number": None,
                    "pr_url": None,
                    "pr_number": None,
                    "pr_state": "pushed",
                    "fork_repo": sdict.get("fork_repo"),
                    "head_branch": sdict.get("head_branch"),
                    "head_sha": sdict.get("head_sha"),
                    "compare_url": curl,
                    "compare_fits": len(curl) <= fb.URL_LIMIT and "(Paste the description" not in curl,
                    "pr_app_configured": bool(gstate.get("configured")),
                    "has_upstream_grant": bool(gstate.get("ready")),
                    "grant_expired": bool(gstate.get("grant_expired")),
                    "grant_required": bool(active_flow),
                    "grant_reason": active_flow.get("reason") if active_flow else None,
                    "device_grant": active_flow,
                    "repo": sdict["repo"],
                    "relay_host": "",
                    "outside_host": "github.com",
                    "current_relay": cur_relay,
                    "relay_changed": False,
                    **agr,
                    "report": report,
                }
            purl = pr_url(sdict["repo"], num)
            reply_flow = (
                gh.active_device_flow(
                    gstate.get("client_id"),
                    report_id=clean_id,
                    expected_login=live_login or (report.get("account") if isinstance(report, dict) else None),
                    purpose="reply",
                )
                if pstate == "updated" else None
            )
            return {
                "report_id": clean_id,
                "topic": eff_topic,
                "state": "sent",
                "issue_url": purl,
                "issue_number": num,
                "pr_url": purl,
                "pr_number": num,
                "pr_state": pstate,
                "updated": pstate == "updated",
                "fork_repo": sdict.get("fork_repo"),
                "head_branch": sdict.get("head_branch"),
                "head_sha": sdict.get("head_sha"),
                "pr_app_configured": bool(gstate.get("configured")),
                "has_upstream_grant": bool(gstate.get("ready")),
                "grant_expired": bool(gstate.get("grant_expired")),
                "grant_required": bool(reply_flow),
                "grant_reason": reply_flow.get("reason") if reply_flow else None,
                "device_grant": reply_flow,
                "repo": sdict["repo"],
                "relay_host": "",
                "outside_host": "github.com",
                "current_relay": cur_relay,
                "relay_changed": False,
                **agr,
                "report": report,
            }
        url = issue_url(sdict["repo"], sdict["number"])
        saved_relay = report.get("relay") if report else cur_relay
        return {
            "report_id": clean_id,
            "topic": eff_topic,
            "state": "sent",
            "issue_url": url,
            "issue_number": int(sdict["number"]),
            "repo": sdict["repo"],
            "relay_host": relay_host_of(saved_relay),
            "current_relay": cur_relay,
            "relay_changed": False,
            "report": report,
        }
    if report is None:
        return {
            "report_id": clean_id,
            "topic": eff_topic,
            "state": "declined" if declined else "missing",
            "issue_url": None,
            "issue_number": None,
            "repo": cur_repo,
            "relay_host": "",
            "current_relay": cur_relay,
            "relay_changed": False,
            "report": None,
        }
    if is_pr:
        import loam_pr_contribution as prc  # noqa: PLC0415
        moved_msg = prc.branch_moved_reason(report)
        ancestry_msg = prc.ancestry_problem_reason(report)
        repo_changed = cur_repo != report.get("repo")
        live_login = _local_github_login()
        draft_login = report.get("account")
        draft_connected = bool(report.get("github_connected") and report.get("signoff") and draft_login)
        account_changed = bool(
            draft_connected and (not live_login or live_login.lower() != str(draft_login).lower())
        )
        agreement_changed = bool(
            draft_connected and (not report.get("agreement") or report.get("agreement_id") != prc.CLA_ID)
        )
        agr = prc.agreement_info(
            report.get("repo") or cur_repo,
            report.get("base_branch") or "main",
            report,
        )
        gstate = prc.upstream_grant_state(report.get("repo") or cur_repo, live_login or draft_login)
        return {
            "report_id": clean_id,
            "topic": eff_topic,
            "state": "declined" if declined else "open",
            "issue_url": None,
            "issue_number": None,
            "pr_url": None,
            "pr_number": None,
            "pr_state": None,
            "fork_repo": report.get("fork_repo"),
            "head_branch": report.get("head_branch"),
            "head_sha": report.get("head_sha"),
            "pr_app_configured": bool(gstate.get("configured")),
            "has_upstream_grant": bool(gstate.get("ready")),
            "grant_expired": bool(gstate.get("grant_expired")),
            "grant_required": False,
            "grant_reason": None,
            "device_grant": None,
            "repo": report.get("repo") or cur_repo,
            "relay_host": "",
            "outside_host": "github.com",
            "current_relay": cur_relay,
            "relay_changed": repo_changed,
            "repo_changed": repo_changed,
            "branch_moved": bool(moved_msg),
            "branch_moved_reason": moved_msg,
            "ancestry_invalid": bool(ancestry_msg),
            "ancestry_invalid_reason": ancestry_msg,
            "github_connected": draft_connected,
            "github_now_connected": bool(live_login),
            "github_now_login": live_login,
            "account_changed": account_changed,
            "agreement_changed": agreement_changed,
            **agr,
            "report": report,
        }
    saved_relay = report.get("relay")
    relay_changed = bool(saved_relay and (cur_relay != saved_relay or cur_repo != report.get("repo")))
    return {
        "report_id": clean_id,
        "topic": eff_topic,
        "state": "declined" if declined else "open",
        "issue_url": None,
        "issue_number": None,
        "repo": report.get("repo") or cur_repo,
        "relay_host": relay_host_of(saved_relay),
        "current_relay": cur_relay,
        "relay_changed": relay_changed,
        "report": report,
    }


def saved(db, ident):
    row = db.execute("SELECT preview FROM drafts WHERE id=?", (ident,)).fetchone()
    if not row:
        raise ValueError("no saved preview with that ID")
    return json.loads(row[0])


def issue_url(repo, number):
    return f"https://github.com/{repo}/issues/{number}"


def pr_url(repo, number):
    return f"https://github.com/{repo}/pull/{number}"


def remember(db, report, url):
    if report.get("kind") == "pr":
        prefix = pr_url(report["repo"], "")
        if not isinstance(url, str) or not re.fullmatch(re.escape(prefix) + r"[1-9][0-9]{0,12}", url):
            raise ValueError("the submitted pull request link must be on the preview's repository")
        number = int(url[len(prefix):])
        prior = db.execute("SELECT number, head_sha FROM sent WHERE id=?", (report["id"],)).fetchone()
        if prior and int(prior["number"] or 0) == 0:
            db.execute("UPDATE sent SET number=?, pr_state='open' WHERE id=?", (number, report["id"]))
            if prior["head_sha"]:
                try:
                    import loam_pr_contribution as prc  # noqa: PLC0415
                    prc._git(prc.prs_repo(), "update-ref", prc.pr_head_ref(number), prior["head_sha"], check=False)
                except Exception:  # noqa: BLE001
                    pass
            return url
        if prior:
            if int(prior["number"]) != number:
                raise ValueError("this preview already has a different submitted pull request")
            return url
        db.execute(
            "INSERT INTO sent("
            "id, repo, number, title, kind, pr_state, fork_repo, head_branch, base_branch, "
            "head_sha, source_commits, patch_ids, pr_base_sha, pr_tip_sha"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                report["id"], report["repo"], number, report["title"], "pr", "open",
                report.get("fork_repo"), report.get("head_branch"),
                report.get("base_branch") or "main", report.get("head_sha"),
                json.dumps(report.get("source_commits") or []),
                json.dumps(report.get("patch_ids") or []),
                report.get("base_sha"), report.get("head_sha"),
            ),
        )
        return url
    prefix = issue_url(report["repo"], "")
    if not isinstance(url, str) or not re.fullmatch(re.escape(prefix) + r"[1-9][0-9]{0,12}", url):
        raise ValueError("the submitted issue link must be on the preview's repository")
    number = int(url[len(prefix):])
    db.execute("INSERT OR IGNORE INTO sent(id,repo,number,title) VALUES (?,?,?,?)",
               (report["id"], report["repo"], number, report["title"]))
    recorded = db.execute("SELECT number FROM sent WHERE id=?", (report["id"],)).fetchone()[0]
    if recorded != number:
        raise ValueError("this preview already has a different submitted issue")
    return url


def track(ident, url):
    with closing(database()) as db, db:
        return remember(db, saved(db, ident), url)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def send_pr(ident, yes, *, names=None, paths=None, domain=False):
    import loam_pr_contribution as prc  # noqa: PLC0415
    folder = lc.STATE / "reports"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / "send.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with closing(database()) as db, db:
            report = saved(db, ident)
            if report.get("kind") != "pr":
                raise ValueError("that saved preview is not a pull request")
            return prc.send_preview(db, report, yes, names=names, paths=paths, domain=domain)


def start_pr_grant(ident, *, purpose=None, reason="missing", force_new=False):
    import loam_pr_contribution as prc  # noqa: PLC0415
    folder = lc.STATE / "reports"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / "send.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with closing(database()) as db, db:
            report = saved(db, ident)
            if report.get("kind") != "pr":
                raise ValueError("that saved preview is not a pull request")
            return prc.start_pr_grant(db, report, purpose=purpose, reason=reason, force_new=force_new)


def poll_pr_grant(ident, flow_id):
    import loam_pr_contribution as prc  # noqa: PLC0415
    folder = lc.STATE / "reports"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / "send.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with closing(database()) as db, db:
            report = saved(db, ident)
            if report.get("kind") != "pr":
                raise ValueError("that saved preview is not a pull request")
            return prc.poll_pr_grant(db, report, flow_id)


def cancel_pr_grant(ident, flow_id=None):
    import loam_pr_contribution as prc  # noqa: PLC0415
    with closing(database()) as db:
        report = saved(db, ident)
    if report.get("kind") != "pr":
        raise ValueError("that saved preview is not a pull request")
    return prc.cancel_pr_grant(report, flow_id=flow_id)


def discover_pr(ident, get=None):
    import loam_pr_contribution as prc  # noqa: PLC0415
    with closing(database()) as db:
        row = db.execute("SELECT * FROM sent WHERE id=?", (ident,)).fetchone()
        if not row or (row["kind"] or "issue") != "pr":
            return None
        rdict = dict(row)
        if int(rdict["number"] or 0) > 0:
            return rdict
        return prc.discover_pr(db, rdict, get=get)


def send(ident, yes):
    folder = lc.STATE / "reports"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / "send.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with closing(database()) as db, db:
            report = saved(db, ident)
            if report.get("kind") == "pr":
                import loam_pr_contribution as prc  # noqa: PLC0415
                res = prc.send_preview(db, report, yes)
                if res.get("state") == "sent" and res.get("url"):
                    dg = res.get("device_grant")
                    if res.get("updated") and dg and dg.get("user_code") and dg.get("verification_uri"):
                        return (
                            f"{res['url']}\n"
                            f"One-time permission needed to post your reply in your name: "
                            f"enter {dg['user_code']} at {dg['verification_uri']} "
                            "(or complete on the card in Loam, or paste the reply on GitHub)."
                        )
                    return res["url"]
                dg = res.get("device_grant")
                if dg and dg.get("user_code") and dg.get("verification_uri"):
                    return (
                        f"Signed off and pushed to {res['fork_repo']} ({res['head_branch']}). "
                        f"Allow Loam once to open pull requests in your name: enter "
                        f"{dg['user_code']} at {dg['verification_uri']} (the card in Loam finishes automatically), "
                        f"or open the pull request on GitHub directly:\n{res['compare_url']}"
                    )
                return (
                    f"Signed off and pushed to {res['fork_repo']} ({res['head_branch']}). "
                    f"Open the pull request on GitHub:\n{res['compare_url']}"
                )
            prior = db.execute("SELECT repo,number FROM sent WHERE id=?", (ident,)).fetchone()
            if prior:
                return issue_url(*prior)
            if not yes:
                raise ValueError("show the saved preview and ask the owner before using --yes")
            url = relay_url()
            if not url:
                raise ValueError("account-free sending is not available yet. Use the preview's GitHub link.")
            if url != report.get("relay") or fb.repo() != report["repo"]:
                raise ValueError("the destination changed. Show a fresh preview and ask again.")
            db.execute("INSERT OR IGNORE INTO settings VALUES ('install',?)", (secrets.token_hex(16),))
            install = db.execute("SELECT value FROM settings WHERE name='install'").fetchone()[0]
            db.commit()  # a lost response must retry with the same installation ID
            packet = {"format": FORMAT, "install": install,
                      **{k: report[k] for k in ("repo", "kind", "title", "body")}}
            raw = json.dumps(packet, ensure_ascii=False).encode()
            if len(raw) > MAX_BYTES:
                raise ValueError("report too long for the relay. Use the preview's GitHub link.")
            loam_offline.guard_url(url)
            req = urllib.request.Request(url, data=raw, headers={"Content-Type": "application/json"})
            try:
                with urllib.request.build_opener(NoRedirect).open(req, timeout=35) as response:
                    result = json.loads(response.read(8192))
            except urllib.error.HTTPError as exc:
                if exc.code == 422:
                    raise ValueError("the relay found more private text. Edit and show a fresh preview.") from None
                raise ValueError(f"relay returned HTTP {exc.code}. Keep this preview for retry.") from None
            if result.get("dry_run"):
                return "Dry run only. No issue filed."
            return remember(db, report, result.get("url"))


def public_get(path):
    import loam_github_app as github
    status, data = github.api("GET", path, "", ok=(200, 404))
    if status == 404:
        if "/git/ref/tags/" in path:
            return {}
        raise ValueError("public issue unavailable")
    return data


def check(get=public_get, notify=None):
    if notify is None:
        from functools import partial
        from loam_attention import tell
        notify = partial(tell, detail="Tell the owner this update in one line with the link.")
    from loam_github_app import IntegrationError
    with closing(database()) as db, (lc.STATE / "reports" / "check.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        issues = db.execute("SELECT * FROM sent WHERE fixed IS NULL ORDER BY number").fetchall()
        errors = []
        for row in issues:
            try:
                follow(db, row, get, notify)
            except (OSError, ValueError, RuntimeError, KeyError, IntegrationError) as exc:
                tag = f"#{row['number']}" if int(row["number"] or 0) > 0 else f"pr:{row['id'][:8]}"
                errors.append(f"{tag} ({type(exc).__name__})")
        if errors:
            raise ValueError("could not check " + ", ".join(errors))


def follow(db, row, get, notify):
    if (row["kind"] if "kind" in row.keys() else "issue") == "pr":
        import loam_pr_contribution as prc  # noqa: PLC0415
        return prc.follow_pr(db, dict(row), get, notify)
    base = f"/repos/{row['repo']}"
    path = f"{base}/issues/{row['number']}"
    url = issue_url(row["repo"], row["number"])
    issue = get(path)
    if "pull_request" in issue:
        raise ValueError("expected an issue")
    title = " ".join(row["title"].split())
    labels = [v.get("name", "") for v in issue.get("labels", [])]
    version = next((m[1] for label in labels
                    if (m := re.fullmatch(r"fixed-in:(v?\d+\.\d+\.\d+)", label))), None)
    if issue.get("state") == "closed" and version:
        # Loam publishes version tags. A target milestone alone can predate shipping.
        tag = get(f"{base}/git/ref/tags/{version}")
        if tag.get("ref") == f"refs/tags/{version}":
            kind = saved(db, row["id"])["kind"]
            line = (f'The bug you reported about “{title}” is fixed in {version}. Updating brings it.'
                    if kind == "bug" else f'Your report about “{title}” was addressed in {version}.')
            outcome = notify(line, by="loam-report", key=f"{url}/fixed/{version}", evidence=url)
            if outcome.startswith("failed"):
                raise ValueError("agent notification pending")
            with db:
                db.execute("UPDATE sent SET fixed=? WHERE id=?", (version, row["id"]))
            return
    if not issue.get("comments"):
        return
    # GitHub returns issue comments oldest first. Aggregate multiple new replies
    # into one notification, excluding the reporter's own comments.
    newest = row["last_comment"]
    page, reply = 1, None
    while True:
        batch = get(f"{path}/comments?per_page=100&page={page}")
        for comment in batch:
            cid = comment["id"]
            if cid <= row["last_comment"]:
                continue
            newest = max(newest, cid)
            if (comment.get("author_association") in {"MEMBER", "OWNER", "COLLABORATOR"}
                    and comment.get("user", {}).get("type") != "Bot"
                    and comment.get("user", {}).get("id") != issue.get("user", {}).get("id")):
                reply = cid
        if len(batch) < 100:
            break
        page += 1
    if reply:
        line = f'A maker replied to your report about “{title}”. {url}#issuecomment-{reply}'
        outcome = notify(line, by="loam-report", key=f"{url}/comment/{reply}", evidence=url)
        if outcome.startswith("failed"):
            raise ValueError("agent notification pending")
    with db:
        db.execute("UPDATE sent SET last_comment=max(last_comment,?) WHERE id=?", (newest, row["id"]))
