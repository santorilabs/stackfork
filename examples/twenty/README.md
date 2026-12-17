# Twenty

[Twenty](https://github.com/twentyhq/twenty) is an open-source CRM: a NestJS server, Postgres, Redis and a React front end, in one Yarn and Nx monorepo. Tested on the release tag `twenty/v2.73.0`.

## What runs inside

- Postgres 18 (from the PostgreSQL apt repo) with the `test` database already reset and seeded, the same as CI's `nx database:reset`.
- Redis, as a service.
- Node 26.15.1, the full `yarn install`, and `nx build twenty-server`.

The server integration tests start the NestJS app themselves (jest's global setup), so the app is not a service here. What the saved state buys is a seeded database and a built server: each copy starts with both, and its writes are thrown away.

## Command

From the folder that holds the clone:

```
uvx stackfork run examples/twenty/world.json \
  --repo apps/twenty --parallel 6 --timeout 1200 -- \
  'set -o pipefail; cd packages/twenty-server && NODE_ENV=test TS_NODE_TRANSPILE_ONLY=true NODE_OPTIONS=--max-old-space-size=6144 npx jest --config ./jest-integration.config.ts --shard=$STACKFORK_COPY_IDX/6 test/integration/rest test/integration/permissions 2>&1 | grep -E "^(PASS|FAIL) |Tests:|Test Suites:|  ● "'
```

`$STACKFORK_COPY_IDX` is 1 to 6, one per copy, so the 6 copies split the suite with jest's own `--shard`.

## Result

```
[copy 01] PASS ... Tests: 173 passed, 173 total (fork=1.34s cmd=141.1s est=$0.0203)
...
[copy 06] PASS ... Tests: 109 passed, 109 total (fork=1.47s cmd=162.62s est=$0.0239)
SUMMARY twenty: 6/6 passed | wall=174.74s | est_cost=$0.1230
```

537 of 537 tests in 49 files (the REST API and permissions integration suites) passed in 2 minutes 55 seconds, for an estimated $0.12. Each copy forked in about 1.4s; most of each copy's time is jest compiling and the app starting (about 60s for a single file).

The first build took about 16 minutes (`VM ready in 960s`), most of it `yarn install`, the server build and the database seed. stackfork shows no output during that time, and its est_cost does not count it.

## What world.json needed that was not obvious

- **`.env.test` is never uploaded.** Twenty commits `packages/twenty-server/.env.test`, and the tests read it, but stackfork refuses every `.env.*` file. world.json downloads the same file from GitHub at the release tag. Change the tag in world.json when you test another release.
- **Do not turn billing on.** CI's step "Update .env.test for integrations tests" appends `IS_BILLING_ENABLED=true` to the repo root's `.env.test`, which the server tests never read. Copying it into the server's file makes 177 tests fail (Stripe mock errors, "Row level permission predicate feature is disabled").
- **ClickHouse is left out.** world.json drops `CLICKHOUSE_URL`, so jest skips the `audit` tests, the only ones that need it.
- **The seed happens in the build, not the boot.** `nx database:reset` takes minutes and stackfork's boot step is cut off at 6 minutes, so a `post_copy_commands` step starts Postgres and Redis, resets and seeds, then stops them.
- **Yarn 4 without corepack.** Node 26 has no corepack, so a small `yarn` script runs the release committed in `.yarn/releases`.
- **Docs and website are left out of the upload** (`ignore`), except their `package.json` files, which the Yarn workspace install needs.
- **8 CPU and 16 GiB**, and `--timeout 1200` (the default 180s is too short for a shard).
- **`set -o pipefail`** in the command: without it, a pipe into `grep` or `tail` reports PASS whatever jest said.
