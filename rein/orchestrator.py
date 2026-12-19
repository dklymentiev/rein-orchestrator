"""
Rein Orchestrator - ProcessManager for workflow execution.

The ProcessManager coordinates block execution with dependency tracking,
semaphore-based parallelism, prompt assembly, and state persistence.
"""

import fcntl
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from typing import Dict, List, Optional, Set

import psutil

# Import refactored modules
from rein import (
    ConfigLoader,
    LogicRunner,
    Process,
    ReinState,
    block_resolver,
    error_handlers,
    get_block_dir,
    get_output_dir,
    process_control,
    prompt_assembler,
    routing_engine,
    run_summary,
    save_readable_output,
    state_machine,
)
from rein import time_budget as tb
from rein.agent_config import load_agent_config, validate_forbidden_behavior
from rein.children import ChildRegistry
from rein.log import get_console, get_logger, scrub_secrets
from rein.providers import create_provider
from rein.providers.base import UsageStats
from rein.run_log import RunLogger
from rein.tasks import new_task_dir as _new_task_dir
from rein.tasks import save_task_to_memory as _save_task_to_memory
from rein.tasks import update_task_status as _update_task_status

logger = get_logger(__name__)
console = get_console()

# Import validation engine (Phase 1: Schema validation)
try:
    from rein.validation.validator import ValidationEngine  # noqa: F401

    HAS_VALIDATION = True
except ImportError:
    import warnings

    warnings.warn("rein.validation could not be imported - workflow schema validation disabled", stacklevel=2)
    HAS_VALIDATION = False


class ProcessManager:
    """Manages process execution with semaphore and dependencies"""

    def __init__(
        self,
        max_parallel: int = 3,
        resume_run_id: Optional[str] = None,
        task_id: Optional[str] = None,
        flow_name: Optional[str] = None,
        task_input: Optional[dict] = None,
        agents_dir: Optional[str] = None,
    ):
        self.max_parallel = max_parallel
        self.guid = None  # Will be set to run_id after directory setup
        self.semaphore = threading.Semaphore(max_parallel)
        self.processes: Dict[str, Process] = {}
        self.running = True
        self.all_blocks = []  # All blocks from config
        self.completed: Set[str] = set()  # Completed block names
        self.lock = threading.Lock()
        self.workflow_dir = os.getcwd()  # PHASE 2.5: workflow directory for relative logic paths

        # STATE MACHINE: next queue and run counts (Phase 2.5.4)
        self.next_queue: List[tuple] = []  # [(block_name, trigger_data), ...] blocks to run next
        self.run_counts: Dict[str, int] = {}  # Track run counts per block name
        self.block_configs: Dict[str, dict] = {}  # Store block configs by name for re-running

        # Workflow pause state
        self.workflow_paused = False
        self.workflow_paused_at: Optional[float] = None
        self.resume_run_id = resume_run_id

        # Flow control - stop workflow on critical failure
        self.stop_workflow = False
        self.stop_reason = None

        # Time budgets (see rein.time_budget); the values are set by load_config.
        self.time_budget: Optional[int] = None  # whole run, seconds
        self.block_time_budgets: Dict[str, int] = {}  # block name -> seconds
        # Bumped when an attempt runs out of time, so that the thread still
        # working on it can tell its result is no longer wanted.
        self._attempt_no: Dict[str, int] = {}
        # Blocks whose last result routed back to themselves (same attempt).
        self._self_routed: Set[str] = set()
        self._time_budget_events = 0
        # Clocks of this task, read from the state database once and kept in
        # step with it. Dropped whenever the task lock is taken, because until
        # then another process may still be changing them.
        self._budget_rows: Optional[Dict[str, tuple]] = None
        # Scripts started for the blocks of this task (see rein.children).
        self._child_registry: Optional[ChildRegistry] = None

        # Agents directory (specialists, teams, flows, tasks)
        from rein.config import DEFAULT_AGENTS_DIR

        self.agents_dir = agents_dir or DEFAULT_AGENTS_DIR

        # Task system
        self.tasks_root = os.path.join(self.agents_dir, "tasks")
        self.task_id = task_id
        self.task_input = task_input or {}
        self.flow_name = flow_name

        # Setup run directory with timestamp
        import uuid as _uuid
        from datetime import datetime

        # Include microseconds + random suffix to avoid collisions between
        # concurrent test runs or rapidly-spawned workflows.
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3] + "-" + _uuid.uuid4().hex[:6]

        # V3: ALWAYS create task directory structure
        # task_id is optional name, otherwise auto-generated
        if task_id:
            self.task_dir = os.path.join(self.tasks_root, task_id)
            self.guid = task_id
        elif resume_run_id:
            self.task_dir = f"/tmp/rein-runs/run-{resume_run_id}"
            self.guid = resume_run_id
        else:
            self.task_dir = f"/tmp/rein-runs/run-{timestamp}"
            self.guid = timestamp

        self.run_dir = self.task_dir  # V3: run_dir = task_dir always

        # V3: Create all task directories
        self.log_dir = os.path.join(self.run_dir, "logs")
        self.rein_log_file = os.path.join(self.run_dir, "rein.log")
        self.db_path = os.path.join(self.run_dir, "state", "rein.db")
        os.makedirs(self.log_dir, exist_ok=True)
        os.makedirs(os.path.join(self.task_dir, "state"), exist_ok=True)

        # Initialize state with unique DB for this run (or reuse existing DB if resuming)
        # Auto-detect resume mode if DB exists with data (allows --task to resume properly)
        db_exists = os.path.exists(self.db_path)
        should_resume = bool(resume_run_id) or db_exists
        self.state = ReinState(self.db_path, resume=should_resume)

        # Initialize refactored components
        self.config_loader = ConfigLoader(agents_dir=self.agents_dir, logger=self._write_rein_log)
        # Provider will be initialized when workflow config is loaded (see _init_provider)
        self._provider = None

        # Cost/token tracking
        self._block_usage: Dict[str, UsageStats] = {}  # block_name -> usage
        self._total_usage = UsageStats()  # Accumulated totals

        # Write metadata
        if resume_run_id:
            # Resuming from previous run - don't create new start_time
            self.metadata = {
                "run_id": resume_run_id,
                "run_dir": self.run_dir,
                "db_path": self.db_path,
                "max_parallel": max_parallel,
                "resumed_at": datetime.now().isoformat(),
            }
            self._write_rein_log(f"REIN RESUMED | run_id={resume_run_id} | db={self.db_path}")
        else:
            self.metadata = {
                "start_time": datetime.now().isoformat(),
                "run_id": timestamp,
                "run_dir": self.run_dir,
                "db_path": self.db_path,
                "max_parallel": max_parallel,
            }
            self._write_rein_log(f"REIN STARTED | run_id={timestamp} | db={self.db_path} | max_parallel={max_parallel}")

    def _write_rein_log(self, message):
        """Write to rein's own log file with shared credential scrubbing."""
        try:
            clean_message = scrub_secrets(str(message))
            with open(self.rein_log_file, "a") as f:
                timestamp = datetime.now().isoformat()
                f.write(f"{timestamp} | {clean_message}\n")
                f.flush()
        except Exception as e:
            logger.error("Log write failed: %s", e)

    def create_task(self, flow_name: str, input_params: dict = None) -> str:
        """Create a new task directory and return task_id (v3.0: new structure)"""
        # Created exclusively: two runs started in the same second must not
        # share a directory (see rein.tasks.new_task_dir).
        task_id, task_dir = _new_task_dir(self.tasks_root, datetime.now())

        # Create task directory structure (v3.0)
        os.makedirs(os.path.join(task_dir, "input"), exist_ok=True)  # Workflow input
        os.makedirs(os.path.join(task_dir, "output"), exist_ok=True)  # Workflow output
        os.makedirs(os.path.join(task_dir, "state"), exist_ok=True)  # State/logs

        # Write task.json to input/ directory (v3.0)
        task_json = {
            "id": task_id,
            "flow": flow_name,
            "input": input_params or {},
            "created": datetime.now().isoformat(),
            "status": "pending",
        }

        with open(os.path.join(task_dir, "input", "task.json"), "w") as f:
            json.dump(task_json, f, indent=2, ensure_ascii=False)

        # Write initial status file to state/
        with open(os.path.join(task_dir, "state", "status"), "w") as f:
            f.write("pending\n")

        self._write_rein_log(f"TASK CREATED | {task_id} | flow={flow_name} | dir={task_dir}")
        return task_id

    def _get_block_dir(self, block_name: str) -> str:
        """Get/create block directory (delegates to output module)"""
        return get_block_dir(self.task_dir, self.workflow_dir, block_name)

    def _get_output_dir(self, block_name: str = None) -> str:
        """Get output directory (delegates to output module)"""
        return get_output_dir(self.task_dir, self.workflow_dir, block_name)

    def _save_readable_output(self, json_file: str, block_name: str, result: str):
        """Save readable MD output (delegates to output module)"""
        save_readable_output(json_file, block_name, result, self._write_rein_log)

    def load_config(self, config: dict, workflow_file: str = None):
        """Load block configuration"""
        self.config = config  # Save full config for task mode
        self.workflow_file = workflow_file  # Save workflow file path
        self.all_blocks = config.get("blocks", [])
        self.timeout = config.get("timeout", None)  # timeout in seconds
        self.team_name = config.get("team", None)  # PHASE 2.5: team name
        self.on_error = config.get("on_error", None)  # Global error handler script
        self.default_max_runs = config.get("default_max_runs", 3)  # Default loop limit
        self.time_budget = tb.run_budget(config)
        self.block_time_budgets = tb.block_budgets(self.all_blocks)

        # Extract workflow directory from file path (for relative logic paths)
        if workflow_file:
            self.workflow_dir = os.path.dirname(os.path.abspath(workflow_file))
        else:
            self.workflow_dir = os.getcwd()

        # Load .env file from flow directory if exists
        self._load_env_file(self.workflow_dir)

        # Initialize LLM provider from workflow config
        self._init_provider(config)

        self._write_rein_log(
            f"CONFIG LOADED | {len(self.all_blocks)} blocks | timeout={self.timeout}s | workflow_dir={self.workflow_dir}"
        )

        # Pre-flight validation (Phase 1: Schema validation)
        if HAS_VALIDATION and workflow_file:
            self._run_preflight_validation(workflow_file)

        # Input validation (v2.6.0: declarative inputs)
        self._validate_task_inputs(config)

        self._initialize_all_processes()

        # The clock of the run starts the first time the flow is loaded for
        # this task and is never restarted: budget_start keeps the first value.
        self._budget_start(tb.RUN_KEY)

        # If resuming, load state from database
        if self.resume_run_id:
            self._load_state_from_db()

    def _run_preflight_validation(self, workflow_file: str):
        """Schema validation (delegates to ConfigLoader)"""
        self.config_loader.run_preflight_validation(
            workflow_file,
            console_info=console.info,
            console_error=console.error,
            pkg_logger=logger,
        )

    def _validate_task_inputs(self, config: dict):
        """Validate task inputs (delegates to ConfigLoader)"""
        self.config_loader.validate_task_inputs(
            config,
            self.task_input,
            console_error=console.error,
            pkg_logger=logger,
        )

    def _load_env_file(self, workflow_dir: str):
        """Load .env file from flow directory (delegates to ConfigLoader)"""
        self.config_loader.load_env_file(workflow_dir)

    def load_team(self, team_name: str) -> str:
        """Load team configuration and return tone (delegates to ConfigLoader)"""
        return self.config_loader.load_team(team_name)

    def load_specialist(self, specialist_name: str) -> str:
        """Load specialist instructions from MD file (delegates to ConfigLoader)"""
        return self.config_loader.load_specialist(specialist_name)

    def assemble_prompt(self, block: dict, team_tone: str) -> str:
        """Assemble full prompt from specialists + team tone + block prompt (PHASE 2.5)"""
        try:
            # Load specialist instructions
            specialist_text = ""
            for agent in prompt_assembler.extract_block_agents(block):
                spec = self.load_specialist(agent)
                specialist_text += f"\n---\n{spec}"

            prompt = block.get("prompt", "")

            # Substitute task.input.* placeholders
            prompt = prompt_assembler.substitute_task_inputs(prompt, self.task_input, self._write_rein_log)

            # Substitute {{ file.json }} placeholders
            prompt = prompt_assembler.substitute_file_placeholders(
                prompt, self.task_dir, self.workflow_dir, self._write_rein_log
            )

            # Safety net: unresolved placeholders
            prompt_assembler.check_unresolved_inputs(prompt, self.task_input)

            full_prompt = prompt_assembler.build_final_prompt(team_tone, specialist_text, prompt)
            self._write_rein_log(f"ASSEMBLED PROMPT | len={len(full_prompt)} | first_200={full_prompt[:200]}")
            return full_prompt
        except ValueError:
            raise
        except Exception as e:
            self._write_rein_log(f"PROMPT ASSEMBLY ERROR | {str(e)}")
            return ""

    def _init_provider(self, workflow_config: dict):
        """Initialize LLM provider from workflow config or environment."""
        if self._provider is not None:
            return  # Already initialized

        provider_cfg = self.config_loader.get_provider_config(workflow_config)
        self._write_rein_log(f"PROVIDER CONFIG | {provider_cfg}")

        try:
            self._provider = create_provider(
                logger=self._write_rein_log,
                **provider_cfg,
            )
            self._write_rein_log(f"PROVIDER READY | {self._provider.provider_name} | model={self._provider.model}")
        except ValueError:
            raise

    def call_claude(self, prompt: str, stage: str, model_override: str = None) -> str:
        """Call LLM provider and track usage (backward-compatible name).

        Args:
            prompt: The assembled prompt text.
            stage: Block name for tracking.
            model_override: Optional model name (from agent config) that takes
                            precedence over the flow-level model.

        Returns only the text; usage is accumulated internally.
        """
        if self._provider is None:
            # Late init with empty config - will auto-detect from env
            self._init_provider({})

        if model_override and hasattr(self._provider, "model"):
            original_model = self._provider.model
            self._provider.model = model_override
            self._write_rein_log(f"MODEL OVERRIDE | {stage} | {original_model} -> {model_override}")
            try:
                text, usage = self._provider.call(prompt, stage)
            finally:
                self._provider.model = original_model
        else:
            text, usage = self._provider.call(prompt, stage)

        self._accumulate_usage(stage, usage)
        return text

    def _accumulate_usage(self, block_name: str, usage: UsageStats):
        """Accumulate per-block and total usage stats."""
        self._block_usage[block_name] = usage
        self._total_usage.input_tokens += usage.input_tokens
        self._total_usage.output_tokens += usage.output_tokens
        self._total_usage.cost += usage.cost
        self._total_usage.duration_ms += usage.duration_ms
        if not self._total_usage.provider:
            self._total_usage.provider = usage.provider
            self._total_usage.model = usage.model

    def _prepare_input_dir(self, block_name: str, depends_on: list) -> str:
        """Create task/block/inputs/ directory (v3.0: no symlinks, direct reads via task_dir)"""
        # Get block directory (creates inputs/, outputs/, logs/)
        block_dir = self._get_block_dir(block_name)
        input_dir = os.path.join(block_dir, "inputs")

        # Log dependencies for debugging (scripts read directly from task_dir/dep/outputs/)
        for dep in depends_on:
            dep_output = os.path.join(self.task_dir, dep, "outputs", "result.json")
            if os.path.exists(dep_output):
                self._write_rein_log(f"INPUT DEP | {block_name} <- {dep}/outputs/result.json")
            else:
                self._write_rein_log(f"INPUT WARN | {block_name} | dependency not ready: {dep}")

        return input_dir

    def _children(self) -> ChildRegistry:
        if self._child_registry is None or self._child_registry.task_dir != self.task_dir:
            self._child_registry = ChildRegistry(self.task_dir, self._write_rein_log)
        return self._child_registry

    def _run_logic(
        self,
        script_path: str,
        data_file: str,
        workflow_dir: str,
        input_dir: str = None,
        block_config: dict = None,
        linux_user: str = None,
        run_count: int = 0,
    ) -> bool:
        """Run logic script (delegates to LogicRunner)"""
        block_name = block_config.get("name") if block_config else None
        block_dir = self._get_block_dir(block_name) if block_name and self.task_dir else None
        depends_on = block_config.get("depends_on", []) if block_config else []

        # Create LogicRunner with current context
        runner = LogicRunner(
            task_dir=self.task_dir,
            workflow_dir=workflow_dir,
            task_id=self.task_id,
            task_input=self.task_input,
            logger=self._write_rein_log,
            children=self._children(),
        )

        # Block-level timeout override (v3.3 feature)
        block_timeout = block_config.get("timeout") if block_config else None
        # A block with a time budget and no `timeout` of its own is limited
        # by the budget alone: the default script limit would cut short a
        # script the budget still allows.
        budget_only = not block_timeout and block_name in self.block_time_budgets

        return runner.run(
            script_path=script_path,
            output_file=data_file,
            block_name=block_name,
            block_dir=block_dir,
            input_dir=input_dir,
            depends_on=depends_on,
            block_config=block_config,
            linux_user=linux_user,
            run_count=run_count,
            timeout_override=block_timeout,
            no_timeout=budget_only,
        )

    def _load_state_from_db(self):
        """Load workflow state from database when resuming"""
        try:
            # Load all processes from DB
            db_processes = self.state.get_all_processes()

            # Update our in-memory processes with DB state
            for db_proc in db_processes:
                if db_proc.name in self.processes:
                    # Update status and completed set
                    self.processes[db_proc.name].status = db_proc.status
                    self.processes[db_proc.name].exit_code = db_proc.exit_code
                    self.processes[db_proc.name].cpu_percent = db_proc.cpu_percent
                    self.processes[db_proc.name].memory_mb = db_proc.memory_mb
                    self.processes[db_proc.name].progress = db_proc.progress
                    self.processes[db_proc.name].pid = db_proc.pid

                    # Mark completed processes in our tracking set
                    if db_proc.status in ("done", "failed", "skipped"):
                        self.completed.add(db_proc.name)

            completed_count = len(self.completed)
            self._write_rein_log(f"STATE LOADED | {completed_count}/{len(self.processes)} processes restored from DB")
        except Exception as e:
            self._write_rein_log(f"STATE LOAD ERROR | {str(e)}")

    def _calculate_phase(self, depends_on: List[str], block_phases: Dict[str, int]) -> int:
        """Calculate phase number based on dependencies"""
        if not depends_on:
            return 1
        max_dep_phase = max(block_phases.get(dep, 0) for dep in depends_on) if depends_on else 0
        return max_dep_phase + 1

    # State machine delegation -- logic lives in rein.state_machine module.
    # These methods preserve the original signatures for backward compat
    # with tests and external callers.

    def _get_dependents_map(self) -> Dict[str, List[str]]:
        return state_machine.get_dependents_map(self.all_blocks)

    def _is_backward_routing(self, source_block: str, target_block: str) -> bool:
        return state_machine.is_backward_routing(self.block_configs, source_block, target_block)

    def _cascade_invalidation(self, failed_blocks: Set[str], dependents_map: Dict[str, List[str]]) -> Set[str]:
        return state_machine.cascade_invalidation(failed_blocks, dependents_map, self._write_rein_log)

    def _get_running_names(self) -> set:
        return state_machine.collect_running_names(self.processes, self.lock)

    def _re_evaluate_pending(self, pending: dict, spawned: set = None):
        running = state_machine.collect_running_names(self.processes, self.lock)
        to_add = state_machine.find_blocks_needing_repending(self.all_blocks, pending, self.completed, running)
        for block in to_add:
            name = block.get("name") or block.get("stage", "unknown")
            pending[name] = block
            if spawned is not None:
                spawned.discard(name)

    def _detect_orphans(self, pending: dict):
        orphans = state_machine.detect_orphans(
            pending, self.completed, self._has_running_processes, self._write_rein_log
        )
        for name in orphans:
            self.completed.add(name)
            del pending[name]

    def _is_stuck(self, pending: dict) -> bool:
        return state_machine.is_stuck(pending, self.completed)

    def _clean_block_outputs(self, block_name: str):
        """Delete output files for a block to prevent stale data."""
        import shutil

        outputs_dir = os.path.join(self.run_dir, block_name, "outputs")
        if os.path.exists(outputs_dir):
            shutil.rmtree(outputs_dir)
            self._write_rein_log(f"CLEANUP | {block_name} | removed outputs")

    def _initialize_all_processes(self):
        """Initialize all processes in DB with 'waiting' status (or restore existing)"""
        # First, load existing processes from DB to check for completed blocks
        existing_status = {}
        try:
            for db_proc in self.state.get_all_processes():
                existing_status[db_proc.name] = db_proc.status
                # Restore run_counts from completed_runs (actual executions),
                # not run_count (routing entries). This prevents forward-routed
                # blocks from being seen as "already ran" in step mode.
                if db_proc.completed_runs > 0:
                    self.run_counts[db_proc.name] = db_proc.completed_runs
        except Exception:
            pass

        # Cascade invalidation: find failed/running blocks and their downstream dependents
        needs_rerun: Set[str] = set()
        failed_blocks = {name for name, status in existing_status.items() if status in ("failed", "running")}
        if failed_blocks:
            dependents_map = self._get_dependents_map()
            needs_rerun = self._cascade_invalidation(failed_blocks, dependents_map)
            self._write_rein_log(
                f"RESUME | {len(failed_blocks)} failed/running blocks, {len(needs_rerun)} total to re-run"
            )
            # TODO: cleanup disabled -- race condition deletes outputs
            # of still-running blocks (Gateway response -> FileNotFoundError).
            # result.json is overwritten on rerun anyway. Re-enable after
            # implementing result versioning (result-000.json, result-001.json).
            # for block_name in needs_rerun:
            #     self._clean_block_outputs(block_name)

        # First pass - calculate phases
        block_phases: Dict[str, int] = {}
        for block in self.all_blocks:
            # Support both 'name' (old) and 'stage' (new Phase 2.5)
            name = block.get("name") or block.get("stage", "unknown")
            depends_on = block.get("depends_on", [])
            phase = self._calculate_phase(depends_on, block_phases)
            block_phases[name] = phase

        # Second pass - create processes with phases (skip if already done)
        restored_count = 0
        for block in self.all_blocks:
            # Support both 'name' (old) and 'stage' (new Phase 2.5)
            name = block.get("name") or block.get("stage", "unknown")
            command = block.get("command", "")  # Make optional for Phase 2.5 blocks
            depends_on = block.get("depends_on", [])
            phase = block_phases[name]
            blocking_pause = block.get("blocking_pause", True)  # default: True (safer)
            agent = block.get("agent", "")  # Get agent name from config
            uid = str(uuid.uuid4())[:8]  # Short UUID (8 chars)

            # STATE MACHINE: read next and max_runs from config (Phase 2.5.4)
            next_spec = block.get("next")
            max_runs = block.get("max_runs", self.default_max_runs)

            # Check if block already completed and not invalidated - skip reinitializing
            prev_status = existing_status.get(name)
            if prev_status in ("done", "skipped") and name not in needs_rerun:
                self._write_rein_log(f"RESUME SKIP | {name} | already {prev_status}")
                self.completed.add(name)
                restored_count += 1
                # Still need to track the process in memory
                process = Process(
                    pid=None,
                    name=name,
                    status=prev_status,
                    start_time=time.time(),
                    command=command,
                    uid=uid,
                    depends_on=depends_on,
                    progress=100,
                    phase=phase,
                    blocking_pause=blocking_pause,
                    agent=agent,
                    next_spec=next_spec,
                    max_runs=max_runs,
                )
                with self.lock:
                    self.processes[uid] = process
                    self.block_configs[name] = block
                continue  # Don't save to DB - keep existing record

            process = Process(
                pid=None,
                name=name,
                status="waiting",
                start_time=time.time(),
                command=command,
                uid=uid,  # Add unique ID
                depends_on=depends_on,
                progress=0,
                phase=phase,
                blocking_pause=blocking_pause,
                agent=agent,  # Add agent
                next_spec=next_spec,  # STATE MACHINE
                max_runs=max_runs,  # STATE MACHINE
            )

            with self.lock:
                self.processes[uid] = process  # Use UID as key
                # Store block config for re-running (STATE MACHINE)
                self.block_configs[name] = block
            self.state.save_process(process)

        if restored_count > 0:
            self._write_rein_log(f"RESUME | Restored {restored_count} completed blocks from previous run")

    def _find_process_by_name(self, name: str) -> Optional[tuple]:
        """Find process by name, return (uid, process)"""
        with self.lock:
            for uid, proc in self.processes.items():
                if proc.name == name:
                    return (uid, proc)
        return None

    def _get_previous_blocks_status(self, block: dict) -> List[str]:
        """Get status of previous blocks - return list of failed block names"""
        failed_blocks = []
        with self.lock:
            for uid, proc in self.processes.items():
                if proc.status == "failed":
                    failed_blocks.append(proc.name)
        return failed_blocks

    def _should_execute_block(self, block: dict, previous_failed: List[str]) -> bool:
        return block_resolver.should_execute_block(block, previous_failed)

    def _should_continue_after_failure(self, block: dict, block_failed: bool) -> bool:
        return block_resolver.should_continue_after_failure(block, block_failed)

    def _evaluate_next_block(self, block: dict, result_data: dict) -> Optional[str]:
        return block_resolver.evaluate_next_block(block, result_data, self._write_rein_log)

    def _evaluate_condition(self, expr: str, result_data: dict) -> bool:
        return block_resolver.evaluate_condition(expr, result_data, self._write_rein_log)

    def _resolve_path(self, path: str, data: dict) -> any:
        return block_resolver.resolve_path(path, data)

    def spawn_process(self, block: dict, team_tone: str = "", from_next_queue: bool = False) -> Optional[Process]:
        """Spawn a new block execution (PHASE 2.5: Claude API instead of subprocess)"""
        name = block.get("name") or block.get("stage", "unknown")

        # Skip if block already completed (resume mode)
        if name in self.completed:
            self._write_rein_log(f"SPAWN SKIP | {name} | already completed (resume)")
            return "skipped"

        depends_on = block.get("depends_on", [])

        # Check if dependencies are met and not blocking-paused
        # Skip dep check for blocks triggered via next_queue (routing already validated)
        if depends_on and not from_next_queue:
            missing = [dep for dep in depends_on if dep not in self.completed]
            if missing:
                return None  # Dependencies not ready

            # Check if any dependency is paused with blocking_pause=True
            with self.lock:
                for uid, proc in self.processes.items():
                    if proc.name in depends_on and proc.status == "paused" and proc.blocking_pause:
                        return None  # Blocked by paused dependency

        # Check if block should be skipped due to previous failures (FLOW CONTROL)
        previous_failed = self._get_previous_blocks_status(block)
        if not self._should_execute_block(block, previous_failed):
            self._write_rein_log(f"BLOCK SKIPPED | {name} | skip_if_previous_failed=true and failures detected")
            return "skipped"  # Return special marker for skipped blocks

        # A block can be reached twice at once: through depends_on and through
        # the routing queue. If it is already running, do not start it again.
        already = self._find_process_by_name(name)
        if already and already[1].status == "running":
            return "skipped" if from_next_queue else None

        self.semaphore.acquire()

        try:
            # Find process
            result = self._find_process_by_name(name)
            if not result:
                raise Exception(f"Block {name} not found")

            uid, process = result
            process.status = "running"
            process.start_time = time.time()
            process.progress = 0
            process.pid = os.getpid()  # Use current process PID (no subprocess)

            self.state.save_process(process)
            if name in self.block_time_budgets:
                self._budget_start(name)

            # Log block start
            depends_str = f" | depends_on={process.depends_on}" if process.depends_on else ""
            agent_str = f" | agent={process.agent}" if process.agent else ""
            self._write_rein_log(f"BLOCK STARTED | {name}[{uid}] | phase={process.phase}{agent_str}{depends_str}")

            # Execute in background thread
            threading.Thread(target=self._execute_block, args=(uid, process, block, team_tone), daemon=True).start()

            return process
        except Exception as e:
            self._write_rein_log(f"SPAWN ERROR | {name} | {str(e)}")
            self.semaphore.release()
            return None

    def _execute_block(self, uid: str, process: Process, block: dict, team_tone: str):
        """Execute block (PHASE 2.5: Call Claude API with Logic Phases)"""
        name = process.name
        block_failed = False
        attempt_no = self._attempt_no.get(name, 0)

        # Create per-run log
        run_log = RunLogger(self.task_dir, name, process.run_count)
        run_log.write(
            "BLOCK START", f"run={process.run_count} agent={process.agent or 'default'} phase={process.phase}"
        )

        # Event marker for WebSocket broadcast (must be stdout for daemon parsing)
        console.info("[BLOCK_START] task=%s block=%s", self.task_id, name)

        try:
            # Load agent config if block has agent: field
            agent_ref = block.get("agent", "")
            agent_cfg = None
            if agent_ref:
                agent_cfg = load_agent_config(agent_ref, self.agents_dir)
                if agent_cfg:
                    self._write_rein_log(
                        f"AGENT CONFIG | {name} | agent={agent_cfg.name} | "
                        f"model={agent_cfg.model or 'default'} | "
                        f"linux_user={agent_cfg.linux_user or 'current'}"
                    )
                    # Validate forbidden_behavior before execution
                    violation = validate_forbidden_behavior(agent_cfg, block)
                    if violation:
                        raise Exception(f"Agent policy violation: {violation}")
                else:
                    self._write_rein_log(f"AGENT CONFIG | {name} | agent={agent_ref} | not found, using defaults")

            process.progress = 25
            self.state.save_process(process)

            # Get workflow directory for relative logic paths
            workflow_dir = self.workflow_dir

            # Get logic configuration
            logic_config = block.get("logic", {})

            # Save file path (v3.0: task/block/outputs/result.json)
            output_dir = self._get_output_dir(name)
            save_file = os.path.join(output_dir, "result.json")
            os.makedirs(output_dir, exist_ok=True)

            # v2.5.5: Prepare input directory with symlinks to dependency outputs
            depends_on = block.get("depends_on", [])
            input_dir = self._prepare_input_dir(name, depends_on)

            # Resolve linux_user from agent config
            agent_linux_user = agent_cfg.linux_user if agent_cfg and agent_cfg.linux_user else None

            # PRE-PHASE: Run pre-processing logic (before Claude)
            if logic_config.get("pre"):
                run_log.write("LOGIC.PRE START", f"script={logic_config['pre']}")
                if not self._run_logic(
                    logic_config["pre"],
                    save_file,
                    workflow_dir,
                    input_dir,
                    block,
                    linux_user=agent_linux_user,
                    run_count=process.run_count,
                ):
                    run_log.write("LOGIC.PRE FAILED", f"script={logic_config['pre']}")
                    raise Exception(f"Pre-phase logic failed: {logic_config['pre']}")
                run_log.write("LOGIC.PRE OK", f"script={logic_config['pre']}")

            # CLAUDE-PHASE: Call Claude API or run custom script
            custom_script = logic_config.get("custom")
            if custom_script:
                # CUSTOM MODE: Skip Claude call
                # If custom is a string (path) - run that script
                # If custom is True (boolean) - skip Claude, pre script already did everything
                if isinstance(custom_script, str):
                    self._write_rein_log(f"CUSTOM SCRIPT | {name} | script={custom_script}")
                    if not self._run_logic(
                        custom_script,
                        save_file,
                        workflow_dir,
                        input_dir,
                        block,
                        linux_user=agent_linux_user,
                        run_count=process.run_count,
                    ):
                        raise Exception(f"Custom logic failed: {custom_script}")
                else:
                    self._write_rein_log(f"CUSTOM SKIP | {name} | pre script handled Claude call")
                process.progress = 75
            else:
                # Check if this is a PHASE 2.5 block (has agents/specialist + prompt) or old block (has command)
                has_agents_or_specialist = "agents" in block or "specialist" in block
                has_prompt = "prompt" in block
                self._write_rein_log(
                    f"DEBUG | block={name} | has_agents={has_agents_or_specialist} | has_prompt={has_prompt} | team_tone={bool(team_tone)}"
                )
                if has_agents_or_specialist and has_prompt and team_tone:
                    # PHASE 2.5: Claude API execution
                    prompt = self.assemble_prompt(block, team_tone)
                    run_log.write("PROMPT", f"chars={len(prompt)} preview={prompt[:200]!r}")
                    process.progress = 50
                    self.state.save_process(process)

                    # Call Claude (priority: block.model > agent_cfg.model > workflow default)
                    block_model = block.get("model") or None
                    agent_model = agent_cfg.model if agent_cfg and agent_cfg.model else None
                    model_override = block_model or agent_model
                    import time as _time

                    _call_start = _time.time()
                    result = self.call_claude(prompt, name, model_override=model_override)
                    _call_dur = _time.time() - _call_start
                    run_log.write("LLM RESPONSE", f"chars={len(result)} duration={_call_dur:.1f}s")
                    process.progress = 75
                else:
                    # FALLBACK: Old system (shell execution)
                    command = block.get("command", "")
                    if not command:
                        raise Exception(f"No command or agents+prompt for block {name}")

                    env = os.environ.copy()
                    env["REIN_LOG_DIR"] = self.log_dir

                    import shlex

                    proc = subprocess.Popen(
                        shlex.split(command),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env=env,
                        start_new_session=True,
                    )
                    self._children().started(name, proc)
                    try:
                        stdout, stderr = proc.communicate()
                    finally:
                        self._children().finished(proc)
                    result = stdout.decode() if stdout else ""

                    if proc.returncode != 0:
                        self._write_rein_log(f"COMMAND ERROR | {name} | {stderr.decode() if stderr else ''}")

                    process.progress = 75

                # Save result from Claude (only if not custom - custom script saves its own result).
                # Scrub credentials from result before persistence so a leaked
                # task directory never exposes provider API keys.
                block_usage = self._block_usage.get(name)
                save_data = {
                    "stage": name,
                    "result": scrub_secrets(result) if isinstance(result, str) else result,
                    "timestamp": datetime.now().isoformat(),
                }
                if block_usage:
                    save_data["usage"] = block_usage.to_dict()
                with open(save_file, "w") as f:
                    json.dump(save_data, f, indent=2, ensure_ascii=False)

            # POST-PHASE: Run post-processing logic (after Claude)
            if logic_config.get("post"):
                run_log.write("LOGIC.POST START", f"script={logic_config['post']}")
                if not self._run_logic(
                    logic_config["post"],
                    save_file,
                    workflow_dir,
                    input_dir,
                    block,
                    linux_user=agent_linux_user,
                    run_count=process.run_count,
                ):
                    run_log.write("LOGIC.POST FAILED", f"script={logic_config['post']}")
                    raise Exception(f"Post-phase logic failed: {logic_config['post']}")
                run_log.write("LOGIC.POST OK", f"script={logic_config['post']}")

            # VALIDATE-PHASE: Run validation logic
            if logic_config.get("validate"):
                if not self._run_logic(
                    logic_config["validate"],
                    save_file,
                    workflow_dir,
                    input_dir,
                    block,
                    linux_user=agent_linux_user,
                    run_count=process.run_count,
                ):
                    raise Exception(f"Validate-phase logic failed: {logic_config['validate']}")

            # save_as: write an alias copy of result.json under a custom filename
            # so other blocks can reference it as {{ custom_name.json }}.
            save_as = block.get("save_as")
            if save_as and os.path.exists(save_file):
                try:
                    alias_path = os.path.join(output_dir, save_as)
                    shutil.copy2(save_file, alias_path)
                    self._write_rein_log(f"SAVE_AS | {name} | alias={alias_path}")
                except Exception as e:
                    self._write_rein_log(f"SAVE_AS ERROR | {name} | {str(e)}")

            if self._attempt_no.get(name, 0) != attempt_no:
                # The time budget of this attempt ran out while it was still
                # working. The flow has already moved on; do not let a late
                # result mark the block done or route anywhere.
                self._write_rein_log(f"LATE RESULT IGNORED | {name}[{uid}] | its time budget ran out first")
                run_log.write("LATE RESULT", "ignored, time budget ran out first")
                return

            process.progress = 100
            process.status = "done"
            process.exit_code = 0
            self.state.save_process(process)

            # Generate readable MD after block completes (works for both custom and regular blocks)
            if self.config.get("readable_outputs", False) and os.path.exists(save_file):
                try:
                    with open(save_file) as f:
                        data = json.load(f)
                    result_content = data.get("result", "")
                    self._save_readable_output(save_file, name, result_content)
                except Exception as e:
                    self._write_rein_log(f"READABLE OUTPUT ERROR | {name} | {str(e)}")

            self._write_rein_log(f"BLOCK COMPLETED | {name}[{uid}] | saved={save_file}")
            run_log.write("BLOCK DONE", f"status=done saved={save_file}")

            # NOTE: completed.add(name) is DEFERRED until after routing evaluation.
            # This prevents a race condition where downstream blocks see this gate
            # as "completed" before routing decides to send workflow backward.
            routing_went_backward = False

            # Event marker for WebSocket broadcast (must be stdout for daemon parsing)
            console.info("[BLOCK_DONE] task=%s block=%s", self.task_id, name)

            # Track actual completion (out_count) for step mode resume
            process.completed_runs += 1
            self.state.save_process(process)

            # ROUTING: Tag-based routing from block output (v3.3)
            if block.get("routing"):
                routing_went_backward = self._apply_routing(block, name, save_file, run_log) or routing_went_backward

            # STATE MACHINE: Evaluate and trigger next block (Phase 2.5.4)
            if block.get("next") and not block.get("routing"):
                routing_went_backward = (
                    self._apply_next_state_machine(block, name, save_file, run_log) or routing_went_backward
                )

            # Time budget: the attempt ends when the block moves on. A block
            # that routed back to itself is still in the same attempt, so its
            # clock keeps running.
            if name in self._self_routed:
                self._self_routed.discard(name)
            else:
                self._budget_clear(name)

            # Deferred completion: only mark as completed if routing didn't send backward
            if routing_went_backward:
                self._write_rein_log(f"GATE DEFERRED | {name} | not marking completed (routing went backward)")
            else:
                self.completed.add(name)

        except Exception as e:
            if self._attempt_no.get(name, 0) != attempt_no:
                self._write_rein_log(f"LATE FAILURE IGNORED | {name}[{uid}] | its time budget ran out first")
                return
            self._write_rein_log(f"BLOCK FAILED | {name}[{uid}] | {str(e)}")
            run_log.write("BLOCK FAILED", f"error={str(e)}")
            process.status = "failed"
            process.exit_code = 1
            block_failed = True
            self.state.save_process(process)
            self.completed.add(name)
            self._budget_clear(name)

            # Run error handlers: logic.error (per-block) > on_error (global)
            self._run_error_handlers(block, name, str(e), run_log)

            # Check continue_if_failed flag (FLOW CONTROL)
            if not self._should_continue_after_failure(block, block_failed):
                self._write_rein_log(f"WORKFLOW STOPPED | {name} | continue_if_failed=false")
                with self.lock:
                    self.stop_workflow = True
                    self.stop_reason = f"Critical failure in block '{name}' (continue_if_failed=false)"
        finally:
            run_log.close()
            self.semaphore.release()

    def _reset_block_for_rerun(self, target_name: str, new_run_count: int) -> None:
        """Reset a process back to waiting state so it can re-run.

        Must be called while holding self.lock.
        """
        for proc_uid, proc in self.processes.items():
            if proc.name == target_name:
                proc.status = "waiting"
                proc.progress = 0
                proc.run_count = new_run_count
                self.state.save_process(proc)
                return

    def _invalidate_cascade(self, cascade_set: set) -> None:
        """Reset all processes in cascade_set back to waiting (if not running).

        Must be called while holding self.lock.
        """
        for dep_name in cascade_set:
            self.completed.discard(dep_name)
            for proc_uid, proc in self.processes.items():
                if proc.name == dep_name:
                    if proc.status != "running":
                        proc.status = "waiting"
                        proc.progress = 0
                        self.state.save_process(proc)
                    break

    def _apply_routing(self, block: dict, name: str, save_file: str, run_log, forced_target: str = None) -> bool:
        """Apply tag-based routing (v3.3) after block completion.

        With forced_target the result file is not read: the block did not
        produce a verdict (its time budget ran out) and the caller names the
        block to go to.

        Returns True if routing went backward (gate should defer completion).
        """
        routing_went_backward = False
        try:
            routing = block["routing"]
            if forced_target:
                next_block_name, matched_signal = forced_target, "time_budget"
            else:
                result_text = routing_engine.read_result_text(save_file)
                signals = routing_engine.extract_verdict_signals(result_text)
                next_block_name, matched_signal = routing_engine.match_routing_rule(routing, signals)

            if next_block_name == "_stop":
                self._write_rein_log(f"ROUTING STOP | {name} | signal={matched_signal}")
                return False

            if not next_block_name:
                return False

            current_runs = self.run_counts.get(next_block_name, 0)
            next_block_config = self.block_configs.get(next_block_name)
            max_runs_val = (
                next_block_config.get("max_runs", self.default_max_runs) if next_block_config else self.default_max_runs
            )

            if current_runs >= max_runs_val:
                self._write_rein_log(
                    f"ROUTING BLOCKED | {next_block_name} | run_count={current_runs} >= max_runs={max_runs_val}"
                )
                with self.lock:
                    self.completed.add(next_block_name)
                    self._write_rein_log(f"ROUTING FORCED COMPLETE | {next_block_name} | max_runs exhausted")
                return False

            self.run_counts[next_block_name] = current_runs + 1
            with self.lock:
                self.completed.discard(next_block_name)
                self._reset_block_for_rerun(next_block_name, self.run_counts[next_block_name])

                # Cascade: invalidate all blocks that depend on the reset block
                dependents_map = self._get_dependents_map()
                cascade = self._cascade_invalidation({next_block_name}, dependents_map)
                cascade.discard(next_block_name)  # already reset above

                # Backward routing: also invalidate gate dependents
                is_backward = self._is_backward_routing(name, next_block_name)
                if is_backward:
                    gate_dependents = set(dependents_map.get(name, []))
                    gate_dependents.discard(next_block_name)
                    cascade.update(gate_dependents)

                self._invalidate_cascade(cascade)

                if cascade:
                    self._write_rein_log(f"ROUTING CASCADE | invalidated: {cascade}")

                # Skip non-chosen routing branches so main loop won't spawn them
                # via depends_on scheduling.
                skip_set = state_machine.compute_routing_skip_set(routing, next_block_name, name, dependents_map)
                for skipped_name in skip_set:
                    self.completed.add(skipped_name)
                    for proc_uid, proc in self.processes.items():
                        if proc.name == skipped_name and proc.status not in ("running", "done", "failed"):
                            proc.status = "skipped"
                            proc.exit_code = 0
                            self.state.save_process(proc)
                            break
                if skip_set:
                    self._write_rein_log(f"ROUTING SKIP BRANCHES | {name} -> {next_block_name} | skipped={skip_set}")

                # Time budget: going back to itself with a verdict continues
                # the same attempt; entering any other block, or being sent
                # back after running out of time, starts a new one.
                if next_block_name == name and not forced_target:
                    self._self_routed.add(name)
                else:
                    self._budget_clear(next_block_name)

                self.next_queue.append((next_block_name, {}))
                if is_backward:
                    routing_went_backward = True

            self._write_rein_log(
                f"ROUTING | {name} -> {next_block_name} | signal={matched_signal} | run={self.run_counts[next_block_name]}/{max_runs_val}"
            )
            if run_log:
                run_log.write("ROUTING", f"-> {next_block_name} signal={matched_signal}")

        except Exception as e:
            self._write_rein_log(f"ROUTING ERROR | {name} | {str(e)}")

        return routing_went_backward

    def _apply_next_state_machine(self, block: dict, name: str, save_file: str, run_log) -> bool:
        """Apply state machine `next:` evaluation after block completion.

        Returns True if routing went backward (gate should defer completion).
        """
        routing_went_backward = False
        try:
            result_data = routing_engine.parse_result_data(save_file)
            if result_data:
                result_data["_stage"] = name
            next_block_name = self._evaluate_next_block(block, result_data)

            if not next_block_name:
                return False

            # Check max_runs for loop protection
            current_runs = self.run_counts.get(next_block_name, 0)
            next_block_config = self.block_configs.get(next_block_name)
            max_runs = (
                next_block_config.get("max_runs", self.default_max_runs) if next_block_config else self.default_max_runs
            )

            if current_runs >= max_runs:
                self._write_rein_log(
                    f"NEXT BLOCKED | {next_block_name} | run_count={current_runs} >= max_runs={max_runs}"
                )
                with self.lock:
                    self.completed.add(next_block_name)
                    self._write_rein_log(
                        f"NEXT FORCED COMPLETE | {next_block_name} | max_runs exhausted, marking completed"
                    )
                return False

            # Increment run count and add to next queue
            self.run_counts[next_block_name] = current_runs + 1
            with self.lock:
                self.completed.discard(next_block_name)
                self._reset_block_for_rerun(next_block_name, self.run_counts[next_block_name])

                # Gate fix: invalidate blocks depending on this gate (except target)
                dependents_map = self._get_dependents_map()
                gate_deps = set(dependents_map.get(name, []))
                gate_deps.discard(next_block_name)
                self._invalidate_cascade(gate_deps)

                if gate_deps:
                    self._write_rein_log(f"GATE CASCADE | {name} | invalidated: {gate_deps}")

                if next_block_name == name:
                    self._self_routed.add(name)
                else:
                    self._budget_clear(next_block_name)

                self.next_queue.append((next_block_name, result_data))
                if current_runs > 0:
                    routing_went_backward = True

            self._write_rein_log(
                f"NEXT QUEUED | {name} -> {next_block_name} | run={self.run_counts[next_block_name]}/{max_runs}"
            )
            run_log.write("NEXT", f"-> {next_block_name} run={self.run_counts[next_block_name]}/{max_runs}")
        except Exception as e:
            self._write_rein_log(f"NEXT EVAL ERROR | {name} | {str(e)}")

        return routing_went_backward

    def _now(self) -> float:
        """Current time. A method so that tests can stop the clock."""
        return time.time()

    def _budgets(self) -> Dict[str, tuple]:
        """Clocks of this task: {name: (started_at, expired_at)}."""
        if self._budget_rows is None:
            self._budget_rows = self.state.budget_rows()
        return self._budget_rows

    def _budget_start(self, name: str) -> None:
        """Start a clock unless it is already running (the first start wins)."""
        if name not in self._budgets():
            now = self._now()
            self.state.budget_start(name, now)
            self._budget_rows[name] = (now, None)

    def _budget_clear(self, name: str) -> None:
        if name in self._budgets():
            self.state.budget_clear(name)
            self._budget_rows.pop(name, None)

    def _budget_claim(self, name: str, now: float) -> bool:
        claimed = self.state.budget_claim_expiry(name, now)
        row = self._budgets().get(name)
        if row:
            self._budget_rows[name] = (row[0], row[1] or now)
        return claimed

    def enforce_time_budgets(self) -> bool:
        """Fail whatever has run out of time. Returns True if the run is over.

        Safe to call as often as anyone likes and from any process that holds
        the task: the start times live in the state database, and the claim on
        an expiry is conditional, so each expiry is acted on exactly once.
        """
        now = self._now()
        rows = self._budgets()

        run_row = rows.get(tb.RUN_KEY)
        if run_row and run_row[1]:
            return True  # stopped for this earlier
        if self.time_budget and run_row and now - run_row[0] > self.time_budget:
            if self._budget_claim(tb.RUN_KEY, now):
                self._expire_run(now - run_row[0])
            return True

        for name, budget in self.block_time_budgets.items():
            row = rows.get(name)
            if not row or row[1] or now - row[0] <= budget:
                continue
            if self._budget_claim(name, now):
                self._expire_block(name, now - row[0], budget)
        return False

    def _expire_block(self, name: str, elapsed: float, budget: int) -> None:
        """A block did not produce its result within its time budget."""
        block = self.block_configs.get(name) or {}
        reason = f"time budget exceeded: {tb.format_seconds(elapsed)} elapsed, budget {tb.format_seconds(budget)}"
        self._write_rein_log(f"TIME BUDGET EXCEEDED | block={name} | elapsed={elapsed:.0f}s > budget={budget}s")
        console.info("[TIME_BUDGET] task=%s block=%s", self.task_id, name)

        # Whatever is still working on this attempt is no longer listened to,
        # and a script of it that is still running is stopped.
        self._attempt_no[name] = self._attempt_no.get(name, 0) + 1
        self._children().stop_block(name, "time budget exceeded")

        # `timeout` is the route for "no answer in time"; without it the
        # block's `fail` route is used; without either it is a plain failure.
        routing = block.get("routing") or {}
        target = routing.get("timeout") or routing.get("fail")

        with self.lock:
            for proc in self.processes.values():
                if proc.name == name:
                    # A routed expiry is settled by the route, like a verdict.
                    # An unrouted one is a failed block, with everything that
                    # means (continue_if_failed, retry on resume).
                    proc.status = "done" if target else "failed"
                    proc.exit_code = 0 if target else 1
                    self.state.save_process(proc)
                    break
            self.completed.add(name)
            self.next_queue = [(queued, data) for queued, data in self.next_queue if queued != name]

        self._record_time_budget_event(name, elapsed, budget)
        self._run_error_handlers(block, name, reason)
        self._budget_clear(name)

        if target:
            self._apply_routing(block, name, None, None, forced_target=target)
        elif not self._should_continue_after_failure(block, True):
            with self.lock:
                self.stop_workflow = True
                self.stop_reason = f"Block '{name}' ran out of its time budget (continue_if_failed=false)"

    def _expire_run(self, elapsed: float) -> None:
        """The run as a whole did not finish within its time budget."""
        reason = (
            f"time budget exceeded: {tb.format_seconds(elapsed)} elapsed, budget {tb.format_seconds(self.time_budget)}"
        )
        self._write_rein_log(f"TIME BUDGET EXCEEDED | run | elapsed={elapsed:.0f}s > budget={self.time_budget}s")
        console.info("[TIME_BUDGET] task=%s run", self.task_id)
        self._fail_unfinished_blocks(reason)
        self._record_time_budget_event(tb.RUN_KEY, elapsed, self.time_budget)
        # The run, not one block, ran out of time: only the global handler applies.
        self._run_error_handlers({}, "", reason)

    def _fail_unfinished_blocks(self, reason: str) -> None:
        """Close a run that is over its time budget: nothing else may start."""
        with self.lock:
            for proc in self.processes.values():
                if proc.status not in ("done", "skipped", "failed"):
                    self._attempt_no[proc.name] = self._attempt_no.get(proc.name, 0) + 1
        self._children().stop_all(reason)
        with self.lock:
            self.next_queue = []
            for proc in self.processes.values():
                if proc.status not in ("done", "skipped", "failed"):
                    proc.status = "failed"
                    proc.exit_code = 1
                    self.state.save_process(proc)
                self.completed.add(proc.name)
            self.stop_workflow = True
            self.stop_reason = reason

    def _record_time_budget_event(self, name: str, elapsed: float, budget: int) -> None:
        """Append to state/time_budget.json, where status readers look."""
        self._time_budget_events += 1
        path = os.path.join(self.task_dir, "state", "time_budget.json")
        try:
            events = []
            if os.path.exists(path):
                with open(path) as f:
                    events = json.load(f)
            events.append(
                {
                    "scope": "block" if name else "run",
                    "block": name,
                    "elapsed_seconds": int(elapsed),
                    "budget_seconds": budget,
                    "at": datetime.now().isoformat(),
                }
            )
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                json.dump(events, f, indent=2)
        except Exception as e:
            self._write_rein_log(f"TIME BUDGET RECORD ERROR | {str(e)}")

    def check_time_budgets(self) -> str:
        """Enforce time budgets without running any block. For `rein --sweep`.

        Returns "busy" when another process holds the task (it enforces the
        budgets itself), "expired" when something was found over budget, and
        "ok" otherwise.
        """
        lock_path = os.path.join(self.task_dir, "state", "rein.lock")
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        lock_fd = open(lock_path, "w")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            lock_fd.close()
            return "busy"
        try:
            self._budget_rows = None  # the lock is ours now: read the clocks afresh
            run_was_over = bool((self._budgets().get(tb.RUN_KEY) or (0, None))[1])
            run_over = self.enforce_time_budgets()
            if run_over:
                # Loading the flow put unfinished blocks back to waiting; a run
                # that is over stays closed.
                self._fail_unfinished_blocks(self.stop_reason or "time budget exceeded")
            if run_over and not run_was_over or self._time_budget_events:
                if state_machine.all_blocks_completed(self.all_blocks, self.completed) and not self.next_queue:
                    self._finalize_run()
                return "expired"
            return "ok"
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            lock_fd.close()

    def _run_error_handlers(self, block: dict, block_name: str, error_msg: str, run_log=None):
        """Delegate to error_handlers module."""
        error_handlers.run_error_handlers(
            block=block,
            block_name=block_name,
            error_msg=error_msg,
            workflow_dir=self.workflow_dir,
            task_dir=self.task_dir,
            task_id=self.task_id or "",
            flow_name=self.flow_name or "",
            global_on_error=self.on_error,
            log_fn=self._write_rein_log,
            run_log=run_log,
        )

    def _monitor_process(self, uid: str, proc: subprocess.Popen, process: Process):
        """Monitor process and collect metrics"""
        name = process.name  # Get name from process object
        try:
            ps_proc = psutil.Process(proc.pid)

            # Thread to read stdout and extract progress from JSON
            def read_output():
                try:
                    if proc.stdout:
                        for line in proc.stdout:
                            try:
                                line = line.decode().strip()
                                # Parse JSON progress lines: [JSON] {...}
                                if line.startswith("[JSON] "):
                                    json_str = line[7:]  # Remove "[JSON] " prefix
                                    data = json.loads(json_str)
                                    if data.get("type") == "progress":
                                        progress = data.get("progress", 0)
                                        process.progress = progress
                                        # Also save to database immediately
                                        self.state.save_process(process)
                            except (json.JSONDecodeError, ValueError, KeyError):
                                pass
                except Exception:
                    pass

            output_thread = threading.Thread(target=read_output, daemon=True)
            output_thread.start()

            # Also read stderr to prevent pipe buffer overflow
            def read_errors():
                try:
                    if proc.stderr:
                        for line in proc.stderr:
                            pass  # Discard stderr
                except Exception:
                    pass

            error_thread = threading.Thread(target=read_errors, daemon=True)
            error_thread.start()

            # Wait for process to complete
            while self.running and proc.poll() is None:
                try:
                    process.cpu_percent = ps_proc.cpu_percent(interval=0.1)
                    process.memory_mb = ps_proc.memory_info().rss / 1024 / 1024
                except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                    pass

                self.state.save_process(process)
                time.sleep(0.25)

            # Process finished - get final status immediately
            exit_code = proc.poll()
            if exit_code is None:
                # Try one more time if poll returned None
                time.sleep(0.1)
                exit_code = proc.poll() or 0

            process.exit_code = exit_code
            process.progress = 100

            # Verify result file (minimal acceptance criteria)
            result_file = os.path.join(self.log_dir, f"{name}.result")
            result_file_exists = os.path.exists(result_file) and os.path.getsize(result_file) > 0

            # Determine final status based on exit code AND result file
            if exit_code == 0 and result_file_exists:
                process.status = "done"
                verification_msg = "result_file_exists"
            elif exit_code != 0 or not result_file_exists:
                process.status = "failed"
                if not result_file_exists:
                    verification_msg = "result_file_missing"
                else:
                    verification_msg = "non_zero_exit"
            else:
                process.status = "done"
                verification_msg = "success"

            # Mark as completed
            with self.lock:
                self.completed.add(name)

            # Final save with status update
            self.state.save_process(process)

            # Log process completion with result verification
            elapsed = time.time() - process.start_time
            self._write_rein_log(
                f"PROCESS {'COMPLETED' if process.status == 'done' else 'FAILED'} | {name}[{uid}] | pid={process.pid} | exit_code={exit_code} | elapsed={elapsed:.1f}s | verification={verification_msg}"
            )

        except Exception as e:
            # On error, still mark as failed and save
            process.status = "failed"
            with self.lock:
                self.completed.add(name)
            self.state.save_process(process)
            self._write_rein_log(f"PROCESS ERROR | {name}[{uid}] | exception={str(e)}")
        finally:
            self.semaphore.release()

    def run_step(self, max_steps: int = 1, agent_id: str = None) -> bool:
        """Execute up to max_steps ready blocks, then return.

        Designed for cron-based async execution: each invocation runs a bounded
        number of blocks, persists state to SQLite, and exits. The next invocation
        resumes from where it left off.

        Args:
            max_steps: Maximum blocks to execute. 0 means unlimited (run to completion).
            agent_id: If set, only execute blocks whose agent field matches (or is empty).

        Returns:
            True if workflow is fully complete, False if more steps remain.
        """
        # Acquire exclusive file lock to prevent concurrent step invocations
        lock_path = os.path.join(self.task_dir, "state", "rein.lock")
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        self._step_lock_fd = open(lock_path, "w")
        try:
            fcntl.flock(self._step_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            self._step_lock_fd.close()
            self._write_rein_log("STEP LOCKED | another instance is running, skipping")
            print("[STEP] Another instance is running on this task. Skipping.")
            return False

        try:
            self._budget_rows = None  # the lock is ours now: read the clocks afresh
            self._stop_orphan_scripts()
            return self._run_step_inner(max_steps, agent_id)
        finally:
            fcntl.flock(self._step_lock_fd, fcntl.LOCK_UN)
            self._step_lock_fd.close()

    def _run_step_inner(self, max_steps: int, agent_id: str = None) -> bool:
        """Inner step execution (called while holding file lock)."""
        unlimited = max_steps == 0
        steps_used = 0

        # Time budgets first: a block that has waited too long is failed (and
        # routed) before this step decides what to run, and a run that is over
        # its budget does not run anything.
        if self.enforce_time_budgets():
            self._fail_unfinished_blocks(self.stop_reason or "time budget exceeded")
            self._write_rein_log("STEP NOOP | run is over its time budget")
            self._finalize_run()
            print("[STEP] Run is over its time budget. Nothing was executed.")
            return True

        # Build pending set, excluding already-completed blocks
        pending = {}
        for block in self.all_blocks:
            name = block.get("name") or block.get("stage", "unknown")
            if name not in self.completed:
                pending[name] = block

        # Load team tone
        team_tone = ""
        if self.team_name:
            team_tone = self.load_team(self.team_name)

        start_time = time.time() if self.timeout else None

        agent_str = f" | agent_id={agent_id}" if agent_id else ""
        self._write_rein_log(
            f"STEP MODE | budget={max_steps} | pending={len(pending)} | "
            f"completed={len(self.completed)} | total={len(self.all_blocks)}{agent_str}"
        )

        # If nothing to do, workflow is already complete
        if not pending and not self.next_queue:
            self._write_rein_log("STEP NOOP | workflow already complete")
            self._finalize_run()
            return True

        while pending or self._has_running_processes() or self.next_queue:
            # Check stop conditions
            if self.stop_workflow:
                self._write_rein_log(f"STEP STOP | reason={self.stop_reason}")
                self._kill_remaining_processes(self.stop_reason or "workflow stop")
                break

            if self.timeout and start_time:
                if time.time() - start_time > self.timeout:
                    self._write_rein_log("STEP TIMEOUT")
                    break

            if self.enforce_time_budgets():
                break

            # Budget exhausted: wait for in-flight blocks, then exit
            if not unlimited and steps_used >= max_steps:
                self._wait_for_inflight()
                break

            ready = state_machine.find_ready_blocks(pending, self.completed, agent_id)

            # Spawn ready blocks up to remaining budget
            spawned_this_round = False
            for name in ready:
                if not unlimited and steps_used >= max_steps:
                    break

                result = self.spawn_process(pending[name], team_tone)
                if result == "skipped":
                    del pending[name]
                    self.completed.add(name)
                elif result:
                    del pending[name]
                    steps_used += 1
                    spawned_this_round = True

            # Process next_queue (state machine triggers), counting against budget
            while self.next_queue:
                if not unlimited and steps_used >= max_steps:
                    break

                with self.lock:
                    if not self.next_queue:
                        break
                    next_block_name, trigger_data = self.next_queue.pop(0)

                block_config = self.block_configs.get(next_block_name)
                if not block_config:
                    self._write_rein_log(f"STEP NEXT ERROR | block not found: {next_block_name}")
                    continue

                result = self.spawn_process(block_config, team_tone, from_next_queue=True)
                if result and result != "skipped":
                    steps_used += 1
                    spawned_this_round = True
                elif result == "skipped":
                    pass
                else:
                    # Failed to spawn - put back for retry
                    with self.lock:
                        self.next_queue.insert(0, (next_block_name, trigger_data))
                    break

            self._re_evaluate_pending(pending)

            time.sleep(0.5)

            # Check if all done
            if not pending and self.all_completed() and not self.next_queue:
                break

            # Stuck check
            if not spawned_this_round and not self._has_running_processes() and not self.next_queue:
                if not pending:
                    break
                if self._is_stuck(pending):
                    self._write_rein_log(f"STUCK DETECTED | {len(pending)} pending but no deps satisfiable")
                    break
                if (
                    agent_id
                    and not state_machine.find_ready_blocks(pending, self.completed, agent_id)
                    and state_machine.find_ready_blocks(pending, self.completed)
                ):
                    # Blocks are ready, but none of them for this agent
                    # (--agent-id). No amount of waiting here changes that,
                    # so yield instead of spinning until the step budget,
                    # which may never run out. Without --agent-id this never
                    # applies: a round with nothing ready then means blocks
                    # are about to be put back in line, and the loop goes on.
                    self._write_rein_log(f"STEP NOTHING READY | {len(pending)} pending, none for agent {agent_id}")
                    break

        # Determine completion status
        all_done = (
            state_machine.all_blocks_completed(self.all_blocks, self.completed)
            and self.all_completed()
            and not self.next_queue
        )

        if all_done:
            self._finalize_run()
            self._write_rein_log(f"STEP COMPLETE | workflow done | steps_used={steps_used}")
        else:
            remaining = state_machine.count_remaining_blocks(self.all_blocks, self.completed)
            self._write_rein_log(f"STEP YIELDING | steps_used={steps_used} | remaining={remaining}")

        # Print summary
        completed_count = len(self.completed)
        total = len(self.all_blocks)
        failed = sum(1 for p in self.processes.values() if p.status == "failed")
        print(f"[STEP] Executed: {steps_used} block(s)")
        print(f"[STEP] Progress: {completed_count}/{total} blocks ({failed} failed)")
        if all_done:
            print("[STEP] Workflow: COMPLETE")
        else:
            print("[STEP] Workflow: IN PROGRESS (more steps remain)")

        return all_done

    # How long a step waits for a block that no time budget covers. A block
    # with a budget (its own, or the run's) is waited for until it finishes
    # or the budget stops it.
    STEP_WAIT_WITHOUT_BUDGET = 300.0
    # How long a finished block gets to register itself (routing, outputs).
    REGISTRATION_GRACE = 30.0

    def _stop_orphan_scripts(self) -> None:
        """Stop scripts left by an engine process that died holding this task.

        Call with the task lock held. Their blocks are still marked running
        and are about to be started again; the old scripts must not go on
        working next to the new ones.
        """
        stopped = self._children().stop_orphans("left by an engine process that is gone")
        if stopped:
            self._write_rein_log(f"ORPHAN SCRIPTS STOPPED | {stopped}")

    def _inflight_wait_limit(self, running: List[Process]) -> Optional[float]:
        """Seconds to wait for these blocks, or None when a budget decides."""
        if self.time_budget or all(p.name in self.block_time_budgets for p in running):
            return None
        return self.STEP_WAIT_WITHOUT_BUDGET

    def _wait_for_inflight(self, timeout: Optional[float] = None):
        """Wait for currently running blocks to finish before returning.

        Waits until no process is 'running' AND all done/failed blocks are
        registered in self.completed set. This ensures threads have finished
        their post-execution work (routing eval, completed.add, output flush).

        The wait never ends by walking away from a working block. Time budgets
        are enforced while waiting, and they stop the block. A block that no
        budget covers is waited for `STEP_WAIT_WITHOUT_BUDGET` seconds (or
        `timeout`, when given) and is then stopped and failed, so that the
        next step retries it instead of starting it a second time next to
        itself.
        """
        started = time.time()
        idle_since = None
        while True:
            with self.lock:
                running = [p for p in self.processes.values() if p.status == "running"]
                # Also wait for done blocks to register in completed set
                pending_registration = [
                    p
                    for p in self.processes.values()
                    if p.status in ("done", "failed") and p.name not in self.completed
                ]
            if not running and not pending_registration:
                # Extra sleep to let stdout buffers flush from daemon threads
                time.sleep(0.1)
                return

            if running:
                idle_since = None
                self.enforce_time_budgets()
                limit = timeout if timeout is not None else self._inflight_wait_limit(running)
                if limit is not None and time.time() - started > limit:
                    self._abandon_inflight(running, limit)
                    continue
            else:
                idle_since = idle_since or time.time()
                if time.time() - idle_since > self.REGISTRATION_GRACE:
                    self._write_rein_log(f"WAIT TIMEOUT | {len(pending_registration)} unregistered")
                    return
            time.sleep(0.2)

    def _abandon_inflight(self, running: List[Process], limit: float) -> None:
        """Stop and fail blocks a step has waited for long enough."""
        for proc in running:
            name = proc.name
            block = self.block_configs.get(name) or {}
            reason = (
                f"no result after {limit:.0f}s and no time budget covers this block; "
                "set time_budget on the block or the flow to allow it more"
            )
            with self.lock:
                if proc.status != "running":
                    continue
                # The thread still working on it is no longer listened to.
                self._attempt_no[name] = self._attempt_no.get(name, 0) + 1
            stopped = self._children().stop_block(name, "step wait limit")
            with self.lock:
                proc.status = "failed"
                proc.exit_code = 1
                self.state.save_process(proc)
                self.completed.add(name)
            self._write_rein_log(f"WAIT TIMEOUT | {name} | scripts stopped={stopped} | block failed | {reason}")
            self._budget_clear(name)
            self._run_error_handlers(block, name, reason)
            if not self._should_continue_after_failure(block, True):
                with self.lock:
                    self.stop_workflow = True
                    self.stop_reason = f"Block '{name}' gave no result in time (continue_if_failed=false)"

    def _has_running_processes(self) -> bool:
        return state_machine.has_running_or_transitioning(self.processes, self.completed, self.lock)

    def _sync_completed_from_processes(self):
        state_machine.sync_completed_from_processes(self.processes, self.completed, self.lock)

    def run_workflow(self):
        """Execute workflow with dependency management.

        Holds the task lock for the whole run, the same lock a step holds, so
        that anything that inspects tasks from outside (`rein --sweep`) can
        tell a task that is being run from one that nobody is running.
        """
        lock_path = os.path.join(self.task_dir, "state", "rein.lock")
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        lock_fd = open(lock_path, "w")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            lock_fd.close()
            self._write_rein_log("RUN LOCKED | another instance is running this task, not starting")
            print("[RUN] Another instance is running this task. Not starting.")
            self.running = False
            return
        try:
            self._budget_rows = None  # the lock is ours now: read the clocks afresh
            self._stop_orphan_scripts()
            self._run_workflow_inner()
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            lock_fd.close()

    def _run_workflow_inner(self):
        """Run loop of run_workflow (called while holding the task lock)."""
        # Support both 'name' (old) and 'stage' (new Phase 2.5)
        pending = {(block.get("name") or block.get("stage", "unknown")): block for block in self.all_blocks}
        spawned = set()
        skipped = set()
        loop_count = 0
        start_time = time.time() if self.timeout else None

        # Load team tone for PHASE 2.5
        team_tone = ""
        if self.team_name:
            team_tone = self.load_team(self.team_name)

        while pending or self.processes or self.next_queue:
            loop_count += 1

            # Check if workflow should stop due to critical failure (FLOW CONTROL)
            if self.stop_workflow:
                self._write_rein_log(f"WORKFLOW STOPPING | reason={self.stop_reason}")
                self._kill_remaining_processes(self.stop_reason or "workflow stop requested")
                break

            if self.enforce_time_budgets():
                break

            # Check if timeout exceeded
            if self.timeout and start_time:
                elapsed = time.time() - start_time
                if elapsed > self.timeout:
                    self._write_rein_log(f"TIMEOUT EXCEEDED | elapsed={elapsed:.1f}s > limit={self.timeout}s")
                    self._kill_remaining_processes("timeout exceeded")
                    break

            # Try to spawn ready blocks
            ready = []
            for name, block in pending.items():
                depends_on = block.get("depends_on", [])
                if not depends_on or all(dep in self.completed for dep in depends_on):
                    ready.append(name)

            # Spawn ready blocks (but not if workflow paused, timeout approaching, or semaphore full)
            for name in ready:
                # Check if workflow is paused
                if self.workflow_paused:
                    self._write_rein_log(f"WORKFLOW PAUSED | skipping spawn of {name}")
                    continue

                # Check timeout approaching
                if self.timeout and start_time:
                    elapsed = time.time() - start_time
                    if elapsed > self.timeout * 0.95:  # Don't spawn if 95% timeout used
                        self._write_rein_log(f"TIMEOUT APPROACHING | stopping new spawns at {elapsed:.1f}s")
                        break

                result = self.spawn_process(pending[name], team_tone)
                if result == "skipped":
                    # Block was skipped due to previous failures
                    skipped.add(name)
                    del pending[name]
                    # Mark as "skipped" in completed to allow dependent blocks to proceed
                    self.completed.add(name)
                elif result:
                    spawned.add(name)
                    del pending[name]
                else:
                    # Failed to spawn, might be semaphore issue or dependencies
                    pass

            # STATE MACHINE: Process next_queue for triggered blocks (Phase 2.5.4)
            while self.next_queue and not self.workflow_paused:
                with self.lock:
                    if not self.next_queue:
                        break
                    next_block_name, trigger_data = self.next_queue.pop(0)

                # Get block config
                block_config = self.block_configs.get(next_block_name)
                if not block_config:
                    self._write_rein_log(f"NEXT ERROR | block not found: {next_block_name}")
                    continue

                # Check timeout before spawning
                if self.timeout and start_time:
                    elapsed = time.time() - start_time
                    if elapsed > self.timeout * 0.95:
                        self._write_rein_log(f"NEXT TIMEOUT | stopping new spawns at {elapsed:.1f}s")
                        break

                # Spawn the next block (skip dep check -- routing already validated)
                self._write_rein_log(f"NEXT SPAWN | {next_block_name} | triggered by state machine")
                result = self.spawn_process(block_config, team_tone, from_next_queue=True)
                if result and result != "skipped":
                    # Block was spawned successfully
                    pass
                elif result == "skipped":
                    self._write_rein_log(f"NEXT SKIPPED | {next_block_name}")
                else:
                    # Failed to spawn - put back in queue for retry
                    with self.lock:
                        self.next_queue.insert(0, (next_block_name, trigger_data))
                    break  # Exit next_queue loop to wait for semaphore

            self._re_evaluate_pending(pending, spawned)

            # Wait a bit for processes to complete
            time.sleep(0.5)

            # Check if all done (all pending spawned, all processes completed, and next_queue empty)
            if not pending and self.all_completed() and not self.next_queue:
                break

            # Stuck check: sync completed from process status first to avoid races
            self._sync_completed_from_processes()
            if not self._has_running_processes() and not self.next_queue:
                time.sleep(0.3)  # Grace period for in-flight completion
                self._sync_completed_from_processes()
                if self._has_running_processes() or self.next_queue:
                    continue
                if not pending:
                    break
                if self._is_stuck(pending):
                    self._detect_orphans(pending)
                    if not pending:
                        break
                    self._write_rein_log(f"STUCK DETECTED | {len(pending)} pending but no deps satisfiable")
                    break

        # Wait for any in-flight threads to complete before finalizing
        self._wait_for_inflight()

        # Workflow finished - save summary and stop the UI
        self._finalize_run()
        self.running = False

    def _finalize_run(self):
        """Save metadata and summary after workflow completion"""
        try:
            # Build and persist summary (delegates to run_summary module)
            summary = run_summary.build_summary(
                self.metadata,
                self.processes,
                self.log_dir,
                self._total_usage,
                self._block_usage,
            )
            run_summary.write_summary_files(self.run_dir, self.metadata, summary)

            completed = summary["completed"]
            failed = summary["failed"]

            self._write_rein_log(
                f"REIN FINISHED | completed={completed} | failed={failed} | total={len(self.processes)}"
            )

            # Cost summary
            if self._total_usage.total_tokens > 0:
                cost_line = run_summary.format_cost_line(self._total_usage)
                self._write_rein_log(cost_line)
                console.info(cost_line)

            # v3.0: Update task status file and task.json
            if self.task_dir:
                run_summary.update_task_status_file(
                    self.task_dir,
                    completed,
                    failed,
                    len(self.processes),
                    self._write_rein_log,
                    self.task_id,
                )

            # Handle task output (copy results to output_dir)
            output_dir = (
                self.all_blocks[0].get("output_dir") if hasattr(self, "all_blocks") and self.all_blocks else None
            )
            if not output_dir:
                output_dir = self.config.get("output_dir") if hasattr(self, "config") else None

            if output_dir:
                workflow_file = getattr(self, "workflow_file", None)
                run_summary.copy_workflow_output_files(output_dir, workflow_file, self._write_rein_log)

            # Update task status via tasks module if status_path is set
            if hasattr(self, "config") and "status_path" in self.config:
                status = "completed" if failed == 0 else "failed"
                _update_task_status(
                    self.config["status_path"],
                    status,
                    progress=100,
                    blocks_completed=completed,
                    blocks_total=len(self.processes),
                )
                if "task_config" in self.config:
                    task_config = self.config["task_config"]
                    if task_config.get("callback", {}).get("save_to_memory"):
                        _save_task_to_memory(output_dir, task_config.get("callback", {}).get("memory_config", {}))

            console.info("\n[OK] Run completed. Logs saved to: %s", self.run_dir)
            if output_dir:
                console.info("[OK] Results saved to: %s", output_dir)
        except Exception as e:
            logger.error("Error saving run summary: %s", e)
            self._write_rein_log(f"FINALIZE ERROR | {str(e)}")

    def _kill_remaining_processes(self, reason: str = "timeout"):
        """Kill remaining running processes gracefully"""
        self._children().stop_all(reason)
        with self.lock:
            for name, process in self.processes.items():
                if process.status == "running" and process.pid:
                    try:
                        os.kill(process.pid, signal.SIGTERM)
                        self._write_rein_log(f"SIGTERM SENT | {name} | pid={process.pid} | reason={reason}")
                    except Exception as e:
                        self._write_rein_log(f"KILL FAILED | {name} | {str(e)}")

    def pause_single(self, identifier: str) -> bool:
        return process_control.pause_single(
            self.processes, identifier, self.lock, self.state.save_process, self._write_rein_log
        )

    def resume_single(self, identifier: str) -> bool:
        return process_control.resume_single(
            self.processes, identifier, self.lock, self.state.save_process, self._write_rein_log
        )

    def cancel_single(self, identifier: str) -> bool:
        return process_control.cancel_single(
            self.processes, identifier, self.lock, self.state.save_process, self._write_rein_log
        )

    def pause_workflow(self) -> bool:
        with self.lock:
            flags = {"paused": self.workflow_paused, "paused_at": self.workflow_paused_at}
            result = process_control.pause_workflow_flags(flags, self._write_rein_log)
            if result:
                self.workflow_paused = flags["paused"]
                self.workflow_paused_at = flags["paused_at"]
        return result

    def resume_workflow(self) -> bool:
        with self.lock:
            flags = {"paused": self.workflow_paused, "paused_at": self.workflow_paused_at}
            result = process_control.resume_workflow_flags(flags, self._write_rein_log)
            if result:
                self.workflow_paused = flags["paused"]
                self.workflow_paused_at = flags["paused_at"]
        return result

    def all_completed(self) -> bool:
        """Check if all processes are completed"""
        with self.lock:
            return all(p.status in ("done", "failed") for p in self.processes.values())

    def handle_stdin_command(self, cmd: str):
        """Handle stdin commands: pause <uid|name>, resume <uid|name>, cancel <uid|name>, status, log <uid|name>, list, pause-workflow, resume-workflow"""
        cmd = cmd.strip()
        if not cmd:
            return

        parts = cmd.split(maxsplit=1)
        action = parts[0].lower()

        if action == "pause" and len(parts) > 1:
            name = parts[1]
            if self.pause_single(name):
                self._write_rein_log(f"COMMAND | pause {name} | SUCCESS")
            else:
                self._write_rein_log(f"COMMAND | pause {name} | FAILED")

        elif action == "resume" and len(parts) > 1:
            name = parts[1]
            if self.resume_single(name):
                self._write_rein_log(f"COMMAND | resume {name} | SUCCESS")
            else:
                self._write_rein_log(f"COMMAND | resume {name} | FAILED")

        elif action == "pause-workflow":
            if self.pause_workflow():
                self._write_rein_log("COMMAND | pause-workflow | SUCCESS")
            else:
                self._write_rein_log("COMMAND | pause-workflow | FAILED (already paused)")

        elif action == "resume-workflow":
            if self.resume_workflow():
                self._write_rein_log("COMMAND | resume-workflow | SUCCESS")
            else:
                self._write_rein_log("COMMAND | resume-workflow | FAILED (not paused)")

        elif action == "status":
            with self.lock:
                running = sum(1 for p in self.processes.values() if p.status == "running")
                paused = sum(1 for p in self.processes.values() if p.status == "paused")
                done = sum(1 for p in self.processes.values() if p.status == "done")
                failed = sum(1 for p in self.processes.values() if p.status == "failed")
                waiting = sum(1 for p in self.processes.values() if p.status == "waiting")
                workflow_paused = "yes" if self.workflow_paused else "no"
            msg = f"COMMAND | status | running={running} paused={paused} done={done} failed={failed} waiting={waiting} workflow_paused={workflow_paused}"
            self._write_rein_log(msg)

        elif action == "log" and len(parts) > 1:
            identifier = parts[1]
            with self.lock:
                # Try to find by UID first, then by name
                process = None
                process_id = identifier

                if identifier in self.processes:
                    process = self.processes[identifier]
                else:
                    for uid, proc in self.processes.items():
                        if proc.name == identifier:
                            process = proc
                            process_id = uid
                            break

                if process:
                    msg = f"COMMAND | log {process.name}[{process_id}] | status={process.status} exit_code={process.exit_code} pid={process.pid} progress={process.progress}"
                    self._write_rein_log(msg)

        elif action == "list":
            # List all processes with their UIDs
            with self.lock:
                for uid, proc in self.processes.items():
                    self._write_rein_log(f"PROCESS | {proc.name}[{uid}] | status={proc.status} pid={proc.pid}")

        elif action == "cancel" and len(parts) > 1:
            identifier = parts[1]
            if self.cancel_single(identifier):
                self._write_rein_log(f"COMMAND | cancel {identifier} | SUCCESS")
            else:
                self._write_rein_log(f"COMMAND | cancel {identifier} | FAILED")

        else:
            self._write_rein_log(f"COMMAND | unknown | {cmd}")

    def start_stdin_reader(self):
        """Start background thread to read stdin commands"""

        def read_stdin():
            try:
                while self.running:
                    try:
                        # Use select for non-blocking read if available (Unix)
                        import select

                        readable, _, _ = select.select([sys.stdin], [], [], 0.5)
                        if readable:
                            cmd = sys.stdin.readline()
                            if cmd:
                                self.handle_stdin_command(cmd)
                    except ImportError:
                        # Fallback: just read with small timeout
                        try:
                            cmd = input()
                            if cmd:
                                self.handle_stdin_command(cmd)
                        except EOFError:
                            break
                        except Exception:
                            pass
            except Exception as e:
                self._write_rein_log(f"STDIN ERROR | {str(e)}")

        thread = threading.Thread(target=read_stdin, daemon=True)
        thread.start()

    def start_socket_server(self, socket_path: Optional[str] = None):
        """Start Unix domain socket server for async command handling"""
        # Use GUID-based socket path if GUID is set
        if socket_path is None:
            if self.guid:
                socket_path = f"/tmp/rein-{self.guid}.sock"
            else:
                socket_path = "/tmp/rein.sock"

        def socket_server():
            # Remove old socket if exists
            try:
                os.unlink(socket_path)
            except FileNotFoundError:
                pass

            try:
                # Create Unix domain socket
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.bind(socket_path)
                sock.listen(5)  # Max 5 pending connections
                sock.setblocking(False)

                self._write_rein_log(f"SOCKET SERVER | listening on {socket_path}")

                clients = []

                try:
                    while self.running:
                        # Non-blocking select with 0.5s timeout (same as stdin)
                        readable, _, _ = select.select([sock] + clients, [], [], 0.5)

                        for s in readable:
                            if s is sock:
                                # New connection
                                try:
                                    client, _ = sock.accept()
                                    client.setblocking(False)
                                    clients.append(client)
                                except Exception as e:
                                    self._write_rein_log(f"SOCKET ACCEPT ERROR | {str(e)}")
                            else:
                                # Data from client
                                try:
                                    data = s.recv(1024).decode().strip()
                                    if data:
                                        # Reuse existing command handler - thread-safe!
                                        self.handle_stdin_command(data)
                                        # Close connection after command (client can send new one)
                                        clients.remove(s)
                                        s.close()
                                    else:
                                        # EOF - close connection
                                        clients.remove(s)
                                        s.close()
                                except Exception:
                                    # Connection error - remove client
                                    if s in clients:
                                        clients.remove(s)
                                    try:
                                        s.close()
                                    except OSError:
                                        pass
                finally:
                    # Cleanup on shutdown
                    for client in clients:
                        try:
                            client.close()
                        except OSError:
                            pass
                    sock.close()
                    try:
                        os.unlink(socket_path)
                    except OSError:
                        pass
                    self._write_rein_log("SOCKET SERVER | stopped")

            except Exception as e:
                self._write_rein_log(f"SOCKET SERVER ERROR | {str(e)}")

        thread = threading.Thread(target=socket_server, daemon=True, name="SocketServer")
        thread.start()

    def has_work(self) -> bool:
        """Check if there's any work left (processes running or about to run)"""
        with self.lock:
            # If there are running processes, there's work
            if any(p.status == "running" for p in self.processes.values()):
                return True
            # Check if there are processes at all
            if len(self.processes) > 0:
                return True
            # If no processes, workflow thread will handle pending tasks
            return True  # Always return True to keep UI running
