"""stackfork copies your checkout to a cloud machine. These tests prove what never goes."""

import io
import pathlib
import subprocess
import tarfile

import pytest

from stackfork.cli import is_secret_file, pack_changes, redact, snapshot_files, upload_filter

SECRETS = [
    ".env",
    "apps/api/.env",
    ".env.local",
    ".env.production",
    ".envrc",
    "certs/server.pem",
    "certs/server.key",
    "deploy/keystore.jks",
    "deploy/cert.p12",
    ".ssh/id_rsa",
    "id_ed25519",
    ".netrc",
    ".pypirc",
    ".git-credentials",
    "credentials.json",
    "gcp/service-account-prod.json",
    ".claude/settings.local.json",
]
NOT_SECRETS = [".env.example", "src/env.ts", "README.md", "keys.md", "id_rsa.pub", "package.json"]


@pytest.mark.parametrize("path", SECRETS)
def test_secret_files_are_recognised(path):
    assert is_secret_file(path)


@pytest.mark.parametrize("path", NOT_SECRETS)
def test_ordinary_files_are_not(path):
    assert not is_secret_file(path)


@pytest.mark.parametrize(
    "line, leaked",
    [
        ("SUPABASE_SERVICE_KEY=abc123xyz", "abc123xyz"),
        ("DB_PASSWORD=hunter2", "hunter2"),
        ("token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl", "eyJhbGciOiJIUzI1NiJ9"),
        ("key sb_secret_AbCdEf123456", "sb_secret_AbCdEf123456"),
        ("postgresql://app:s3cret@db:5432/app", "s3cret"),
        ("redis://default:r3dis@cache:6379", "r3dis"),
        ("ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "ghp_aaaaaaaaaaaaaaaa"),
        ("sk-ant-api03-aaaaaaaaaaaaaaaaaaaaaaaa", "sk-ant-api03"),
        ("AKIAABCDEFGHIJKLMNOP", "AKIAABCDEFGHIJKLMNOP"),
        ("sk_live_51Habcdefghijk", "sk_live_51Habcdefghijk"),
        ("xoxb-1234567890-abcdef", "xoxb-1234567890"),
        ("Authorization: Bearer abc.def.ghi", "abc.def.ghi"),
    ],
)
def test_logs_hide_secrets(line, leaked):
    out = redact(line)
    assert leaked not in out
    assert "[redacted]" in out


def test_logs_keep_ordinary_text():
    line = "3 passed in 4.2s on http://localhost:8787"
    assert redact(line) == line


def sh(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def write(repo: pathlib.Path, rel: str, text: str = "x") -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


@pytest.fixture
def repo(tmp_path):
    sh(tmp_path, "init", "-q")
    sh(tmp_path, "config", "user.email", "t@example.test")
    sh(tmp_path, "config", "user.name", "t")
    write(tmp_path, ".gitignore", "local.db\nbuild/\n")
    write(tmp_path, "src/app.ts")
    write(tmp_path, ".env.example")
    # a secret someone committed by mistake: still never uploaded
    write(tmp_path, "config/.env", "OLD=1")
    sh(tmp_path, "add", "-A")
    sh(tmp_path, "commit", "-qm", "base")
    for rel in SECRETS:
        write(tmp_path, rel, "SECRET")
    write(tmp_path, "local.db")  # ignored by git
    write(tmp_path, "build/out.js")  # ignored by git
    write(tmp_path, "src/new.ts")  # new, not ignored
    write(tmp_path, "config/.env", "NEW=2")  # change to the committed secret
    return tmp_path


def test_first_build_uploads_only_tracked_files_minus_secrets(repo):
    files = snapshot_files(repo, {})
    assert files == {".gitignore", ".env.example", "src/app.ts"}


def test_first_build_filter_agrees(repo):
    ignore = upload_filter(repo, {})
    for rel in SECRETS + ["local.db", "build/out.js", "build", "config/.env"]:
        assert ignore(pathlib.Path(rel)), rel
    assert ignore(pathlib.Path("src/new.ts"))  # untracked: stays home
    for rel in ["src/app.ts", "src", ".env.example"]:
        assert not ignore(pathlib.Path(rel)), rel


def test_include_brings_back_an_ignored_file_but_never_a_secret(repo):
    files = snapshot_files(repo, {"include": ["local.db", ".env"]})
    assert "local.db" in files
    assert ".env" not in files


def test_each_run_sends_only_changed_non_secret_files(repo):
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    tar_bytes, changed, deleted = pack_changes(repo, base, [])
    assert changed == ["src/new.ts"]
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tf:
        names = [n for n in tf.getnames() if n != ".stackfork.deleted"]
    assert names == ["src/new.ts"]
    for rel in SECRETS + ["config/.env"]:
        assert rel not in names


def test_secret_named_symlink_is_never_kept(repo):
    import os
    os.symlink("src/app.ts", repo / "deploy.pem")
    os.symlink("src/app.ts", repo / "web.env.lnk")
    os.symlink("missing", repo / ".env.staging")
    sh(repo, "add", "-f", "deploy.pem", ".env.staging", "web.env.lnk")
    files = snapshot_files(repo, {})
    assert "deploy.pem" not in files and ".env.staging" not in files
    assert "web.env.lnk" in files


def test_tracked_test_env_file_goes_untracked_does_not(repo):
    write(repo, ".env.test", "APP_ENV=test")
    write(repo, "apps/api/.env.testing", "APP_ENV=testing")
    sh(repo, "add", "-f", ".env.test", "apps/api/.env.testing")
    sh(repo, "commit", "-qm", "test env")
    write(repo, "apps/web/.env.test", "UNTRACKED=1")  # not tracked: stays home
    files = snapshot_files(repo, {"include": ["apps/web/.env.test", ".env"]})
    assert ".env.test" in files and "apps/api/.env.testing" in files
    assert "apps/web/.env.test" not in files
    for rel in SECRETS + ["config/.env"]:
        assert rel not in files, rel
    ignore = upload_filter(repo, {})
    assert not ignore(pathlib.Path(".env.test"))
    assert ignore(pathlib.Path("apps/web/.env.test"))


def test_each_run_sends_a_changed_tracked_test_env_but_not_an_untracked_one(repo):
    write(repo, ".env.test", "A=1")
    sh(repo, "add", "-f", ".env.test")
    sh(repo, "commit", "-qm", "test env")
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    write(repo, ".env.test", "A=2")
    write(repo, "web/.env.testing", "B=1")  # untracked
    _, changed, _ = pack_changes(repo, base, [])
    assert ".env.test" in changed
    assert "web/.env.testing" not in changed
    for rel in SECRETS + ["config/.env"]:
        assert rel not in changed


@pytest.mark.parametrize(
    "line, leaked",
    [
        ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI", "wJalrXUtnFEMI"),
        ("db_password=hunter2", "hunter2"),
        ("API_KEYS=k1,k2", "k1,k2"),
    ],
)
def test_names_ending_in_a_secret_word_are_hidden(line, leaked):
    assert leaked not in redact(line)


@pytest.mark.parametrize(
    "line",
    ["ssh -o StrictHostKeyChecking=no git@host", "TOKEN_URL=https://example.test/token", "KEYBOARD=us"],
)
def test_names_with_a_secret_word_inside_are_kept(line):
    assert redact(line) == line


def test_a_run_sends_new_untracked_files_but_not_old_ones(repo):
    import os, time
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    old = time.time() - 3600
    os.utime(repo / "src/new.ts", (old, old))  # an old note, there before the build
    started = time.time() - 60
    write(repo, "src/made_by_agent.ts")  # made after the build started
    _, changed, _ = pack_changes(repo, base, [], None, started)
    assert "src/made_by_agent.ts" in changed
    assert "src/new.ts" not in changed
