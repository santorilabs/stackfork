---
name: stackfork-setup
description: Set up stackfork for a repo, so its tests run against a full copy of the app in the cloud instead of on this computer. Use when the person asks to run tests or the app off their laptop, in parallel, or without Docker, or names stackfork.
---

# Set up stackfork

stackfork boots a repo's whole stack once on a cloud machine, saves it while it runs, and gives each test run its own copy in about a second. You write one file, `world.json`, and change it until the stack boots and the tests pass. The README explains every field; `examples/` has working files for several stacks.

## The idea

Set the machine up the way the project's CI sets up its own, with each service installed directly (there is no Docker inside), and do every slow step once, at build time. Each copy then starts with everything installed, built, migrated and running.

```
Good: the build installs deps, builds the app and loads the schema. Boot: 8 seconds.
Bad:  the boot script installs, builds and migrates every time. Boot: 6 minutes.
```

It runs on the person's Modal account and costs cents. Tell them once before the first build.

## Test values only

The copy is a test machine. Where the app wants a key or a password, make one up. Never copy a value from a real `.env`, and never point the copy at a production database or service.

## The loop

Boot it, read what stackfork says, change `world.json`, repeat. Then run the tests.

A test that passes on this computer and fails in a copy points at `world.json`, not at the test. Leave the test alone.

## Report

What passed, with the time and cost stackfork printed; what `world.json` needed that the repo didn't make obvious; what still fails. Commit nothing until the person says so.
