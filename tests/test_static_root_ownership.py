"""ensure_static_roots must chown every intermediate directory it creates under
ai-labs (such as commons/ when creating commons/www/) and repair any existing
static root or intermediate directory under ai-labs left root-owned.

Run: python3 tests/test_static_root_ownership.py
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

loader = importlib.machinery.SourceFileLoader("gen_deploy", str(ROOT / "bin" / "gen-deploy"))
spec = importlib.util.spec_from_loader("gen_deploy", loader)
gen_deploy = importlib.util.module_from_spec(spec)
loader.exec_module(gen_deploy)

fails = 0


def check(label, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {label:64} {got!r}"[:220]
          + ("" if ok else f"\n      wanted {want!r}"))


scratch = Path(tempfile.mkdtemp(prefix="loam-static-root-own-"))
try:
    ai_labs = scratch / "agents"
    ai_labs.mkdir()
    commons = ai_labs / "commons"
    www = commons / "www"

    USER_UID, USER_GID = 1001, 1001
    fake_owners: dict[Path, tuple[int, int]] = {ai_labs: (USER_UID, USER_GID)}
    chown_calls: list[tuple[Path, int, int]] = []

    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        st = real_stat(path, *args, **kwargs)
        p = Path(path)
        if p in fake_owners:
            uid, gid = fake_owners[p]
            return SimpleNamespace(st_uid=uid, st_gid=gid, st_mode=st.st_mode)
        return SimpleNamespace(st_uid=0, st_gid=0, st_mode=st.st_mode)

    def fake_chown(path, uid, gid):
        p = Path(path)
        chown_calls.append((p, uid, gid))
        fake_owners[p] = (uid, gid)

    with (
        mock.patch.object(gen_deploy.dep, "AI_LABS", ai_labs),
        mock.patch.object(gen_deploy.dep, "static_roots", return_value=[www]),
        mock.patch("os.stat", side_effect=fake_stat),
        mock.patch("os.chown", side_effect=fake_chown),
    ):
        # 1. Fresh install: neither commons/ nor commons/www/ exists yet.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            gen_deploy.ensure_static_roots(dry=False)

        check("fresh: commons/ created", commons.is_dir(), True)
        check("fresh: commons/www/ created", www.is_dir(), True)
        check("fresh: chowned commons/ and commons/www/ to run-as user",
              chown_calls, [(commons, USER_UID, USER_GID), (www, USER_UID, USER_GID)])
        check("fresh: commons/ owned by run-as user",
              fake_owners.get(commons), (USER_UID, USER_GID))

        # 2. Existing install with root-owned commons/ (the 2026-11-19 bug).
        fake_owners[commons] = (0, 0)
        fake_owners[www] = (USER_UID, USER_GID)
        chown_calls.clear()

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            gen_deploy.ensure_static_roots(dry=True)
        check("repair dry-run: no chown performed", chown_calls, [])
        check("repair dry-run: reports would chown commons/",
              f"would chown {commons}" in buf.getvalue(), True)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            gen_deploy.ensure_static_roots(dry=False)
        check("repair live: chowned only commons/",
              chown_calls, [(commons, USER_UID, USER_GID)])
        check("repair live: commons/ now owned by run-as user",
              fake_owners.get(commons), (USER_UID, USER_GID))
        check("repair live: reports chowned commons/",
              f"chowned {commons}" in buf.getvalue(), True)

        # 3. Clean install: second run is a no-op.
        chown_calls.clear()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            gen_deploy.ensure_static_roots(dry=False)
        check("idempotent: no chown on clean install", chown_calls, [])

    # 4. Home directory traversal repair on existing installs (`loam update` / `gen-deploy`).
    fake_home = scratch / "home"
    fake_home.mkdir()
    ssh_dir = fake_home / ".ssh"
    ssh_dir.mkdir()
    secret_file = ssh_dir / "id_ed25519"
    secret_file.write_text("key\n", encoding="utf-8")
    os.chmod(ssh_dir, 0o700)
    os.chmod(secret_file, 0o600)
    os.chmod(fake_home, 0o750)

    with mock.patch.object(gen_deploy.dep.lc, "HOME", fake_home):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            changed = gen_deploy.ensure_home_traversable(dry=True)
        check("home repair dry-run: reports change needed", changed, True)
        check("home repair dry-run: prints would chmod", f"would chmod {fake_home}" in buf.getvalue(), True)
        check("home repair dry-run: leaves 0750 untouched", oct(os.stat(fake_home).st_mode & 0o777), "0o750")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            changed = gen_deploy.ensure_home_traversable(dry=False)
        check("home repair live (0750): reports changed", changed, True)
        check("home repair live (0750): opens home to 0755", oct(os.stat(fake_home).st_mode & 0o777), "0o755")
        check("home repair live (0750): leaves .ssh at 0700", oct(os.stat(ssh_dir).st_mode & 0o777), "0o700")
        check("home repair live (0750): leaves file inside home at 0600",
              oct(os.stat(secret_file).st_mode & 0o777), "0o600")

        # Idempotent when already 0755.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            changed = gen_deploy.ensure_home_traversable(dry=False)
        check("home repair idempotent (0755): no change", (changed, buf.getvalue()), (False, ""))

        # Repairs 0700 as well (Debian 13 HOME_MODE).
        os.chmod(fake_home, 0o700)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            changed = gen_deploy.ensure_home_traversable(dry=False)
        check("home repair live (0700): opens home to 0755",
              (changed, oct(os.stat(fake_home).st_mode & 0o777)), (True, "0o755"))

        # Leaves already-traversable home (e.g. 0711) alone.
        os.chmod(fake_home, 0o711)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            changed = gen_deploy.ensure_home_traversable(dry=False)
        check("home repair (0711): traversable by others left alone",
              (changed, oct(os.stat(fake_home).st_mode & 0o777)), (False, "0o711"))
finally:
    shutil.rmtree(scratch, ignore_errors=True)

print(f"\nFAILURES: {fails}")
sys.exit(1 if fails else 0)
