# Contributing to Loam

Thank you for wanting to make Loam better. This guide is for people and for the coding agents working with them.

**Read [VISION.md](VISION.md) first.** Loam has a strong point of view, and it settles most questions before any code is written: above all, that the core is small on purpose, and that agents are given information and trusted, not handed rules.

## Before you write code

**Could it be a plugin?** Usually, yes. Build it as one ([docs/plugins.md](docs/plugins.md)), and share it in the Market if others would want it. If a plugin cannot do it because Loam lacks a place for it to attach, that missing seam is a welcome contribution: open an issue for it.

**Is it already here?** Search open and closed issues, pull requests, and the code. If someone has raised it, add to their issue instead of opening another.

**Issue or pull request?** Ask one question: *would Loam behave or feel any different, beyond the bug going away?*

- **No:** it is a fix. Send a pull request. A crash, a typo, a failing test, something plainly broken. Making Loam faster with nothing else different is a fix too, with numbers from before and after.
- **Yes:** open an issue first. Describe the problem rather than the solution, and wait for a yes before writing code. Finished code for a change nobody agreed to is the work most likely to be turned away, however good it is.

A fix stays a fix only while it stays small in what it changes. New words on screen, a plugin contract that works differently, or a rewrite of how something works make it a *yes*, even when it starts from a bug.

**A bug you can't fix** goes as an issue: what happened, and how to make it happen again on Loam as it ships, not on something changed on your own install. If you can't make it happen again yet, wait until you can.

**Every provider.** A fix for one provider's bug is complete. New behaviour works on every provider, or says why it can't.

**One thing at a time.** Put related small fixes in one pull request, and let it land before sending the next.

## Getting it running and running the tests

- **Web app preview (`app/`).** Needs Node 22 or newer and has zero npm
  dependencies. Run `npm start` in `app/` and open
  `http://localhost:8080/?threads=fixture` for a self-contained design preview
  using synthetic sample data. Run the app's tests with `npm test` in `app/`.
- **Runtime test suite (`tests/`).** Run `python3 tests/run-all` from the
  repository root. The suite is sealed and offline: each test file gets its own
  temporary scratch install ([tests/README.md](tests/README.md)). It needs
  Python 3.11+ with `pyyaml`, `cryptography` and `uv` (plus Node 22+ for
  `test_app.py`), and `mcp/.venv` built from `mcp/requirements.txt` for the MCP
  server tests (`test_files_server.py`, `test_move_symlink.py`,
  `test_delete_symlink.py`):
  ```sh
  python3 -m pip install pyyaml cryptography uv
  uv venv mcp/.venv
  uv pip install --python mcp/.venv/bin/python -r mcp/requirements.txt
  ```
  `tests/test_schedule.py` starts a private systemd user manager
  (`tests/private_systemd.py`) on Linux systems with systemd and never touches
  your running units; where a host cannot run a private user manager (such as
  GitHub's hosted runner), it skips visibly.
- **Developing the full runtime.** Today the full runtime needs a Linux server;
  the simplest place to develop Loam end-to-end is a running Loam install, by
  asking its engineer.

## The bar

Every pull request meets the same craft Loam's own engineer works to:

- **One purpose** per pull request.
- **Evidence in the description:** state what must be true after the change and
  how you checked it (exact commands and their results).
- **Tests:** add or update tests for what changed, and keep `python3 tests/run-all`
  and `npm test` in `app/` green.
- **Screenshots for changed screens:** include real screenshots of every changed
  screen on **phone and desktop**, in **light and dark**, captured from the
  sample-data preview (`?threads=fixture`).
- **Providers:** work across Claude Code, Codex, Antigravity and OpenCode, or
  state plainly which providers you could not test.
- **Docs and map:** update the relevant library page in `docs/library/skills/`
  when user- or agent-visible behavior changes, and keep
  [ARCHITECTURE.md](ARCHITECTURE.md) current if you add or remove a module or
  shipped plugin.
- **Contracts:** if you change a plugin seam, `app/public/loam.d.ts`, a broker
  `/v1` route, a vault/workspace file format, or the update path, call it out
  explicitly and say what happens to installs on the previous version.
- **Nothing personal:** no real names, email addresses, hosts, keys or captured
  sessions from a real install. All fixtures must be synthetic.
- **Sign-off and contributor agreement:** every commit in a pull request carries
  a `Signed-off-by:` line (DCO 1.1) and a `Contributor-agreement: CLA-1.0` line
  from its author (see [Terms](#terms) below). Only the human contributor may
  add these — an AI agent never agrees for a person.

## How to send a change

- **Pull request (recommended):** fork `loamhq/loam`, read [CLA.md](CLA.md)
  (version 1.0), commit your changes with both your DCO sign-off and
  contributor agreement, and open a pull request against `main`:
  ```sh
  git commit -s --trailer "Contributor-agreement: CLA-1.0 $(git config user.name) <$(git config user.email)>"
  ```
  To add both trailers to existing commits on your branch:
  ```sh
  git rebase --signoff --exec 'git commit --amend --no-edit --trailer "Contributor-agreement: CLA-1.0 $(git config user.name) <$(git config user.email)>"' origin/main
  ```
- **From a running Loam install:** your agents do the git work and show you an
  approval card in chat before anything leaves your server:
  1. Connect GitHub in **Settings › Connections › GitHub** (if you haven't
     already).
  2. Ask your agent to offer the fix to Loam. Your install's engineer puts that
     one change on a clean branch from the running release, checks it for
     personal details (stopping if any appear), runs the tests, and prepares an
     unsigned preview (`loam report pr`).
  3. Review the card in chat — what it says, what changes, what was taken out,
     and the contributor agreement ([CLA.md](CLA.md), readable right inside the
     card, with the exact `Signed-off-by:` and `Contributor-agreement: CLA-1.0`
     lines in **Details**). Nothing is signed or pushed until you tap **Send**.
  4. Tap **Send**. Loam signs the commits in your name, makes a copy of Loam
     under your GitHub account the first time, and pushes the branch.
  5. **The first time only:** the card shows a short code (**Allow once on
     GitHub**) so GitHub lets Loam open pull requests to Loam under your own
     name (never a bot's) and nothing else. Enter the code on GitHub and Loam
     opens the pull request on its own. Every later **Send** (and any reply on
     an update) goes straight through unless that permission expires or is
     removed.
  6. If you cancel that step or GitHub refuses it, your branch is already saved
     — tap **Finish on GitHub** on the card to open it there, and Loam follows
     it from then on.

  Without GitHub connected, the card offers to connect it, or your agent can
  send a scrubbed fix inside a bug report (`loam report bug --patch`, see
  [docs/library/skills/loam-filing-a-bug-or-feature/SKILL.md](docs/library/skills/loam-filing-a-bug-or-feature/SKILL.md)).

## What happens next

1. Automated checks run on your pull request (the runtime suite, the app suite,
   and the commit sign-off and contributor agreement check).
2. A maintainer reads the change — security first, because merged code runs
   with full host access on every install — and walks any UI change on phone
   and desktop.
3. The project owner decides whether to accept, ask for changes, or decline.
4. **If accepted:** the maintainers rebase, resolve conflicts, test, and land the change with **you kept as author**, so you do not have to chase `main`. When a pull request is nearly there, we may finish the last small part ourselves rather than send it back, still with you as author.
5. **If declined:** we tell you why, and point you to the plugin route when that
   fits better.

## Terms

Loam is free software under the GNU Affero General Public License, version 3
only (AGPL-3.0-only, see [LICENSE](LICENSE)).

Contributions require agreeing to the
[Loam Individual Contributor License Agreement, version 1.0](CLA.md). In plain
words: you keep ownership of your work. It ships in Loam under the AGPL. You
also give the project's owner the right to license it under other terms in the
future, without asking you again. Every version already published under the
AGPL stays available under the AGPL.

Every commit in a pull request to `loamhq/loam` must carry two trailer lines in
its final trailer block, placed there by the human contributor (never by an AI
agent on a person's behalf):

- `Signed-off-by: Your Name <you@example.com>` (`git commit -s`), certifying
  the [Developer Certificate of Origin 1.1](DCO) — that you have the right to
  submit the work.
- `Contributor-agreement: CLA-1.0 Your Name <you@example.com>` (email matching
  the commit's author), recording your agreement to version 1.0 of
  [CLA.md](CLA.md) (including its copyright and patent licence grants).

The automated check verifies both lines on pull requests (commits authored by
the project owner, the maintainers' install engineer, or the repository bot on
maintainer pull requests are exempt; commits landing on a Loam install's own
local `main` branch need neither trailer).

Participation in this repository follows our [Code of Conduct](CODE_OF_CONDUCT.md).

---

For how the maintainers' install lands changes and cuts signed releases, see
[docs/maintainers.md](docs/maintainers.md). To report a security vulnerability
privately, see [SECURITY.md](SECURITY.md).
