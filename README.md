# stackfork

Boot your whole dev stack once in the cloud, save it while it runs, and fork it in about a second for every test run. No Docker on your laptop.

```
$ stackfork run world.json -- npx playwright test
[copy 01] PASS  2 passed (11.2s)  (fork=1.65s cmd=12.18s est=$0.0013)
SUMMARY my-app: 1/1 passed | wall=22.67s | est_cost=$0.0013
```

## Why

Coding agents test their work against a running app: a database, an API, a web server, a browser. On a laptop, 5 to 10 agents doing that at once means 11 to 23 GB of memory, ports that collide and one shared database. Pushing to CI saves the laptop, but every check becomes commit, push and a 5 to 8 minute boot.

stackfork gives every run its own full copy of the app, already running, off your laptop:

1. **Boot the stack once.** Your database, services and browser run directly on a Linux machine, with no Docker inside.
2. **Save it while it runs.** The save includes memory, so Postgres, your API and your dev server are already up in every copy.
3. **Fork it for each run.** A copy is ready in 0.6 to 1.8s. stackfork sends in only the files you changed, applies new SQL migrations, restarts only the services those files touch, runs your command and prints one line.

## Measured

Same runner, no code changes, one `world.json` per project. Measured on Modal in December 2026.

| Project | What runs inside | Result | Time | Cost |
|---|---|---|---|---|
| NetBox | Django, Postgres, Redis, worker | 5/5 passed | 11s | $0.0025 |
| vercel-labs/emulate | Stripe, GitHub and Google emulators | 10/10 passed | 5s | $0.0027 |
| A Supabase + Vite app | Postgres, auth, relay, websockets, Chromium | 10/10 browser journeys | 1m 57s | $0.029 |
| A Cloudflare Workers app | Postgres 18, 2 workerd Workers, Vite | 5/5 passed | 66s | $0.015 |

Where it does not help: unit tests that already take under 2 seconds (a fork adds about 1.5s), tests that sleep for minutes, and native macOS or iOS apps.

## Start

You need a [Modal](https://modal.com) account (`pip install modal && modal token new`) and [uv](https://docs.astral.sh/uv/).

1. Write a `world.json` at the root of your repo (see below, or copy one from `examples/`).
2. Run your tests:

   ```
   uvx stackfork run world.json -- npm test
   ```

   The first run builds and saves the stack (a few minutes). Later runs fork the save.
3. Run 10 copies at once, or a different command in each:

   ```
   uvx stackfork run world.json --parallel 10 -- npm test
   uvx stackfork run world.json --each "api::npm run test:api" --each "web::npx playwright test"
   ```

   `--parallel N` runs the same command N times, each in its own copy. It does not split your suite. To split a suite, give each part its own `--each label::cmd`, or let each copy take its share: every copy has `STACKFORK_COPY_IDX` (1 to N), so `--parallel 4 -- 'npx jest --shard=$STACKFORK_COPY_IDX/4'` splits Jest four ways (single quotes, so your own shell leaves the variable alone). A command that pipes into `| tail` reports the exit code of `tail`, so a failing test looks like a pass; start it with `set -o pipefail;`.

A small `world.json`, for a Node app with Postgres:

```json
{
  "name": "my-app",
  "pre_copy_commands": [
    "apt-get update && apt-get install -y nodejs npm postgresql"
  ],
  "post_copy_commands": ["cd /app && npm ci"],
  "pre_start_script": "service postgresql start",
  "services": [
    {
      "name": "api",
      "cmd": "cd /app && exec npm run dev",
      "health": "curl -fsS http://localhost:3000/health",
      "watch_paths": ["src/"]
    }
  ],
  "migrations": {
    "path_prefix": "db/migrations/",
    "apply_cmd": "psql -U postgres -f {file}"
  }
}
```

Setting up a real project usually takes an agent 10 to 20 minutes of trying, mostly on what the stack expects from its machine (a hostname, a mail server, a service that wants Docker). Point your coding agent at this README and the closest example.

## What leaves your computer

stackfork copies your checkout to a cloud machine in your own Modal account. It sends:

- **On the first build:** the files git tracks, plus any paths you list under `include`. Untracked files stay on your computer.
- **On each run:** tracked files that changed since that build, and untracked files created or changed since it started (a file your agent just made goes; old notes in the folder do not).
- **Symlinks** git knows about arrive as symlinks, even when their target does not exist yet. The file they point to is never sent in their place.

It never sends these, whatever git says, even if you list them under `include`: `.env` and `.env.*` (except `.env.example`, and a `.env.test` or `.env.testing` that git tracks, since it is already public with your repo; an untracked one stays home), `.envrc`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`, `*.keystore`, SSH keys (`id_rsa`, `id_ed25519` and the like), `.netrc`, `.pypirc`, `.git-credentials`, `credentials.json`, `service-account*.json` and `settings.local.json`.

Logs it prints or saves hide passwords in database URLs, `KEY=`, `SECRET=`, `TOKEN=` and `PASSWORD=` values, `Authorization` headers, JWTs, and GitHub, Anthropic, OpenAI, AWS, Stripe, Slack and Supabase keys.

`tests/test_safety.py` checks all of this. Give your stack the values it needs in `world.json` (test values only) or with Modal secrets, never by uploading a real `.env`.

## world.json

| Field | Default | What it does |
|---|---|---|
| `name` | required | Names the stack in output and in the saved state. |
| `base_image` | `ubuntu:24.04` | The image the machine starts from. |
| `python_version` | `3.12` | Python added to the image. |
| `build_env` | `{}` | Environment variables while the image builds. |
| `pre_copy_commands` | `[]` | Build steps before your code is copied (system packages). Cached. |
| `post_copy_commands` | `[]` | Steps after your code is copied (install dependencies, build). |
| `cache_files` | `[]` | Files whose change forces a full rebuild, such as a lockfile. |
| `copy_repo` | `true` | Copy your checkout into the image. |
| `remote_dir` | `/app` | Where your checkout lives on the machine. |
| `ignore` | `[]` | Dockerignore-style patterns never copied, such as `**/node_modules`. |
| `include` | `[]` | Paths copied even though git ignores them. Secrets stay out. |
| `sync_ignore_prefixes` | `[]` | Path prefixes never sent, such as test output folders. |
| `run_as_user` | root | Run the stack and your command as this user. |
| `cpu`, `memory_mib` | `4.0`, `8192` | Machine size. |
| `copy_timeout_s` | `600` | Longest the build machine may live, in seconds. |
| `boot_timeout_s` | `360` | Longest the boot (services starting and getting healthy) may take, in seconds. |
| `pre_start_script` | none | Shell run before services start (start a database, write env files). Each service logs to `/tmp/stackfork/logs/<name>.log`, and scripts may write there too. If it writes `KEY=value` lines to `/tmp/stackfork/stack.env`, every service loads them when it starts or restarts, and each fork loads them before its migrations, `build_triggers` and your command. stackfork never writes that file itself. |
| `services` | `[]` | Long-running processes, each `{name, cmd, health}`. `health` is a command that succeeds once it is up; `health_retries` (default 160) sets how long to wait. `watch_paths` lists folders whose change restarts it; with `hot_reload: true` it is left to reload itself. |
| `post_start_script` | none | Shell run once every service is healthy. |
| `build_triggers` | `[]` | `{watch_paths, cmd}`: run `cmd` in the fork when those folders change. |
| `migrations` | none | `{path_prefix, apply_cmd}`: new `.sql` files under the prefix are applied in each fork with `apply_cmd` (`{file}` is the file). |
| `default_cmd` | `true` | What `run` runs when you give no command. |
| `modal_profile` | Modal's default | The Modal profile to use. |
| `modal_app` | `stackfork` | The Modal app the machines belong to. |
| `repo_root` | found with git | The checkout to copy. |

## Commands

```
stackfork setup <world.json> [--repo PATH]
stackfork run   <world.json> [--repo PATH] [--parallel N] [--max-concurrency M]
                [--timeout S] [--rebuild] [--no-auto-setup]
                [--each LABEL::CMD ...] [-- <command>]
```

`run` gives your command 600 seconds by default (`--timeout S`). Each copy's full output is saved on your computer, and its line ends with `log=` and the path.

`setup` prints an `est_cost` for the machine time it measured (starting the machine, booting, saving). Building the image is not included.

To run stackfork from a checkout of its source, use `uvx --refresh --from <path> stackfork ...`. Without `--refresh`, uv can reuse an older build of the same version.

`run` starts at most 16 copies at a time, and says so when it holds some back; `--max-concurrency` changes that. `run` builds the save first if there is none, if it is older than 6 days (Modal keeps saves for 7), or if `world.json` or a `cache_files` file changed. `--rebuild` forces it.

## Where it runs

Modal today. stackfork needs six things from a provider: make a machine from an image, run a command, copy files in, save the machine while it runs, start a copy from the save, and shut it down. Providers that can save a running machine (E2B, Daytona) would be as fast; ones that save only files (local Docker, Fly) would work but boot the stack on every run. More providers are planned.

## License

MIT
