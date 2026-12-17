# Saleor

[Saleor](https://github.com/saleor/saleor) 3.23.55: Django, GraphQL, Postgres, Redis, pytest.

## What runs inside

- Postgres 16 (Ubuntu's package), with Saleor's dev database migrated and pytest's 4 test databases (`test_saleor_gw0` to `gw3`) already created.
- Redis, as CI uses it for the cache.
- The API: `uvicorn saleor.asgi:application` on port 8000, health check `GET /health/`. After boot, a GraphQL query (`{ shop { name } }`) has to answer.

## Command

From a shallow clone of the release tag:

```
uvx stackfork run world.json --repo /path/to/saleor --timeout 900 \
  --each "menu+tax::curl -fsS http://127.0.0.1:8000/health/ && /opt/venv/bin/pytest -n 4 --reuse-db -p no:cacheprovider -q saleor/graphql/menu/tests saleor/graphql/tax/tests" \
  --each "warehouse+shipping::curl -fsS http://127.0.0.1:8000/health/ && /opt/venv/bin/pytest -n 4 --reuse-db -p no:cacheprovider -q saleor/graphql/warehouse/tests saleor/graphql/shipping/tests" \
  --each "shop+channel::curl -fsS http://127.0.0.1:8000/health/ && /opt/venv/bin/pytest -n 4 --reuse-db -p no:cacheprovider -q saleor/graphql/shop/tests saleor/graphql/channel/tests" \
  --each "giftcard+page::curl -fsS http://127.0.0.1:8000/health/ && /opt/venv/bin/pytest -n 4 --reuse-db -p no:cacheprovider -q saleor/graphql/giftcard/tests saleor/graphql/page/tests"
```

## Result

```
[menu+tax]           166 passed  (fork=1.27s cmd=14.59s est=$0.0012)
[warehouse+shipping] 246 passed  (fork=1.28s cmd=16.16s est=$0.0013)
[shop+channel]       369 passed  (fork=1.28s cmd=16.49s est=$0.0013)
[giftcard+page]      657 passed  (fork=1.28s cmd=20.63s est=$0.0016)
SUMMARY saleor: 4/4 passed | wall=23.25s | est_cost=$0.0054
```

1438 GraphQL API tests, 0 failed, in 23 seconds. The first build took about 5.5 minutes (image with dependencies and migrations, then 9.5s to boot and 1.8s to save).

## What world.json needed that was not obvious

- **Modal's image builder points uv at its own package mirror**, so `uv sync --locked` refuses Saleor's lockfile ("The index for locked package ... is no longer configured"). The build step unsets `UV_INDEX_URL`, `UV_DEFAULT_INDEX`, `UV_EXTRA_INDEX_URL` and `PIP_INDEX_URL`.
- **`CC=gcc`**: the dev dependency `pywatchman` builds from source, and the Python Modal adds asks for `clang`.
- **Migrations run while the image builds, not at boot.** The boot has a fixed 6 minute limit, and Saleor's migrations plus creating 4 test databases take about 3 minutes. The build starts Postgres, migrates, runs one test module with `pytest -n 4 --reuse-db --create-db` and stops Postgres, so the data directory is in the image.
- **Let pytest create the test databases.** Copying them from the migrated dev database gives one extra default channel (Saleor's normal settings populate defaults; its test settings do not), and a channel test fails. Without `--reuse-db`, pytest drops the databases when it ends.
- **Every copy must use `-n 4`**, matching the 4 databases made at build time, and `--reuse-db`, or each copy migrates again for minutes.
- **Environment for services and commands** goes in `/tmp/stackfork/stack.env`, which stackfork sources before each service and each command. Postgres and Redis use `127.0.0.1`, because Saleor's pytest config blocks sockets except to `127.0.0.1` and a host named `cache`.
- Every value is a test value (`SECRET_KEY=ci-test`, password `saleor`), the same ones Saleor's CI uses.
