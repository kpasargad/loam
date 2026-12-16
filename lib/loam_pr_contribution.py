"""Prepare, scrub, sign off, push and dissolve upstream pull requests to Loam.

Builds on ``lib/loam_feedback.py`` (privacy scrubbing and saved-preview card
fences), ``lib/loam_report_delivery.py`` (SQLite previews, single offers,
tracking and nightly follow-up), ``lib/loam_git_identity.py`` (connected
GitHub account identity and no-reply address resolution) and
``lib/loam_github_app.py`` (GitHub App user token and REST client).

Design notes:
- Prepared branches live in a bare git staging repository at
  ``<state>/reports/prs.git`` (mode ``0700``), writable even inside an
  engineer job's mount-namespace wall where ``paths.root`` is read-only, and
  persisting after the job's temporary clone is removed. ``paths.root`` stays
  clean for ``loam update``.
- Every staged commit is stripped of provider attribution and any pre-existing
  ``Signed-off-by:`` or ``Contributor-agreement:`` trailer at preparation time.
  Author/committer attribution, the owner's DCO 1.1 ``Signed-off-by:`` trailer,
  and their ``Contributor-agreement: CLA-1.0`` trailer are added exclusively at
  ``send_preview(..., yes=True)`` via ``git commit-tree``, verifying that the
  resulting tree OID and unified diff match the frozen preview byte-for-byte.
- Where a private name, path, address, IP, note name or secret sits inside a
  commit message, changed path or added line, preparation stops and reports
  exactly where; code is never silently rewritten.
- Personal GitHub Apps are not installed on ``loamhq/loam``: GitHub allows
  forking a public repository (``POST /repos/<repo>/forks``) and pushing to
  the owner's fork, while refusing cross-repo ``POST /repos/<repo>/pulls``
  with ``403 Resource not accessible by integration``. When an org installation
  or a one-time Device Flow user-to-server grant for the upstream contribution
  app (``DEFAULT_PR_APP_CLIENT_ID`` for ``loamhq/loam``, or
  ``feedback.pr_app_client_id``, no client secret on any install) is present,
  ``POST /pulls`` (and review reply comments on ``--update N``) runs as the
  owner's own GitHub user account and records the PR immediately
  (``state="sent"``). When no grant exists yet (or a grant expired / was
  revoked) and a client ID is active, Loam saves the signed-off pushed branch
  (``state="pushed"``) and starts a one-time GitHub Device Flow grant on the
  card, completing automatically once approved.
  When unconfigured, offline, disabled, cancelled or refused (``403``/``404``),
  Loam falls back cleanly to GitHub's prefilled compare URL and discovers and
  follows the PR automatically once opened (unauthenticated).
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import urllib.parse
from contextlib import closing
from pathlib import Path

import loam_config as lc
import loam_feedback as fb
import loam_git_identity as git_id
import loam_github_app as gh
import loam_offline
import loam_pr_terms as pr_terms

REMOTE_BASE = "https://github.com"
FORK_READY_TRIES = 10
FORK_READY_WAIT_S = 2.0
DIFF_MAX_BYTES = 512 * 1024  # generous safety cap for storing full diff in preview JSON

# Public client ID of the dedicated minimal public GitHub App (`loam-contributions`,
# owned by `loamhq`, installed on `loamhq/loam` with `pull_requests: write` +
# `metadata: read`, Device Flow enabled, no client secret on any install).
# Override per install with `feedback.pr_app_client_id` in loam.toml; set
# `feedback.pr_app_client_id = ""` to disable Device Flow explicitly.
DEFAULT_PR_APP_CLIENT_ID = "Iv23li6d7dszJaz5k6hw"
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{6,80}$")

# Re-exported from `loam_pr_terms` (single source of truth with `.github/workflows/checks.yml`).
CLA_VERSION = pr_terms.CLA_VERSION
CLA_DATE = pr_terms.CLA_DATE
CLA_ID = pr_terms.CLA_ID
DCO_RE = pr_terms.DCO_RE
SIGNOFF_LINE_RE = pr_terms.SIGNOFF_LINE_RE
CLA_RE = pr_terms.CLA_RE
CLA_LINE_RE = pr_terms.CLA_LINE_RE
TRAILER_LINE_RE = pr_terms.TRAILER_LINE_RE
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

# Plain one-sentence explanation shown in Details on the card
# (no quoted legal text; see CLA.md, DCO, and LICENSE in the repository root).
SIGN_OFF_NOTE = pr_terms.SIGN_OFF_NOTE
AGREEMENT_NOTE = pr_terms.AGREEMENT_NOTE

# Files local to one install that must never enter an upstream pull request.
FORBIDDEN_PATHS = frozenset({
    "engineer/memory/box.md",
    "engineer/CLAUDE.md",
    "engineer/role.md",
    "engineer/project.md",
    "engineer/.claude/settings.json",
    "app/CLAUDE.md",
    "app/role.md",
    "app/project.md",
    "app/.claude/settings.json",
    "reviewer/CLAUDE.md",
    "reviewer/.claude/settings.json",
})
FORBIDDEN_PREFIXES = (
    "projects/",
    "engineer/.claude/",
    "app/.claude/",
    "reviewer/.claude/",
)

# Unquoted RHS expressions in code like `token = user_token()` or `secret = row.get("x")`.
_CODE_EXPR_RE = re.compile(
    r"^(?:None|True|False|null|undefined|true|false|\{\}|\[\]|''|\"\""
    r"|[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*(?:\([^)]*\)|\[[^\]]*\])*)$"
)
_NUMERIC_BRACKET_RE = re.compile(r"^[\d\s,._+\-*/'\"]+$")


class ContributionError(ValueError):
    """Actionable preparation or delivery failure with a stable error code."""

    def __init__(self, message: str, *, code: str = "pr_error", **detail) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


def pr_url(repository: str, number: int) -> str:
    return f"https://github.com/{repository}/pull/{int(number)}"


def _effective_remote_base() -> str:
    if REMOTE_BASE != "https://github.com":
        return REMOTE_BASE.rstrip("/")
    cfg = lc.get("feedback.remote_base")
    if cfg:
        val = str(cfg).strip().rstrip("/")
        if val.startswith(("http://", "https://")):
            parsed = urllib.parse.urlsplit(val)
            if (not parsed.hostname or parsed.username or parsed.password
                    or parsed.query or parsed.fragment
                    or not (parsed.scheme == "https" or (
                        parsed.scheme == "http"
                        and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
                    ))):
                raise ValueError("feedback.remote_base needs an HTTPS URL (HTTP is allowed on loopback)")
            return val
        if val.startswith("/") and not any(ch in val for ch in ("\n", "\r", "\0")):
            return val
        raise ValueError("feedback.remote_base must be an HTTPS URL or an absolute directory path")
    return REMOTE_BASE.rstrip("/")


def remote_url_for(full_name: str) -> str:
    base = _effective_remote_base()
    if base.startswith(("http://", "https://")):
        return f"{base}/{full_name}.git"
    return str(Path(base) / f"{full_name}.git")


def compare_url(repository: str, base_branch: str, fork_repo: str,
                head_branch: str, title: str, body: str) -> tuple[str, bool]:
    """Prefilled GitHub compare / open-pull-request URL and whether ``body``
    fit within ``fb.URL_LIMIT``."""
    up_owner, _, up_name = repository.partition("/")
    fk_owner, _, fk_name = fork_repo.partition("/")
    q_base = urllib.parse.quote(base_branch, safe="/")
    q_head = urllib.parse.quote(head_branch, safe="/")
    if fork_repo.lower() == repository.lower():
        spec = f"{q_base}...{q_head}"
    elif fk_name.lower() == up_name.lower():
        spec = f"{q_base}...{urllib.parse.quote(fk_owner)}:{q_head}"
    else:
        spec = (f"{q_base}...{urllib.parse.quote(fk_owner)}:"
                f"{urllib.parse.quote(fk_name)}:{q_head}")
    base_url = f"{gh.WEB.rstrip('/')}/{repository}/compare/{spec}"

    def build(text: str) -> str:
        params = {"expand": "1", "title": title, "body": text}
        return base_url + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)

    full = build(body)
    if len(full) <= fb.URL_LIMIT:
        return full, True
    short = build("(Paste the description from your Loam card.)")
    return short, False


def _git(repo: Path, *args: str, check: bool = True, env: dict | None = None,
         input_text: str | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
    run_env = dict(os.environ if env is None else env)
    run_env.setdefault("GIT_TERMINAL_PROMPT", "0")
    run_env.setdefault("LC_ALL", "C")
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=run_env,
    )
    if check and res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        raise ContributionError(f"git {' '.join(args[:4])}: {err[:400]}", code="git_error")
    return res


def _git_env_for_remote(url: str, token: str) -> dict[str, str]:
    if url.startswith(("http://", "https://")):
        loam_offline.guard_url(url, f"git remote {url.split('?')[0]}")
        if url.startswith("https://github.com/"):
            if token:
                return gh.git_token_env(token)
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith(("GIT_CONFIG", "GIT_SSH")) and k != "LOAM_GIT_REPO"}
            env.update({
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "credential.helper",
                "GIT_CONFIG_VALUE_0": "",
            })
            return env
        # Non-github HTTP loopback in tests
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("GIT_CONFIG", "GIT_SSH")) and k != "LOAM_GIT_REPO"}
        env["GIT_TERMINAL_PROMPT"] = "0"
        return env
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GIT_CONFIG", "GIT_SSH")) and k != "LOAM_GIT_REPO"}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def prs_repo() -> Path:
    """Bare staging repository under ``<state>/reports/prs.git`` (mode 0700).
    Writable inside an engineer job's wall where ``paths.root`` is read-only."""
    folder = lc.STATE / "reports"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    bare = folder / "prs.git"
    if not (bare / "HEAD").is_file():
        bare.mkdir(mode=0o700, parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "--quiet", "--bare", str(bare)],
            capture_output=True, text=True, check=True,
        )
        os.chmod(bare, 0o700)
    # Use canonical checkout's object store as an alternate when available so
    # staging only writes objects the release lacks.
    root_objs = lc.ROOT / ".git" / "objects"
    alt = bare / "objects" / "info" / "alternates"
    if root_objs.is_dir():
        want = str(root_objs.resolve()) + "\n"
        try:
            cur = alt.read_text(encoding="utf-8") if alt.is_file() else ""
        except OSError:
            cur = ""
        if cur != want:
            alt.parent.mkdir(parents=True, exist_ok=True)
            alt.write_text(want, encoding="utf-8")
    elif alt.is_file():
        alt.unlink(missing_ok=True)
    return bare


def draft_ref(ident: str) -> str:
    return f"refs/loam/pr/{ident}"


def sent_ref(ident: str) -> str:
    return f"refs/loam/pr-sent/{ident}"


def pr_head_ref(number: int) -> str:
    return f"refs/loam/pr-num/{int(number)}"


def default_source_repo(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    tree = os.getenv("LOAM_JOB_TREE")
    if tree and os.getenv("LOAM_JOB_CANONICAL") == str(lc.ROOT):
        p = Path(tree)
        if p.is_dir():
            return p.resolve()
    return lc.ROOT.resolve()


# ---------------------------------------------------------------------------
# Commit message sign-off & contributor-agreement helpers
# ---------------------------------------------------------------------------

def strip_signoff(message: str) -> str:
    """Remove any ``Signed-off-by:`` line from ``message``."""
    return pr_terms.strip_signoff(message)


def strip_agreement(message: str) -> str:
    """Remove any ``Contributor-agreement:`` line from ``message``."""
    return pr_terms.strip_agreement(message)


def strip_terms_trailers(message: str) -> str:
    """Remove any ``Signed-off-by:`` or ``Contributor-agreement:`` line from
    ``message`` so no prepared commit carries either before the owner agrees."""
    return pr_terms.strip_terms_trailers(message)


def append_signoff(message: str, signoff: str) -> str:
    """Append ``Signed-off-by: Name <email>`` as a proper git trailer."""
    clean = strip_signoff(git_id.strip_provider(message))
    return pr_terms.append_trailers(clean, [signoff])


def append_terms(message: str, signoff: str, agreement: str) -> str:
    """Append DCO ``Signed-off-by:`` and ``Contributor-agreement:`` trailers as
    consecutive lines in the commit message's final trailer paragraph."""
    clean = strip_terms_trailers(git_id.strip_provider(message))
    return pr_terms.append_trailers(clean, [signoff, agreement])


def format_signoff(identity: dict) -> str:
    return pr_terms.format_signoff(identity["name"], identity["email"])


def format_agreement(identity: dict, version: str = CLA_VERSION) -> str:
    return pr_terms.format_agreement(identity["name"], identity["email"], version=version)


def load_agreement_text() -> str | None:
    """Read the installed ``CLA.md`` text for inline display on the offer card."""
    return (
        pr_terms.load_cla_text(lc.ROOT)
        or pr_terms.load_cla_text(Path(__file__).resolve().parent.parent)
    )


def agreement_info(repository: str, base_branch: str = "main",
                   report: dict | None = None) -> dict:
    """Metadata and full text for the offer card's inline agreement view."""
    rep = report if isinstance(report, dict) else {}
    return {
        "agreement_id": rep.get("agreement_id") or CLA_ID,
        "agreement_version": rep.get("agreement_version") or CLA_VERSION,
        "agreement_date": rep.get("agreement_date") or CLA_DATE,
        "agreement_url": rep.get("agreement_url") or pr_terms.agreement_url(
            repository, base_branch, web_base=gh.WEB
        ),
        "agreement_text": load_agreement_text(),
    }


# ---------------------------------------------------------------------------
# Privacy scanning (strict hold on commit messages, paths, and added lines)
# ---------------------------------------------------------------------------

def _effective_names(names: list[tuple[str, str]] | None) -> list[tuple[str, str]]:
    if names is not None:
        return list(names)
    found = list(fb.private_names())
    seen = {t.lower() for t, _ in found}
    env_agent = (os.getenv("LOAM_AGENT") or "").strip()
    if (len(env_agent) >= 3 and env_agent.lower() not in fb.STARTER_AGENTS
            and env_agent.lower() not in fb.NEVER_PRIVATE
            and env_agent.lower() not in seen):
        found.append((env_agent, "an agent's name"))
        found.sort(key=lambda item: -len(item[0]))
    return found


def scan_code_line(text: str, *, is_markdown: bool = False,
                   names: list[tuple[str, str]] | None = None,
                   paths: list[tuple[str, str]] | None = None,
                   domain: str | None | bool = False) -> dict[str, int]:
    """Run ``loam_feedback``'s privacy rules over one added source line.

    Returns ``{what: count}`` (empty dict when clean). Avoids only three pure
    code-syntax false positives that ``loam_feedback.scrub`` hits on source
    code: bare unquoted identifier expressions after ``token =`` (e.g.
    ``token = user_token()``), numeric nested brackets (``[[1, 2]]``) outside
    Markdown, and query strings on URLs inside code (any secret, private name,
    email or install domain inside the URL still hits).
    """
    removed: dict[str, int] = {}

    def count(what: str, n: int = 1) -> None:
        if n:
            removed[what] = removed.get(what, 0) + n

    eff_names = _effective_names(names)
    eff_paths = fb._paths() if paths is None else paths
    eff_domain = fb._domain() if domain is False else domain

    def keep_hash(m: re.Match) -> str:
        found = m.group(0)
        if not fb.looks_secret(found):
            return found
        count("a key or a token")
        return "<secret>"

    work = fb.SECRET.sub(keep_hash, text)

    def check_keyed(m: re.Match) -> str:
        full = m.group(0)
        sep = m.group(2)
        quote = m.group(3)
        rhs = full[len(m.group(1)) + len(sep):]
        if quote:
            inner = rhs[1:-1] if len(rhs) >= 2 and rhs.startswith(quote) and rhs.endswith(quote) else rhs
            if inner in ("<secret>", "<token>", "<key>", ""):
                return full
            count("a key or a token")
            return f"{m.group(1)}{sep}<secret>"
        if "=" in sep and _CODE_EXPR_RE.match(rhs):
            return full
        if rhs in ("<secret>", "<token>", "<key>"):
            return full
        # In bare header/space form (`Bearer <var>`), allow plain placeholders like `<token>` or `{tok}`
        if rhs.startswith(("<", "{", "$")) and rhs.endswith((">", "}")):
            return full
        if m.group(1).lower() in ("token", "secret", "password", "passwd", "api_key", "api-key", "apikey"):
            if _CODE_EXPR_RE.match(rhs) and not re.search(r"[0-9]", rhs):
                return full
        count("a key or a token")
        return f"{m.group(1)}{sep}<secret>"

    work = fb.KEYED.sub(check_keyed, work)
    for path, label in eff_paths:
        work, n = re.subn(re.escape(path) + r"(?=/|\b|$)", label, work)
        count("a path on this server", n)
    work, n = fb.HOME_PATH.subn(r"\1<user>", work)
    count("a path on this server", n)
    work, n = fb.VAULT_PATH.subn(fb._vault_path, work)
    count("the name of a note", n)
    work, n = fb.EMAIL.subn("<email>", work)
    count("an e-mail address", n)
    if eff_domain:
        work, n = re.subn(r"(?i)(?:[a-z0-9-]+\.)*" + re.escape(eff_domain), "<domain>", work)
        count("this install's web address", n)

    def check_ip(m: re.Match) -> str:
        try:
            addr = ipaddress.ip_address(m.group(0))
        except ValueError:
            return m.group(0)
        if addr.is_loopback or addr.is_unspecified:
            return m.group(0)
        count("an IP address")
        return "<ip>"

    work = fb.IPV4.sub(check_ip, work)
    work = fb.IPV6.sub(check_ip, work)
    for term, what in eff_names:
        work, n = re.subn(
            r"(?i)(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])",
            "<agent>" if what == "an agent's name" else "<name>",
            work,
        )
        count(what, n)

    def check_wikilink(m: re.Match) -> str:
        inner = m.group(0)[2:-2]
        if not is_markdown and _NUMERIC_BRACKET_RE.match(inner):
            return m.group(0)
        count("the name of a note")
        return "[[<note>]]"

    fb.WIKILINK.sub(check_wikilink, work)
    return removed


def scan_commits(repo: Path, base_sha: str, head_sha: str, *,
                 names=None, paths=None, domain=False) -> list[dict]:
    """Scan every commit in ``base_sha..head_sha`` (messages, paths and added
    lines). Returns a list of ``{"commit", "where", "what", "location"}``
    findings without raw secret values; empty when clean."""
    eff_names = _effective_names(names)
    shas = [s for s in _git(repo, "rev-list", "--reverse", f"{base_sha}..{head_sha}").stdout.splitlines() if s.strip()]
    findings: list[dict] = []

    def add_finding(sha: str, where: str, location: str, counts: dict[str, int]) -> None:
        if not counts:
            return
        what = ", ".join(sorted(counts))
        findings.append({
            "commit": sha[:10],
            "where": where,
            "location": location,
            "what": what,
        })

    for sha in shas:
        # 1. Commit message (line by line so exact line number is reported).
        msg = _git(repo, "show", "-s", "--format=%B", sha).stdout
        for lineno, line in enumerate(msg.splitlines(), start=1):
            _, rem = fb.scrub(line, names=eff_names, paths=paths, domain=domain)
            if rem:
                add_finding(sha, "message", f"commit {sha[:10]} message line {lineno}", rem)

        # 2. Changed file paths (and install-private harness files).
        parent_check = _git(repo, "rev-parse", "--verify", "--quiet", f"{sha}^", check=False)
        diff_args = (["diff", "--name-only", "-z", f"{sha}^", sha]
                     if parent_check.returncode == 0
                     else ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "-z", sha])
        raw_paths = _git(repo, *diff_args).stdout
        for rel in (p for p in raw_paths.split("\0") if p):
            if rel in FORBIDDEN_PATHS or rel.startswith(FORBIDDEN_PREFIXES):
                findings.append({
                    "commit": sha[:10],
                    "where": "path",
                    "location": f"commit {sha[:10]} path {rel}",
                    "what": "an install-private file",
                })
                continue
            scrubbed_path, rem = fb.scrub(rel, names=eff_names, paths=paths, domain=domain)
            if rem:
                add_finding(sha, "path", f"commit {sha[:10]} path {scrubbed_path}", rem)

        # 3. Added lines (unified=0, skipping binary patches).
        patch_args = (["diff", "--unified=0", "--no-color", "--no-ext-diff", f"{sha}^", sha]
                      if parent_check.returncode == 0
                      else ["diff-tree", "-p", "--unified=0", "--no-color", "--root", sha])
        patch_text = _git(repo, *patch_args).stdout
        cur_file = ""
        cur_line = 0
        for raw_line in patch_text.splitlines():
            if raw_line.startswith("+++ "):
                target = raw_line[4:]
                cur_file = target[2:] if target.startswith("b/") else ("" if target == "/dev/null" else target)
                continue
            if raw_line.startswith("@@ "):
                m = HUNK_RE.match(raw_line)
                cur_line = int(m.group(1)) if m else 0
                continue
            if raw_line.startswith("+") and not raw_line.startswith("+++"):
                if cur_file:
                    is_md = cur_file.lower().endswith(".md")
                    rem = scan_code_line(
                        raw_line[1:], is_markdown=is_md,
                        names=eff_names, paths=paths, domain=domain,
                    )
                    if rem:
                        safe_file, _ = fb.scrub(cur_file, names=eff_names, paths=paths, domain=domain)
                        add_finding(sha, "line", f"{safe_file}:{cur_line}", rem)
                cur_line += 1
    return findings


def _format_findings(findings: list[dict]) -> str:
    shown = findings[:12]
    lines = [
        "Personal or private details were found inside the commits, so "
        "preparation stopped without rewriting code:"
    ]
    for item in shown:
        lines.append(f"  - {item['location']}: {item['what']}")
    if len(findings) > len(shown):
        lines.append(f"  - … and {len(findings) - len(shown)} more")
    lines.append("Remove them from the commit(s) and prepare the pull request again.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Base & commit selection
# ---------------------------------------------------------------------------

def _ancestor_release_tags(repo: Path, tip: str) -> list[tuple[tuple[int, int, int], str]]:
    import loam_update  # noqa: PLC0415
    done = _git(repo, "tag", "--merged", tip, check=False)
    if done.returncode != 0:
        return []
    found = []
    for tag in done.stdout.splitlines():
        tag = tag.strip()
        vk = loam_update.version_key(tag)
        if vk:
            found.append((vk, tag))
    found.sort(key=lambda item: item[0], reverse=True)
    return found


def _parse_commit_specs(repo: Path, specs: list[str] | None, base_sha: str | None) -> list[str]:
    if not specs:
        if not base_sha:
            raise ContributionError(
                "could not find a release tag to measure local commits from; pass --commits RANGE or --base REF",
                code="no_base",
            )
        out = _git(repo, "rev-list", "--reverse", "--no-merges", f"{base_sha}..HEAD").stdout
        commits = [s.strip() for s in out.splitlines() if s.strip()]
        if not commits:
            raise ContributionError(
                "there are no local commits to offer since the base release",
                code="empty",
            )
        return commits

    commits: list[str] = []
    seen: set[str] = set()
    for raw in specs:
        for piece in (p.strip() for p in str(raw).split(",") if p.strip()):
            if piece.startswith("-"):
                raise ContributionError(f"invalid commit specification {piece!r}", code="bad_spec")
            if ".." in piece:
                out = _git(repo, "rev-list", "--reverse", "--no-merges", piece).stdout
                batch = [s.strip() for s in out.splitlines() if s.strip()]
                if not batch:
                    raise ContributionError(f"commit range {piece!r} selected no commits", code="empty")
            else:
                sha = _git(repo, "rev-parse", "--verify", f"{piece}^{{commit}}").stdout.strip()
                parents = _git(repo, "rev-list", "--parents", "-n", "1", sha).stdout.split()
                if len(parents) > 2:
                    raise ContributionError(
                        f"commit {sha[:10]} is a merge commit; name the non-merge commit(s) instead",
                        code="bad_spec",
                    )
                batch = [sha]
            for sha in batch:
                if sha not in seen:
                    seen.add(sha)
                    commits.append(sha)
    if not commits:
        raise ContributionError("no commits selected for this pull request", code="empty")
    return commits


def upstream_target_ref(repository: str, base_branch: str) -> str:
    return f"refs/loam/upstream/{repository}/{base_branch}"


def cached_upstream_sha(bare: Path, repository: str, base_branch: str) -> str | None:
    if not repository or not base_branch:
        return None
    ref = upstream_target_ref(repository, base_branch)
    res = _git(bare, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    return res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else None


def fetch_upstream_target(bare: Path, repository: str, base_branch: str) -> str:
    """Fetch ``refs/heads/<base_branch>`` directly from ``repository`` (never
    the install's ``origin``) into ``prs.git`` and return its commit SHA."""
    url = remote_url_for(repository)
    ref = upstream_target_ref(repository, base_branch)
    res = _git(
        bare, "fetch", "--quiet", "--no-tags", "--force",
        url, f"+refs/heads/{base_branch}:{ref}",
        check=False, env=_git_env_for_remote(url, ""), timeout=180,
    )
    if res.returncode != 0 and url.startswith("https://github.com/"):
        tok = ""
        try:
            tok = gh.user_token(org=None)
        except (gh.IntegrationError, OSError, ValueError):
            tok = ""
        if tok:
            res2 = _git(
                bare, "fetch", "--quiet", "--no-tags", "--force",
                url, f"+refs/heads/{base_branch}:{ref}",
                check=False, env=_git_env_for_remote(url, tok), timeout=180,
            )
            if res2.returncode == 0:
                res = res2
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip()[:300]
        raise ContributionError(
            f"could not fetch {repository}:{base_branch} to verify upstream ancestry: {err}",
            code="upstream_unreachable",
        )
    return _git(bare, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip()


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    if not ancestor or not descendant:
        return False
    return _git(
        repo, "merge-base", "--is-ancestor", ancestor, descendant, check=False
    ).returncode == 0


def github_compare(bare: Path, upstream_sha: str, tip_sha: str) -> tuple[list[str], list[str]]:
    """Return ``(commit_shas, changed_files)`` exactly as GitHub computes a PR
    comparing ``upstream_sha`` (base) against ``tip_sha`` (head)."""
    shas = [
        ln.strip()
        for ln in _git(bare, "rev-list", "--reverse", f"{upstream_sha}..{tip_sha}").stdout.splitlines()
        if ln.strip()
    ]
    mb = _git(bare, "merge-base", upstream_sha, tip_sha, check=False).stdout.strip()
    if mb:
        files = [
            ln for ln in _git(bare, "diff", "--name-only", mb, tip_sha).stdout.splitlines()
            if ln.strip()
        ]
    else:
        files = [
            ln for ln in _git(bare, "ls-tree", "-r", "--name-only", tip_sha).stdout.splitlines()
            if ln.strip()
        ]
    return shas, files


def verify_upstream_ancestry(
    bare: Path,
    upstream_sha: str,
    base_sha: str,
    tip_sha: str,
    expected_commit_shas: list[str],
    expected_files: list[str],
    *,
    repository: str,
    base_branch: str = "main",
    updates_pr: int | None = None,
    prior_base_sha: str | None = None,
) -> tuple[list[str], list[str]]:
    """Verify that ``tip_sha`` carries zero foreign local ancestry against
    ``upstream_sha`` and that the exact commits (and, for new PRs, files)
    GitHub will show match the selected commits. Returns ``(gh_shas, gh_files)``
    or raises ``ContributionError(..., code='foreign_ancestry')``."""
    gh_shas, gh_files = github_compare(bare, upstream_sha, tip_sha)
    if updates_pr is None:
        base_ok = _is_ancestor(bare, base_sha, upstream_sha)
        commits_ok = gh_shas == expected_commit_shas
        files_ok = sorted(gh_files) == sorted(expected_files)
        if not base_ok:
            raise ContributionError(
                f"The base ({base_sha[:10]}) is not on {repository}:{base_branch}, so GitHub would see "
                f"{len(gh_shas)} commit(s) and {len(gh_files)} file(s) instead of the "
                f"{len(expected_commit_shas)} selected commit(s) ({len(expected_files)} file(s)). "
                "Nothing was pushed. Prepare a fresh preview and show a fresh card.",
                code="foreign_ancestry",
                github_commits=len(gh_shas),
                github_files=len(gh_files),
                expected_commits=len(expected_commit_shas),
                expected_files=len(expected_files),
            )
        if not commits_ok or not files_ok:
            raise ContributionError(
                f"GitHub would see {len(gh_shas)} commit(s) and {len(gh_files)} file(s) against "
                f"{repository}:{base_branch}, which does not match the {len(expected_commit_shas)} "
                f"selected commit(s) and {len(expected_files)} file(s). Nothing was pushed. "
                "Prepare a fresh preview and show a fresh card.",
                code="foreign_ancestry",
                github_commits=len(gh_shas),
                github_files=len(gh_files),
                expected_commits=len(expected_commit_shas),
                expected_files=len(expected_files),
            )
        return gh_shas, gh_files

    # Updating an existing tracked PR #N: verify the PR's root base is on upstream
    # and only the existing PR commits plus the selected follow-up commits appear.
    if prior_base_sha and not _is_ancestor(bare, prior_base_sha, upstream_sha):
        raise ContributionError(
            f"Pull request #{updates_pr} was built on base {prior_base_sha[:10]}, which is not on "
            f"{repository}:{base_branch}, so GitHub would see {len(gh_shas)} commit(s) and "
            f"{len(gh_files)} file(s). Nothing was pushed. Close #{updates_pr} and prepare a fresh pull request.",
            code="foreign_ancestry",
            github_commits=len(gh_shas),
            github_files=len(gh_files),
        )
    prior_gh_shas, _ = github_compare(bare, upstream_sha, base_sha)
    if prior_base_sha:
        expected_prior = [
            ln.strip()
            for ln in _git(bare, "rev-list", "--reverse", f"{prior_base_sha}..{base_sha}").stdout.splitlines()
            if ln.strip()
        ]
        if prior_gh_shas != expected_prior:
            raise ContributionError(
                f"Pull request #{updates_pr} carries commits outside {repository}:{base_branch} "
                f"({len(gh_shas)} total commit(s), {len(gh_files)} file(s)). Nothing was pushed. "
                f"Close #{updates_pr} and prepare a fresh pull request.",
                code="foreign_ancestry",
                github_commits=len(gh_shas),
                github_files=len(gh_files),
            )
    if gh_shas != prior_gh_shas + expected_commit_shas:
        raise ContributionError(
            f"Updating #{updates_pr} would send unexpected ancestry against {repository}:{base_branch} "
            f"({len(gh_shas)} commit(s), {len(gh_files)} file(s)). Nothing was pushed. "
            "Prepare a fresh preview and show a fresh card.",
            code="foreign_ancestry",
            github_commits=len(gh_shas),
            github_files=len(gh_files),
        )
    return gh_shas, gh_files


def _release_tag_at(repo: Path, target_sha: str, anchor: str) -> str | None:
    for _vk, tag in _ancestor_release_tags(repo, anchor):
        tsha = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}", check=False).stdout.strip()
        if tsha == target_sha:
            return tag
    return None


def resolve_base(repo: Path, *, explicit_base: str | None = None,
                 first_commit: str | None = None,
                 anchor_rev: str | None = None,
                 bare: Path | None = None,
                 upstream_sha: str | None = None,
                 repository: str = "loamhq/loam",
                 base_branch: str = "main",
                 tmp_refs: list[str] | None = None,
                 tok: str = "") -> tuple[str, str]:
    """Choose ``(base_sha, base_label)`` guaranteed to be an ancestor of the
    real upstream target branch ``upstream_sha`` (fetched from ``repository``).

    Never treats the local checkout's ``origin/main`` or ``first_commit^`` as
    upstream: on installs whose ``origin`` is the owner's own fork or repo,
    ``origin/main`` holds private local commits.
    """
    if bare is None or not upstream_sha:
        bare = prs_repo() if bare is None else bare
        upstream_sha = fetch_upstream_target(bare, repository, base_branch)

    def push_to_bare(rev: str, tag: str) -> str:
        tname = f"{tag}-{tok or secrets.token_hex(4)}"
        if tmp_refs is not None:
            tmp_refs.append(f"refs/loam/tmp/{tname}")
        return _ensure_object_in_bare(repo, bare, rev, tname)

    if explicit_base:
        if explicit_base.startswith("-"):
            raise ContributionError(f"invalid base ref {explicit_base!r}", code="bad_spec")
        sha = push_to_bare(explicit_base, "expbase")
        if not _is_ancestor(bare, sha, upstream_sha):
            raise ContributionError(
                f"base {explicit_base!r} ({sha[:10]}) is not on {repository}:{base_branch}; "
                f"a pull request base must be on upstream {base_branch}. "
                "Omit --base to use the upstream base automatically, or pass an upstream release tag or commit.",
                code="local_base",
            )
        return sha, explicit_base

    anchor_sha = None
    if first_commit:
        p = _git(repo, "rev-parse", "--verify", "--quiet", f"{first_commit}^", check=False)
        if p.returncode == 0 and p.stdout.strip():
            anchor_sha = p.stdout.strip()
    else:
        rev = anchor_rev or "HEAD"
        p = _git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", check=False)
        if p.returncode == 0 and p.stdout.strip():
            anchor_sha = p.stdout.strip()

    if anchor_sha:
        push_to_bare(anchor_sha, "anchor")
        mb = _git(bare, "merge-base", anchor_sha, upstream_sha, check=False).stdout.strip()
        if mb and _is_ancestor(bare, mb, upstream_sha):
            tag_name = _release_tag_at(repo, mb, anchor_sha)
            if tag_name:
                return mb, f"release {tag_name.lstrip('v')}"
            if mb == upstream_sha:
                return mb, f"upstream {base_branch}"
            return mb, f"{base_branch} ({mb[:10]})"

    if first_commit:
        # Checkout has no shared ancestor with upstream (e.g. unrelated local history
        # or root commit): rebuild the selected commit(s) directly onto upstream tip.
        return upstream_sha, f"upstream {base_branch}"

    raise ContributionError(
        f"could not find a common ancestor with {repository}:{base_branch}; pass --commits SPEC to choose specific commits",
        code="no_base",
    )


def _source_author(repo: Path, sha: str) -> tuple[str, str, str]:
    out = _git(repo, "show", "-s", "--format=%an%x1f%ae%x1f%aI", sha).stdout.strip()
    parts = out.split("\x1f", 2)
    name = (parts[0] if len(parts) > 0 and parts[0] else lc.AUTOCOMMIT_NAME)
    email = (parts[1] if len(parts) > 1 and parts[1] else lc.AUTOCOMMIT_EMAIL)
    date = (parts[2] if len(parts) > 2 else "")
    return name, email, date


def patch_id_of_diff(diff_text: str, cwd: Path | None = None) -> str:
    """Stable ``git patch-id --stable`` digest for a unified diff, or ``""``."""
    if not (diff_text or "").strip():
        return ""
    res = subprocess.run(
        ["git", "patch-id", "--stable"],
        input=diff_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(cwd) if cwd else None,
        timeout=30,
    )
    if res.returncode != 0:
        return ""
    first = (res.stdout.strip().splitlines() or [""])[0]
    return first.split()[0] if first else ""


def _diff_stats(repo: Path, a: str, b: str) -> tuple[list[str], int, int]:
    files = [ln for ln in _git(repo, "diff", "--name-only", a, b).stdout.splitlines() if ln.strip()]
    ins = dels = 0
    for ln in _git(repo, "diff", "--numstat", a, b).stdout.splitlines():
        parts = ln.split("\t", 2)
        if len(parts) >= 2:
            if parts[0].isdigit():
                ins += int(parts[0])
            if parts[1].isdigit():
                dels += int(parts[1])
    return files, ins, dels


def _clean_branch_name(raw: str | None, title: str, base_branch: str,
                       *, names=None, paths=None, domain=False) -> str:
    if raw:
        candidate = raw.strip().removeprefix("refs/heads/")
        scrubbed, rem = fb.scrub(candidate, names=_effective_names(names), paths=paths, domain=domain)
        if rem or scrubbed != candidate:
            raise ContributionError(
                f"branch name contains personal details ({', '.join(sorted(rem))}); choose a neutral --branch name",
                code="privacy",
            )
    else:
        clean_title, _ = fb.scrub(title, names=_effective_names(names), paths=paths, domain=domain)
        candidate = gh._slug(clean_title)
    if not candidate or candidate.lower() == base_branch.lower():
        candidate = f"{candidate or 'change'}-pr"
    if subprocess.run(["git", "check-ref-format", "--branch", candidate],
                      capture_output=True, check=False).returncode != 0:
        raise ContributionError(f"{candidate!r} is not a valid git branch name", code="bad_branch")
    return candidate


# ---------------------------------------------------------------------------
# PR body (follows .github/pull_request_template.md)
# ---------------------------------------------------------------------------

def _format_issue_ref(issue: str | int | None) -> str:
    if issue is None:
        return ""
    raw = str(issue).strip()
    if not raw:
        return ""
    if raw.isdigit():
        return f"#{raw}"
    return raw


def build_pr_body(body: str, *, issue: str | int | None = None,
                  tests: str | None = None,
                  screens: str | None = None, contracts: str | None = None,
                  agreement_url: str | None = None,
                  install_line: str | None = None) -> str:
    text = (body or "").strip()
    footer = (
        f"---\n{install_line or fb.install_line()}. "
        "Prepared by the owner's Loam install and sent by its owner, "
        "with personal details taken out."
    )
    if "**What was wrong, and what this changes" in text:
        if "Prepared by the owner's Loam" not in text:
            return f"{text}\n\n{footer}"
        return text

    checked = (tests or "").strip() or "Not recorded."
    screen_note = (screens or "").strip() or "None (no screen changed)."
    issue_ref = _format_issue_ref(issue)
    cla_url = (agreement_url or "").strip() or pr_terms.agreement_url("loamhq/loam", "main")
    parts = [f"**What was wrong, and what this changes:**\n{text}"]
    if issue_ref:
        parts.append(f"**The issue it answers:** {issue_ref}")
    parts.extend([
        f"**How you checked it:**\n{checked}",
        f"**Screens:**\n{screen_note}",
    ])
    if contracts and contracts.strip():
        parts.append(f"**Changed contracts:**\n{contracts.strip()}")
    parts.append("\n".join([
        f"- [x] Every commit carries the sign-off and contributor agreement ([CLA.md]({cla_url}); `Signed-off-by:` and `Contributor-agreement: {CLA_ID}`, added when sent by the owner).",
        "- [x] Nothing personal in it. Fixtures are synthetic.",
        "- [x] Any changed contract (plugin seam, `loam.d.ts`, `/v1` route, file format, update path) is named above.",
    ]))
    parts.append(footer)
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# GitHub connection lookup (never writes a second identity resolver)
# ---------------------------------------------------------------------------

def github_status(repository: str, *, probe_fork: bool = True) -> dict:
    """Inspect the owner's connected GitHub account via
    ``loam_git_identity.connected_github`` without raising when disconnected."""
    try:
        data = gh.load()
    except gh.IntegrationError:
        return {"connected": False, "reason": "unreadable", "identity": None,
                "account": None, "signoff": None, "agreement": None,
                "fork_repo": None, "will_create_fork": True}
    user_slot = data.get("user") if isinstance(data, dict) else None
    if not data.get("app") or not isinstance(user_slot, dict) or not user_slot.get("token"):
        return {"connected": False, "reason": "disconnected", "identity": None,
                "account": None, "signoff": None, "agreement": None,
                "fork_repo": None, "will_create_fork": True}
    api_host = urllib.parse.urlsplit(gh.API).hostname or ""
    if loam_offline.offline() and not loam_offline._local(api_host):
        cached = user_slot.get("profile") if isinstance(user_slot.get("profile"), dict) else None
        if cached and isinstance(cached.get("id"), int) and cached.get("login"):
            try:
                ident = git_id.from_github(cached)
            except git_id.IdentityError:
                ident = None
            if ident:
                up_owner, _, up_name = repository.partition("/")
                same = ident["login"].lower() == up_owner.lower()
                return {
                    "connected": True,
                    "identity": ident,
                    "account": ident["login"],
                    "signoff": format_signoff(ident),
                    "agreement": format_agreement(ident),
                    "fork_repo": repository if same else f"{ident['login']}/{up_name}",
                    "will_create_fork": not same,
                    "fork_checked": False,
                }
        return {"connected": False, "reason": "offline", "identity": None,
                "account": None, "signoff": None, "agreement": None,
                "fork_repo": None, "will_create_fork": True}
    try:
        ident = git_id.connected_github(org=None)
    except git_id.IdentityError as exc:
        return {"connected": False, "reason": str(exc), "identity": None,
                "account": None, "signoff": None, "agreement": None,
                "fork_repo": None, "will_create_fork": True}

    up_owner, _, up_name = repository.partition("/")
    if ident["login"].lower() == up_owner.lower():
        return {
            "connected": True,
            "identity": ident,
            "account": ident["login"],
            "signoff": format_signoff(ident),
            "agreement": format_agreement(ident),
            "fork_repo": repository,
            "will_create_fork": False,
            "fork_checked": True,
        }

    fork_repo = f"{ident['login']}/{up_name}"
    will_create = True
    fork_checked = False
    if probe_fork:
        try:
            tok = gh.user_token(org=None)
            found = _find_existing_fork(repository, ident["login"], tok)
            if found:
                fork_repo = found["full_name"]
                will_create = False
            fork_checked = True
        except (gh.IntegrationError, OSError, ValueError):
            pass
    return {
        "connected": True,
        "identity": ident,
        "account": ident["login"],
        "signoff": format_signoff(ident),
        "agreement": format_agreement(ident),
        "fork_repo": fork_repo,
        "will_create_fork": will_create,
        "fork_checked": fork_checked,
    }


def _find_existing_fork(repository: str, login: str, token: str) -> dict | None:
    """Locate an existing fork of ``repository`` owned by ``login``, or None."""
    _, _, up_name = repository.partition("/")
    status, data = gh.api("GET", f"/repos/{login}/{up_name}", token, ok=(200, 404))
    if status == 200 and isinstance(data, dict) and data.get("fork"):
        parent = (data.get("parent") or {}).get("full_name") or ""
        if parent.lower() == repository.lower():
            return data
    # Fallback: renamed fork (e.g. `<login>/loam-1` when `<login>/loam` was taken).
    st2, repos = gh.api("GET", "/user/repos?affiliation=owner&per_page=100", token,
                        ok=(200, 403, 404))
    if st2 == 200 and isinstance(repos, list):
        candidates = [
            r for r in repos
            if isinstance(r, dict) and r.get("fork")
            and ((r.get("owner") or {}).get("login") or "").lower() == login.lower()
            and (r.get("name") or "").lower().startswith(up_name.lower())
        ]
        for cand in candidates[:5]:
            fn = cand.get("full_name")
            if not fn or fn.lower() == f"{login}/{up_name}".lower():
                continue
            st3, detail = gh.api("GET", f"/repos/{fn}", token, ok=(200, 404))
            if st3 == 200 and isinstance(detail, dict):
                parent = (detail.get("parent") or {}).get("full_name") or ""
                if parent.lower() == repository.lower():
                    return detail
    return None


def upstream_pr_app_client_id(repository: str | None = None) -> str | None:
    """Public client ID of the GitHub App used for one-time Device Flow user
    authorization to open pull requests on ``repository`` (never a secret).

    Reads ``feedback.pr_app_client_id`` from ``loam.toml``; an explicit empty
    string ``""`` disables Device Flow. When absent, falls back to
    ``DEFAULT_PR_APP_CLIENT_ID`` only for the stock ``loamhq/loam`` repo.
    """
    value = lc.get("feedback.pr_app_client_id")
    if value is None:
        try:
            target = repository or fb.repo()
        except ValueError:
            target = fb.DEFAULT_REPO
        value = DEFAULT_PR_APP_CLIENT_ID if target.lower() == fb.DEFAULT_REPO.lower() else ""
    if value is False or value == "":
        return None
    clean = str(value).strip()
    if not clean:
        return None
    if not _CLIENT_ID_RE.fullmatch(clean):
        raise ValueError("feedback.pr_app_client_id is not a valid GitHub App client ID")
    return clean


def _has_local_org_app_token(repository: str, login: str | None) -> bool:
    try:
        data = gh.load()
        slot, _inst = gh.route(data, repository)
    except (gh.IntegrationError, OSError, ValueError):
        return False
    user_slot = slot.get("user") if isinstance(slot, dict) else None
    if not isinstance(user_slot, dict) or not user_slot.get("token"):
        return False
    if login and (user_slot.get("login") or "").lower() != login.lower():
        return False
    return True


def upstream_grant_state(repository: str, login: str | None = None) -> dict:
    """Local-only (no network) view of how this install can open PRs on ``repository``."""
    try:
        cid = upstream_pr_app_client_id(repository)
    except ValueError:
        cid = None
    has_org = _has_local_org_app_token(repository, login)
    gstat = gh.user_grant_status(cid, expected_login=login) if cid else {
        "configured": False, "authorized": False, "expired": False, "login": None,
    }
    has_grant = bool(gstat.get("authorized"))
    return {
        "client_id": cid,
        "configured": bool(cid),
        "has_org_app": has_org,
        "has_user_grant": has_grant,
        "grant_expired": bool(gstat.get("expired")),
        "ready": has_org or has_grant,
    }


def _resolve_upstream_token(repository: str, login: str, *,
                            force_refresh: bool = False) -> tuple[str | None, str, str | None]:
    """Return ``(token, source, failure_reason)`` for user-attributed writes on
    ``repository`` as ``login``.

    ``source`` is one of:
      - ``"org_app"`` — recorded GitHub App installation covering ``repository``
      - ``"user_grant"`` — stored Device Flow user-to-server token (no client secret)
      - ``"none"`` — ``feedback.pr_app_client_id`` is configured, grant needed (``failure_reason`` explains why)
      - ``"network_error"`` — transient error refreshing a stored Device Flow grant (grant kept)
      - ``"unconfigured"`` — no covering installation and no ``feedback.pr_app_client_id``
    """
    try:
        data = gh.load()
        slot, _inst = gh.route(data, repository)
        org = slot.get("org")
        user_slot = slot.get("user") if isinstance(slot, dict) else None
        if (isinstance(user_slot, dict) and user_slot.get("token")
                and (user_slot.get("login") or "").lower() == login.lower()):
            return gh.user_token(force_refresh=force_refresh, org=org), "org_app", None
    except (gh.IntegrationError, OSError, ValueError):
        pass

    try:
        cid = upstream_pr_app_client_id(repository)
    except ValueError:
        cid = None
    if not cid:
        return None, "unconfigured", None

    try:
        tok = gh.user_grant_token(cid, expected_login=login, force_refresh=force_refresh)
        return tok, "user_grant", None
    except gh.GrantError as exc:
        if exc.reason == "network":
            return None, "network_error", "network"
        return None, "none", exc.reason


def _token_for_upstream(repository: str, login: str) -> str | None:
    """User token for ``repository`` whose user matches ``login``, from either
    a recorded covering installation or a stored Device Flow user grant."""
    tok, _source, _reason = _resolve_upstream_token(repository, login)
    return tok


def _is_maintainer_modify_422(payload) -> bool:
    if not isinstance(payload, dict):
        return False
    parts = [str(payload.get("message") or "")]
    for err in payload.get("errors") or []:
        if isinstance(err, dict):
            parts.append(str(err.get("field") or ""))
            parts.append(str(err.get("message") or ""))
        else:
            parts.append(str(err))
    blob = " ".join(parts).lower()
    return "fork_collab" in blob or "maintainer_can_modify" in blob


def _probe_token_revoked(token: str) -> bool:
    """Distinguish a revoked user token (HTTP 401 on ``GET /user``) from a
    valid token refused on a specific endpoint (HTTP 403)."""
    try:
        st, _ = gh.api("GET", "/user", token, ok=(200, 401, 403))
        return st == 401
    except (gh.IntegrationError, OSError, ValueError):
        return False


def _start_grant_safe(client_id: str | None, login: str, repository: str,
                      ident: str, *, purpose: str, reason: str) -> tuple[dict | None, str | None]:
    if not client_id:
        return None, "unconfigured"
    try:
        flow = gh.start_device_flow(
            client_id,
            expected_login=login,
            repo=repository,
            purpose=purpose,
            report_id=ident,
            reason=reason or "missing",
        )
        return flow, None
    except gh.GrantError as exc:
        return None, exc.reason
    except (gh.IntegrationError, loam_offline.Offline, OSError, ValueError):
        return None, "network"


def _actor_login(payload, fallback: str) -> str:
    user = payload.get("user") if isinstance(payload, dict) else None
    if isinstance(user, dict) and user.get("login"):
        return str(user["login"])
    return fallback


def _try_open_pr(repository: str, preview: dict, fork_repo: str, head_branch: str,
                 base_branch: str, login: str, user_tok: str) -> dict:
    """Attempt ``POST /repos/<repository>/pulls`` using an owner user token.

    Never uses an installation/bot token. Refreshes once on HTTP 401, probes
    ``GET /user`` on HTTP 403 for Device Flow grants to tell revocation apart
    from a genuine permission refusal (avoiding re-auth loops), and retries
    once with ``maintainer_can_modify: False`` on a ``fork_collab`` 422.
    """
    fk_owner, _, fk_name = fork_repo.partition("/")
    _, _, up_name = repository.partition("/")
    head_param = f"{fk_owner}:{head_branch}" if fork_repo.lower() != repository.lower() else head_branch
    pr_payload = {
        "title": preview["title"],
        "head": head_param,
        "base": base_branch,
        "body": preview["body"],
        "maintainer_can_modify": True,
    }
    if fork_repo.lower() != repository.lower() and fk_name.lower() != up_name.lower():
        pr_payload["head_repo"] = fork_repo

    try:
        cid = upstream_pr_app_client_id(repository)
    except ValueError:
        cid = None

    token, source, fail_reason = _resolve_upstream_token(repository, login)
    if source == "none":
        return {"outcome": "needs_grant", "reason": fail_reason or "missing", "status": 0, "source": source}
    if source == "network_error":
        return {"outcome": "forbidden", "status": 0, "source": source}
    if source == "unconfigured":
        token = user_tok
        source = "personal_app"

    def _post(tok: str, body: dict) -> tuple[int, dict]:
        return gh.api("POST", f"/repos/{repository}/pulls", tok, body=body,
                      ok=(201, 401, 403, 404, 422))

    status, pr_data = _post(token, pr_payload)
    if status == 401 and source in ("user_grant", "org_app"):
        refreshed, ref_src, ref_reason = _resolve_upstream_token(repository, login, force_refresh=True)
        if refreshed and ref_src == source:
            token = refreshed
            status, pr_data = _post(token, pr_payload)
        elif source == "user_grant":
            if ref_src == "network_error":
                return {"outcome": "forbidden", "status": 401, "source": "network_error"}
            if cid:
                gh.clear_user_grant(cid, login=login)
            return {"outcome": "needs_grant", "reason": ref_reason or "revoked", "status": 401, "source": source}

    if status == 401 and source == "user_grant":
        if cid:
            gh.clear_user_grant(cid, login=login)
        return {"outcome": "needs_grant", "reason": "revoked", "status": 401, "source": source}

    if status == 422 and pr_payload.get("maintainer_can_modify") and _is_maintainer_modify_422(pr_data):
        retry_body = {**pr_payload, "maintainer_can_modify": False}
        status, pr_data = _post(token, retry_body)

    if status == 201 and isinstance(pr_data, dict) and pr_data.get("number"):
        num = int(pr_data["number"])
        return {
            "outcome": "opened",
            "number": num,
            "url": pr_data.get("html_url") or pr_url(repository, num),
            "author": _actor_login(pr_data, login),
            "source": source,
            "status": 201,
        }

    if status == 422:
        query = urllib.parse.urlencode({"head": f"{fk_owner}:{head_branch}", "state": "open"})
        st_l, open_prs = gh.api("GET", f"/repos/{repository}/pulls?{query}", token, ok=(200, 401, 403, 404))
        if st_l == 200 and isinstance(open_prs, list) and open_prs:
            num = int(open_prs[0]["number"])
            return {
                "outcome": "opened",
                "number": num,
                "url": open_prs[0].get("html_url") or pr_url(repository, num),
                "author": _actor_login(open_prs[0], login),
                "source": source,
                "status": 200,
            }
        raise ContributionError(
            f"Branch pushed to {fork_repo}:{head_branch}, but GitHub refused the pull request "
            f"(HTTP 422: {pr_data.get('message', '')}).",
            code="github_error",
        )

    if status == 403 and source == "user_grant" and _probe_token_revoked(token):
        if cid:
            gh.clear_user_grant(cid, login=login)
        return {"outcome": "needs_grant", "reason": "revoked", "status": 401, "source": source}

    return {"outcome": "forbidden", "status": status, "source": source}


def _try_post_reply(repository: str, number: int, reply_text: str,
                    login: str, user_tok: str) -> dict:
    """Post a review reply comment on ``repository#number`` using an owner user token."""
    try:
        cid = upstream_pr_app_client_id(repository)
    except ValueError:
        cid = None

    token, source, fail_reason = _resolve_upstream_token(repository, login)
    if source == "none":
        return {
            "state": "manual",
            "status": 0,
            "text": reply_text,
            "url": pr_url(repository, number),
            "needs_grant": True,
            "grant_reason": fail_reason or "missing",
            "detail": (
                f"Your commits are pushed to #{number}. Allow the one-time GitHub permission "
                "to post your reply in your name, or copy the reply below to paste it on GitHub."
            ),
        }
    if source == "network_error":
        return {
            "state": "manual",
            "status": 0,
            "text": reply_text,
            "url": pr_url(repository, number),
            "detail": (
                f"Your commits are pushed to #{number}, but GitHub could not be reached to "
                "refresh your permission. Copy the reply below to paste it on GitHub."
            ),
        }
    if source == "unconfigured":
        token = user_tok
        source = "personal_app"

    def _post(tok: str) -> tuple[int, dict]:
        return gh.api("POST", f"/repos/{repository}/issues/{number}/comments", tok,
                      body={"body": reply_text}, ok=(201, 401, 403, 404))

    st_c, cdata = _post(token)
    if st_c == 401 and source in ("user_grant", "org_app"):
        refreshed, ref_src, ref_reason = _resolve_upstream_token(repository, login, force_refresh=True)
        if refreshed and ref_src == source:
            token = refreshed
            st_c, cdata = _post(token)
        elif source == "user_grant":
            if ref_src != "network_error" and cid:
                gh.clear_user_grant(cid, login=login)
            return {
                "state": "manual",
                "status": 401,
                "text": reply_text,
                "url": pr_url(repository, number),
                "needs_grant": ref_src != "network_error",
                "grant_reason": (ref_reason or "revoked") if ref_src != "network_error" else None,
                "detail": (
                    f"Your commits are pushed to #{number}, and your earlier GitHub permission "
                    "expired or was removed. Allow it again to post your reply, or copy it below."
                ),
            }

    if st_c == 401 and source == "user_grant":
        if cid:
            gh.clear_user_grant(cid, login=login)
        return {
            "state": "manual",
            "status": 401,
            "text": reply_text,
            "url": pr_url(repository, number),
            "needs_grant": True,
            "grant_reason": "revoked",
            "detail": (
                f"Your commits are pushed to #{number}, and your earlier GitHub permission "
                "was revoked. Allow it again to post your reply, or copy it below."
            ),
        }

    if st_c == 201 and isinstance(cdata, dict):
        return {
            "state": "posted",
            "url": cdata.get("html_url"),
            "id": cdata.get("id"),
            "author": _actor_login(cdata, login),
        }

    if st_c == 403 and source == "user_grant" and _probe_token_revoked(token):
        if cid:
            gh.clear_user_grant(cid, login=login)
        return {
            "state": "manual",
            "status": 401,
            "text": reply_text,
            "url": pr_url(repository, number),
            "needs_grant": True,
            "grant_reason": "revoked",
            "detail": (
                f"Your commits are pushed to #{number}, and your earlier GitHub permission "
                "was revoked. Allow it again to post your reply, or copy it below."
            ),
        }

    return {
        "state": "manual",
        "status": st_c,
        "text": reply_text,
        "url": pr_url(repository, number),
        "detail": (
            f"Your commits are pushed to #{number}, but GitHub returned HTTP {st_c} "
            "for posting a comment automatically. Copy the reply below to post it on GitHub."
        ),
    }


# ---------------------------------------------------------------------------
# Running tests on the clean branch
# ---------------------------------------------------------------------------

def run_branch_tests(bare_repo: Path, head_sha: str, command: str,
                     *, timeout: int = 1800) -> dict:
    """Check out ``head_sha`` in a temporary directory and run ``command``."""
    with tempfile.TemporaryDirectory(prefix="loam-pr-test-") as tmp:
        wt_dir = Path(tmp) / "tree"
        _git(bare_repo, "worktree", "add", "--quiet", "--detach", str(wt_dir), head_sha)
        try:
            start = time.monotonic()
            proc = subprocess.run(
                command,
                shell=True,
                cwd=str(wt_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            elapsed = round(time.monotonic() - start, 1)
        finally:
            _git(bare_repo, "worktree", "remove", "--force", str(wt_dir), check=False)
            _git(bare_repo, "worktree", "prune", check=False)
    combined = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
    tail_lines = [ln for ln in combined.splitlines() if ln.strip()][-6:]
    tail = "\n".join(tail_lines)[-500:]
    return {
        "command": command,
        "returncode": proc.returncode,
        "ok": proc.returncode == 0,
        "elapsed_s": elapsed,
        "tail": tail,
        "summary": (
            f"`{command}` — passed (exit 0, {elapsed}s)"
            if proc.returncode == 0
            else f"`{command}` — failed (exit {proc.returncode}, {elapsed}s)"
        ),
    }


# ---------------------------------------------------------------------------
# Prepare a frozen, unsigned PR preview
# ---------------------------------------------------------------------------

def _tracked_pr_row(db, repository: str, number: int):
    row = db.execute(
        "SELECT * FROM sent WHERE kind='pr' AND repo=? AND number=? "
        "ORDER BY CASE WHEN fixed IS NULL THEN 0 ELSE 1 END, rowid ASC LIMIT 1",
        (repository, int(number)),
    ).fetchone()
    return dict(row) if row else None


def tracked_pr(number: int, repository: str | None = None) -> dict | None:
    import loam_report_delivery as delivery  # noqa: PLC0415
    target_repo = repository or fb.repo()
    with closing(delivery.database()) as db:
        return _tracked_pr_row(db, target_repo, int(number))


def _ensure_object_in_bare(source: Path, bare: Path, rev: str, tmp_name: str) -> str:
    sha = _git(source, "rev-parse", "--verify", f"{rev}^{{commit}}").stdout.strip()
    if _git(bare, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0:
        return sha
    _git(source, "push", "--quiet", str(bare), f"{sha}:refs/loam/tmp/{tmp_name}")
    return sha


def prepare(*, title: str = "", body: str = "",
            issue: str | int | None = None,
            commits: list[str] | None = None,
            base: str | None = None,
            base_branch: str = "main",
            branch: str | None = None,
            source_branch: str | None = None,
            updates_pr: int | None = None,
            reply: str = "",
            tests: str | None = None,
            run_tests_cmd: str | None = None,
            allow_failed_tests: bool = False,
            screens: str | None = None,
            contracts: str | None = None,
            repo_dir: str | Path | None = None,
            names=None, paths=None, domain=False,
            github_info: dict | None = None) -> dict:
    """Build a clean, scrubbed, unsigned pull-request branch in
    ``<state>/reports/prs.git`` and return its frozen preview dict (call
    ``loam_report_delivery.save`` to persist it)."""
    import loam_report_delivery as delivery  # noqa: PLC0415

    target_repo = fb.repo()
    base_branch = (base_branch or "main").strip().removeprefix("refs/heads/")
    if subprocess.run(["git", "check-ref-format", "--branch", base_branch],
                      capture_output=True, check=False).returncode != 0:
        raise ContributionError(f"invalid base branch {base_branch!r}", code="bad_branch")

    source = default_source_repo(repo_dir)
    if _git(source, "rev-parse", "--is-inside-work-tree", check=False).returncode != 0:
        raise ContributionError(f"{source} is not a git repository", code="no_git")

    prior_pr = None
    if updates_pr is not None:
        with closing(delivery.database()) as db:
            prior_pr = _tracked_pr_row(db, target_repo, int(updates_pr))
        if not prior_pr:
            raise ContributionError(
                f"pull request #{updates_pr} is not tracked on {target_repo}; "
                "track it first with `loam report track ID PR_URL`",
                code="bad_pr",
            )
        if prior_pr.get("pr_state") in ("merged", "closed"):
            raise ContributionError(
                f"pull request #{updates_pr} is already {prior_pr['pr_state']} on {target_repo}",
                code="bad_pr",
            )
        if not title.strip():
            title = prior_pr["title"]
        base_branch = prior_pr.get("base_branch") or base_branch

    title = (title or "").strip()
    body = (body or "").strip()
    reply = (reply or "").strip()
    if not title:
        raise ContributionError("a pull request needs a title", code="bad_input")
    if not body and updates_pr is None:
        raise ContributionError(
            "a pull request needs a description: what was wrong, and what this changes",
            code="bad_input",
        )
    if not body and updates_pr is not None:
        body = f"Follow-up changes for #{updates_pr}."

    bare = prs_repo()
    tok = secrets.token_hex(6)
    tmp_refs: list[str] = []
    try:
        upstream_sha = fetch_upstream_target(bare, target_repo, base_branch)

        source_ref = None
        source_ref_sha = None
        if source_branch:
            ref = source_branch if source_branch.startswith("refs/") else f"refs/heads/{source_branch}"
            source_ref_sha = _git(source, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip()
            source_ref = ref
            if not commits:
                base_probe, _ = resolve_base(
                    source,
                    explicit_base=base,
                    anchor_rev=source_ref_sha,
                    bare=bare,
                    upstream_sha=upstream_sha,
                    repository=target_repo,
                    base_branch=base_branch,
                    tmp_refs=tmp_refs,
                    tok=tok,
                )
                commits = [f"{base_probe}..{source_ref_sha}"]

        prior_base_sha = (prior_pr.get("pr_base_sha") or None) if prior_pr is not None else None

        # Select commits first when explicit, else resolve base then take base..HEAD.
        if commits:
            selected = _parse_commit_specs(source, commits, None)
            if prior_pr is None:
                base_sha, base_label = resolve_base(
                    source,
                    explicit_base=base,
                    first_commit=selected[0],
                    bare=bare,
                    upstream_sha=upstream_sha,
                    repository=target_repo,
                    base_branch=base_branch,
                    tmp_refs=tmp_refs,
                    tok=tok,
                )
            else:
                base_sha = prior_pr.get("head_sha") or ""
                base_label = f"PR #{updates_pr} ({base_sha[:10]})"
        else:
            if prior_pr is not None:
                raise ContributionError(
                    f"pass --commits SPEC to choose the follow-up commit(s) for #{updates_pr}",
                    code="bad_spec",
                )
            base_sha, base_label = resolve_base(
                source,
                explicit_base=base,
                bare=bare,
                upstream_sha=upstream_sha,
                repository=target_repo,
                base_branch=base_branch,
                tmp_refs=tmp_refs,
                tok=tok,
            )
            selected = _parse_commit_specs(source, None, base_sha)

        # Ensure base commit is in prs.git (for updates, it may already be stored
        # in prs.git from when the PR was pushed, or fetched from the fork).
        if prior_pr is not None:
            stored_sha = prior_pr.get("head_sha") or ""
            if not stored_sha or _git(bare, "cat-file", "-e", f"{stored_sha}^{{commit}}", check=False).returncode != 0:
                fk = prior_pr.get("fork_repo") or ""
                hb = prior_pr.get("head_branch") or ""
                if not fk or not hb:
                    raise ContributionError(
                        f"tracked PR #{updates_pr} has no recorded fork branch head to build on",
                        code="bad_pr",
                    )
                fk_url = remote_url_for(fk)
                utok = ""
                try:
                    utok = gh.user_token(org=None)
                except gh.IntegrationError:
                    pass
                _git(bare, "fetch", "--quiet", "--no-tags", fk_url,
                     f"refs/heads/{hb}:refs/loam/tmp/prbase-{tok}",
                     env=_git_env_for_remote(fk_url, utok))
                tmp_refs.append(f"refs/loam/tmp/prbase-{tok}")
                base_sha = _git(bare, "rev-parse", f"refs/loam/tmp/prbase-{tok}^{{commit}}").stdout.strip()
                base_label = f"PR #{updates_pr} ({base_sha[:10]})"
            else:
                base_sha = stored_sha
        elif _git(bare, "cat-file", "-e", f"{base_sha}^{{commit}}", check=False).returncode != 0:
            tname = f"base-{tok}"
            tmp_refs.append(f"refs/loam/tmp/{tname}")
            base_sha = _ensure_object_in_bare(source, bare, base_sha, tname)

        # Transfer selected commits (and their parents so cherry-pick has bases).
        for idx, sha in enumerate(selected):
            tname = f"pick-{tok}-{idx}"
            tmp_refs.append(f"refs/loam/tmp/{tname}")
            _ensure_object_in_bare(source, bare, sha, tname)

        # Cherry-pick selected commits onto a clean detached worktree at base_sha.
        staged_commits: list[dict] = []
        with tempfile.TemporaryDirectory(prefix="loam-pr-stage-") as tmp:
            wt_dir = Path(tmp) / "stage"
            _git(bare, "worktree", "add", "--quiet", "--detach", str(wt_dir), base_sha)
            try:
                for sha in selected:
                    pick = _git(wt_dir, "cherry-pick", "--no-commit", sha, check=False)
                    if pick.returncode != 0:
                        conflicts = [
                            ln for ln in _git(wt_dir, "diff", "--name-only", "--diff-filter=U", check=False).stdout.splitlines()
                            if ln.strip()
                        ]
                        _git(wt_dir, "cherry-pick", "--abort", check=False)
                        _git(wt_dir, "reset", "--hard", "--quiet", check=False)
                        files_msg = (", in: " + ", ".join(conflicts[:10])) if conflicts else ""
                        raise ContributionError(
                            f"commit {sha[:10]} did not apply cleanly onto {base_label}{files_msg}",
                            code="conflict",
                            files=conflicts,
                        )
                    # Skip if cherry-pick produced an empty diff against HEAD.
                    if _git(wt_dir, "diff", "--cached", "--quiet", check=False).returncode == 0:
                        continue
                    raw_msg = _git(source, "show", "-s", "--format=%B", sha).stdout
                    clean_msg = strip_terms_trailers(git_id.strip_provider(raw_msg))
                    if not clean_msg.strip():
                        clean_msg = f"Change from {sha[:10]}\n"
                    an, ae, ad = _source_author(source, sha)
                    commit_env = {
                        **os.environ,
                        "GIT_AUTHOR_NAME": an,
                        "GIT_AUTHOR_EMAIL": ae,
                        "GIT_COMMITTER_NAME": an,
                        "GIT_COMMITTER_EMAIL": ae,
                    }
                    if ad:
                        commit_env["GIT_AUTHOR_DATE"] = ad
                    _git(wt_dir, "commit", "--quiet", "--no-verify", "-F", "-",
                         input_text=clean_msg, env=commit_env)
                    new_sha = _git(wt_dir, "rev-parse", "HEAD").stdout.strip()
                    subj = _git(wt_dir, "show", "-s", "--format=%s", new_sha).stdout.strip()
                    staged_commits.append({"sha": new_sha, "source": sha, "subject": subj})
                if not staged_commits:
                    raise ContributionError(
                        "selected commit(s) produced no change on top of " + base_label,
                        code="empty",
                    )
                head_sha = _git(wt_dir, "rev-parse", "HEAD").stdout.strip()
                tree_sha = _git(wt_dir, "rev-parse", "HEAD^{tree}").stdout.strip()
            finally:
                _git(bare, "worktree", "remove", "--force", str(wt_dir), check=False)
                _git(bare, "worktree", "prune", check=False)

        # Hold immediately if any commit carries a sign-off or agreement trailer already (invariant check).
        for c in staged_commits:
            msg_check = _git(bare, "show", "-s", "--format=%B", c["sha"]).stdout
            if DCO_RE.search(msg_check) or any(CLA_LINE_RE.match(ln) for ln in msg_check.splitlines()):
                raise ContributionError(
                    "internal error: staged commit retained a sign-off or contributor-agreement line",
                    code="internal",
                )

        # Strict privacy scan over commit messages, paths, and added lines.
        findings = scan_commits(bare, base_sha, head_sha, names=names, paths=paths, domain=domain)
        if findings:
            raise ContributionError(_format_findings(findings), code="privacy", findings=findings)

        # Compute full diff, stats, and stable patch-ids (for release dissolution).
        diff_text = _git(bare, "diff", "--no-color", "--no-ext-diff", base_sha, head_sha).stdout
        if not diff_text.strip():
            raise ContributionError("the prepared branch has an empty diff", code="empty")
        diff_bytes = len(diff_text.encode("utf-8"))
        if diff_bytes > DIFF_MAX_BYTES:
            raise ContributionError(
                f"diff is {diff_bytes} bytes (limit {DIFF_MAX_BYTES} bytes); split into a smaller focused change",
                code="too_large",
            )
        diff_sha256 = hashlib.sha256(diff_text.encode("utf-8")).hexdigest()
        files, insertions, deletions = _diff_stats(bare, base_sha, head_sha)

        # Verify against real upstream target branch (fetched from target_repo)
        # that GitHub will see ONLY the selected commits and files.
        gh_shas, gh_files = verify_upstream_ancestry(
            bare,
            upstream_sha,
            base_sha,
            head_sha,
            [c["sha"] for c in staged_commits],
            files,
            repository=target_repo,
            base_branch=base_branch,
            updates_pr=int(updates_pr) if updates_pr is not None else None,
            prior_base_sha=prior_base_sha,
        )

        patch_ids: list[str] = []
        for uflag in ("--unified=3", "--unified=0"):
            d_txt = diff_text if uflag == "--unified=3" else _git(
                bare, "diff", uflag, "--no-color", "--no-ext-diff", base_sha, head_sha
            ).stdout
            cpid = patch_id_of_diff(d_txt, bare)
            if cpid and cpid not in patch_ids:
                patch_ids.append(cpid)
        for c in staged_commits:
            for uflag in ("--unified=3", "--unified=0"):
                cdiff = _git(bare, "diff", uflag, "--no-color", "--no-ext-diff", f"{c['sha']}^", c["sha"]).stdout
                pid = patch_id_of_diff(cdiff, bare)
                if pid and pid not in patch_ids:
                    patch_ids.append(pid)

        # Optionally run tests on the exact isolated clean branch.
        test_run = None
        tests_note = (tests or "").strip()
        if run_tests_cmd:
            test_run = run_branch_tests(bare, head_sha, run_tests_cmd)
            if not test_run["ok"] and not allow_failed_tests:
                raise ContributionError(
                    f"tests failed on the prepared branch ({test_run['summary']}):\n{test_run['tail']}",
                    code="tests_failed",
                    test_run=test_run,
                )
            tests_note = (f"{tests_note}\n{test_run['summary']}" if tests_note else test_run["summary"]).strip()

        # Scrub prose (title, body, optional reply) with loam_feedback.scrub().
        eff_names = _effective_names(names)
        clean_title, removed = fb.scrub(title, names=eff_names, paths=paths, domain=domain)
        raw_body = build_pr_body(
            body, issue=issue, tests=tests_note, screens=screens, contracts=contracts,
            agreement_url=pr_terms.agreement_url(target_repo, base_branch),
            install_line=fb.install_line(),
        )
        clean_body, body_rem = fb.scrub(raw_body, names=eff_names, paths=paths, domain=domain)
        for k, n in body_rem.items():
            removed[k] = removed.get(k, 0) + n
        clean_reply = ""
        if reply:
            clean_reply, rep_rem = fb.scrub(reply, names=eff_names, paths=paths, domain=domain)
            for k, n in rep_rem.items():
                removed[k] = removed.get(k, 0) + n

        # Branch name (reuse existing fork head on --update).
        if prior_pr is not None:
            head_branch = prior_pr.get("head_branch") or _clean_branch_name(
                branch, clean_title, base_branch, names=eff_names, paths=paths, domain=domain)
        else:
            head_branch = _clean_branch_name(
                branch, clean_title, base_branch, names=eff_names, paths=paths, domain=domain)

        # Resolve connected GitHub identity (single resolver in loam_git_identity).
        gh_info = github_info if github_info is not None else github_status(target_repo)
        connected = bool(gh_info.get("connected") and gh_info.get("identity") and gh_info.get("signoff"))
        account = gh_info.get("account") if connected else None
        signoff = gh_info.get("signoff") if connected else None
        agreement = (
            (gh_info.get("agreement") or format_agreement(gh_info["identity"]))
            if connected else None
        )
        agr_url = pr_terms.agreement_url(target_repo, base_branch, web_base=gh.WEB)
        identity = (
            {k: gh_info["identity"][k] for k in ("name", "email", "login") if k in gh_info["identity"]}
            if connected else None
        )
        fork_repo = (prior_pr.get("fork_repo") if prior_pr else None) or (gh_info.get("fork_repo") if connected else None)
        will_create_fork = False if prior_pr else (bool(gh_info.get("will_create_fork", True)) if connected else True)

        # Fallback prefilled issue URL (useful when GitHub is not connected).
        fb_url = fb.issue_url(clean_title, "(Paste the patch report prepared by `loam report bug --patch`.)", "bug", target_repo)

        id_seed = "\0".join((
            target_repo,
            "pr",
            base_branch,
            head_branch,
            base_sha,
            head_sha,
            clean_title,
            clean_body,
            clean_reply,
            str(updates_pr or ""),
            signoff or "",
            agreement or "",
            CLA_ID,
        ))
        ident = hashlib.sha256(id_seed.encode("utf-8")).hexdigest()[:16]

        # Pin the exact unsigned prepared branch in prs.git.
        ref = draft_ref(ident)
        _git(bare, "update-ref", ref, head_sha)
        # Also pin base_sha so GC never drops it when distinct from canonical checkout.
        _git(bare, "update-ref", f"refs/loam/pr-base/{ident}", base_sha)

        preview = {
            "id": ident,
            "repo": target_repo,
            "kind": "pr",
            "label": "pull-request",
            "title": clean_title,
            "body": clean_body,
            "diff": diff_text,
            "diff_sha256": diff_sha256,
            "files": files,
            "insertions": insertions,
            "deletions": deletions,
            "commits": staged_commits,
            "source_commits": [c["source"] for c in staged_commits],
            "patch_ids": patch_ids,
            "base_branch": base_branch,
            "base_sha": base_sha,
            "base_label": base_label,
            "upstream_sha": upstream_sha,
            "github_commits": len(gh_shas),
            "github_files": len(gh_files),
            "pr_root_base_sha": prior_base_sha if prior_pr is not None else base_sha,
            "head_branch": head_branch,
            "head_sha": head_sha,
            "tree_sha": tree_sha,
            "draft_ref": ref,
            "source_repo": str(source) if source_ref else None,
            "source_ref": source_ref,
            "source_ref_sha": source_ref_sha,
            "removed": removed,
            "github_connected": connected,
            "github_reason": None if connected else (gh_info.get("reason") or "disconnected"),
            "account": account,
            "identity": identity,
            "signoff": signoff,
            "signoff_note": SIGN_OFF_NOTE,
            "signoff_applied": False,
            "agreement": agreement,
            "agreement_id": CLA_ID,
            "agreement_version": CLA_VERSION,
            "agreement_date": CLA_DATE,
            "agreement_url": agr_url,
            "agreement_note": AGREEMENT_NOTE,
            "agreement_applied": False,
            "fork_repo": fork_repo,
            "will_create_fork": will_create_fork,
            "updates_pr": int(updates_pr) if updates_pr is not None else None,
            "reply": clean_reply or None,
            "tests": tests_note or None,
            "test_run": test_run,
            "url": fb_url,
            "fits": True,
            "relay": None,
        }
        return preview
    finally:
        for tref in tmp_refs:
            _git(bare, "update-ref", "-d", tref, check=False)


# ---------------------------------------------------------------------------
# Integrity check & commit-tree sign-off at "send it"
# ---------------------------------------------------------------------------

def branch_moved_reason(preview: dict) -> str | None:
    """Return a plain-English reason if the prepared branch moved or vanished,
    or ``None`` when the staged ref matches the frozen preview byte-for-byte."""
    bare = prs_repo()
    ref = preview.get("draft_ref") or draft_ref(preview["id"])
    res = _git(bare, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    cur_sha = res.stdout.strip() if res.returncode == 0 else ""
    want_sha = preview.get("head_sha") or ""
    if not cur_sha:
        return "The prepared branch is no longer present on this install. Prepare a fresh preview and show a fresh card."
    if cur_sha != want_sha:
        return (f"The prepared branch moved from {want_sha[:10]} to {cur_sha[:10]} "
                "since this preview was saved. Prepare a fresh preview and show a fresh card before sending.")
    src_repo = preview.get("source_repo")
    src_ref = preview.get("source_ref")
    src_sha = preview.get("source_ref_sha")
    if src_repo and src_ref and src_sha and Path(src_repo).is_dir():
        sr = _git(Path(src_repo), "rev-parse", "--verify", "--quiet", f"{src_ref}^{{commit}}", check=False)
        got = sr.stdout.strip() if sr.returncode == 0 else ""
        if got != src_sha:
            return (f"Branch {src_ref.removeprefix('refs/heads/')} moved since this preview was saved "
                    f"({src_sha[:10]} → {got[:10] or 'deleted'}). Prepare a fresh preview and show a fresh card.")
    tree = _git(bare, "rev-parse", "--verify", "--quiet", f"{cur_sha}^{{tree}}", check=False).stdout.strip()
    if tree != preview.get("tree_sha"):
        return "The prepared branch's files no longer match the preview. Prepare a fresh preview and show a fresh card."
    diff = _git(bare, "diff", "--no-color", "--no-ext-diff", preview["base_sha"], cur_sha).stdout
    if hashlib.sha256(diff.encode("utf-8")).hexdigest() != preview.get("diff_sha256"):
        return "The prepared diff no longer matches the preview byte-for-byte. Prepare a fresh preview and show a fresh card."
    return None


def ancestry_problem_reason(preview: dict) -> str | None:
    """Local-only (no network) check for whether a saved PR preview would push
    foreign ancestry or was saved before upstream ancestry checks existed."""
    if not isinstance(preview, dict) or preview.get("kind") != "pr":
        return None
    repository = str(preview.get("repo") or "").strip()
    base_branch = str(preview.get("base_branch") or "main").strip()
    base_sha = str(preview.get("base_sha") or "").strip()
    head_sha = str(preview.get("head_sha") or "").strip()
    updates_pr = preview.get("updates_pr")
    expected_commits = [
        c["sha"] for c in (preview.get("commits") or [])
        if isinstance(c, dict) and c.get("sha")
    ]
    expected_files = list(preview.get("files") or [])

    if updates_pr is None:
        gh_c = preview.get("github_commits")
        gh_f = preview.get("github_files")
        if isinstance(gh_c, int) and gh_c != len(expected_commits):
            return (
                f"GitHub would see {gh_c} commit(s) against {repository}:{base_branch}, "
                f"which does not match the {len(expected_commits)} selected commit(s). "
                "Ask your agent for a fresh card before sending."
            )
        if isinstance(gh_f, int) and gh_f != len(expected_files):
            return (
                f"GitHub would see {gh_f} file(s) against {repository}:{base_branch}, "
                f"which does not match the {len(expected_files)} changed file(s). "
                "Ask your agent for a fresh card before sending."
            )

    bare = prs_repo()
    up_sha = cached_upstream_sha(bare, repository, base_branch)
    if not up_sha:
        saved_up = str(preview.get("upstream_sha") or "").strip()
        if saved_up and _git(bare, "cat-file", "-e", f"{saved_up}^{{commit}}", check=False).returncode == 0:
            up_sha = saved_up

    if (up_sha and base_sha and head_sha
            and _git(bare, "cat-file", "-e", f"{base_sha}^{{commit}}", check=False).returncode == 0
            and _git(bare, "cat-file", "-e", f"{head_sha}^{{commit}}", check=False).returncode == 0):
        try:
            verify_upstream_ancestry(
                bare,
                up_sha,
                base_sha,
                head_sha,
                expected_commits,
                expected_files,
                repository=repository or "loamhq/loam",
                base_branch=base_branch,
                updates_pr=int(updates_pr) if updates_pr is not None else None,
                prior_base_sha=preview.get("pr_root_base_sha"),
            )
        except ContributionError as exc:
            return str(exc)

    if not preview.get("upstream_sha"):
        return (
            f"This offer was saved before upstream ancestry checks were added, so its "
            f"commits and files against {repository or 'loamhq/loam'}:{base_branch} were "
            "not verified. Ask your agent for a fresh card before sending."
        )
    return None


def signoff_commits(bare: Path, base_sha: str, head_sha: str,
                    identity: dict, signoff: str,
                    *, agreement: str | None = None,
                    expected_tree: str, expected_diff_sha256: str) -> str:
    """Replay ``base_sha..head_sha`` via ``git commit-tree``, setting author
    and committer to ``identity`` and appending ``signoff`` (DCO 1.1) and
    ``agreement`` (``Contributor-agreement: CLA-<version>``) to every commit.
    Never modifies ``refs/loam/pr/<id>``."""
    shas = [s.strip() for s in _git(bare, "rev-list", "--reverse", f"{base_sha}..{head_sha}").stdout.splitlines() if s.strip()]
    if not shas:
        raise ContributionError("no commits to sign off", code="empty")
    eff_agreement = agreement if agreement is not None else format_agreement(identity)
    parent = base_sha
    for sha in shas:
        tree = _git(bare, "rev-parse", f"{sha}^{{tree}}").stdout.strip()
        raw_msg = _git(bare, "show", "-s", "--format=%B", sha).stdout
        author_date = _git(bare, "show", "-s", "--format=%aI", sha).stdout.strip()
        signed_msg = append_terms(raw_msg, signoff, eff_agreement)
        verdict = pr_terms.check_commit_message(
            signed_msg,
            author_email=identity["email"],
            expected_version=CLA_VERSION,
        )
        if not verdict["has_dco"]:
            raise ContributionError("generated sign-off line did not match the DCO format", code="bad_signoff")
        if not verdict["has_cla"]:
            raise ContributionError("generated contributor-agreement line did not match the CLA format", code="bad_agreement")
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": identity["name"],
            "GIT_AUTHOR_EMAIL": identity["email"],
            "GIT_COMMITTER_NAME": identity["name"],
            "GIT_COMMITTER_EMAIL": identity["email"],
        }
        if author_date:
            env["GIT_AUTHOR_DATE"] = author_date
        parent = _git(bare, "commit-tree", tree, "-p", parent, input_text=signed_msg, env=env).stdout.strip()

    got_tree = _git(bare, "rev-parse", f"{parent}^{{tree}}").stdout.strip()
    if got_tree != expected_tree:
        raise ContributionError("signed-off tree differs from preview; nothing was pushed", code="branch_moved")
    got_diff = _git(bare, "diff", "--no-color", "--no-ext-diff", base_sha, parent).stdout
    if hashlib.sha256(got_diff.encode("utf-8")).hexdigest() != expected_diff_sha256:
        raise ContributionError("signed-off diff differs from preview; nothing was pushed", code="branch_moved")
    return parent


# ---------------------------------------------------------------------------
# Fork, push, open / update PR, and automatic PR discovery
# ---------------------------------------------------------------------------

def _ensure_fork(repository: str, login: str, token: str) -> tuple[str, bool]:
    """Return ``(fork_full_name, created_now)``. Raises ``ContributionError``
    with ``code='fork_required'`` and ``fork_url`` if GitHub refuses automatic
    fork creation (HTTP 403/404)."""
    up_owner, _, _ = repository.partition("/")
    if login.lower() == up_owner.lower():
        return repository, False
    existing = _find_existing_fork(repository, login, token)
    if existing and existing.get("full_name"):
        return existing["full_name"], False

    status, payload = gh.api(
        "POST", f"/repos/{repository}/forks", token,
        body={"default_branch_only": True},
        ok=(200, 201, 202, 403, 404, 422),
    )
    if status in (403, 404):
        raise ContributionError(
            f"GitHub did not allow creating a fork of {repository} automatically "
            f"(HTTP {status}: {payload.get('message', 'forbidden')}). "
            f"Fork {repository} once on GitHub, then try again.",
            code="fork_required",
            fork_url=f"{gh.WEB.rstrip('/')}/{repository}/fork",
        )
    if status not in (200, 201, 202) or not isinstance(payload, dict) or not payload.get("full_name"):
        raise ContributionError(
            f"GitHub refused to fork {repository} (HTTP {status}: {payload.get('message', '')}).",
            code="github_error",
        )
    fork_full = payload["full_name"]
    fork_id = payload.get("id")
    # If the personal installation only covers selected repositories, add the new fork.
    data = gh.load()
    inst = data.get("installation") or {}
    if inst.get("repository_selection") == "selected" and isinstance(fork_id, int):
        try:
            gh.add_repo_to_installation(fork_id, fork_full)
        except gh.IntegrationError:
            # Non-fatal if user_token already reaches the newly forked repo; push below verifies.
            pass
    # Wait briefly for GitHub's asynchronous fork creation on disk.
    bare = prs_repo()
    fork_url = remote_url_for(fork_full)
    env = _git_env_for_remote(fork_url, token)
    for attempt in range(max(1, FORK_READY_TRIES)):
        probe = _git(bare, "ls-remote", "--heads", fork_url, check=False, env=env, timeout=30)
        if probe.returncode == 0:
            break
        if attempt + 1 < FORK_READY_TRIES:
            time.sleep(FORK_READY_WAIT_S)
    return fork_full, True


def _pick_free_branch(bare: Path, fork_url: str, desired: str, base_branch: str,
                      signed_sha: str, env: dict[str, str], token: str) -> str:
    listed = _git(bare, "ls-remote", "--heads", fork_url, check=False, env=env, timeout=60)
    if listed.returncode != 0:
        err = (listed.stderr or listed.stdout).replace(token, "***").strip()[:300]
        raise ContributionError(f"could not list branches on your fork: {err}", code="github_error")
    remote_heads: dict[str, str] = {}
    for line in listed.stdout.splitlines():
        if "\trefs/heads/" in line:
            sha, _, ref = line.partition("\t")
            remote_heads[ref.removeprefix("refs/heads/").lower()] = sha.strip()
    if desired.lower() not in remote_heads or remote_heads[desired.lower()] == signed_sha:
        return desired
    n = 2
    while True:
        cand = f"{desired}-{n}"
        if cand.lower() != base_branch.lower() and cand.lower() not in remote_heads:
            return cand
        n += 1


def discover_pr(db, row: dict, get=None) -> dict | None:
    """Query ``GET /repos/<repo>/pulls?head=<fork_owner>:<head_branch>&state=all``
    unauthenticated (where possible) to discover a PR opened via GitHub's web
    compare page. Updates ``sent`` when found and returns the updated row dict."""
    import loam_report_delivery as delivery  # noqa: PLC0415

    if get is None:
        get = delivery.public_get
    fork_repo = row.get("fork_repo") or ""
    head_branch = row.get("head_branch") or ""
    repository = row.get("repo") or ""
    if not fork_repo or not head_branch or not repository:
        return None
    fork_owner = fork_repo.partition("/")[0]
    query = urllib.parse.urlencode({"head": f"{fork_owner}:{head_branch}", "state": "all"})
    pulls = get(f"/repos/{repository}/pulls?{query}")
    if not isinstance(pulls, list) or not pulls:
        return None
    # Prefer an open PR, else newest by number.
    open_pulls = [p for p in pulls if isinstance(p, dict) and p.get("state") == "open"]
    chosen = (sorted(open_pulls, key=lambda p: int(p.get("number") or 0), reverse=True)[0]
              if open_pulls else
              sorted([p for p in pulls if isinstance(p, dict)],
                     key=lambda p: int(p.get("number") or 0), reverse=True)[0])
    num = int(chosen.get("number") or 0)
    if num <= 0:
        return None
    merged = bool(chosen.get("merged") or chosen.get("merged_at"))
    pr_state = "merged" if merged else ("closed" if chosen.get("state") == "closed" else "open")
    with db:
        db.execute(
            "UPDATE sent SET number=?, pr_state=?, merge_commit_sha=COALESCE(?, merge_commit_sha) "
            "WHERE id=?",
            (num, pr_state, chosen.get("merge_commit_sha"), row["id"]),
        )
    if row.get("head_sha"):
        try:
            _git(prs_repo(), "update-ref", pr_head_ref(num), row["head_sha"], check=False)
        except Exception:  # noqa: BLE001
            pass
    fresh = db.execute("SELECT * FROM sent WHERE id=?", (row["id"],)).fetchone()
    return dict(fresh) if fresh else None


def _record_opened_pr(db, ident: str, repository: str, num: int, preview: dict,
                      fork_repo: str, head_branch: str, base_branch: str,
                      signed_sha: str, src_commits: list[str], pids: list[str],
                      base_sha: str, head_sha: str) -> None:
    if signed_sha:
        try:
            _git(prs_repo(), "update-ref", pr_head_ref(num), signed_sha, check=False)
        except Exception:  # noqa: BLE001
            pass
    with db:
        db.execute(
            "INSERT OR REPLACE INTO sent("
            "id, repo, number, title, kind, pr_state, fork_repo, head_branch, base_branch, "
            "head_sha, source_commits, patch_ids, pr_base_sha, pr_tip_sha"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ident, repository, num, preview["title"], "pr", "open",
             fork_repo, head_branch, base_branch, signed_sha,
             json.dumps(src_commits), json.dumps(pids), base_sha, head_sha),
        )


def _pushed_response(preview: dict, repository: str, fork_repo: str | None,
                     head_branch: str | None, head_sha: str | None, curl: str,
                     *, created_fork: bool = False, api_status: int | None = None,
                     device_grant: dict | None = None, grant_reason: str | None = None,
                     grant_unavailable: str | None = None,
                     grant_note: str | None = None) -> dict:
    fits = len(curl) <= fb.URL_LIMIT and "(Paste the description" not in curl
    out = {
        "state": "pushed",
        "updated": False,
        "url": None,
        "number": None,
        "repo": repository,
        "fork_repo": fork_repo,
        "head_branch": head_branch,
        "head_sha": head_sha,
        "compare_url": curl,
        "compare_fits": fits,
        "signoff": preview.get("signoff"),
        "agreement": preview.get("agreement"),
        "agreement_id": preview.get("agreement_id"),
        "grant_required": bool(device_grant),
        "device_grant": device_grant,
        "grant_reason": grant_reason if device_grant else None,
    }
    if created_fork:
        out["created_fork"] = True
    if api_status is not None:
        out["api_status"] = api_status
    if grant_unavailable:
        out["grant_unavailable"] = grant_unavailable
    if grant_note:
        out["grant_note"] = grant_note
    return out


def _verified_connected_login(preview: dict) -> tuple[str, str]:
    """Verify the live connected personal GitHub login matches ``preview['account']``
    and return ``(login, personal_user_token)``."""
    want = str(preview.get("account") or "").strip()
    if not want:
        raise ContributionError(
            "GitHub was not connected when this preview was saved.",
            code="no_github",
        )
    try:
        data = gh.load()
    except gh.IntegrationError as exc:
        raise ContributionError(str(exc), code="no_github") from None
    user_slot = data.get("user") if isinstance(data, dict) else None
    local_login = str((user_slot or {}).get("login") or "").strip()
    if not data.get("app") or not isinstance(user_slot, dict) or not user_slot.get("token") or not local_login:
        raise ContributionError(
            "GitHub is no longer connected. Reconnect in Settings › Connections › GitHub.",
            code="no_github",
        )
    if local_login.lower() != want.lower():
        raise ContributionError(
            f"The connected GitHub account changed (@{want} → @{local_login}) since this preview was saved.",
            code="account_changed",
        )
    try:
        tok = gh.user_token(org=None)
    except gh.IntegrationError as exc:
        raise ContributionError(str(exc), code="no_github") from None
    return local_login, tok


def open_pushed_pr(db, preview: dict, row: dict, *, start_grant: bool = False,
                   after_fresh_grant: bool = False) -> dict:
    """Try opening an already-pushed fork branch (``sent.pr_state == 'pushed'``,
    ``number == 0``) as a pull request under the owner's GitHub account.

    Never re-pushes commits. Falls back cleanly to ``state='pushed'`` with the
    stored compare URL whenever opening via API is not possible.
    """
    ident = preview["id"]
    repository = row.get("repo") or preview["repo"]
    fork_repo = row.get("fork_repo") or preview.get("fork_repo") or ""
    head_branch = row.get("head_branch") or preview.get("head_branch") or ""
    base_branch = row.get("base_branch") or preview.get("base_branch") or "main"
    signed_sha = row.get("head_sha") or preview.get("head_sha") or ""
    curl = row.get("compare_url") or ""
    if not curl and fork_repo and head_branch:
        curl, _ = compare_url(repository, base_branch, fork_repo, head_branch,
                              preview["title"], preview["body"])
    src_commits = _load_json_list(row.get("source_commits")) or list(preview.get("source_commits") or [])
    pids = _load_json_list(row.get("patch_ids")) or list(preview.get("patch_ids") or [])
    base_sha = row.get("pr_base_sha") or preview.get("base_sha") or ""
    head_sha = row.get("pr_tip_sha") or preview.get("head_sha") or ""

    try:
        login, user_tok = _verified_connected_login(preview)
    except ContributionError:
        return _pushed_response(preview, repository, fork_repo, head_branch, signed_sha, curl)

    if not fork_repo or not head_branch:
        return _pushed_response(preview, repository, fork_repo, head_branch, signed_sha, curl)

    try:
        cid = upstream_pr_app_client_id(repository)
    except ValueError:
        cid = None

    if not cid and not _has_local_org_app_token(repository, login):
        return _pushed_response(preview, repository, fork_repo, head_branch, signed_sha, curl)

    attempt = _try_open_pr(repository, preview, fork_repo, head_branch, base_branch, login, user_tok)
    if attempt["outcome"] == "opened":
        num = int(attempt["number"])
        _record_opened_pr(
            db, ident, repository, num, preview, fork_repo, head_branch,
            base_branch, signed_sha, src_commits, pids, base_sha, head_sha,
        )
        if cid:
            gh.cancel_device_flow(client_id=cid, report_id=ident)
        return {
            "state": "sent",
            "updated": False,
            "url": attempt.get("url") or pr_url(repository, num),
            "number": num,
            "author": attempt.get("author") or login,
            "via_grant": attempt.get("source"),
            "repo": repository,
            "fork_repo": fork_repo,
            "head_branch": head_branch,
            "head_sha": signed_sha,
            "signoff": preview.get("signoff"),
            "agreement": preview.get("agreement"),
            "agreement_id": preview.get("agreement_id"),
        }

    if attempt["outcome"] == "needs_grant" and cid:
        reason = attempt.get("reason") or "missing"
        existing = gh.active_device_flow(cid, report_id=ident, expected_login=login, purpose="pr")
        if existing:
            return _pushed_response(
                preview, repository, fork_repo, head_branch, signed_sha, curl,
                device_grant=existing, grant_reason=existing.get("reason") or reason,
            )
        if start_grant:
            flow, unavail = _start_grant_safe(
                cid, login, repository, ident, purpose="pr", reason=reason,
            )
            return _pushed_response(
                preview, repository, fork_repo, head_branch, signed_sha, curl,
                device_grant=flow, grant_reason=reason, grant_unavailable=unavail,
            )

    note = None
    if after_fresh_grant and attempt["outcome"] == "forbidden":
        st_num = attempt.get("status")
        note = (
            f"Permission was saved for @{login}, but GitHub still did not allow opening "
            f"this pull request automatically"
            + (f" (HTTP {st_num})" if st_num else "")
            + ". Your branch is already pushed — press Finish on GitHub below."
        )
    return _pushed_response(
        preview, repository, fork_repo, head_branch, signed_sha, curl,
        api_status=attempt.get("status") or None,
        grant_note=note,
    )


def start_pr_grant(db, preview: dict, *, purpose: str | None = None,
                   reason: str = "missing", force_new: bool = False) -> dict:
    """Start (or resume) a one-time GitHub Device Flow grant for a pushed PR
    card or an updated PR's pending review reply comment."""
    ident = preview["id"]
    repository = preview["repo"]
    updates_pr = preview.get("updates_pr")
    eff_purpose = purpose or ("reply" if updates_pr is not None else "pr")

    try:
        cid = upstream_pr_app_client_id(repository)
    except ValueError as exc:
        raise ContributionError(str(exc), code="grant_unconfigured") from None
    if not cid:
        raise ContributionError(
            "One-time GitHub pull-request permission is not configured on this install yet.",
            code="grant_unconfigured",
        )

    login, _user_tok = _verified_connected_login(preview)
    prior = db.execute("SELECT * FROM sent WHERE id=?", (ident,)).fetchone()
    if not prior:
        raise ContributionError("Send the card first so your signed change is saved on your fork.", code="bad_pr")
    prow = dict(prior)

    if eff_purpose == "pr":
        if int(prow.get("number") or 0) > 0:
            num = int(prow["number"])
            return {
                "state": "sent",
                "updated": False,
                "url": pr_url(repository, num),
                "number": num,
                "repo": repository,
                "fork_repo": prow.get("fork_repo"),
                "head_branch": prow.get("head_branch"),
                "head_sha": prow.get("head_sha"),
                "grant_status": "already_sent",
            }
        # If a valid grant already exists (e.g. authorized on another card), open now!
        gstat = gh.user_grant_status(cid, expected_login=login)
        if gstat.get("authorized") and not force_new:
            res = open_pushed_pr(db, preview, prow, start_grant=True)
            res["grant_status"] = "authorized" if res.get("state") == "sent" else (
                "pending" if res.get("device_grant") else "fallback"
            )
            return res
    else:
        reply_text = (preview.get("reply") or "").strip()
        if not reply_text:
            raise ContributionError("This update has no reply comment to post.", code="bad_input")

    if not force_new:
        existing = gh.active_device_flow(cid, report_id=ident, expected_login=login, purpose=eff_purpose)
        if existing:
            return {
                "state": "sent" if eff_purpose == "reply" else "pushed",
                "updated": eff_purpose == "reply",
                "grant_status": "pending",
                "grant_required": True,
                "grant_reason": existing.get("reason") or reason,
                "device_grant": existing,
                "compare_url": prow.get("compare_url") or "",
                "compare_fits": (
                    len(prow.get("compare_url") or "") <= fb.URL_LIMIT
                    and "(Paste the description" not in (prow.get("compare_url") or "")
                ),
                "repo": repository,
            }

    try:
        flow = gh.start_device_flow(
            cid,
            expected_login=login,
            repo=repository,
            purpose=eff_purpose,
            report_id=ident,
            reason=reason,
        )
    except gh.GrantError as exc:
        raise ContributionError(str(exc), code=exc.reason) from None
    return {
        "state": "sent" if eff_purpose == "reply" else "pushed",
        "updated": eff_purpose == "reply",
        "grant_status": "pending",
        "grant_required": True,
        "grant_reason": flow.get("reason") or reason,
        "device_grant": flow,
        "compare_url": prow.get("compare_url") or "",
        "compare_fits": (
            len(prow.get("compare_url") or "") <= fb.URL_LIMIT
            and "(Paste the description" not in (prow.get("compare_url") or "")
        ),
        "repo": repository,
    }


def poll_pr_grant(db, preview: dict, flow_id: str) -> dict:
    """Poll a pending Device Flow grant and, once GitHub returns the user token
    for the owner's account, immediately open the pushed pull request (or post
    the pending ``--update N --reply`` comment) with no extra user click."""
    ident = preview["id"]
    repository = preview["repo"]
    updates_pr = preview.get("updates_pr")
    prior = db.execute("SELECT * FROM sent WHERE id=?", (ident,)).fetchone()
    if not prior:
        raise ContributionError("No pushed change was found for this card.", code="bad_pr")
    prow = dict(prior)
    curl = prow.get("compare_url") or ""
    fits = len(curl) <= fb.URL_LIMIT and "(Paste the description" not in curl

    try:
        cid = upstream_pr_app_client_id(repository)
    except ValueError:
        cid = None

    if updates_pr is None and int(prow.get("number") or 0) > 0:
        num = int(prow["number"])
        if flow_id:
            gh.cancel_device_flow(flow_id=flow_id)
        return {
            "grant_status": "authorized",
            "state": "sent",
            "updated": False,
            "url": pr_url(repository, num),
            "number": num,
            "repo": repository,
            "fork_repo": prow.get("fork_repo"),
            "head_branch": prow.get("head_branch"),
            "head_sha": prow.get("head_sha"),
        }

    login, user_tok = _verified_connected_login(preview)
    res = gh.poll_device_flow(flow_id, expected_login=login)
    gstatus = res.get("status")

    # Handle cross-tab race: another tab may have just finished the same flow.
    if gstatus == "missing" and cid and gh.user_grant_status(cid, expected_login=login).get("authorized"):
        gstatus = "authorized"
        res = {"status": "authorized", "login": login, "client_id": cid,
               "purpose": "reply" if updates_pr is not None else "pr"}

    is_reply = (res.get("purpose") == "reply") or (updates_pr is not None)
    base_state = "sent" if is_reply else "pushed"

    if gstatus == "pending":
        return {
            "grant_status": "pending",
            "state": base_state,
            "updated": is_reply,
            "interval": int(res.get("interval") or 5),
            "wait_seconds": int(res.get("wait_seconds") or res.get("interval") or 5),
            "slow_down": bool(res.get("slow_down")),
            "grant_required": True,
            "device_grant": res.get("flow"),
            "compare_url": curl,
            "compare_fits": fits,
            "repo": repository,
        }
    if gstatus == "expired":
        return {
            "grant_status": "expired",
            "state": base_state,
            "updated": is_reply,
            "grant_required": False,
            "device_grant": None,
            "message": "That one-time code expired. Get a new code, or finish on GitHub instead.",
            "compare_url": curl,
            "compare_fits": fits,
            "repo": repository,
        }
    if gstatus == "denied":
        return {
            "grant_status": "denied",
            "state": base_state,
            "updated": is_reply,
            "grant_required": False,
            "device_grant": None,
            "message": "Permission was cancelled on GitHub. Your change is still saved — get a new code or finish on GitHub.",
            "compare_url": curl,
            "compare_fits": fits,
            "repo": repository,
        }
    if gstatus == "wrong_account":
        got = res.get("got_login") or "another account"
        want = res.get("expected_login") or login
        return {
            "grant_status": "wrong_account",
            "state": base_state,
            "updated": is_reply,
            "grant_required": False,
            "device_grant": None,
            "got_login": got,
            "expected_login": want,
            "message": (
                f"You approved on GitHub as @{got}, but this offer is under @{want}. "
                f"Sign in as @{want} on GitHub and get a new code."
            ),
            "compare_url": curl,
            "compare_fits": fits,
            "repo": repository,
        }
    if gstatus == "missing":
        return {
            "grant_status": "missing",
            "state": base_state,
            "updated": is_reply,
            "grant_required": False,
            "device_grant": None,
            "message": "That code is no longer active. Get a new code, or finish on GitHub instead.",
            "compare_url": curl,
            "compare_fits": fits,
            "repo": repository,
        }
    if gstatus != "authorized":
        return {
            "grant_status": "error",
            "state": base_state,
            "updated": is_reply,
            "error_code": res.get("error") or "github_error",
            "message": res.get("message") or "Could not check GitHub permission right now.",
            "compare_url": curl,
            "compare_fits": fits,
            "repo": repository,
        }

    # Authorized as the verified owner account: continue automatically!
    if is_reply:
        num = int(updates_pr or prow.get("number") or 0)
        reply_text = (preview.get("reply") or "").strip()
        reply_res = (
            _try_post_reply(repository, num, reply_text, login, user_tok)
            if (num > 0 and reply_text) else {"state": "none"}
        )
        return {
            "grant_status": "authorized",
            "state": "sent",
            "updated": True,
            "url": pr_url(repository, num) if num > 0 else None,
            "number": num or None,
            "repo": repository,
            "fork_repo": prow.get("fork_repo"),
            "head_branch": prow.get("head_branch"),
            "head_sha": prow.get("head_sha"),
            "reply": reply_res,
            "grant_required": False,
            "device_grant": None,
        }

    opened = open_pushed_pr(db, preview, prow, start_grant=False, after_fresh_grant=True)
    opened["grant_status"] = "authorized" if opened.get("state") == "sent" else "fallback"
    return opened


def cancel_pr_grant(preview: dict, flow_id: str | None = None) -> dict:
    """Cancel any pending Device Flow for ``preview`` without losing the pushed branch."""
    try:
        cid = upstream_pr_app_client_id(preview.get("repo"))
    except ValueError:
        cid = None
    cancelled = gh.cancel_device_flow(
        flow_id=flow_id or None,
        client_id=cid,
        report_id=preview.get("id"),
    )
    return {"cancelled": bool(cancelled)}


def send_preview(db, preview: dict, yes: bool, *, names=None, paths=None, domain=False) -> dict:
    """Sign off commits as the owner, fork ``feedback.repo`` if needed, push to
    the owner's fork, and open (or update) the pull request."""
    ident = preview["id"]
    repository = preview["repo"]
    updates_pr = preview.get("updates_pr")

    # Idempotency check.
    prior = db.execute("SELECT * FROM sent WHERE id=?", (ident,)).fetchone()
    if prior:
        prow = dict(prior)
        if prow.get("pr_state") == "pushed" and int(prow.get("number") or 0) == 0:
            try:
                found = discover_pr(db, prow)
            except (gh.IntegrationError, ValueError, OSError):
                found = None
            if found and int(found.get("number") or 0) > 0:
                num = int(found["number"])
                return {
                    "state": "sent",
                    "url": pr_url(repository, num),
                    "number": num,
                    "repo": repository,
                    "fork_repo": found.get("fork_repo"),
                    "head_branch": found.get("head_branch"),
                    "head_sha": found.get("head_sha"),
                    "signoff": preview.get("signoff"),
                    "agreement": preview.get("agreement"),
                    "agreement_id": preview.get("agreement_id"),
                    "updated": False,
                }
            # If the owner has since granted permission (or a Device Flow app is
            # configured), complete opening without re-pushing commits.
            try:
                return open_pushed_pr(db, preview, prow, start_grant=bool(yes))
            except (gh.IntegrationError, loam_offline.Offline, ContributionError, ValueError, OSError):
                curl = prow.get("compare_url") or ""
                return _pushed_response(
                    preview, repository, prow.get("fork_repo"),
                    prow.get("head_branch"), prow.get("head_sha"), curl,
                )
        num = int(prow["number"])
        return {
            "state": "sent",
            "url": pr_url(repository, num),
            "number": num,
            "repo": repository,
            "fork_repo": prow.get("fork_repo"),
            "head_branch": prow.get("head_branch"),
            "head_sha": prow.get("head_sha"),
            "signoff": preview.get("signoff"),
            "agreement": preview.get("agreement"),
            "agreement_id": preview.get("agreement_id"),
            "updated": prow.get("pr_state") == "updated",
        }

    if not yes:
        raise ContributionError(
            "show the saved preview and ask the owner before using --yes",
            code="needs_yes",
        )

    if fb.repo() != repository:
        raise ContributionError(
            "the destination changed. Show a fresh preview and ask again.",
            code="changed",
        )

    if not preview.get("github_connected") or not preview.get("signoff") or not preview.get("account"):
        raise ContributionError(
            "GitHub was not connected when this preview was saved. Connect GitHub in "
            "Settings › Connections › GitHub, then prepare a fresh preview so you can "
            "review your account, sign-off, and contributor agreement before sending.",
            code="no_github",
        )

    if not preview.get("agreement") or preview.get("agreement_id") != CLA_ID:
        raise ContributionError(
            f"This preview was saved before the current contributor agreement ({CLA_ID}). "
            "Prepare a fresh preview and show a fresh card so you can review and agree before sending.",
            code="agreement_changed",
        )

    moved = branch_moved_reason(preview)
    if moved:
        raise ContributionError(moved, code="branch_moved")

    bare = prs_repo()
    base_sha = preview["base_sha"]
    head_sha = preview["head_sha"]
    base_branch = preview.get("base_branch") or "main"

    canonical = _tracked_pr_row(db, repository, int(updates_pr)) if updates_pr is not None else None
    prior_base_sha = (
        (preview.get("pr_root_base_sha") or (canonical.get("pr_base_sha") if canonical else None))
        if updates_pr is not None else None
    )

    # Fetch the real upstream target branch right before signing and verify the
    # staged preview carries zero foreign ancestry (catches pre-fix drafts too).
    upstream_sha = fetch_upstream_target(bare, repository, base_branch)
    staged_expected = [
        c["sha"] for c in (preview.get("commits") or [])
        if isinstance(c, dict) and c.get("sha")
    ]
    verify_upstream_ancestry(
        bare,
        upstream_sha,
        base_sha,
        head_sha,
        staged_expected,
        list(preview.get("files") or []),
        repository=repository,
        base_branch=base_branch,
        updates_pr=int(updates_pr) if updates_pr is not None else None,
        prior_base_sha=prior_base_sha,
    )
    if not preview.get("upstream_sha"):
        raise ContributionError(
            "This preview was saved before upstream ancestry verification was added. "
            "Prepare a fresh preview and show a fresh card before sending.",
            code="foreign_ancestry",
        )

    # Re-verify scrub before pushing (defense in depth).
    findings = scan_commits(bare, base_sha, head_sha, names=names, paths=paths, domain=domain)
    if findings:
        raise ContributionError(_format_findings(findings), code="privacy", findings=findings)

    # Resolve live GitHub identity via the single resolver in loam_git_identity.
    try:
        live = git_id.connected_github(org=None)
        user_tok = gh.user_token(org=None)
    except (git_id.IdentityError, gh.IntegrationError) as exc:
        raise ContributionError(str(exc), code="no_github") from None

    live_signoff = format_signoff(live)
    live_agreement = format_agreement(live)
    if (
        live_signoff != preview["signoff"]
        or live_agreement != preview["agreement"]
        or live["login"].lower() != preview["account"].lower()
    ):
        raise ContributionError(
            f"The connected GitHub account changed ({preview['signoff']} → {live_signoff}) "
            "since this preview was saved. Prepare a fresh preview and show a fresh card.",
            code="account_changed",
        )

    # Add author/committer + DCO Signed-off-by + Contributor-agreement right here at "send it".
    signed_sha = signoff_commits(
        bare, base_sha, head_sha, live, live_signoff,
        agreement=live_agreement,
        expected_tree=preview["tree_sha"],
        expected_diff_sha256=preview["diff_sha256"],
    )

    if updates_pr is not None:
        if not canonical or not canonical.get("fork_repo") or not canonical.get("head_branch"):
            raise ContributionError(
                f"tracked pull request #{updates_pr} has no recorded fork branch",
                code="bad_pr",
            )
        fork_repo = canonical["fork_repo"]
        head_branch = canonical["head_branch"]
        created_fork = False
        if head_branch.lower() == base_branch.lower():
            raise ContributionError(
                f"refusing to push to default branch {base_branch}",
                code="bad_branch",
            )
        fork_url = remote_url_for(fork_repo)
        env = _git_env_for_remote(fork_url, user_tok)
        # Strict fast-forward check against remote branch head.
        fetched = _git(bare, "fetch", "--quiet", "--no-tags", fork_url,
                       f"refs/heads/{head_branch}", check=False, env=env, timeout=180)
        if fetched.returncode != 0:
            err = (fetched.stderr or fetched.stdout).replace(user_tok, "***").strip()[:300]
            raise ContributionError(f"could not fetch {fork_repo}:{head_branch}: {err}", code="github_error")
        remote_head = _git(bare, "rev-parse", "FETCH_HEAD^{commit}").stdout.strip()
        if _git(bare, "merge-base", "--is-ancestor", remote_head, signed_sha, check=False).returncode != 0:
            raise ContributionError(
                f"#{updates_pr}'s branch {fork_repo}:{head_branch} is at {remote_head[:10]}, "
                f"which is not an ancestor of {signed_sha[:10]}; nothing was pushed and "
                "nothing here force-pushes. Re-prepare the update on top of the current PR head.",
                code="not_fast_forward",
            )
    else:
        fork_repo, created_fork = _ensure_fork(repository, live["login"], user_tok)
        fork_url = remote_url_for(fork_repo)
        env = _git_env_for_remote(fork_url, user_tok)
        head_branch = _pick_free_branch(
            bare, fork_url, preview["head_branch"], base_branch, signed_sha, env, user_tok
        )
        if head_branch.lower() == base_branch.lower():
            raise ContributionError(
                f"refusing to push to default branch {base_branch}",
                code="bad_branch",
            )

    # Final pre-push gate against the signed tip: the commits GitHub will see
    # (upstream_main..signed_sha) must match the selected commits exactly.
    signed_shas = [
        s.strip()
        for s in _git(bare, "rev-list", "--reverse", f"{base_sha}..{signed_sha}").stdout.splitlines()
        if s.strip()
    ]
    if len(signed_shas) != len(staged_expected):
        raise ContributionError(
            f"Signed commit count ({len(signed_shas)}) did not match the preview ({len(staged_expected)}); "
            "nothing was pushed. Prepare a fresh preview and show a fresh card.",
            code="foreign_ancestry",
        )
    verify_upstream_ancestry(
        bare,
        upstream_sha,
        base_sha,
        signed_sha,
        signed_shas,
        list(preview.get("files") or []),
        repository=repository,
        base_branch=base_branch,
        updates_pr=int(updates_pr) if updates_pr is not None else None,
        prior_base_sha=prior_base_sha,
    )

    push = _git(bare, "push", "--quiet", fork_url, f"{signed_sha}:refs/heads/{head_branch}",
                check=False, env=env, timeout=180)
    if push.returncode != 0:
        err = (push.stderr or push.stdout).replace(user_tok, "***").strip()[:400]
        raise ContributionError(f"pushing {head_branch} to {fork_repo} failed: {err}", code="github_error")

    _git(bare, "update-ref", sent_ref(ident), signed_sha)

    src_commits = list(preview.get("source_commits") or [])
    pids = list(preview.get("patch_ids") or [])

    if updates_pr is not None:
        num = int(updates_pr)
        _git(bare, "update-ref", pr_head_ref(num), signed_sha)
        old_src = _load_json_list(canonical.get("source_commits"))
        old_pids = _load_json_list(canonical.get("patch_ids"))
        merged_src = list(dict.fromkeys(old_src + src_commits))
        merged_pids = list(dict.fromkeys(old_pids + pids))
        with db:
            db.execute(
                "UPDATE sent SET head_sha=?, source_commits=?, patch_ids=?, pr_tip_sha=? WHERE id=?",
                (signed_sha, json.dumps(merged_src), json.dumps(merged_pids), head_sha, canonical["id"]),
            )
            db.execute(
                "INSERT OR REPLACE INTO sent("
                "id, repo, number, title, kind, pr_state, fork_repo, head_branch, base_branch, "
                "head_sha, source_commits, patch_ids, pr_base_sha, pr_tip_sha, fixed"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ident, repository, num, preview["title"], "pr", "updated",
                 fork_repo, head_branch, base_branch, signed_sha,
                 json.dumps(src_commits), json.dumps(pids), base_sha, head_sha, "updated"),
            )
        reply_result = {"state": "none"}
        reply_grant = None
        reply_grant_reason = None
        reply_grant_unavail = None
        reply_text = (preview.get("reply") or "").strip()
        if reply_text:
            reply_result = _try_post_reply(repository, num, reply_text, live["login"], user_tok)
            if reply_result.get("state") == "manual" and reply_result.get("needs_grant"):
                try:
                    cid = upstream_pr_app_client_id(repository)
                except ValueError:
                    cid = None
                reply_grant_reason = reply_result.get("grant_reason") or "missing"
                reply_grant, reply_grant_unavail = _start_grant_safe(
                    cid, live["login"], repository, ident,
                    purpose="reply", reason=reply_grant_reason,
                )
        out_upd = {
            "state": "sent",
            "updated": True,
            "url": pr_url(repository, num),
            "number": num,
            "repo": repository,
            "fork_repo": fork_repo,
            "head_branch": head_branch,
            "head_sha": signed_sha,
            "signoff": live_signoff,
            "agreement": live_agreement,
            "agreement_id": CLA_ID,
            "reply": reply_result,
            "grant_required": bool(reply_grant),
            "device_grant": reply_grant,
            "grant_reason": reply_grant_reason if reply_grant else None,
        }
        if reply_grant_unavail:
            out_upd["grant_unavailable"] = reply_grant_unavail
        return out_upd

    # New PR: open via owner user token (recorded covering installation or
    # stored Device Flow grant). When a Device Flow app is configured and no
    # valid grant exists yet (or the grant expired/was revoked), record the
    # signed-off pushed branch first, then start the one-time grant. Always
    # keep the prefilled compare URL fallback so nothing is ever lost.
    attempt = _try_open_pr(repository, preview, fork_repo, head_branch, base_branch, live["login"], user_tok)
    if attempt["outcome"] == "opened":
        num = int(attempt["number"])
        _record_opened_pr(
            db, ident, repository, num, preview, fork_repo, head_branch,
            base_branch, signed_sha, src_commits, pids, base_sha, head_sha,
        )
        return {
            "state": "sent",
            "updated": False,
            "url": attempt.get("url") or pr_url(repository, num),
            "number": num,
            "author": attempt.get("author") or live["login"],
            "via_grant": attempt.get("source"),
            "repo": repository,
            "fork_repo": fork_repo,
            "created_fork": created_fork,
            "head_branch": head_branch,
            "head_sha": signed_sha,
            "signoff": live_signoff,
            "agreement": live_agreement,
            "agreement_id": CLA_ID,
        }

    # Record pushed branch & prefilled compare URL before attempting Device Flow
    # so even a cancelled/disabled/interrupted grant never loses the signed push.
    curl, _fits = compare_url(repository, base_branch, fork_repo, head_branch,
                              preview["title"], preview["body"])
    with db:
        db.execute(
            "INSERT OR REPLACE INTO sent("
            "id, repo, number, title, kind, pr_state, fork_repo, head_branch, base_branch, "
            "head_sha, source_commits, patch_ids, pr_base_sha, pr_tip_sha, compare_url"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ident, repository, 0, preview["title"], "pr", "pushed",
             fork_repo, head_branch, base_branch, signed_sha,
             json.dumps(src_commits), json.dumps(pids), base_sha, head_sha, curl),
        )

    device_grant = None
    grant_reason = None
    grant_unavail = None
    if attempt["outcome"] == "needs_grant":
        try:
            cid = upstream_pr_app_client_id(repository)
        except ValueError:
            cid = None
        grant_reason = attempt.get("reason") or "missing"
        device_grant, grant_unavail = _start_grant_safe(
            cid, live["login"], repository, ident, purpose="pr", reason=grant_reason,
        )

    return _pushed_response(
        preview, repository, fork_repo, head_branch, signed_sha, curl,
        created_fork=created_fork,
        api_status=attempt.get("status") or None,
        device_grant=device_grant,
        grant_reason=grant_reason,
        grant_unavailable=grant_unavail,
    )


def _load_json_list(raw) -> list[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return [str(x) for x in data if x] if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []


# ---------------------------------------------------------------------------
# Nightly follow-up on tracked pull requests (unauthenticated where possible)
# ---------------------------------------------------------------------------

def follow_pr(db, row: dict, get, notify) -> None:
    """Watch one tracked pull request for discovery, comments, review requests,
    merge or close. Reads public endpoints unauthenticated via ``get``."""
    if row.get("pr_state") == "pushed" and int(row.get("number") or 0) == 0:
        found = discover_pr(db, row, get=get)
        if not found:
            return
        row = found

    number = int(row["number"])
    repository = row["repo"]
    base = f"/repos/{repository}"
    url = pr_url(repository, number)
    pr = get(f"{base}/pulls/{number}")
    if not isinstance(pr, dict) or not pr.get("number"):
        raise ValueError("public pull request unavailable")

    title = " ".join((row.get("title") or pr.get("title") or f"#{number}").split())
    author_id = (pr.get("user") or {}).get("id")
    labels = {v.get("name", "").lower() for v in (pr.get("labels") or []) if isinstance(v, dict)}
    is_merged = bool(pr.get("merged") or pr.get("merged_at") or "merged" in labels)

    if is_merged:
        line = f'Your pull request “{title}” was merged. It will dissolve on your next Loam update carrying it. {url}'
        outcome = notify(line, by="loam-report", key=f"{url}/merged", evidence=url)
        if outcome.startswith("failed"):
            raise ValueError("agent notification pending")
        with db:
            db.execute(
                "UPDATE sent SET pr_state='merged', fixed='merged', "
                "merge_commit_sha=COALESCE(?, merge_commit_sha) WHERE id=?",
                (pr.get("merge_commit_sha"), row["id"]),
            )
        return

    if pr.get("state") == "closed":
        line = f'Your pull request “{title}” was closed without merging; your change stays on this install. {url}'
        outcome = notify(line, by="loam-report", key=f"{url}/closed", evidence=url)
        if outcome.startswith("failed"):
            raise ValueError("agent notification pending")
        with db:
            db.execute("UPDATE sent SET pr_state='closed', fixed='closed' WHERE id=?", (row["id"],))
        return

    # Open PR: inspect issue comments, PR reviews, and inline review comments.
    maintainer_roles = {"MEMBER", "OWNER", "COLLABORATOR"}

    def is_maintainer(item: dict) -> bool:
        user = item.get("user") or {}
        return (
            item.get("author_association") in maintainer_roles
            and user.get("type") != "Bot"
            and user.get("id") != author_id
        )

    last_comment = int(row.get("last_comment") or 0)
    last_review = int(row.get("last_review") or 0)
    last_rcomment = int(row.get("last_review_comment") or 0)
    newest_comment, newest_review, newest_rcomment = last_comment, last_review, last_rcomment
    hit_comment = None
    hit_review = None
    hit_changes = False
    hit_rcomment = None

    if pr.get("comments"):
        page = 1
        while True:
            batch = get(f"{base}/issues/{number}/comments?per_page=100&page={page}")
            if not isinstance(batch, list):
                break
            for item in batch:
                cid = int(item["id"])
                if cid <= last_comment:
                    continue
                newest_comment = max(newest_comment, cid)
                if is_maintainer(item):
                    hit_comment = cid
            if len(batch) < 100:
                break
            page += 1

    page = 1
    while True:
        batch = get(f"{base}/pulls/{number}/reviews?per_page=100&page={page}")
        if not isinstance(batch, list):
            break
        for item in batch:
            rid = int(item["id"])
            if rid <= last_review:
                continue
            newest_review = max(newest_review, rid)
            state = (item.get("state") or "").upper()
            has_body = bool((item.get("body") or "").strip())
            if is_maintainer(item) and (state == "CHANGES_REQUESTED" or has_body or state == "APPROVED"):
                hit_review = rid
                if state == "CHANGES_REQUESTED":
                    hit_changes = True
        if len(batch) < 100:
            break
        page += 1

    if pr.get("review_comments"):
        page = 1
        while True:
            batch = get(f"{base}/pulls/{number}/comments?per_page=100&page={page}")
            if not isinstance(batch, list):
                break
            for item in batch:
                rcid = int(item["id"])
                if rcid <= last_rcomment:
                    continue
                newest_rcomment = max(newest_rcomment, rcid)
                if is_maintainer(item):
                    hit_rcomment = rcid
            if len(batch) < 100:
                break
            page += 1

    if hit_changes and hit_review:
        line = (f'A maker asked for a change on your pull request “{title}” '
                f'(brief `Updates #{number}` to revise it). {url}#pullrequestreview-{hit_review}')
        key = f"{url}/review/{hit_review}"
    elif hit_review:
        line = f'A maker reviewed your pull request “{title}”. {url}#pullrequestreview-{hit_review}'
        key = f"{url}/review/{hit_review}"
    elif hit_rcomment:
        line = f'A maker commented on your pull request “{title}”. {url}#discussion_r{hit_rcomment}'
        key = f"{url}/rcomment/{hit_rcomment}"
    elif hit_comment:
        line = f'A maker replied to your pull request “{title}”. {url}#issuecomment-{hit_comment}'
        key = f"{url}/comment/{hit_comment}"
    else:
        line = key = None

    if line:
        outcome = notify(line, by="loam-report", key=key, evidence=url)
        if outcome.startswith("failed"):
            raise ValueError("agent notification pending")

    with db:
        db.execute(
            "UPDATE sent SET last_comment=max(last_comment,?), "
            "last_review=max(COALESCE(last_review,0),?), "
            "last_review_comment=max(COALESCE(last_review_comment,0),?) "
            "WHERE id=?",
            (newest_comment, newest_review, newest_rcomment, row["id"]),
        )


# ---------------------------------------------------------------------------
# Dissolving merged contributions during `loam update`
# ---------------------------------------------------------------------------

def _merges_are_clean(repo: Path, target_ref: str) -> bool:
    """True when every merge commit in ``target_ref..HEAD`` equals its clean
    automatic 3-way merge tree (so dropping a dissolved commit and replaying
    remaining local commits cannot discard a hand-resolved merge edit)."""
    merges = [
        ln.strip()
        for ln in _git(repo, "rev-list", "--merges", f"{target_ref}..HEAD", check=False).stdout.splitlines()
        if ln.strip()
    ]
    for msha in merges:
        parents = _git(repo, "rev-list", "--parents", "-n", "1", msha, check=False).stdout.split()[1:]
        if len(parents) != 2:
            return False
        mt = _git(repo, "merge-tree", "--write-tree", "--no-messages", parents[0], parents[1], check=False)
        if mt.returncode != 0:
            return False
        auto_tree = (mt.stdout.splitlines() or [""])[0].strip()
        actual_tree = _git(repo, "rev-parse", f"{msha}^{{tree}}", check=False).stdout.strip()
        if auto_tree != actual_tree:
            return False
    return True


def _upstream_patch_ids(repo: Path, target_ref: str) -> tuple[set[str], set[str]]:
    """``(u3_ids, u0_ids)`` stable patch-ids of all non-merge commits in
    ``HEAD..target_ref`` (with default 3-line context and with 0-line context
    for commits rebased beside adjacent upstream edits)."""
    shas = [
        ln.strip()
        for ln in _git(repo, "rev-list", "--no-merges", f"HEAD..{target_ref}", check=False).stdout.splitlines()
        if ln.strip()
    ]
    u3: set[str] = set()
    u0: set[str] = set()
    for sha in shas:
        d3 = _git(repo, "diff", "--no-color", "--no-ext-diff", f"{sha}^", sha, check=False).stdout
        p3 = patch_id_of_diff(d3, repo)
        if p3:
            u3.add(p3)
        d0 = _git(repo, "diff", "--unified=0", "--no-color", "--no-ext-diff", f"{sha}^", sha, check=False).stdout
        p0 = patch_id_of_diff(d0, repo)
        if p0:
            u0.add(p0)
    return u3, u0


def _nontrivial_u0_diff(diff_u0: str) -> bool:
    """True when a zero-context diff changes at least one substantive line,
    avoiding accidental collisions on lone braces or blank lines."""
    for ln in diff_u0.splitlines():
        if (ln.startswith("+") and not ln.startswith("+++")) or (
            ln.startswith("-") and not ln.startswith("---")
        ):
            if len("".join(ln[1:].split())) >= 6:
                return True
    return False


def _tracked_pr_rows_active() -> list[dict]:
    db_path = lc.STATE / "reports" / "reports.sqlite3"
    if not db_path.is_file():
        return []
    try:
        import loam_report_delivery as delivery  # noqa: PLC0415
        with closing(delivery.database()) as db:
            rows = db.execute(
                "SELECT id, number, pr_state, source_commits, patch_ids, pr_base_sha, pr_tip_sha "
                "FROM sent WHERE kind='pr' AND dissolved_in IS NULL "
                "AND COALESCE(pr_state,'') != 'updated'"
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception:  # noqa: BLE001 -- updater never fails on reports DB issues
        return []


def _simulate_replay(repo: Path, target_ref: str, keep: list[str]) -> list[str]:
    """Simulate replaying ``keep`` onto ``target_ref`` without touching the
    working tree. Returns conflicting file paths (empty when clean)."""
    cur_tree = _git(repo, "rev-parse", f"{target_ref}^{{tree}}").stdout.strip()
    for sha in keep:
        parent_res = _git(repo, "rev-parse", "--verify", "--quiet", f"{sha}^", check=False)
        if parent_res.returncode != 0:
            return ["(root commit)"]
        parent_sha = parent_res.stdout.strip()
        mt = _git(
            repo, "merge-tree", "--write-tree", "--name-only", "--no-messages",
            f"--merge-base={parent_sha}", cur_tree, sha, check=False,
        )
        if mt.returncode == 0:
            cur_tree = (mt.stdout.splitlines() or [cur_tree])[0].strip()
        elif mt.returncode == 1:
            return [ln for ln in mt.stdout.splitlines()[1:] if ln.strip()] or ["(conflict)"]
        else:
            return ["(merge-tree error)"]
    return []


def dissolve_plan(repo: Path, target_ref: str) -> dict:
    """Detect local non-merge commits in ``target_ref..HEAD`` whose content is
    already present in ``target_ref`` (e.g. a rebased contribution that shipped
    in this release).

    Returns ``{"dissolve": False}`` when no commit dissolves (caller performs
    a normal ``git merge``), or ``{"dissolve": True, "dissolved": [...],
    "keep": [...], "conflicts": [...], "pr_ids": [...]}``.
    """
    cherry = _git(
        repo, "rev-list", "--reverse", "--no-merges", "--cherry-mark",
        "--right-only", f"{target_ref}...HEAD", check=False,
    )
    if cherry.returncode != 0:
        return {"dissolve": False}
    local_order: list[str] = []
    dissolved: set[str] = set()
    for ln in cherry.stdout.splitlines():
        if len(ln) > 1 and ln[0] in ("=", "+"):
            sha = ln[1:].strip()
            local_order.append(sha)
            if ln[0] == "=":
                dissolved.add(sha)
    if not local_order:
        return {"dissolve": False}

    local_set = set(local_order)
    target_tree = _git(repo, "rev-parse", f"{target_ref}^{{tree}}", check=False).stdout.strip()
    pr_ids: list[str] = []

    # Check zero-context patch-ids for commits rebased right beside an adjacent
    # upstream line edit (where default `-U3` context in `--cherry-mark` differs
    # and plain `git merge-tree` would stop on a conflict).
    tracked = _tracked_pr_rows_active()
    closed_commits = {
        s for row in tracked if row.get("pr_state") == "closed"
        for s in _load_json_list(row.get("source_commits"))
    }
    up_ids: tuple[set[str], set[str]] | None = None

    def get_up_ids() -> tuple[set[str], set[str]]:
        nonlocal up_ids
        if up_ids is None:
            up_ids = _upstream_patch_ids(repo, target_ref)
        return up_ids

    for sha in local_order:
        if sha in dissolved or sha in closed_commits:
            continue
        d0 = _git(repo, "diff", "--unified=0", "--no-color", "--no-ext-diff", f"{sha}^", sha, check=False).stdout
        if not d0.strip() or not _nontrivial_u0_diff(d0):
            continue
        p0 = patch_id_of_diff(d0, repo)
        if p0 and p0 in get_up_ids()[1]:
            dissolved.add(sha)

    # Check tracked PR contributions (handles multi-commit PRs squashed upstream
    # or rebased alongside other commits in the release).
    for row in tracked:
        srcs = [s for s in _load_json_list(row.get("source_commits")) if s in local_set]
        if not srcs:
            continue
        if all(s in dissolved for s in srcs):
            pr_ids.append(row["id"])
            continue
        # Only use tracked-PR matching when not explicitly closed without merging.
        if row.get("pr_state") == "closed":
            continue
        matched = False
        pids = _load_json_list(row.get("patch_ids"))
        if pids:
            u3_set, u0_set = get_up_ids()
            all_up = u3_set | u0_set
            # Combined PR patch-id is recorded first (u3, then u0).
            if any(pid in all_up for pid in pids[:2]):
                matched = True
        if not matched and len(srcs) >= 1:
            # Check whether applying the combined local change onto target_ref is a no-op.
            first_parent = _git(repo, "rev-parse", "--verify", "--quiet", f"{srcs[0]}^", check=False).stdout.strip()
            last_sha = srcs[-1]
            if first_parent:
                orig_diff = _git(repo, "diff", "--no-color", "--no-ext-diff", first_parent, last_sha, check=False).stdout
                if orig_diff.strip():
                    mt = _git(
                        repo, "merge-tree", "--write-tree", "--no-messages",
                        f"--merge-base={first_parent}", target_ref, last_sha, check=False,
                    )
                    if mt.returncode == 0 and (mt.stdout.splitlines() or [""])[0].strip() == target_tree:
                        matched = True
                    else:
                        u3_set, u0_set = get_up_ids()
                        cpid3 = patch_id_of_diff(orig_diff, repo)
                        d0_comb = _git(repo, "diff", "--unified=0", "--no-color", "--no-ext-diff",
                                       first_parent, last_sha, check=False).stdout
                        cpid0 = patch_id_of_diff(d0_comb, repo)
                        if (cpid3 and cpid3 in u3_set) or (cpid0 and cpid0 in u0_set):
                            matched = True
        if matched:
            dissolved.update(srcs)
            pr_ids.append(row["id"])

    # Also detect exact whole-tree convergence when all local changes together
    # are non-empty relative to merge-base and already present verbatim in target_ref
    # (e.g. a single fix landed squashed inside an upstream release commit).
    if not dissolved:
        mb = _git(repo, "merge-base", "HEAD", target_ref, check=False).stdout.strip()
        if mb:
            mb_tree = _git(repo, "rev-parse", f"{mb}^{{tree}}", check=False).stdout.strip()
            head_tree = _git(repo, "rev-parse", "HEAD^{tree}", check=False).stdout.strip()
            if mb_tree and head_tree and head_tree != mb_tree:
                mt = _git(repo, "merge-tree", "--write-tree", "--no-messages",
                          "HEAD", target_ref, check=False)
                if mt.returncode == 0 and (mt.stdout.splitlines() or [""])[0].strip() == target_tree:
                    dissolved.update(local_order)
                    for row in tracked:
                        srcs = [s for s in _load_json_list(row.get("source_commits")) if s in local_set]
                        if srcs and row["id"] not in pr_ids:
                            pr_ids.append(row["id"])

    if not dissolved:
        return {"dissolve": False}

    # Never drop a hand-edited merge commit.
    if not _merges_are_clean(repo, target_ref):
        return {"dissolve": False}

    keep = [s for s in local_order if s not in dissolved]
    conflicts = _simulate_replay(repo, target_ref, keep) if keep else []
    return {
        "dissolve": True,
        "dissolved": [s for s in local_order if s in dissolved],
        "keep": keep,
        "conflicts": conflicts,
        "pr_ids": pr_ids,
    }


def apply_dissolve(repo: Path, target_ref: str, plan: dict) -> tuple[str, int, int]:
    """Build the post-dissolution history in git's object database, then move
    ``HEAD`` atomically via ``git reset --hard`` (or ``checkout --detach``).
    Returns ``(new_head_sha, dissolved_count, kept_count)``."""
    target_sha = _git(repo, "rev-parse", f"{target_ref}^{{commit}}").stdout.strip()
    parent = target_sha
    kept = 0
    for sha in plan.get("keep") or []:
        parent_sha = _git(repo, "rev-parse", f"{sha}^").stdout.strip()
        parent_tree = _git(repo, "rev-parse", f"{parent}^{{tree}}").stdout.strip()
        mt = _git(
            repo, "merge-tree", "--write-tree", "--no-messages",
            f"--merge-base={parent_sha}", parent_tree, sha, check=False,
        )
        if mt.returncode != 0:
            raise ContributionError(f"conflict while replaying local commit {sha[:10]}", code="conflict")
        new_tree = (mt.stdout.splitlines() or [""])[0].strip()
        if new_tree == parent_tree:
            # Became empty once dissolved commits were absorbed into target.
            continue
        an, ae, ad = _source_author(repo, sha)
        msg = _git(repo, "show", "-s", "--format=%B", sha).stdout
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": an,
            "GIT_AUTHOR_EMAIL": ae,
            "GIT_COMMITTER_NAME": an,
            "GIT_COMMITTER_EMAIL": ae,
        }
        if ad:
            env["GIT_AUTHOR_DATE"] = ad
        parent = _git(repo, "commit-tree", new_tree, "-p", parent, input_text=msg, env=env).stdout.strip()
        kept += 1

    on_branch = _git(repo, "symbolic-ref", "-q", "--short", "HEAD", check=False).returncode == 0
    if on_branch:
        _git(repo, "reset", "--quiet", "--hard", parent)
    else:
        _git(repo, "checkout", "--quiet", "--detach", parent)
    return parent, len(plan.get("dissolved") or []), kept


def mark_dissolved(pr_ids: list[str], version: str) -> None:
    if not pr_ids:
        return
    try:
        import loam_report_delivery as delivery  # noqa: PLC0415
        with closing(delivery.database()) as db, db:
            for pid in pr_ids:
                db.execute(
                    "UPDATE sent SET dissolved_in=? WHERE id=? AND dissolved_in IS NULL",
                    (version, pid),
                )
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# Human-readable CLI preview formatting
# ---------------------------------------------------------------------------

def show_pr(preview: dict) -> str:
    removed = preview.get("removed") or {}
    taken = ("Taken out: " + "; ".join(f"{what} ({n})" for what, n in sorted(removed.items()))
             + ".") if removed else "Nothing personal was found to take out."
    upd = preview.get("updates_pr")
    header = (f"Update pull request #{upd} on {preview['repo']}:"
              if upd else f"Pull request to {preview['repo']} ({preview.get('base_branch', 'main')}):")
    lines = [header, "", f"Title: {preview['title']}"]
    lines.append(f"Base: {preview.get('base_label') or preview.get('base_sha', '')[:10]} → {preview.get('base_branch', 'main')}")
    lines.append(f"Branch: {preview.get('head_branch')} ({preview.get('head_sha', '')[:10]}, unsigned)")
    if preview.get("github_connected") and preview.get("account"):
        lines.append(f"Account: @{preview['account']}")
        if preview.get("will_create_fork") and not upd:
            lines.append(f"Fork: creates a public fork {preview.get('fork_repo')} under @{preview['account']} the first time.")
        elif preview.get("fork_repo"):
            lines.append(f"Fork: {preview['fork_repo']}")
    else:
        lines.append("Account: GitHub is not connected (connect in Settings › Connections › GitHub, or use `loam report bug --patch`).")
    lines.extend(["", preview.get("body") or "", ""])
    if preview.get("reply"):
        lines.extend(["Review reply:", preview["reply"], ""])
    commits = preview.get("commits") or []
    gh_c = preview.get("github_commits")
    gh_f = preview.get("github_files")
    if isinstance(gh_c, int) and isinstance(gh_f, int):
        lines.append(
            f"GitHub will see: {gh_c} {'commit' if gh_c == 1 else 'commits'}, "
            f"{gh_f} {'file' if gh_f == 1 else 'files'} "
            f"(against {preview['repo']}:{preview.get('base_branch', 'main')})"
        )
    lines.append(f"Commits ({len(commits)}, no sign-off or agreement yet):")
    for c in commits:
        lines.append(f"  - {c['subject']}")
    files = preview.get("files") or []
    lines.extend([
        "",
        f"Diff ({len(files)} file(s), +{preview.get('insertions', 0)} −{preview.get('deletions', 0)}):",
        "```diff",
        (preview.get("diff") or "").rstrip("\n"),
        "```",
        "",
        taken,
        "Commit messages, paths, and added lines checked — nothing personal found.",
        "",
    ])
    if preview.get("signoff"):
        lines.append(f"Sign-off added when you say yes: {preview['signoff']}")
        if preview.get("agreement"):
            lines.append(f"Agreement added when you say yes: {preview['agreement']}")
        lines.append(preview.get("agreement_note") or preview.get("signoff_note") or SIGN_OFF_NOTE)
        agr_url = preview.get("agreement_url") or pr_terms.agreement_url(
            preview.get("repo") or "loamhq/loam", preview.get("base_branch") or "main", web_base=gh.WEB
        )
        lines.append(f"Full agreement (CLA {preview.get('agreement_version') or CLA_VERSION}, {preview.get('agreement_date') or CLA_DATE}): {agr_url}")
        lines.append("")
        lines.append(f"Send it? On approval, run `loam report send {preview['id']} --yes` (or tap Send on the card).")
    else:
        lines.append("Connect GitHub first, then prepare a fresh preview so you can review your account, sign-off, and contributor agreement.")
        lines.append("Without GitHub, `loam report bug --patch` sends a scrubbed patch through the relay.")
    lines.append(f"Saved preview: {preview['id']}")
    lines.append("")
    lines.append("Offer this pull request in a thread using Loam's ready card "
                 "(paste verbatim; do not draw your own card or visual):")
    lines.append(preview.get("card") or fb.card_fence(preview["id"], preview.get("topic")))
    return "\n".join(lines)
