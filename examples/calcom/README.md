# Cal.com

Cal.com v6.2.0 (https://github.com/calcom/cal.com), a Next.js and Prisma monorepo on Postgres, tested with its own Vitest integration suite and a slice of its Playwright e2e specs.

## What runs inside

- Postgres 16 from Ubuntu, migrated and seeded (`yarn workspace @calcom/prisma db-deploy` and `db-seed`) while the image builds, so every copy starts with the seeded database.
- MailHog on ports 1025 and 8025, because the e2e email checks use the `mailhog` npm client.
- The Next.js dev server (`next dev --turbopack`) on port 3000, with the login, event types, availability, bookings and a public booking page compiled before the save, so copies do not pay for that first compile.
- Chromium for Playwright.

## Command

From this folder, with the app cloned at `<clone>`:

```
I='cd /app && NO_COLOR=1 TZ=UTC VITEST_MODE=integration yarn vitest run --reporter=dot --maxWorkers=1'
P='cd /app && PLAYWRIGHT_HEADLESS=1 NEXT_PUBLIC_IS_E2E=1 NO_COLOR=1 yarn playwright test --project=@calcom/web --workers=2 --retries=2 --reporter=dot'
D=apps/web/playwright
stackfork run world.json --repo <clone> --timeout 900 \
 --each "int-1::$I --shard=1/4" --each "int-2::$I --shard=2/4" --each "int-3::$I --shard=3/4" --each "int-4::$I --shard=4/4" \
 --each "e2e-event-types::$P $D/event-types.e2e.ts" \
 --each "e2e-availability::$P $D/availability.e2e.ts" \
 --each "e2e-booking-pages::$P $D/booking-pages.e2e.ts" \
 --each "e2e-profile::$P $D/profile.e2e.ts $D/change-password.e2e.ts" \
 --each "e2e-misc::$P $D/unpublished.e2e.ts $D/hash-my-url.e2e.ts $D/change-theme.e2e.ts $D/login.e2e.ts" \
 --each "e2e-reschedule::$P $D/reschedule.e2e.ts" \
 --each "e2e-webhook::$P $D/webhook.e2e.ts" \
 --each "e2e-ooo::$P $D/out-of-office.e2e.ts" \
 --each "e2e-limits::$P $D/booking-limits.e2e.ts" \
 --each "e2e-dynamic::$P $D/dynamic-booking-pages.e2e.ts"
```

## Result

Measured on Modal, December 2026, 4 CPU and 16 GiB per copy.

| | Result |
|---|---|
| Integration (48 files, 4 copies) | 441 passed, 4 skipped, 0 failed |
| Playwright e2e (14 spec files, 10 copies) | 130 passed, 1 flaky (passed on retry), 13 skipped, 0 failed |
| stackfork summary | 14/14 passed, wall 206s, est_cost $0.093 |
| First build (`stackfork setup`) | 526s: image 408s, stack boot 94s, save 21s. stackfork prints no cost for it |

Each copy forked in 1.4s. The integration shards took 20 to 28s each; the slowest e2e copy (booking pages, 34 tests) took 3.4 minutes.

## What world.json needed that was not obvious

- **Run integration tests one file at a time inside a copy** (`--maxWorkers=1`), as CI does on its 2 CPU runners. With 4 CPUs Vitest runs files at once against the one database, and the two managed event reassignment files collide on a unique `idempotencyKey`. Splitting the suite across copies with `--shard` gives the speed back, each copy with its own database.
- **MailHog, not Mailpit.** The tests call MailHog's own API through the `mailhog` npm package, and set `E2E_TEST_MAILHOG_ENABLED=1`. Without it the secondary email test in `profile.e2e.ts` fails.
- **Seed in the image build, not in `pre_start_script`.** Hundreds of Prisma migrations plus the seed do not fit the boot's fixed 360s; started and stopped in one `post_copy_commands` step they are cached with the image.
- **Warm the dev server in `post_start_script`.** The first request to each page compiles it (13s for the login page). Done before the save, every copy has those pages ready.
- The web service's health check only opens port 3000 (`/dev/tcp`), since an HTTP request would wait for a compile.
- Do not set `CI`: Playwright then reuses the running dev server instead of starting `next start`, which needs a production build. Set `PLAYWRIGHT_HEADLESS=1` instead. Without `CI`, Playwright's timeouts are the long local ones (120s).
- `packages/prisma/.env` is a committed symlink to `../../.env`, and stackfork never sends `.env*` files, so every value goes in `build_env` (test values only).
- `--timeout 900`: stackfork's default is 180s per copy, which the longer e2e files pass.
