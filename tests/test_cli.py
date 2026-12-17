"""Argument parsing, fork scripts and output lines: what can be checked without Modal."""

import io
import os
import pathlib
import subprocess
import tarfile

import pytest

from stackfork.cli import (
    boot_failed_msg,
    build_failed_line,
    health_fail_msg,
    timeout_msg,
    est_usd,
    make_boot_script,
    pack_changes,
    parse_args,
    snapshot_files,
    snapshot_symlinks,
    symlink_command,
    upload_filter,
    wake_health_lines,
)


def test_one_word_after_dashes_runs_as_written():
    o = parse_args(["run", "w.json", "--", "npm test -- --grep 'a b'"])
    assert o["cmd"] == "npm test -- --grep 'a b'"


def test_several_words_after_dashes_keep_their_quoting():
    o = parse_args(["run", "w.json", "--", "bash", "-c", "echo a b"])
    assert o["cmd"] == "bash -c 'echo a b'"
    out = subprocess.run(["bash", "-c", o["cmd"]], capture_output=True, text=True).stdout
    assert out == "a b\n"


def test_unknown_option_exits_2_with_usage(capsys):
    with pytest.raises(SystemExit) as e:
        parse_args(["run", "w.json", "--paralel", "4", "--", "true"])
    assert e.value.code == 2
    err = capsys.readouterr().err
    assert "unknown option --paralel" in err
    assert "usage: stackfork" in err


def test_stray_word_exits_2(capsys):
    with pytest.raises(SystemExit) as e:
        parse_args(["run", "w.json", "npm", "test"])
    assert e.value.code == 2
    assert "after --" in capsys.readouterr().err


def test_option_without_value_exits_2(capsys):
    with pytest.raises(SystemExit) as e:
        parse_args(["run", "w.json", "--parallel"])
    assert e.value.code == 2


def test_known_options_and_defaults():
    o = parse_args(["run", "w.json", "--parallel", "3", "--rebuild", "--each", "api::npm test"])
    assert o["parallel"] == 3 and o["rebuild"] and o["each"] == [("api", "npm test")]
    assert o["timeout_s"] == 600
    assert parse_args(["setup", "w.json"])["cmd"] is None


WORLD = {
    "name": "w",
    "services": [
        {"name": "db", "cmd": "x", "health": "pg_isready", "health_retries": 400},
        {"name": "api", "cmd": "y", "health": "curl -fsS localhost:3000"},
        {"name": "worker", "cmd": "z"},
    ],
}


def test_fork_waits_for_each_service_as_long_as_the_boot():
    lines = wake_health_lines(WORLD)
    assert len(lines) == 2
    assert "seq 1 400" in lines[0] and "pg_isready" in lines[0] and "db" in lines[0]
    assert "seq 1 160" in lines[1] and "api" in lines[1]
    boot = make_boot_script(WORLD)
    assert "seq 1 400" in boot and "seq 1 160" in boot


def test_fork_health_wait_runs(tmp_path):
    world = {"services": [{"name": "s", "health": f"test -f {tmp_path}/up", "health_retries": 2}]}
    script = "\n".join(wake_health_lines(world)) + "\necho fine"
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert r.returncode == 2 and "STACKFORK_ERR Service s never became healthy in the fork" in r.stdout
    (tmp_path / "up").write_text("")
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert r.returncode == 0 and "fine" in r.stdout


def test_setup_cost_uses_the_run_estimate():
    assert est_usd(100, 4.0, 8192) == round(100 * (4 * 0.0000131 + 8 * 0.00000222), 5)


def test_build_failure_is_one_line_with_the_log_command(monkeypatch):
    class Err(Exception):
        image_id = "im-123"

    monkeypatch.setenv("MODAL_PROFILE", "team")
    line = build_failed_line({"name": "w"}, Err("boom"))
    assert "\n" not in line
    assert "The image build failed" in line
    assert "MODAL_PROFILE=team modal image logs im-123 --all" in line


def test_timeout_message_says_what_to_raise():
    assert timeout_msg(600) == "The command timed out after 600s; raise --timeout to give it longer."


def test_boot_timeout_names_the_field():
    msg = boot_failed_msg(-1, "", 361.0, 360)
    assert "360s" in msg and "boot_timeout_s" in msg
    assert "\n" not in msg


def test_boot_failure_without_timeout_says_where_to_look():
    msg = boot_failed_msg(1, "starting\n", 12.0, 360)
    assert "exit code 1" in msg and "pre_start_script" in msg


def test_unhealthy_service_message_names_service_command_and_log():
    svc = {"name": "api", "health": "curl -fsS localhost:3000/health", "health_retries": 40}
    msg = health_fail_msg(svc, "during the boot")
    assert "api" in msg and "curl -fsS localhost:3000/health" in msg
    assert "/tmp/stackfork/logs/api.log" in msg and "health_retries" in msg and "10s" in msg
    assert "\n" not in msg
    boot = boot_failed_msg(1, "x\nSTACKFORK_ERR " + msg + "\nlog tail", 5.0, 360)
    assert boot == "Boot failed. " + msg


def test_build_failure_without_image_id_points_to_the_dashboard(monkeypatch):
    monkeypatch.delenv("MODAL_PROFILE", raising=False)
    line = build_failed_line({"name": "w"}, Exception("boom"))
    assert "Modal dashboard" in line and "pre_copy_commands" in line


def sh(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def linked(tmp_path):
    sh(tmp_path, "init", "-q")
    sh(tmp_path, "config", "user.email", "t@example.test")
    sh(tmp_path, "config", "user.name", "t")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.ts").write_text("x")
    os.symlink("../build/generated.js", tmp_path / "src" / "gen.js")  # target made by the build
    os.symlink("app.ts", tmp_path / "src" / "alias.ts")
    sh(tmp_path, "add", "-A")
    sh(tmp_path, "commit", "-qm", "base")
    return tmp_path


def test_tracked_dangling_symlink_is_kept_and_made_as_a_symlink(linked):
    keep = snapshot_files(linked, {})
    assert {"src/gen.js", "src/alias.ts", "src/app.ts"} <= keep
    links = snapshot_symlinks(linked, keep)
    assert links == {"src/alias.ts": "app.ts", "src/gen.js": "../build/generated.js"}
    ignore = upload_filter(linked, {})
    assert ignore(pathlib.Path("src/gen.js")) and ignore(pathlib.Path("src/alias.ts"))
    assert not ignore(pathlib.Path("src/app.ts"))
    remote = linked / "remote"
    subprocess.run(["sh", "-c", symlink_command(links, str(remote))], check=True)
    assert os.readlink(remote / "src" / "gen.js") == "../build/generated.js"
    assert os.readlink(remote / "src" / "alias.ts") == "app.ts"


def test_changed_dangling_symlink_is_sent_as_a_symlink(linked):
    base = sh(linked, "rev-parse", "HEAD").strip()
    os.symlink("../missing/thing", linked / "src" / "new-link")
    tar_bytes, changed, _ = pack_changes(linked, base, [])
    assert "src/new-link" in changed
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tf:
        m = tf.getmember("src/new-link")
        assert m.issym() and m.linkname == "../missing/thing"


def test_dirty_dangling_symlink_at_setup_is_not_taken_as_deleted(linked):
    base = sh(linked, "rev-parse", "HEAD").strip()
    _, changed, deleted = pack_changes(linked, base, [], ["src/gen.js"])
    assert "src/gen.js" in changed and "src/gen.js" not in deleted
