# Rules for agents working on stackfork

stackfork is one Python command (`src/stackfork/cli.py`), a setup skill (`skills/stackfork-setup/SKILL.md`) and example configs (`examples/<app>/world.json`). MIT.

## Before a pull request

```bash
uv run --with pytest python -m pytest -q
```

A change to how files are picked for upload, or to what logs hide, comes with a case in `tests/test_safety.py`. Never weaken a safety test to make it pass.

A change that affects a running stack: run one example on Modal (`uvx --refresh --from . stackfork run examples/<app>/world.json --repo <a clone of that app>`) and put the summary line in the pull request. Keep `--refresh`: without it uv can run an older build of the same version.

## Rules

- Nothing that matches `is_secret_file` ever leaves the computer, in any upload path.
- The only dependency is `modal`. Ask before adding another.
- A new `world.json` field gets its row in the README's table in the same change.
- Plain words in docs and output. No em dashes.
