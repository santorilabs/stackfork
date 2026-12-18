# stackfork

Run your whole app in the cloud for every test, instead of on your laptop.

stackfork starts your app once on a cloud machine (database, servers, browser, everything), saves it while it is running, and gives each test run its own copy in about a second. You send only the files you changed. Nothing runs on your laptop but a short command.

```
$ uvx stackfork run world.json --parallel 8 -- bin/rspec
[copy 01] PASS  ... (fork=1.4s cmd=88s est=$0.005)
...
SUMMARY mastodon: 8/8 passed | wall=104.66s | est_cost=$0.044
```

## Why

Coding agents check their work against a running copy of the app. When each agent runs its own copy on one laptop, the laptop runs out of memory, ports collide, and the copies share one database. On our own app, tests that pass alone started failing once 3 ran at the same time.

With stackfork, every agent gets its own full copy in the cloud. Ten agents can test at once and the laptop stays cool.

## Is it a good fit?

**Good fit**

- Several agents (or people) working on the same app at once.
- An app with a real backend: a database, an API, workers, a browser.
- Test suites that take minutes and can be split into parts.
- Checking a change before you push it.

**Little or no gain**

- Unit tests that already finish in a couple of seconds. A copy adds about 1 to 2 seconds before your command starts.
- One agent at a time on a small app. Running it on your laptop is just as fast.
- A frontend whose backend is serverless functions and a hosted database. A preview deploy (Vercel, Netlify) may be close enough.

**Does not work**

- macOS, iOS or Windows apps. Copies are Linux machines.
- Stacks that need Docker inside. There is no Docker in a copy, so each service is installed directly instead.
- Code that must not leave your computer. Your changed files go to a machine in your own cloud account.
- Tests that call real outside services (payments, SMS, a production API). Use test keys or fakes.

## Tested on

Agents set these up with only this README and the setup skill. Each folder in `examples/` has the config and the exact command.

| App | What runs inside | What ran | Copies | Time | Cost |
|---|---|---|---|---|---|
| [Mastodon](examples/mastodon) | Rails, Postgres, Redis | 7,989 tests: the RSpec suite, minus the browser, streaming and search specs Mastodon skips by default | 8 | 1m 45s | $0.04 |
| [Cal.com](examples/calcom) | Next.js, Prisma, Postgres | 441 integration tests and 130 browser tests | 14 | 3m 26s | $0.09 |
| [Twenty](examples/twenty) | NestJS, Postgres, Redis | 537 API and permission tests | 6 | 2m 55s | $0.12 |
| [Gitea](examples/gitea) | Go, Postgres | 201 Postgres integration tests | 10 | 2m 44s | $0.04 |
| [Saleor](examples/saleor) | Django, Postgres, Redis | 1,438 GraphQL tests | 4 | 23s | $0.005 |
| [NetBox](examples/netbox) | Django, Postgres, Redis | 15,210 tests, the whole Django suite | 8 | 2m 9s | $0.04 |
| [Docmost](examples/docmost) | NestJS, Postgres, Redis | a sign-up and write check, each copy with its own data | 5 | 10s | $0.002 |

Costs are cloud machine time for the run, measured on Modal in December 2026. The first build of each app took 4 to 16 minutes, and setup took an agent 2 to 5 tries.

We also run it every day on our own apps, from browser journeys to server suites. One suite went from 15 minutes on a laptop to 99 seconds on 12 copies, for $0.07.

## How it works

1. **Start the app once.** stackfork builds a Linux machine from your `world.json`: installs packages, builds your app, sets up the database, starts every service and waits until each is healthy.
2. **Save it while it runs.** The save includes memory, so the database and servers are already up in every copy.
3. **Copy it for each run.** A copy is ready in 1 to 2 seconds. stackfork sends the files you changed, applies new SQL migrations, restarts only the services those files touch, runs your command, and prints one line: pass or fail, time and cost. The full log is saved on your computer.

The save is rebuilt on its own when `world.json` or a lockfile changes, and every 6 days.

## Start

You need a [Modal](https://modal.com) account (`pip install modal && modal token new`) and [uv](https://docs.astral.sh/uv/).

1. Write a `world.json` for your app. Start from the closest one in `examples/`, or the small one below. The table further down explains every field.
2. Build it once:

   ```
   uvx stackfork setup world.json
   ```

3. Run your tests:

   ```
   uvx stackfork run world.json -- npm test
   ```

To split a suite, give each part its own copy:

```
stackfork run world.json --each "api::npm run test:api" --each "web::npx playwright test"
```

`--parallel N` runs the same command N times. It does not split your suite by itself. Each copy has `STACKFORK_COPY_IDX` (1 to N), so a test runner that can shard can take its share: `--parallel 4 -- 'npx jest --shard=$STACKFORK_COPY_IDX/4'` (single quotes, so your own shell leaves the variable alone). A command that pipes into `| tail` reports `tail`'s exit code, so a failing test looks like a pass; start it with `set -o pipefail;`.

A small `world.json`, for a Node app with Postgres:

```json
{
  "name": "my-app",
  "pre_copy_commands": [
    "apt-get update && apt-get install -y nodejs npm postgresql"
  ],
  "post_copy_commands": ["cd /app && npm ci && npm run build"],
  "pre_start_script": "service postgresql start",
  "services": [
    {
      "name": "api",
      "cmd": "cd /app && exec npm start",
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

### Let your agent set it up

Install the skill (`npx skills add santorilabs/stackfork --skill '*' -y`) and ask your coding agent to set up stackfork for the repo. It reads how your CI starts the app, writes `world.json`, and fixes it until the app boots and the tests pass. Plan on 10 to 20 minutes and a few cents.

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
| `provider` | `modal` | Where the machines run: `modal` or `e2b`. Saves made on one are never used by the other. |
| `modal_profile` | Modal's default | The Modal profile to use. Ignored on E2B. |
| `modal_app` | `stackfork` | The Modal app the machines belong to. Ignored on E2B. |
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

Modal by default, or E2B with `"provider": "e2b"` in `world.json`. stackfork needs six things from a provider: make a machine from an image, run a command, copy files in, save the machine while it runs, start a copy from the save, and shut it down. Both Modal and E2B save memory too, so copies start with the stack already up.

E2B support is written against the e2b 2.68.0 Python SDK and has not yet been run on a real E2B account. To try it, set `E2B_API_KEY` (get a key at [e2b.dev](https://e2b.dev)). Differences from Modal:

- Python is not added to the image; install it in `pre_copy_commands` if your stack needs it. Setup says so.
- Machines have whole CPUs, so `cpu: 1.5` becomes 2. Setup says so.
- The estimate uses [E2B's prices](https://e2b.dev/pricing). E2B Hobby accounts keep a machine for at most 1 hour and run 10 at a time; use `--max-concurrency 10` there.

Other providers that can save a running machine (Daytona) would be as fast; ones that save only files (local Docker, Fly) would work but boot the stack on every run.

## License

MIT
