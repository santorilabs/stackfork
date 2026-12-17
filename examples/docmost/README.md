# Docmost

[Docmost](https://github.com/docmost/docmost) v0.98.1, an open-source wiki (NestJS API, React client, Postgres, Redis).

## What runs inside

- Postgres 17 from Debian's packages, started in `pre_start_script`, with a `docmost` role and database.
- Redis, as a service.
- The API server, built at image time and run as `node dist/main` with `NODE_ENV=production`. In production mode it applies its own database migrations when it starts.
- The web client, as the Vite dev server on port 5173. It proxies `/api` to the server, so the test goes through it.

## The test

Docmost's own tests are unit tests that do not need the stack (its only e2e test is a leftover "Hello World" check). So `world.json` has its own check as `default_cmd`, in curl and jq, through the web client's proxy: set up the first workspace, find its space, create a page, read it back and compare the title and text, then count what is in that copy's database.

```
uvx stackfork run world.json --repo <docmost checkout> --parallel 5
```

## Result

```
[copy 01] PASS copy 1 read back its page; db has 1 workspace, 1 pages: Page from copy 1 (... fork=0.65s ... cmd=1.8s est=$0.0007)
...
[copy 05] PASS copy 5 read back its page; db has 1 workspace, 1 pages: Page from copy 5 (... fork=0.65s ... cmd=0.87s est=$0.0003)
SUMMARY docmost: 5/5 passed | wall=9.98s | pack=0.03s (0 files, 0B) | est_cost=$0.0017
```

Each copy set up its own first workspace (Docmost allows that only once per database) and sees only its own page, so each copy has its own database.

The first image build (installing and building the whole monorepo) took a few minutes. After that, a fresh save took 28s (VM 16s, stack up in 8s, save 3s) and a run of 5 copies 10s. A second run on the same save took 5.4s for $0.0018.

## What world.json needed that was not obvious

- `base_image: node:26`, the Node version in Docmost's Dockerfile, and `pnpm@12.21.0` from `packageManager`.
- `NODE_OPTIONS=--max-old-space-size=6144` while building, for the client's build.
- `NODE_ENV=production` on the server, or it skips its migrations and the database stays empty.
- Redis with `--maxmemory-policy noeviction`, as Docmost's compose file runs it (BullMQ needs it).
- The variables go in `/tmp/stackfork/stack.env`, which stackfork loads for every service and for the test command. Variables exported in `pre_start_script` do not reach the test command.
- The enterprise submodule (`apps/server/src/ee`) is not needed; the server loads without it.
- Docmost's migrations are TypeScript, not `.sql`, so `migrations` does not apply. A change under `apps/server/src/` rebuilds and restarts the server instead (`build_triggers` and `watch_paths`), which applies new migrations as it starts.
- The test is long and has quotes, so it lives in `default_cmd`. Passed after `--`, it must be one quoted argument: stackfork joins the words after `--` with spaces.
