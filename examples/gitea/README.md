# Gitea

[Gitea](https://github.com/go-gitea/gitea) v1.27.3 (Go), with its own Postgres integration tests (`tests/integration`) run against Postgres and MinIO inside each copy.

## What runs inside

- Postgres 16 from Ubuntu, started with `service postgresql start` (password `postgres`, a test value).
- MinIO on port 9000, as a service. Gitea's `tests/pgsql.ini.tmpl` stores attachments, LFS and avatars in MinIO.
- The `gitea` binary and the integration test binary `integrations.pgsql.test`, both built once in the image, so a copy only runs tests.

## Command

```
cd /path/to/stackfork/examples/gitea
R='set -o pipefail; cd /app && ./integrations.pgsql.test -test.v -test.run'
S='>/tmp/t.log 2>&1; rc=$?; echo "top-level pass=$(grep -c "^--- PASS" /tmp/t.log) fail=$(grep -c "^--- FAIL" /tmp/t.log)"; grep "^--- FAIL" /tmp/t.log | head -5; exit $rc'
uvx stackfork run world.json --repo /path/to/gitea --timeout 900 \
  --each "user::$R '^TestUser' $S" \
  --each "org::$R '^TestOrg' $S" \
  --each "issue::$R '^TestIssue' $S" \
  --each "repo::$R '^TestRepo' $S" \
  --each "pull::$R '^TestPull' $S" \
  --each "signup-admin::$R '^(TestSignup|TestAdmin)' $S" \
  --each "api-repo::$R '^TestAPIRepo' $S" \
  --each "api-user-org::$R '^TestAPI(User|Org)' $S" \
  --each "api-issue-pull::$R '^TestAPI(Issue|Pull)' $S" \
  --each "git::$R '^TestGit' $S"
```

## Result

```
[user] PASS top-level pass=21 fail=0
[org] PASS top-level pass=11 fail=0
[issue] PASS top-level pass=12 fail=0
[repo] PASS top-level pass=22 fail=0
[pull] PASS top-level pass=37 fail=0
[signup-admin] PASS top-level pass=9 fail=0
[api-repo] PASS top-level pass=38 fail=0
[api-user-org] PASS top-level pass=20 fail=0
[api-issue-pull] PASS top-level pass=15 fail=0
[git] PASS top-level pass=6 fail=0
SUMMARY gitea: 10/10 passed | wall=164.24s | est_cost=$0.0387
```

201 top-level tests in 10 copies, 2m 44s wall (the `git` group alone takes most of it), est_cost $0.039. Each copy forked in 0.6 to 0.9s. The first build took about 6 minutes (5.5 of them building the image and compiling Go). stackfork prints no cost for the build.

## What world.json needed that was not obvious

- **Not root.** Gitea refuses to run as root, and the test harness clears the `GITEA_*` variable that would allow it. So `run_as_user` is `gitea`, with passwordless sudo only to start Postgres, and `/app` is chowned to it after the build.
- **Test settings by environment, not make.** The test binary fills `tests/pgsql.ini.tmpl` from environment variables (`TEST_PGSQL_HOST` and the rest), so they go in `/tmp/stackfork/stack.env` pointing at `localhost` instead of CI's `pgsql` and `minio` hostnames. No `/etc/hosts` edit is needed.
- **MinIO binary.** dl.min.io no longer serves community binaries (HTTP 410). The binary comes from the same image Gitea's CI uses, `bitnamilegacy/minio:2025.7.23`, pulled with `crane export`.
- **A newer git.** Ubuntu 24.04's git 2.43 fails `TestGitSmartHTTP` (`git archive --remote` over HTTP: "operation not supported by protocol"). git comes from the git-core PPA.
- **openssh-client.** SSH clone tests call `ssh`; `--no-install-recommends` leaves it out.
- **--timeout.** The default 180s is too close for the `git` group (160s), so the command sets 900.
- No frontend build: CI's integration jobs skip it too, and Gitea only logs a missing asset manifest.
