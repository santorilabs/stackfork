# NetBox

[NetBox](https://github.com/netbox-community/netbox) v4.7.7: Django, Postgres, Redis and gunicorn, with NetBox's whole Django test suite split across 8 copies. Measured on Modal on 2026-12-17.

## What runs inside

- Postgres 16 (Ubuntu's package). The dev database `netbox` is migrated at image build time, and copied into `test_netbox` and its 4 clones (`test_netbox_1` to `_4`) that `manage.py test --parallel 4 --keepdb` uses, so no copy migrates.
- Redis, as a service, for NetBox's cache and task queue.
- The web app: `gunicorn netbox.wsgi` on port 8001, health check `GET /login/`.

## Command

The whole suite (every `test_*.py` under `netbox/`), split by module across 8 copies:

```
cd examples/netbox
APP=/path/to/netbox
S='>/tmp/t.log 2>&1; rc=$?; grep -E "^(Ran|OK|FAILED)" /tmp/t.log | tr "\n" " "; exit $rc'
args=()
for k in 0 1 2 3 4 5 6 7; do
  mods=$(cd "$APP/netbox" && find . -path '*/tests/*' -name 'test_*.py' | sort | awk -v k=$k 'NR%8==k' | sed 's|^\./||; s|\.py$||; s|/|.|g' | tr '\n' ' ')
  args+=(--each "part-$((k+1))::cd /app/netbox && python manage.py test --keepdb --parallel 4 $mods $S")
done
uvx stackfork run world.json --repo "$APP" --timeout 1500 "${args[@]}"
```

## Result

```
[part-1] PASS Ran 1692 tests in 23.362s OK
[part-2] PASS Ran 1795 tests in 91.687s OK (skipped=2)
[part-3] PASS Ran 1409 tests in 35.235s OK
[part-4] PASS Ran 1294 tests in 24.478s OK (skipped=1)
[part-5] PASS Ran 1030 tests in 21.924s OK (skipped=11)
[part-6] PASS Ran 1916 tests in 21.548s OK
[part-7] PASS Ran 694 tests in 12.204s OK
[part-8] PASS Ran 5380 tests in 95.631s OK (skipped=4)
SUMMARY netbox: 8/8 passed | wall=129.45s | est_cost=$0.0369
```

15,210 tests, 0 failed, in 2m 9s. Each copy forked in 1.3s. The first build took about 10.5 minutes (installing dependencies and running every migration), then 20s to boot and 2.3s to save.

## What world.json needed that was not obvious

- **NetBox's own test settings.** `NETBOX_CONFIGURATION=netbox.configuration_testing` (in `build_env` and `/tmp/stackfork/stack.env`) uses the test values NetBox's CI uses: user and password `netbox`, Postgres and Redis on `localhost`, a fixed test `SECRET_KEY`. No `configuration.py` is written.
- **psycopg from a wheel.** `requirements.txt` pins `psycopg[c,pool]`, which compiles against libpq. The build installs from a copy with `psycopg[binary,pool]`, as NetBox's CI does for ordinary runs.
- **Migrations run while the image builds**, with `--run-syncdb` for the test plugins' models, and `test_netbox` is made from the migrated database with `createdb -T`, the way CI restores its cached dump. Every copy must use `--parallel 4 --keepdb` to match the 4 clones made at build time.
- **No rqworker.** Tests that check what was queued share Redis with the copy, and a running worker would take those jobs first. CI runs none either.
- `gettext` is installed for the `makemessages` test.
