"""The E2B provider, against a fake e2b module: which calls, in what order, and
that it uploads the same secret-filtered files as Modal."""

import json
import os
import pathlib
import subprocess
import sys
import tarfile
import types

import pytest

from stackfork import cli


class FakeE2B:
    """Stands in for the e2b package. Records every call in self.calls."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.uploaded: list[str] | None = None
        fake = self

        class CommandExitException(Exception):
            def __init__(self, stdout, stderr, exit_code, error=None):
                self.stdout, self.stderr, self.exit_code, self.error = stdout, stderr, exit_code, error

        class BuildException(Exception):
            pass

        class Result:
            def __init__(self, out):
                self.stdout, self.stderr, self.exit_code, self.error = out, "", 0, None

        class Commands:
            def run(self, cmd, user=None, envs=None, timeout=60):
                fake.calls.append(("commands.run", cmd.splitlines()[0][:40], user, timeout))
                if "STACKFORK_STACK_READY" in cmd:
                    return Result("STACKFORK_STACK_READY\n")
                if "STACKFORK_CMD_RC" in cmd:
                    return Result("METRIC cmd_ms=5\nSTACKFORK_CMD_RC 0\n---CMDOUT\nall good\n")
                return Result("")

        class Files:
            def write(self, path, data, user=None):
                fake.calls.append(("files.write", path, user))

        class Snap:
            snapshot_id = "snap-1"

        class Sandbox:
            n = 0

            def __init__(self):
                Sandbox.n += 1
                self.sandbox_id = f"sbx-{Sandbox.n}"
                self.commands = Commands()
                self.files = Files()

            @classmethod
            def create(cls, template=None, timeout=None):
                fake.calls.append(("Sandbox.create", template, timeout))
                return cls()

            def create_snapshot(self):
                fake.calls.append(("create_snapshot", self.sandbox_id))
                return Snap()

            def kill(self):
                fake.calls.append(("kill", self.sandbox_id))
                return True

        class Template:
            def __init__(self, file_context_path=None):
                self.ctx = pathlib.Path(file_context_path)

            def from_image(self, image):
                fake.calls.append(("from_image", image))
                return self

            def set_envs(self, envs):
                fake.calls.append(("set_envs", sorted(envs)))
                return self

            def run_cmd(self, command, user=None):
                fake.calls.append(("run_cmd", command.split(" ")[0], user))
                return self

            def copy(self, src, dest, user=None):
                fake.calls.append(("copy", src, dest, user))
                with tarfile.open(self.ctx / src) as tf:
                    fake.uploaded = sorted(tf.getnames())
                return self

            @staticmethod
            def build(template, name, cpu_count=None, memory_mb=None, on_build_logs=None):
                fake.calls.append(("Template.build", name, cpu_count, memory_mb))
                return types.SimpleNamespace(template_id="tpl-1")

        self.module = types.SimpleNamespace(
            Sandbox=Sandbox,
            Template=Template,
            CommandExitException=CommandExitException,
            BuildException=BuildException,
            default_build_logger=lambda: None,
        )

    def names(self):
        return [c[0] for c in self.calls]


def sh(repo, *args):
    subprocess.run(args, cwd=repo, check=True, capture_output=True)


@pytest.fixture
def e2b(monkeypatch, tmp_path):
    fake = FakeE2B()
    monkeypatch.setitem(sys.modules, "e2b", fake.module)
    monkeypatch.setenv("E2B_API_KEY", "test-not-a-key")
    monkeypatch.setattr(cli, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(cli, "LOGS_DIR", tmp_path / "logs")
    return fake


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    sh(r, "git", "init", "-q")
    (r / "app.py").write_text("print(1)\n")
    (r / "src").mkdir()
    (r / "src" / "main.py").write_text("x = 1\n")
    (r / "build").mkdir()
    (r / "build" / "out.txt").write_text("built\n")
    (r / ".env").write_text("SECRET=1\n")
    (r / "server.pem").write_text("key\n")
    sh(r, "git", "add", "-f", ".")
    (r / "notes.md").write_text("untracked\n")
    sh(r, "git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    return r


def world(repo, **extra):
    data = {
        "name": "demo",
        "provider": "e2b",
        "pre_copy_commands": ["apt-get update"],
        "post_copy_commands": ["echo post"],
        "ignore": ["build/**"],
        "services": [],
        **extra,
    }
    raw = json.dumps(data)
    path = repo / "world.json"
    path.write_text(raw)
    return {**data, "_world_path": str(path), "_world_raw": raw}


def test_setup_builds_boots_saves_and_kills_in_order(e2b, repo):
    st = cli.cmd_setup(world(repo), repo)
    assert e2b.names() == [
        "from_image", "set_envs", "run_cmd",  # base image, env, pre_copy_commands
        "copy", "run_cmd",  # the repo tar, then unpacking it
        "run_cmd", "run_cmd",  # the .env check, then post_copy_commands
        "Template.build",
        "Sandbox.create",
        "commands.run", "commands.run",  # chmod /tmp, the boot script
        "create_snapshot",
        "kill",
    ]
    build = next(c for c in e2b.calls if c[0] == "Template.build")
    assert build[2:] == (4, 8192)
    assert build[1].startswith("stackfork-demo-e2b-")
    assert ("Sandbox.create", "tpl-1", 600) in e2b.calls
    assert all(c[2] == "root" for c in e2b.calls if c[0] in ("run_cmd", "commands.run"))
    assert st["provider"] == "e2b" and st["snapshot_id"] == "snap-1"
    assert "modal_app" not in st


def test_run_starts_a_copy_from_the_save_sends_changes_runs_and_kills(e2b, repo, capsys):
    w = world(repo)
    cli.cmd_setup(w, repo)
    e2b.calls.clear()
    (repo / "app.py").write_text("print(2)\n")
    with pytest.raises(SystemExit) as e:
        cli.cmd_run(w, repo, [("copy 01", "pytest")], 16, 600, False, True)
    assert e.value.code == 0
    assert e2b.names() == ["Sandbox.create", "files.write", "commands.run", "kill"]
    assert e2b.calls[0] == ("Sandbox.create", "snap-1", 720)
    assert e2b.calls[1] == ("files.write", "/tmp/stackfork.part.00000", "root")
    assert e2b.calls[2][3] == 660  # the command's timeout plus 60, as on Modal
    out = capsys.readouterr().out
    assert "[copy 01] PASS all good" in out
    assert "SUMMARY demo: 1/1 passed" in out


def test_missing_key_says_where_to_get_one_and_exits_2(e2b, repo, monkeypatch, capsys):
    monkeypatch.delenv("E2B_API_KEY")
    with pytest.raises(SystemExit) as e:
        cli.cmd_setup(world(repo), repo)
    assert e.value.code == 2
    err = capsys.readouterr().err
    assert err.strip() == "Set E2B_API_KEY to run on E2B (get a key at https://e2b.dev)."
    assert e2b.calls == []


def test_provider_is_in_the_cache_key(repo):
    w = world(repo)
    m = {**w, "_world_raw": w["_world_raw"]}
    m.pop("provider")
    e2b_key = cli.compute_world_key(w, repo)
    modal_key = cli.compute_world_key(m, repo)
    assert "-e2b-" in e2b_key
    assert e2b_key.rsplit("-", 1)[1] == modal_key.rsplit("-", 1)[1]  # same files, different save
    assert e2b_key != modal_key
    assert modal_key.count("-") == 1  # Modal keeps its old key


def test_unknown_provider_exits_2(repo, capsys):
    with pytest.raises(SystemExit) as e:
        cli.compute_world_key(world(repo, provider="fly"), repo)
    assert e.value.code == 2
    assert "modal or e2b" in capsys.readouterr().err


def test_e2b_uploads_the_same_files_as_modal(e2b, repo):
    w = world(repo)
    cli.cmd_setup(w, repo)

    # what Modal's add_local_dir sends: walk the checkout, skip what ignore() says
    ignore = cli.upload_filter(repo, w)
    modal_sent = []
    for root, dirs, files in os.walk(repo):
        rel_root = pathlib.Path(root).relative_to(repo)
        dirs[:] = [d for d in dirs if d != ".git" and not ignore(rel_root / d)]
        modal_sent += [str(rel_root / f) if str(rel_root) != "." else f for f in files if not ignore(rel_root / f)]

    assert e2b.uploaded == sorted(modal_sent)
    assert e2b.uploaded == ["app.py", "src/main.py"]


def test_cost_uses_e2b_rates_and_whole_cpus():
    assert cli.est_usd(100, 4, 8192, "e2b") == round(100 * (4 * 0.000014 + 8 * 0.0000045), 5)
    assert cli.est_usd(100, 1.5, 1024, "e2b") == cli.est_usd(100, 2, 1024, "e2b")
    assert cli.est_usd(100, 4, 8192) == cli.est_usd(100, 4, 8192, "modal")
