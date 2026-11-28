[English](README.md) | [简体中文](README.zh-CN.md)

# Hermes-Patch.Dispatching-Spawn

Persistent named-session routing for Hermes's native Kanban: a card can name the durable session it executes in — the full task history stays in that session, the session remains usable for human work after the task completes, and later cards of the same project keep landing in the same session. Cards without the header keep stock behaviour entirely (a fresh worker session per execution).

- Upstream baseline: [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) `v0.23.4` @ `8fc037444731` (see `patches/manifest.json`)
- Form: a pure source patch (applied with `git am`); no second plugin toggle
- Status: **v0.1.0 prerelease** — unit/integration tests pass; full-machine acceptance (a real gateway running a card end to end) has not been executed, see [Known Limitations](#known-limitations-v010)

## Usage

On the **first line** of a card's description (the header block, up to the first blank line), write:

```text
Session: My Project Design

(The task body follows…)
```

Behaviour:

| Case | Handling |
|---|---|
| No `Session:` header | Stock behaviour, zero impact |
| Name resolves to a unique live session in the profile | Reuse that session (a compression continuation `"#N"` counts as the same logical session) |
| Name does not exist | Create a normal **visible** durable session titled with the name |
| Multiple same-name sessions (not one compression lineage) | Stop and report ambiguity — no guessing (stricter than the stock latest-wins rule) |
| The session is busy (an executing or reserved attempt) | The card stays `ready`: not claimed, not spawned, not running, no execution budget; a `skipped_session_route` event lands on the board and the next dispatch tick re-checks |
| Malformed header (empty value / conflicting headers) | The card does not move + an explicit error event |

`Session:` parsing is an exact string match: case-sensitive, no leading whitespace, no natural-language inference.

## Install

```bash
./scripts/apply.sh            # defaults to ~/.hermes/hermes-agent; or pass your Hermes checkout
./scripts/apply.sh /path/to/hermes-agent
```

The script verifies the checkout is exactly the pinned baseline with clean target files, applies the patch series with `git am`, then re-verifies every patched file's SHA-256 against `patches/manifest.json`. **Restart the Hermes gateway** after applying so the patched code is loaded.

## Verify

```bash
# Deployment-layer fail-closed check: every patched file's SHA-256 matches the manifest
./scripts/verify.py
./scripts/verify.py --hermes-root /path/to/hermes-agent

# Tests (run against a patched Hermes checkout)
cd /path/to/hermes-agent
python3 -m pytest tests/hermes_cli/test_kanban_session_route.py tests/hermes_cli/test_kanban_dispatch_session_route.py
```

`verify.py` exits non-zero when the patch is not in place (for example, after a `hermes update` overwrote the sources). **That is the disable signal**: with the patch gone, the stock dispatcher no longer recognises `Session:` headers and routed cards would silently fall back to fresh sessions — after any upgrade, run `verify.py` first and stop auto-dispatching routed cards while it fails (the patch's fail-closed semantics are also built into admission: a reservation mismatch refuses the run instead of falling back).

## Rollback

```bash
./scripts/rollback.sh         # git am --abort (half-applied) or reset the patch commits back to the baseline
```

## Mechanism (at a glance)

```
card(ready) → dispatch gate → claim → spawn submitter → owner admission → session execution → release
```

- **Dispatch gate**: an atomic reservation (key = assignee profile + route name, holder-token CAS) in one board-shared `kanban-routes.db`, taken *before* the claim; a busy route leaves the card `ready` with a skip event
- **Owner admission**: re-checks the reservation for this exact attempt, resolves or creates the named session, then freezes the binding and the execution policy to the run
- **Release**: when the worker records its result (the session submit queue serialises successor turns); the dispatcher sweep clears dead reservations as the backstop
- **Shared history, per-attempt control**: requirements, discussion and results stay in the durable session; the card id, run, claim lock, tools and budget are injected per execution (frozen into `task_runs.metadata`), leaving no control residue after the task — human turns are unaffected
- **Idempotent retries**: a reconnect of the same attempt reuses the frozen session id; a vanished frozen session stops the attempt (no auto-migration, to avoid repeating side effects)
- Full design: `docs/DESIGN.md` (Chinese)

## Known Limitations (v0.1.0)

- **Full-machine acceptance not executed**: 44 unit/integration tests (real SQLite boards) pass and the native kanban regression batch shows no patch-introduced failures; the "real gateway + real worker end-to-end" matrix (design doc §9) is still pending — per project process it runs only after the acceptance plan is confirmed
- Archived-session handling (refusing when only an archived match exists, `session_route_archived`) is a conservative implementation; the final semantics await a project-side ruling
- Cross-board mutual exclusion depends on each board dispatcher's sweep tick to clear dead reservations; a board whose dispatcher stops for a long time leaves its reservations stale (correctness is unaffected, only the release timing of that route name)
- The patch guarantees admission semantics on the shared `dispatch_once` path (gateway auto-dispatch, manual CLI `hermes kanban dispatch` and the dashboard entry all go through that function)

## Repository layout

```
patches/    git format-patch series + manifest.json (baseline and per-file hashes)
tests/      patch tests (run against a patched Hermes checkout)
scripts/    apply.sh / verify.py / rollback.sh
docs/       technical design
```

## License

Patch code MIT (Annipu Technology), see `LICENSE`; upstream Hermes is MIT (Nous Research), see `NOTICE`. This repository does not redistribute the upstream source tree — applying the patch requires your own checkout of the pinned baseline.
