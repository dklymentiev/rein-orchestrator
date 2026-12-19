# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [3.5.0] - 2026-12-18

### Added

- Rein is on PyPI: `pip install rein-orchestrator`, with `[anthropic]`, `[openai]` or `[all]` for the provider you use. The command is still `rein`.
- `rein --mcp` runs the MCP server over stdio, and the base install includes it, so `uvx rein-orchestrator --mcp` is enough to connect an AI client. `rein-mcp` works as before.
- README setup for Claude Code, Claude Desktop, Cursor and VS Code.

### Changed

- Installing Rein adds one Python package, `rein`. Before, it also installed packages named `models` and `schemas`, which could clash with yours. If you imported them, use `rein.validation` instead.

### Fixed

- `run_workflow` of the MCP server started the workflow on the same input the AI client writes to, so the workflow could swallow the client's next messages. The workflow now gets an empty input.
- `run_workflow` returned an empty error when a workflow did not pass validation. The answer now includes what Rein printed, with the reason.

## [3.4.1] - 2026-10-11

### Fixed

- In step mode a block whose script ran longer than five minutes was run twice. The step stopped waiting after a fixed 300 seconds and exited, the script kept running, and the next step found the block unfinished and started it again next to the first one. A step now never walks away from a working script: it waits, or it stops the script and fails the block.
- How long a step waits is decided by the time budget. A block with a `time_budget`, or any block of a run that has one, is waited for until it finishes or the budget stops it. A block that no budget covers is still waited for 300 seconds; after that its script is stopped, the block is failed with a message that says so, and the next step retries it.
- A time budget that runs out stops the script of the block, together with everything the script started. Before, the budget only stopped listening for the result and the script ran on.
- A script the engine stops is stopped as a whole. Scripts run in a session of their own, and the script's `timeout` and a workflow stop now end the processes the script started as well.
- If the engine process dies while a script is running, the next step or run on that task stops the leftover script before it starts the block again.

### Changed

- A block with a `time_budget` and no `timeout` of its own is limited by the budget alone. The default script limit of 8 minutes no longer cuts short a script the budget still allows. A `timeout` set on the block still applies.
- A script that runs as another user (`linux_user`) cannot be stopped by the engine; the log says so when that happens.

## [3.4.0] - 2026-10-10

### Added

- Time budgets. `time_budget` on a block limits how long one attempt of that block may take, waiting for its result included; `time_budget` at the top of a flow limits the whole run. Values are seconds or `90s`, `30m`, `2h`, `1d`. The start times are kept in the task's state, so a budget holds across restarts and step-mode calls. Before, a block that handed work off and never got an answer left its task waiting forever with nothing in the log.
- When a block runs out of time its error handlers run once and the flow follows the block's `timeout` route, or `fail` if there is none. A result that arrives after that is ignored. When a run runs out of time, `on_error` runs once, unfinished blocks are failed and the task ends as `failed`.
- `rein --sweep` checks every task for an exceeded time budget and fails those over it, without running any block. It is meant for cron or a timer; `deploy/rein-sweep.service` and `deploy/rein-sweep.timer` are an example. The daemon does the same check on every loop, and every step checks its own task before it runs anything.
- `task_status` and `--state` report exceeded time budgets as `time_budget_exceeded`.
- Schema version 3.4.0 (`schemas/workflow-v3.4.0.json`, now the schema the validator checks against; `workflow-v3.3.0.json` is unchanged). A flow that declares it and sets no `time_budget` gets a run budget of 24 hours. Flows that declare an older version have no run budget unless they set one.

### Changed

- A continuous run holds the task lock for its duration, the same lock a step holds. Starting a second continuous run on a task that is already running is refused instead of both writing to the same state.
- A block that is reached through `depends_on` and through the routing queue at the same moment is started once, not twice.

## [3.3.4] - 2026-10-10

### Fixed

- Two runs started in the same second no longer share a task directory. The directory was named after the clock, to the second, and a directory that already existed was silently reused, so the later run wrote over the input of the earlier one and both used one state database. A new task directory is now created exclusively: a name that already exists is never taken for a new task. This covers `rein --flow`, the `create_task` MCP tool and the local mode of the OpenClaw plugin.
- `rein --step N --agent-id NAME` no longer hangs when the blocks of that agent are finished and the blocks that are ready belong to another agent. The step used to wait forever for its budget to run out; it now ends and leaves the remaining blocks to their agent.

### Changed

- The name of a new task directory ends in a random suffix: `task-20261010-153012-a3f9c1` instead of `task-20261010-153012`. Names still sort by creation time. Directories created by earlier versions keep working, and a directory named explicitly with `--task-dir` or `--task` is used as before.

## [3.3.3] - 2026-10-03

### Fixed

- A branch that routing did not choose stays skipped when a run is resumed one step at a time (`rein --step`). Before, the skipped mark was lost on resume and the non-chosen branch ran on the next step, so a "cancel" or "reject" path still ran the block it was meant to stop.
- When a block result matches several routing keys, routing takes the first key in YAML declaration order. Before, the choice depended on hash order and could differ between runs.
- Forward routing no longer blocks step-mode resume.
- Output cleanup during cascade invalidation is disabled: it could delete the outputs of blocks that were still running.
- Required workflow inputs are checked before the task directory is created, so a missing input no longer leaves an empty task directory behind.
- The gateway provider module is included in the repository; a clean install no longer fails importing it.
- The Flow Board derives its WebSocket address from the page (`wss`/`ws`, same host, port 8765) instead of a fixed host name. `window.REIN_WS` still overrides it.
- `rein --version` reports the release it belongs to (3.3.2 reported 3.3.1).
- The MCP server (`rein-mcp`) starts again on a fresh install. `mcp` 2.x renamed the API Rein uses, so the `mcp` dependency is now limited to 1.x.

### Changed

- The package is named `rein-orchestrator` and is installed from this repository; Rein is not published on PyPI. The `rein` command and `import rein` are unchanged. See Installation in the README.
- Repository, issue and security-advisory links point to this repository.
- The release workflow builds and tests on tags and no longer tries to upload to PyPI.
- The gateway provider documents the session API it calls.
- The README no longer carries a comparison table with other frameworks.

### Removed

- `BRAIN_API_URL`, a legacy alias of `AI_GATEWAY_URL`. Set `AI_GATEWAY_URL` instead.
- The `mesh_workspace` field of `agent.yaml`. It was parsed and never used; the key is now ignored.

## [3.3.2] - 2026-04-08

Tagged and released on GitHub without a changelog entry; recorded here afterwards from the commit history.

### Added

- Flow Board v6: state-diff animation, grid layout for very large flows, minimal embed mode.
- Any `VERDICT:` value is emitted as a lowercase routing signal, so a workflow can route on its own verdicts (`VERDICT: bounced` routes on `bounced`). The legacy aliases PASS/APPROVED and REVISE still map as before.

### Changed

- Workflow depth calculation is memoized (linear instead of exponential in the number of blocks).
- Schema: maximum number of blocks raised from 100 to 300.

### Security

- The MCP server ignores a caller-supplied `agents_dir` and uses the configured one, closing a path traversal through `list_specialists` and `list_teams`.
- Path containment for file placeholders, flow names, task directories and agent references.
- Provider credentials are scrubbed from run logs and from `result.json`.
- Error handler scripts must be relative to the workflow directory; the fallback to absolute paths is removed.
- The trust model (workflow YAML is trusted input) is documented in `SECURITY.md`.

## [3.3.1] - 2026-04-04

Stability and hardening release. No API changes; 3.3.0 flows run unchanged.
Focus: make the orchestrator core robust enough for pre-release handoff.

### Fixed

- Blocks no longer stuck in `waiting` after routing cascade -- pending re-evaluation now correctly re-queues cascade-invalidated blocks.
- Busy-wait 99% CPU eliminated -- main loop now sleeps when no blocks are ready to spawn.
- Daemon process now exits cleanly after all blocks complete (was hanging on orphaned threads).
- Cascade invalidation no longer re-runs unrelated blocks -- BFS walk respects dependency boundaries.
- JSON Schema and Pydantic validator now agree on allowed fields.
- Fixed RE-PENDING duplicate execution during routing loops.
- Per-block `timeout:` now actually applied to execution.
- Per-block `model:` override now correctly reaches the provider call.
- Block-level `save_as:` field now writes an alias of `result.json` under the custom filename; `{{ custom_name.json }}` placeholders resolve across all block output dirs.
- Routing no longer races with `depends_on` scheduling -- when a gate routes to one branch, all non-chosen branches (and their exclusive descendants) are marked `skipped` so the main loop does not spawn them. Reconverging paths are preserved.

### Added

- Daemon pidfile lock (`state/rein-daemon.pid`) with exclusive `fcntl.flock`. A second daemon instance exits immediately with a clear error instead of causing duplicate task execution. Lock is released on SIGTERM/SIGINT/normal exit.
- Orchestrator decomposition: the monolithic `orchestrator.py` (2501 lines) was split into 9 focused modules:
  - `state_machine` -- dependency graph, cascade, routing direction, orphan/stuck detection
  - `block_resolver` -- flow control predicates, condition evaluation, `next:` resolution
  - `process_control` -- pause / resume / cancel semantics
  - `routing_engine` -- VERDICT signal parsing and routing rule matching
  - `error_handlers` -- `logic.error` and `on_error` script execution
  - `run_summary` -- metadata, summary, and task-status finalization
  - `prompt_assembler` -- template substitution with `task.input` and file placeholders
  - `config` (extended) -- validation and input handling
  - Internal `_apply_routing`, `_apply_next_state_machine`, `_reset_block_for_rerun`, `_invalidate_cascade` helpers
  
  `orchestrator.py` is now **1832 lines (-27%)**, with the remaining content tightly focused on threading and subprocess lifecycle.
- Test suite expanded from 129 to ~390 tests (characterization, in-process integration, stable subprocess integration, and new unit tests). Coverage on `orchestrator.py` rose from ~14% to ~51%.

### Changed

- Flow Board v2: split CSS/JS files, zoom controls, fit-to-screen, phase ordering, loop sparkle behavior, edge labels.
- JSON Schema: `phase` limit raised from 10 to 1000.
- Documentation: README and `getting-started.md` expanded with Advanced Features reference (routing, error handling, phases, flow control, `save_as`, `readable_outputs`).

### Notes

- No breaking changes. Existing 3.3.0 workflows run unmodified.
- Known limitations (tracked for a future release): per-block budget limits, WebSocket full-state push, async wait blocks and sub-flow triggers.

## [3.3.0] - 2026-04-03

### Step Mode -- Run Workflows Incrementally

Rein can now execute workflows **one step at a time** instead of running everything in one blocking process. This is the major feature of v3.3.

**Before (v3.2):** `rein --flow my-flow` runs all blocks, blocks the terminal for minutes, and if it crashes halfway -- you restart from scratch.

**Now (v3.3):** `rein --step 1 --flow my-flow` runs one block, saves progress to SQLite, and exits. Run it again -- it picks up where it left off.

```bash
# First call: run 1 block
rein --flow product-eval --step 1 --input '{"product":"Rein"}'
# Exit code 2 = more steps remain

# Next calls: resume and run more blocks
rein --step 13 --task-dir /agents/tasks/task-20260402-170000
# Runs up to 13 blocks (parallel if dependencies allow)

# Run everything remaining
rein --step 0 --task-dir /agents/tasks/task-20260402-170000
# Exit code 0 = workflow complete
```

**Exit codes:** `0` = workflow complete, `2` = more steps remain, `1` = error.

**Why this matters:**
- Cron jobs can drive workflows: one block per tick, predictable resource usage
- Different agents can run different blocks (see Agent Routing below)
- Workflows can pause for hours/days between steps (human review, approvals)
- Crash recovery is automatic -- SQLite tracks which blocks are done

### Agent Routing -- Different Agents Per Block

Blocks can now specify **who** should run them with the `agent:` field:

```yaml
blocks:
  - name: draft
    agent: smm           # Only the SMM agent runs this block
    prompt: "Write a social media post..."
  - name: review
    agent: editor         # Only the editor agent runs this
    depends_on: [draft]
    prompt: "Review: {{ draft.json }}"
```

Use `--agent-id` to tell Rein which agent you are:

```bash
# SMM agent's cron job -- only runs "draft"
rein --step 1 --task-dir task-2000 --agent-id smm

# Editor's cron job -- only runs "review"
rein --step 1 --task-dir task-2000 --agent-id editor
```

Blocks without `agent:` run for anyone. Without `--agent-id`, all blocks run (backward compatible).

### Agent Config (agent.yaml)

Rein now reads `agent.yaml` from agent directories when a block has `agent:` field. This provides model overrides, security constraints, and OS user isolation.

```yaml
# /agents/smm/agent.yaml
name: smm
model: claude-sonnet-4-20250514    # Overrides flow-level model
linux_user: agent-smm              # Run logic scripts as this OS user
department: marketing
forbidden_behavior:
  - modify_other_agents
  - access_credentials
```

### Error Handlers

Two levels of error handling for workflow blocks:

```yaml
# Flow-level (catches any block failure)
on_error: scripts/notify-telegram.sh

blocks:
  - name: critical-step
    prompt: "..."
    logic:
      error: scripts/rollback.sh    # Block-level (specific handler)
```

Priority: `logic.error` (per-block) runs first. If it succeeds, `on_error` (global) is skipped. If `logic.error` fails, `on_error` runs as fallback. Handlers receive JSON context on stdin: `{block_name, error, task_dir, task_id, flow_name}`.

### Per-Run Structured Logs

Each block execution now creates a detailed log at `task_dir/{block}/runs/run-NNN.log`:

```
17:24:01.123 | BLOCK START | run=0 agent=smm phase=1
17:24:01.456 | PROMPT | chars=1847 preview="You are a social media..."
17:24:05.789 | LLM RESPONSE | chars=2341 duration=4.3s
17:24:06.012 | LOGIC.POST START | script=scripts/save-draft.sh
17:24:06.234 | LOGIC.POST OK | script=scripts/save-draft.sh
17:24:06.345 | BLOCK DONE | status=done saved=outputs/result.json
```

Revision loops create `run-001.log`, `run-002.log`, etc. -- full history of every attempt.

### Security Fixes

- Removed hardcoded internal IP addresses from source code
- Added path traversal protection (realpath containment checks)
- Task directory names validated against safe character set
- API keys scrubbed from log files (sk-*, anthropic-*, Bearer tokens)
- MCP server `agents_dir` pinned to environment variable (callers cannot override)

### Other Changes

- `run_count` now persists in SQLite across step invocations (existing databases auto-migrate)
- File lock prevents concurrent step invocations on the same task directory
- `summary.json` now includes per-block stats (runs, status, phase, duration)
- `linux_user` from agent config: logic scripts run as specified OS user via `sudo -u`
- 57 new tests (step mode, agent config, error handlers)

## [3.2.0] - 2026-02-20

### Added
- Declarative `inputs:` section in workflow YAML for pre-dispatch validation
- `InputFieldConfig` Pydantic model with `description`, `required`, `default` fields
- Cross-check validator: verifies `{{ task.input.X }}` placeholders match declared inputs
- Unresolved placeholder safety net in `assemble_prompt()`
- MCP `list_flows` now shows inputs schema per flow
- MCP `create_task` accepts `input_json` parameter
- Centralized logging module (`rein/log.py`) replacing print statements

### Changed
- Replaced all `print()` calls with structured `logging` in orchestrator and daemon
- Internal diagnostics go to stderr (`[REIN] LEVEL: message` format)
- CLI user output goes to stdout via separate console logger

## [3.1.3] - 2026-01-16

### Fixed
- Inverted `skip_if_previous_failed` logic -- blocks were skipped when flag was false

### Changed
- Increased LLM API timeout from 120s to 300s

## [3.1.2] - 2026-01-15

### Fixed
- Race condition between PHP UI and daemon writing to status.json
- PHP now reads block status from rein.db (SQLite) as single source of truth
- Restart properly clears rein.db state

## [3.1.1] - 2026-01-04

### Security
- Logic scripts now run in task directory (`cwd=task_dir`) instead of project root
- Default file access restricted to task directory only

### Added
- SECURITY.md documenting task isolation rules

## [3.1.0] - 2026-01-02

### Changed
- Renamed project from "Dog" to "Rein"
- Updated all internal references, log prefixes, temp directories, env variables

## [3.0.0] - 2026-01-02

### Added
- Block isolation architecture: each block gets `{inputs,outputs,logs}/` subdirectories
- Standard output naming: all blocks write to `result.json`
- UI columns: FLAGS (P/D/L/N/S/C/R) and IN/OUT data sizes
- Automatic task directory creation

### Removed
- Symlinks between blocks -- replaced with direct reads via `task_dir/dep/outputs/`

## [2.5.5] - 2026-01-02

### Added
- Input directory architecture: `inputs/<block>/` with symlinks to dependency outputs
- `input_dir` and `block_config` fields in logic script context

### Fixed
- `custom: true` (boolean) no longer causes `join()` type error

## [2.5.4] - 2026-01-01

### Added
- State machine flow control via `next` field (simple string or conditional list)
- `max_runs` for loop protection in revision loops
- Condition syntax: `{{ result.field }}`, comparisons, equality checks
- `--question FILE` for simple question input

### Fixed
- ClaudeWrapper file access with `--tools` and `--add-dir` flags

## [2.5.3] - 2026-01-01

### Added
- `skip_if_previous_failed` block parameter (default: false)
- `continue_if_failed` block parameter (default: true)
- Flow control logging for skipped blocks and workflow stops

## [2.5.2] - 2025-12-31

### Added
- Task execution mode with `--task` flag
- `task.yaml` configuration format
- Automatic status tracking: pending -> running -> completed/failed
- Memory system callbacks for result storage

## [2.5.1] - 2025-12-30

### Added
- Parallel block execution support

### Fixed
- Placeholder substitution with regex (preserves spaces)
- JSON extraction from mixed text responses
- Per-flow `.env` file loading

## [2.5.0] - 2025-12-28

### Added
- Flow-centric architecture with `flows/`, `specialists/`, `teams/` directories
- Logic phases: `pre`, `post`, `validate`, `custom`
- Per-flow `.env` configuration
- Specialist system with Markdown definitions and team tone injection
- `{{ file.json }}` placeholder substitution in prompts

## [2.4.0] - 2025-12-20

### Added
- Unix domain socket server for async command handling
- Pause/resume individual processes and entire workflow
- Process cancellation
- Interactive commands: `pause`, `resume`, `cancel`, `status`, `log`, `list`

## [2.3.0] - 2025-12-18

### Added
- SQLite database for process state persistence
- Resume from previous run with `--resume RUN_ID`
- State recovery on interruption

## [2.2.0] - 2025-12-15

### Added
- Block-level dependencies with `depends_on`
- Automatic phase calculation from dependency graph
- Semaphore-based parallelism control (`max_parallel`)
- Blocking pause support

## [2.1.0] - 2025-12-10

### Added
- Rich terminal UI (htop-like) with live process monitoring
- Progress bars, CPU/memory metrics, elapsed time
- Color-coded status display

## [2.0.0] - 2025-12-08

### Added
- Initial release as workflow orchestrator
- Process manager with dependency tracking
- YAML-based workflow configuration
- JSON output per block
- SQLite state persistence
- Unix domain socket command interface
