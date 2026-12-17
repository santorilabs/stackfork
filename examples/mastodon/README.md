# Mastodon

[Mastodon](https://github.com/mastodon/mastodon) v5.0.3: Rails on Ruby 4.0.10, Postgres 17, Redis, and Node 26 for the Vite asset build. Measured on Modal on 2026-12-17.

## What runs inside

- Postgres (Debian trixie's package), started in `pre_start_script`. The test database is created and its schema loaded at image build time, so every fork starts with it.
- Redis, as a service.
- No Sidekiq or web server: Mastodon's RSpec suite runs jobs inline and drives Rails in process, so neither is needed for these tests.

## Command

The whole RSpec suite, split by file across 8 forks:

```
cd examples/mastodon
APP=/path/to/mastodon
args=()
for k in 0 1 2 3 4 5 6 7; do
  files=$(cd "$APP" && find spec -name '*_spec.rb' | sort | awk -v k=$k 'NR%8==k' | tr '\n' ' ')
  args+=(--each "suite-$((k+1))::cd /app && bin/rspec --format progress $files")
done
uvx stackfork run world.json --repo "$APP" --timeout 1500 "${args[@]}"
```

`--parallel 8` would run the same command 8 times, so a split needs `--each`.

## Result

```
SUMMARY mastodon: 8/8 passed | wall=104.66s | pack=0.08s (0 files, 0B) | est_cost=$0.0445
```

7,989 examples, 0 failures, 2 pending. That is every spec except the ones Mastodon itself skips by default (`:js` browser specs, `:streaming`, `:search` with Elasticsearch). The slowest fork took 105s; each fork started in about 0.7s.

The first build (image and saved stack) took about 4 to 7 minutes, most of it `bundle install`, `yarn install` and the Vite build. stackfork prints no cost for it.

## What world.json needed that was not obvious

- **The test env vars.** Mastodon commits `.env.test` with test-only encryption keys and `LOCAL_DOMAIN`. stackfork never uploads `.env.*` files, so those values are copied into `build_env`. Change them there if `.env.test` changes.
- **Built assets.** Request specs that render HTML need the Vite manifest, so Node 26 and `yarn build:production` are part of the image. Without it about 50 specs fail with `No such file or directory - yarn`.
- **Three symlinks.** `public/sw.js`, `public/sw.js.map` and `public/500.html` are symlinks in git into built folders. On a fresh checkout their targets do not exist, and stackfork skips them, so `post_copy_commands` makes them again after the build. Without it the service worker spec gets a 404.
- **A database password.** Debian's Postgres uses peer auth for local sockets; the specs connect over TCP as `postgres` / `postgres`, as in Mastodon's CI.
- `ruby:4.0.10-trixie` as `base_image`, since Ubuntu has no Ruby 4.
