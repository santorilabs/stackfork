#!/usr/bin/env python3
"""
stackfork: Shared, config-driven live stateful world forker on Modal or E2B.
Zero per-app Python code. Each repo defines its stack in a declarative world.json.

Commands:
  stackfork setup <world.json> [--repo <path>]
  stackfork run     <world.json> [--repo <path>] [--parallel N] [--max-concurrency M]
                   [--timeout S] [--rebuild] [--no-auto-setup]
                   [--each LABEL::CMD ...] [-- <shell command>]
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import io
import json
import math
import os
import pathlib
import re
import shlex
import signal
import subprocess
import sys
import tarfile
import threading
import time
import uuid

from .providers import RATES, build_failed_line, get_provider, provider_name  # noqa: F401

CACHE_DIR = pathlib.Path(os.environ.get("STACKFORK_CACHE_DIR", pathlib.Path.home() / ".cache" / "stackfork"))
STATE_DIR = CACHE_DIR / "state"
LOGS_DIR = CACHE_DIR / "logs"
MAX_SNAP_AGE_S = 6 * 86400  # Modal memory snapshots expire after 7 days

REDACT = [
    (re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+"), "[redacted]"),
    (re.compile(r"sb_(secret|publishable)_[\w-]+"), "[redacted]"),
    # a name that ends in key, secret, token or password (StrictHostKeyChecking=no stays)
    (re.compile(r"(?i)\b([A-Z0-9_]*(KEY|SECRET|TOKEN|PASSWORD)S?)=\S+"), r"\1=[redacted]"),
    (re.compile(r"(?i)\b(postgres(ql)?|mysql|redis|mongodb(\+srv)?|amqp)://[^@\s/]+@"), r"\1://[redacted]@"),
    (re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"), "[redacted]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "[redacted]"),
    (re.compile(r"\bsk-(ant-)?[A-Za-z0-9_-]{20,}"), "[redacted]"),
    (re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"), "[redacted]"),
    (re.compile(r"\b(sk|rk|pk)_(live|test)_[A-Za-z0-9]{10,}"), "[redacted]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "[redacted]"),
    (re.compile(r"(?i)(authorization:\s*(bearer|basic)\s+)\S+"), r"\1[redacted]"),
]

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_SANDBOXES: set = set()  # (provider, machine) pairs


def _register_sb(provider, sb):
    with _ACTIVE_LOCK:
        _ACTIVE_SANDBOXES.add((provider, sb))


def _unregister_sb(provider, sb):
    with _ACTIVE_LOCK:
        _ACTIVE_SANDBOXES.discard((provider, sb))


def _cleanup_all_sandboxes(*_args):
    with _ACTIVE_LOCK:
        sbs = list(_ACTIVE_SANDBOXES)
        _ACTIVE_SANDBOXES.clear()
    for provider, sb in sbs:
        try:
            provider.terminate(sb)
        except Exception:
            pass
    sys.exit(130)


def est_usd(seconds: float, cpu: float, memory_mib: float, provider: str = "modal") -> float:
    """Rough cost of a machine of this size running for this long."""
    rate = RATES[provider]
    if provider == "e2b":
        cpu = math.ceil(cpu)  # E2B machines have whole CPUs
    return round(seconds * (cpu * rate["vcpu_s"] + memory_mib / 1024.0 * rate["gib_s"]), 5)


def redact(text: str) -> str:
    for rx, repl in REDACT:
        text = rx.sub(repl, text)
    return text


SECRET_NAMES = {
    ".netrc", ".pypirc", ".git-credentials", "credentials.json",
    "settings.local.json", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
}
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")


def is_secret_file(path: str) -> bool:
    """True for files that must never leave this computer, whatever git says."""
    name = path.rsplit("/", 1)[-1]
    if name.startswith(".env") and name != ".env.example":
        return True
    if name in SECRET_NAMES or name.endswith(SECRET_SUFFIXES):
        return True
    if name.startswith("service-account") and name.endswith(".json"):
        return True
    return False


# Test env files a repo commits on purpose (Laravel's .env.testing, many apps'
# .env.test). One that git tracks is already public with the repo, so it may go;
# an untracked one is treated like any other .env file.
TRACKED_ENV_OK = {".env.test", ".env.testing"}


def git_tracked(repo: pathlib.Path) -> set[str]:
    """Paths git tracks (committed or staged). Empty outside a git repo."""
    res = git(repo, "ls-files", "--cached", "-z", check=False)
    return {p for p in res.stdout.split("\0") if p} if res.returncode == 0 else set()


def may_upload(path: str, tracked: set[str]) -> bool:
    """False for secrets. The one exception is a test env file git tracks."""
    if not is_secret_file(path):
        return True
    return path.rsplit("/", 1)[-1] in TRACKED_ENV_OK and path in tracked


def _present(fp: pathlib.Path) -> bool:
    """A regular file, or a symlink (even one whose target is missing)."""
    return fp.is_symlink() or fp.is_file()


def snapshot_files(repo: pathlib.Path, world: dict) -> set[str]:
    """The files the first build uploads: the files git tracks, minus secrets and
    the world's own ignore prefixes, plus any paths the world lists under
    "include". Untracked files stay home: a checkout often holds notes or
    documents nobody meant to send. Tracked symlinks are kept even when their
    target is missing."""
    res = git(repo, "ls-files", "--cached", "-z", check=False)
    if res.returncode == 0:
        files = {p for p in res.stdout.split("\0") if p}
        tracked = git_tracked(repo)
    else:  # not a git repo: every file, still minus secrets
        files = {str(f.relative_to(repo)) for f in repo.rglob("*") if f.is_file() and ".git" not in f.parts}
        tracked = set()
    for rel in world.get("include", []):
        fp = repo / rel
        if fp.is_file():
            files.add(rel)
        elif fp.is_dir():
            files.update(str(f.relative_to(repo)) for f in fp.rglob("*") if f.is_file())
    prefixes = tuple(world.get("sync_ignore_prefixes", []))
    return {
        p for p in files
        if may_upload(p, tracked)
        and not (prefixes and p.startswith(prefixes))
        and _present(repo / p)
    }


def snapshot_symlinks(repo: pathlib.Path, keep: set[str]) -> dict[str, str]:
    """The kept paths that are symlinks, each with its target as written."""
    return {p: os.readlink(repo / p) for p in sorted(keep) if (repo / p).is_symlink()}


def symlink_command(links: dict[str, str], remote_dir: str) -> str:
    """One shell command that makes each symlink on the machine. Modal's upload
    follows symlinks (and drops dangling ones), so they are made here instead."""
    steps = []
    for p, target in sorted(links.items()):
        dest = f"{remote_dir}/{p}"
        steps.append(f"mkdir -p {shlex.quote(dest.rsplit('/', 1)[0])} && ln -sfn {shlex.quote(target)} {shlex.quote(dest)}")
    return " && ".join(steps)


def upload_filter(repo: pathlib.Path, world: dict, keep: set[str] | None = None):
    """Returns ignore(path) for the first build's upload: True means "don't upload".
    Paths are relative to the repo, as Modal passes them. Symlinks are never
    uploaded as files; build_image makes them on the machine."""
    if keep is None:
        keep = snapshot_files(repo, world)
    links = {p for p in keep if (repo / p).is_symlink()}
    keep = keep - links
    keep_dirs = {k.rsplit("/", i)[0] for k in keep for i in range(1, k.count("/") + 1)}
    patterns = world.get("ignore", [])
    user_ignore = None
    if patterns:
        from modal.file_pattern_matcher import FilePatternMatcher
        user_ignore = FilePatternMatcher(*patterns)

    def ignore(p: pathlib.Path) -> bool:
        rel = p.as_posix()
        if rel in links or (repo / rel).is_symlink():
            return True
        if rel in keep:
            return bool(user_ignore and user_ignore(p))
        return rel not in keep_dirs  # a folder stays only if something under it is kept

    return ignore


def git(repo: pathlib.Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def resolve_repo_root(world: dict, repo_override: str | None) -> pathlib.Path | None:
    if repo_override:
        p = pathlib.Path(repo_override).resolve()
        res = git(p, "rev-parse", "--show-toplevel", check=False)
        return pathlib.Path(res.stdout.strip()).resolve() if res.returncode == 0 else p
    if world.get("repo_root"):
        return pathlib.Path(world["repo_root"]).resolve()
    world_dir = pathlib.Path(world["_world_path"]).parent
    for candidate in (pathlib.Path.cwd(), world_dir, world_dir.parent):
        res = git(candidate, "rev-parse", "--show-toplevel", check=False)
        if res.returncode == 0 and res.stdout.strip():
            return pathlib.Path(res.stdout.strip()).resolve()
    return world_dir.parent.resolve()


def load_world(path: str) -> dict:
    p = pathlib.Path(path).resolve()
    raw = p.read_text()
    data = json.loads(raw)
    data["_world_path"] = str(p)
    data["_world_raw"] = raw
    return data


def compute_world_key(world: dict, repo: pathlib.Path | None) -> str:
    h = hashlib.sha256()
    h.update(world["_world_raw"].encode("utf-8"))
    if repo:
        for rel in world.get("cache_files", []):
            fp = repo / rel
            if fp.is_file():
                h.update(rel.encode("utf-8"))
                h.update(b"\0")
                h.update(fp.read_bytes())
                h.update(b"\0")
    provider = provider_name(world)
    # Modal keeps its old key, so saves made before providers existed stay valid.
    middle = "" if provider == "modal" else f"{provider}-"
    return f"{world['name']}-{middle}{h.hexdigest()[:10]}"


def state_path(world_key: str) -> pathlib.Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return STATE_DIR / f"{world_key}.json"


def image_plan(world: dict, repo: pathlib.Path | None) -> dict:
    """What every provider's image is built from: the same commands and the same
    secret-filtered files."""
    remote_dir = world.get("remote_dir", "/app")
    plan = {
        "base_image": world.get("base_image", "ubuntu:24.04"),
        "python_version": world.get("python_version", "3.12"),
        "env": {"DEBIAN_FRONTEND": "noninteractive", **world.get("build_env", {})},
        "pre_cmds": list(world.get("pre_copy_commands", [])),
        "repo": None,
        "remote_dir": remote_dir,
        "ignore": None,
        "files": [],
    }
    pre_post: list[str] = []
    if repo and world.get("copy_repo", True):
        keep = snapshot_files(repo, world)
        ignore = upload_filter(repo, world, keep)
        plan["repo"] = repo
        plan["ignore"] = ignore
        # the regular files that go: what Modal's upload keeps after ignore()
        plan["files"] = sorted(
            p for p in keep if not (repo / p).is_symlink() and not ignore(pathlib.Path(p))
        )
        allowed_env = "".join(
            f" -not -path {shlex.quote(f'{remote_dir}/{p}')}"
            for p in sorted(keep)
            if is_secret_file(p)  # only a tracked test env file can be both
        )
        pre_post.append(
            f"test -z \"$(find {remote_dir} -name '.env*' -not -name '.env.example'{allowed_env} "
            f"-not -path '*/node_modules/*' -not -path '*/venv/*' -not -path '*/.git/*')\""
        )
        links = snapshot_symlinks(repo, keep)
        if links:
            pre_post.append(symlink_command(links, remote_dir))
    plan["post_cmds"] = pre_post + list(world.get("post_copy_commands", []))
    return plan


def image_name(world_key: str) -> str:
    """A name a provider accepts for the image: lowercase letters, digits and dashes."""
    return "stackfork-" + re.sub(r"[^a-z0-9-]+", "-", world_key.lower()).strip("-")


def timeout_msg(timeout_s: int) -> str:
    return f"The command timed out after {timeout_s}s; raise --timeout to give it longer."


def boot_timeout_msg(boot_timeout_s: int) -> str:
    return (
        f"The boot did not finish within {boot_timeout_s}s; raise boot_timeout_s in world.json, "
        "or look at the output below for the step that hangs."
    )


def health_fail_msg(svc: dict, when: str) -> str:
    """What to say when a service never answers its health command."""
    name = svc["name"]
    retries = int(svc.get("health_retries", 160))
    return (
        f"Service {name} never became healthy {when}: its health command `{svc['health']}` still failed "
        f"after {retries} tries ({retries * 0.25:.0f}s). The end of its log, /tmp/stackfork/logs/{name}.log, "
        "follows; fix what it shows, or raise its health_retries in world.json if it only needs longer."
    )


def health_wait(svc: dict, when: str, exit_code: int) -> str:
    """Shell that polls svc's health command up to health_retries times, 0.25s apart,
    and on failure says so in one line, then prints the end of the service's log."""
    retries = int(svc.get("health_retries", 160))
    msg = shlex.quote("STACKFORK_ERR " + health_fail_msg(svc, when))
    return (
        f"ok=0; for i in $(seq 1 {retries}); do if {svc['health']} >/dev/null 2>&1; then ok=1; break; fi; sleep 0.25; done; "
        f"[ $ok = 1 ] || {{ echo {msg}; tail -n 40 /tmp/stackfork/logs/{svc['name']}.log 2>/dev/null; exit {exit_code}; }}"
    )


def wake_health_lines(world: dict) -> list[str]:
    """In a fork, wait for each service to be healthy, with the same patience as the boot."""
    return [
        health_wait(svc, "in the fork", 2)
        for svc in world.get("services", [])
        if svc.get("health")
    ]


def make_boot_script(world: dict) -> str:
    remote_dir = world.get("remote_dir", "/app")
    lines = ["set -euo pipefail", f"cd {remote_dir}", "mkdir -p /tmp/stackfork/logs /tmp/stackfork/pids"]
    if world.get("pre_start_script"):
        lines.append(world["pre_start_script"])

    for svc in world.get("services", []):
        name = svc["name"]
        script_path = f"/tmp/stackfork/svc-{name}.sh"
        cmd = svc["cmd"]
        lines.append(
            f"cat >{script_path} <<'SVCEOF'\n"
            "#!/bin/bash\nset -eo pipefail\n"
            "[ -f /tmp/stackfork/stack.env ] && { set -a; source /tmp/stackfork/stack.env; set +a; }\n"
            f"cd {remote_dir}\n"
            f"echo $$ >/tmp/stackfork/pids/{name}.pid\n"
            f"{cmd}\n"
            "SVCEOF"
        )
        lines.append(f"chmod +x {script_path}")
        lines.append(f"nohup {script_path} >/tmp/stackfork/logs/{name}.log 2>&1 </dev/null &")

    for svc in world.get("services", []):
        if svc.get("health"):
            lines.append(health_wait(svc, "during the boot", 1))

    if world.get("post_start_script"):
        lines.append(world["post_start_script"])

    lines.append("echo STACKFORK_STACK_READY")
    return "\n".join(lines) + "\n"


def boot_failed_msg(rc: int, out: str, elapsed_s: float, boot_timeout_s: int) -> str:
    """One sentence for a boot that did not reach STACKFORK_STACK_READY."""
    m = re.search(r"^STACKFORK_ERR (.*)$", out, re.M)
    if m:
        return "Boot failed. " + redact(m.group(1))
    if elapsed_s >= boot_timeout_s - 2:
        return "Boot failed. " + boot_timeout_msg(boot_timeout_s)
    return (
        f"Boot failed: the boot script stopped with exit code {rc}. The end of its output follows; "
        "fix the step it shows in world.json (pre_start_script, a service cmd or post_start_script) and run again."
    )


def cmd_setup(world: dict, repo: pathlib.Path | None, provider=None) -> dict:
    provider = provider or get_provider(world)
    t0 = time.monotonic()
    started_ts = time.time()
    world_key = compute_world_key(world, repo)
    base_commit = ""
    if repo and (repo / ".git").exists():
        base_commit = git(repo, "rev-parse", "HEAD").stdout.strip()

    plan = image_plan(world, repo)

    cpu = float(world.get("cpu", 4.0))
    mem = int(world.get("memory_mib", 8192))
    copy_timeout = int(world.get("copy_timeout_s", 600))
    boot_timeout = int(world.get("boot_timeout_s", 360))
    for note in provider.notes(cpu, mem):
        print(f"[{world['name']}] {note}", flush=True)

    print(f"[{world['name']}] 1. building image (cached steps are skipped; the build log follows)...", flush=True)
    t = time.monotonic()
    image = provider.build_image(plan, cpu, mem, image_name(world_key))
    build_s = time.monotonic() - t
    print(f"[{world['name']}]    image ready in {build_s:.1f}s", flush=True)

    print(f"[{world['name']}]    starting base VM ({cpu} CPU, {mem} MiB)...", flush=True)
    t = time.monotonic()
    sb = provider.create(image, cpu, mem, copy_timeout)
    _register_sb(provider, sb)
    create_s = time.monotonic() - t
    print(f"[{world['name']}]    VM ready in {create_s:.1f}s", flush=True)

    try:
        print(f"[{world['name']}] 2. booting stateful world...", flush=True)
        t = time.monotonic()
        provider.exec(sb, None, "chmod 1777 /tmp", timeout=60)
        boot_script = make_boot_script(world)
        try:
            rc, out, err = provider.exec(sb, world.get("run_as_user"), boot_script, timeout=boot_timeout)
        except Exception as e:
            rc, out, err = -1, "", repr(e)
        if rc != 0 or "STACKFORK_STACK_READY" not in out:
            print(f"[{world['name']}] {boot_failed_msg(rc, out, time.monotonic() - t, boot_timeout)}", flush=True)
            print(redact((out + "\n" + err)[-3000:]), flush=True)
            sys.exit(1)
        boot_s = time.monotonic() - t
        for line in out.splitlines():
            if line.startswith(("METRIC ", "STACKFORK_")):
                print(f"[{world['name']}]    {line}", flush=True)
        print(f"[{world['name']}]    world ready in {boot_s:.1f}s", flush=True)

        print(f"[{world['name']}] 3. saving live memory snapshot...", flush=True)
        t = time.monotonic()
        snapshot_id = provider.save(sb)
        snap_s = time.monotonic() - t
        print(f"[{world['name']}]    snapshot saved in {snap_s:.1f}s id={snapshot_id}", flush=True)
    finally:
        _unregister_sb(provider, sb)
        try:
            provider.terminate(sb)
        except Exception:
            pass

    st = {
        "name": world["name"],
        "world_key": world_key,
        "snapshot_id": snapshot_id,
        "provider": provider.name,
        **provider.state_extra(),
        "remote_dir": world.get("remote_dir", "/app"),
        "base_commit": base_commit,
        "dirty_at_setup": list_dirty_files(repo, world.get("sync_ignore_prefixes", [])) if repo and (repo / ".git").exists() else [],
        "cpu": cpu,
        "memory_mib": mem,
        "copy_timeout_s": copy_timeout,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "created_at_ts": time.time(),
        "started_ts": started_ts,
        "timings_s": {
            "image_build": round(build_s, 2),
            "vm_create": round(create_s, 2),
            "world_boot": round(boot_s, 2),
            "snapshot": round(snap_s, 2),
            "total": round(time.monotonic() - t0, 2),
        },
    }
    vm_s = create_s + boot_s + snap_s
    st["est_usd"] = est_usd(vm_s, cpu, mem, provider.name)
    sp = state_path(world_key)
    sp.write_text(json.dumps(st, indent=2) + "\n")
    print(f"[{world['name']}] cached {sp} (total {time.monotonic() - t0:.1f}s)", flush=True)
    print(
        f"[{world['name']}] est_cost=${st['est_usd']:.4f} for {vm_s:.1f}s of VM time (create, boot, snapshot). "
        "Image build time is not included.",
        flush=True,
    )
    return st


def list_dirty_files(repo: pathlib.Path, extra_ignore_prefixes: list[str]) -> list[str]:
    dirty = set()
    tracked = git_tracked(repo)
    for line in git(repo, "status", "--porcelain", "-uno", check=False).stdout.splitlines():
        if len(line) < 4:
            continue
        p = line[3:]
        if " -> " in p:
            p = p.split(" -> ", 1)[1]
        p = p.strip('"')
        if p and may_upload(p, tracked) and not any(p.startswith(pref) for pref in extra_ignore_prefixes):
            dirty.add(p)
    return sorted(dirty)


def pack_changes(
    repo: pathlib.Path,
    base: str,
    extra_ignore_prefixes: list[str],
    dirty_at_setup: list[str] | None = None,
    since_ts: float | None = None,
) -> tuple[bytes, list[str], list[str]]:
    """Files to send to a copy: tracked files changed since the build, and
    untracked files created or changed since the build started (since_ts), so
    an agent's new file goes and old untracked notes stay home."""
    changed, deleted = set(), set()
    if base:
        diff_names = git(repo, "diff", "--name-status", "--no-renames", base).stdout
        for line in diff_names.splitlines():
            if not line.strip():
                continue
            status, p = line.split("\t", 1)
            (deleted if status.startswith("D") else changed).add(p)

    for p in dirty_at_setup or []:
        full = repo / p
        if _present(full):
            changed.add(p)
        elif not full.exists():
            deleted.add(p)

    tracked = git_tracked(repo)

    def ok(p: str) -> bool:
        if not may_upload(p, tracked):
            return False
        return not any(p.startswith(pref) for pref in extra_ignore_prefixes)

    for p in git(repo, "ls-files", "--others", "--exclude-standard").stdout.splitlines():
        if not (p.strip() and ok(p)):
            continue
        if since_ts is not None:
            try:
                if (repo / p).lstat().st_mtime < since_ts:
                    continue
            except OSError:
                continue
        changed.add(p)

    to_copy = []
    for p in sorted(changed):
        full = repo / p
        # a symlink goes as a symlink (tarfile does not follow it), even if dangling
        if ok(p) and (full.is_symlink() or (full.is_file() and full.stat().st_size < 5_000_000)):
            to_copy.append(p)

    to_delete = sorted([p for p in deleted if ok(p) and p not in to_copy])

    if not to_copy and not to_delete:
        return b"", [], []

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for p in to_copy:
            tf.add(repo / p, arcname=p)
        if to_delete:
            del_bytes = ("\n".join(to_delete) + "\n").encode("utf-8")
            info = tarfile.TarInfo(".stackfork.deleted")
            info.size = len(del_bytes)
            tf.addfile(info, io.BytesIO(del_bytes))
    return buf.getvalue(), to_copy, to_delete


def match_prefix(files: list[str], prefixes: list[str]) -> bool:
    for f in files:
        for pref in prefixes:
            if pref == "*" or f.startswith(pref) or f == pref:
                return True
    return False


def run_one_copy(
    idx: int,
    label: str,
    world: dict,
    st: dict,
    tar_bytes: bytes,
    touched: list[str],
    new_migrations: list[str],
    user_cmd: str,
    timeout_s: int,
    provider=None,
) -> dict:
    provider = provider or get_provider(world)
    t_start = time.monotonic()
    rec: dict = {"copy_idx": idx, "label": label, "id": uuid.uuid4().hex[:6]}
    sb = None
    try:
        t = time.monotonic()
        # E2B needs a lifetime up front; Modal ignores it
        sb = provider.from_save(st["snapshot_id"], timeout=timeout_s + 120)
        _register_sb(provider, sb)
        rec["copy_id"] = provider.machine_id(sb)
        rec["fork_s"] = round(time.monotonic() - t, 2)

        t = time.monotonic()
        inline = ""
        if tar_bytes:
            inline = provider.send(sb, tar_bytes)
        rec["send_s"] = round(time.monotonic() - t, 2)

        restarts = []
        hot_waits = []
        for svc in world.get("services", []):
            wp = svc.get("watch_paths", [])
            if wp and match_prefix(touched, wp):
                if svc.get("hot_reload"):
                    hot_waits.append(svc)
                else:
                    restarts.append(svc)

        build_cmds = []
        for trig in world.get("build_triggers", []):
            if match_prefix(touched, trig.get("watch_paths", [])):
                build_cmds.append(trig["cmd"])

        rec["restarted"] = [s["name"] for s in restarts]
        rec["migrations_applied"] = new_migrations

        remote_dir = st["remote_dir"]
        script_lines = [
            "set -uo pipefail",
            "ms() { date +%s%3N; }",
            "T0=$(ms)",
            f"cd {remote_dir}",
            "[ -f /tmp/stackfork/stack.env ] && { set -a; source /tmp/stackfork/stack.env; set +a; }",
        ]

        script_lines.extend(wake_health_lines(world))
        script_lines.append("T1=$(ms); echo \"METRIC healthy_ms=$((T1 - T0))\"")

        if inline:
            script_lines.append(f"printf %s '{inline}' >/tmp/stackfork.part.00000")
        script_lines.append(
            "if ls /tmp/stackfork.part.* >/dev/null 2>&1; then "
            f"cat /tmp/stackfork.part.* | base64 -d | tar -xzf - -C {remote_dir} || {{ echo 'STACKFORK_ERR unpack failed'; exit 2; }}; "
            f"if [ -s {remote_dir}/.stackfork.deleted ]; then while IFS= read -r df; do [ -n \"$df\" ] && rm -f \"{remote_dir}/$df\"; done < {remote_dir}/.stackfork.deleted; fi; "
            f"rm -f {remote_dir}/.stackfork.deleted /tmp/stackfork.part.*; fi"
        )
        script_lines.append("T2=$(ms); echo \"METRIC unpack_ms=$((T2 - T1))\"")

        mig_cfg = world.get("migrations")
        if mig_cfg and new_migrations:
            apply_tpl = mig_cfg["apply_cmd"]
            for mf in new_migrations:
                cmd = apply_tpl.replace("{file}", f"{remote_dir}/{mf}")
                script_lines.append(
                    f"({cmd}) >/tmp/stackfork/mig.log 2>&1 || {{ echo \"STACKFORK_ERR migration {mf} failed: $(tail -n 3 /tmp/stackfork/mig.log | tr '\\n' ' ')\"; exit 1; }}"
                )
        script_lines.append("T2B=$(ms); echo \"METRIC migrate_ms=$((T2B - T2))\"")

        for bcmd in build_cmds:
            script_lines.append(
                f"({bcmd}) >/tmp/stackfork/build.log 2>&1 || {{ echo \"STACKFORK_ERR build failed: $(tail -n 5 /tmp/stackfork/build.log | tr '\\n' ' ')\"; exit 1; }}"
            )

        for svc in restarts:
            name = svc["name"]
            script_lines.append(
                f"if [ -f /tmp/stackfork/pids/{name}.pid ]; then kill $(cat /tmp/stackfork/pids/{name}.pid) 2>/dev/null || true; sleep 0.3; fi; "
                f"nohup /tmp/stackfork/svc-{name}.sh >/tmp/stackfork/logs/{name}.log 2>&1 </dev/null & "
                + (health_wait(svc, "after your change restarted it", 1) if svc.get("health") else "true")
            )
        for svc in hot_waits:
            script_lines.append("sleep 1")
            if svc.get("health"):
                script_lines.append(f"{svc['health']} >/dev/null 2>&1 || true")
        script_lines.append("T3=$(ms); echo \"METRIC reload_ms=$((T3 - T2B))\"")

        b64_cmd = base64.b64encode(user_cmd.encode()).decode("ascii")
        script_lines.append(f"export STACKFORK_COPY_IDX={idx} STACKFORK_COPY_ID={rec['id']}")
        script_lines.append(f"USER_CMD=$(printf %s '{b64_cmd}' | base64 -d)")
        script_lines.append(f"timeout {timeout_s} bash -lc \"$USER_CMD\" >/tmp/stackfork/cmd.out 2>&1; CMD_RC=$?")
        script_lines.append("T4=$(ms); echo \"METRIC cmd_ms=$((T4 - T3))\"")
        script_lines.append("echo \"STACKFORK_CMD_RC $CMD_RC\"")
        script_lines.append("echo '---CMDOUT'")
        script_lines.append("tail -c 2000000 /tmp/stackfork/cmd.out")

        t = time.monotonic()
        rc, out, err = provider.exec(sb, world.get("run_as_user"), "\n".join(script_lines) + "\n", timeout=timeout_s + 60)
        rec["in_copy_s"] = round(time.monotonic() - t, 2)

        for m in re.finditer(r"^METRIC (\w+)_ms=(\d+)$", out, re.M):
            rec[m.group(1) + "_s"] = round(int(m.group(2)) / 1000, 2)

        apply_m = re.search(r"^STACKFORK_ERR_APPLY (.*)$", out, re.M)
        err_m = re.search(r"^STACKFORK_ERR (.*)$", out, re.M)
        rc_m = re.search(r"^STACKFORK_CMD_RC (\d+)$", out, re.M)
        cmd_out = out.split("---CMDOUT\n", 1)[1].strip() if "---CMDOUT\n" in out else out.strip()
        cmd_out = redact(cmd_out)

        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        lp = LOGS_DIR / f"{world['name']}-{rec['id']}.log"
        lp.write_text(redact(out + "\n---STDERR\n" + err))
        rec["log"] = str(lp)

        if apply_m:
            rec["ok"] = False
            rec["needs_rebuild"] = True
            rec["summary"] = f"FAIL {redact(apply_m.group(1))[:180]}"
        elif err_m:
            rec["ok"] = False
            rec["summary"] = f"FAIL {redact(err_m.group(1))[:400]}"
        elif rc_m:
            cmd_rc = int(rc_m.group(1))
            rec["cmd_rc"] = cmd_rc
            rec["ok"] = cmd_rc == 0
            tail_txt = " | ".join([l.strip() for l in cmd_out.splitlines() if l.strip()][-3:])[:220]
            if cmd_rc == 124:
                rec["summary"] = f"FAIL {timeout_msg(timeout_s)}" + (f" Last lines: {tail_txt}" if tail_txt else "")
            else:
                rec["summary"] = ("PASS " if cmd_rc == 0 else "FAIL ") + tail_txt
        else:
            rec["ok"] = False
            rec["summary"] = f"FAIL unexpected exit rc={rc}: {cmd_out[-160:]}"
    except Exception as e:
        msg = redact(repr(e))
        if "NotFound" in msg or "not found" in msg.lower() or "expired" in msg.lower():
            rec["needs_rebuild"] = True
        rec["ok"] = False
        rec["summary"] = f"FAIL {msg[:160]}"
    finally:
        if sb is not None:
            _unregister_sb(provider, sb)
            try:
                provider.terminate(sb)
            except Exception:
                pass

    rec["total_s"] = round(time.monotonic() - t_start, 2)
    vm_s = rec.get("in_copy_s", rec["total_s"]) + rec.get("fork_s", 0.0)
    rec["est_usd"] = est_usd(vm_s, float(st["cpu"]), float(st["memory_mib"]), st.get("provider", "modal"))
    return rec


def ensure_state(world: dict, repo: pathlib.Path | None, force_rebuild: bool, auto_setup: bool, provider=None) -> dict:
    world_key = compute_world_key(world, repo)
    sp = state_path(world_key)
    reason = None
    if force_rebuild:
        reason = "forced --rebuild"
    elif not sp.exists():
        reason = "no cached snapshot for current config/lockfile"
    else:
        st = json.loads(sp.read_text())
        age_s = time.time() - float(st.get("created_at_ts", 0))
        if age_s > MAX_SNAP_AGE_S:
            ttl = "near Modal 7d TTL" if provider_name(world) == "modal" else "rebuilt every 6 days"
            reason = f"snapshot is {age_s / 86400:.1f}d old ({ttl})"
        elif repo and st.get("base_commit"):
            check_commit = git(repo, "cat-file", "-e", f"{st['base_commit']}^{{commit}}", check=False)
            if check_commit.returncode != 0:
                reason = "snapshot base commit not in local git history"
        if not reason:
            return st

    if not auto_setup:
        print(f"FAIL {reason}; run setup or omit --no-auto-setup", flush=True)
        sys.exit(2)
    print(f"[{world['name']}] refreshing snapshot ({reason})...", flush=True)
    return cmd_setup(world, repo, provider)


def cmd_run(
    world: dict,
    repo: pathlib.Path | None,
    jobs: list[tuple[str, str]],
    max_concurrency: int,
    timeout_s: int,
    force_rebuild: bool,
    auto_setup: bool,
):
    provider = get_provider(world)
    st = ensure_state(world, repo, force_rebuild, auto_setup, provider)

    for attempt in range(2):
        t_pack = time.monotonic()
        tar_bytes, changed, deleted = b"", [], []
        if repo and (repo / ".git").exists():
            tar_bytes, changed, deleted = pack_changes(
                repo,
                st.get("base_commit", ""),
                world.get("sync_ignore_prefixes", []),
                st.get("dirty_at_setup", []),
                st.get("started_ts", st.get("created_at_ts")),
            )
        touched = changed + deleted
        pack_s = round(time.monotonic() - t_pack, 2)

        mig_cfg = world.get("migrations")
        new_migrations = []
        if mig_cfg:
            pref = mig_cfg["path_prefix"]
            new_migrations = sorted([p for p in changed if p.startswith(pref) and p.endswith(".sql")])

        t0 = time.monotonic()
        results: list[dict] = []
        if len(jobs) == 1:
            lbl, cmd = jobs[0]
            results = [run_one_copy(1, lbl, world, st, tar_bytes, touched, new_migrations, cmd, timeout_s, provider)]
        else:
            workers = min(len(jobs), max(1, max_concurrency))
            if workers < len(jobs):
                print(f"[{world['name']}] {len(jobs)} copies, {workers} at a time "
                      f"(raise with --max-concurrency)", flush=True)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [
                    pool.submit(run_one_copy, i + 1, lbl, world, st, tar_bytes, touched, new_migrations, cmd, timeout_s, provider)
                    for i, (lbl, cmd) in enumerate(jobs)
                ]
                for fut in as_completed(futs):
                    results.append(fut.result())
            results.sort(key=lambda r: r["copy_idx"])

        if attempt == 0 and auto_setup and any(r.get("needs_rebuild") for r in results):
            print(f"[{world['name']}] snapshot expired or diverged; rebuilding once and retrying...", flush=True)
            st = cmd_setup(world, repo, provider)
            continue

        wall_s = round(time.monotonic() - t0, 2)
        passed = sum(1 for r in results if r["ok"])
        total_usd = round(sum(r.get("est_usd", 0.0) for r in results), 5)

        for r in results:
            tag = r["label"] or f"copy {r['copy_idx']:02d}"
            extra = f" log={r['log']}" if r.get("log") else ""
            print(
                f"[{tag}] {r['summary']} "
                f"(total={r['total_s']}s fork={r.get('fork_s',0)}s healthy={r.get('healthy_s',0)}s "
                f"mig={r.get('migrate_s',0)}s reload={r.get('reload_s',0)}s cmd={r.get('cmd_s',0)}s est=${r.get('est_usd',0):.4f}){extra}",
                flush=True,
            )
        print(
            f"SUMMARY {world['name']}: {passed}/{len(results)} passed | wall={wall_s}s | pack={pack_s}s ({len(touched)} files, {len(tar_bytes)}B) | est_cost=${total_usd:.4f}",
            flush=True,
        )
        sys.exit(0 if passed == len(results) else 1)


USAGE = (
    "usage: stackfork setup <world.json> [--repo P]\n"
    "       stackfork run <world.json> [--repo P] [--parallel N] [--max-concurrency M] "
    "[--timeout S] [--rebuild] [--no-auto-setup] [--each LABEL::CMD ...] [-- <cmd>]"
)
DEFAULT_TIMEOUT_S = 600


def usage_error(msg: str):
    print(msg, file=sys.stderr)
    print(USAGE, file=sys.stderr)
    sys.exit(2)


def command_from_words(words: list[str]) -> str:
    """The shell command after --. One word is taken as written (it is usually a
    whole quoted command); several are re-quoted so each stays one argument."""
    if len(words) == 1:
        return words[0]
    return shlex.join(words)


def parse_args(argv: list[str]) -> dict:
    """Parses everything after the command name. Exits 2 with the usage on a mistake."""
    if len(argv) < 2 or argv[0] not in ("setup", "run"):
        usage_error("stackfork needs a command (setup or run) and a world.json")
    opts: dict = {
        "mode": argv[0],
        "world_path": argv[1],
        "repo": None,
        "parallel": 1,
        "max_concurrency": 16,
        "timeout_s": DEFAULT_TIMEOUT_S,
        "rebuild": False,
        "auto_setup": True,
        "each": [],
        "cmd": None,
    }
    rest = argv[2:]
    if "--" in rest:
        sep = rest.index("--")
        if rest[sep + 1 :]:
            opts["cmd"] = command_from_words(rest[sep + 1 :])
        rest = rest[:sep]

    def value(i: int, name: str, kind=str):
        if i + 1 >= len(rest):
            usage_error(f"{name} needs a value")
        try:
            return kind(rest[i + 1])
        except ValueError:
            usage_error(f"{name} needs a number, got {rest[i + 1]!r}")

    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--repo":
            opts["repo"] = value(i, tok)
            i += 2
        elif tok == "--parallel":
            opts["parallel"] = value(i, tok, int)
            i += 2
        elif tok == "--max-concurrency":
            opts["max_concurrency"] = value(i, tok, int)
            i += 2
        elif tok == "--timeout":
            opts["timeout_s"] = value(i, tok, int)
            i += 2
        elif tok == "--rebuild":
            opts["rebuild"] = True
            i += 1
        elif tok == "--no-auto-setup":
            opts["auto_setup"] = False
            i += 1
        elif tok == "--each":
            raw = value(i, tok)
            if "::" in raw:
                lbl, cmd = raw.split("::", 1)
            else:
                lbl, cmd = f"job {len(opts['each']) + 1}", raw
            opts["each"].append((lbl.strip(), cmd.strip()))
            i += 2
        elif tok.startswith("-"):
            usage_error(f"unknown option {tok}")
        else:
            usage_error(f"unexpected word {tok!r}; put the command to run after --")
    return opts


def main():
    signal.signal(signal.SIGINT, _cleanup_all_sandboxes)
    signal.signal(signal.SIGTERM, _cleanup_all_sandboxes)

    o = parse_args(sys.argv[1:])
    world = load_world(o["world_path"])
    repo = resolve_repo_root(world, o["repo"])
    if o["mode"] == "setup":
        cmd_setup(world, repo)
    else:
        if o["each"]:
            jobs = o["each"]
        else:
            user_cmd = o["cmd"] or world.get("default_cmd", "true")
            jobs = [(f"copy {k + 1:02d}", user_cmd) for k in range(o["parallel"])]
        cmd_run(world, repo, jobs, o["max_concurrency"], o["timeout_s"], o["rebuild"], o["auto_setup"])


if __name__ == "__main__":
    main()
