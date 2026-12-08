"""Sequential, process-isolated trials with private store setup and scoring."""

import hashlib
import os
import subprocess
import multiprocessing
import platform
import random
import signal
import sys
import uuid
import warnings
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from time import monotonic

from shopping_agent.agent.agent import Agent as ClaudeAgent
from shopping_agent.agent.baselines import CONDITIONS, OfflineAgent
from shopping_agent.agent.rules import RulesAgent
from shopping_agent.contracts import (
    CartSelection,
    CatalogExample,
    IngestCatalog,
    ShoppingRequest,
    TaskDefinition,
    TrialResult,
)
from shopping_agent.eval.scoring import score
from shopping_agent.interfaces import AgentInput, AgentOutput
from shopping_agent.tools.api import CatalogAPI
from shopping_agent.tools.budget import BudgetExceeded, BudgetedTools

ROOT = Path(__file__).resolve().parents[3]
CLAUDE_CONDITIONS = ("claude", "snippets_only")


def model_turns_for_tool_budget(max_calls: int) -> int:
    """Derive the Claude ReAct turn budget from the public tool-call budget.

    A rejected verification spends one model turn *and* one public tool call
    (the refresh inside ``finish``). Aliasing 20 tool calls to a fixed 10 turns
    could strand tool budget and end a run in ``recovery_exhausted``. Allow one
    turn per permitted public call plus a final decision turn; the interpretation
    call is counted separately in the trial's model-turn diagnostic.
    """
    return max_calls + 1


def agent_input_for_task(task: TaskDefinition) -> AgentInput:
    """NL surface gets original_text only; structured keeps constraints + ranking.

    Every call returns fresh objects, so an agent that mutates its input cannot
    change the shared task or a sibling trial of another condition.
    """
    if task.agent_surface == "nl":
        return AgentInput(
            request=ShoppingRequest(original_text=task.request.original_text),
            ranking_rule=None,
            task_constraints=list(task.constraints),
        )

    return AgentInput(
        request=task.request.model_copy(deep=True),
        ranking_rule=task.ranking_rule,
        task_constraints=list(task.constraints),
    )


def load_store_modules():
    # Mock environment remains an independently runnable repository application.
    path = str(ROOT / "mock-store")
    if path not in sys.path:
        sys.path.insert(0, path)

    from server.app import create_app
    from server.multi_store import MultiStore, load_multi_store_examples
    from server.state import Store, load_examples

    return create_app, Store, MultiStore, load_examples, load_multi_store_examples


def agent_metadata(agent):
    selected, name = select_agent(agent)
    return {
        "agent_name": name,
        "model_id": getattr(selected, "model", None),
        "prompt_id": getattr(selected, "prompt_id", None),
    }


def metadata(
    max_calls: int, seconds: float, agent_name: str = "rules",
    max_turns: int | None = None,
) -> dict:
    source = hashlib.sha256()
    for path in sorted((ROOT / "src").rglob("*.py")):
        source.update(str(path.relative_to(ROOT)).encode())
        source.update(path.read_bytes())

    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        commit = None
    return {
        "git_commit": commit,
        "source_sha256": source.hexdigest(),
        "runner": "evaluation",
        "baseline": agent_name,
        "max_tool_calls": max_calls,
        "max_model_turns": (
            max_turns if max_turns is not None
            else model_turns_for_tool_budget(max_calls)
        ),
        "timeout_seconds": seconds,
        "python": platform.python_version(),
        "packages": {name: version(name) for name in ("fastapi", "pydantic", "httpx", "requests", "starlette")},
        "started_at": datetime.now(timezone.utc).isoformat(),
    }


def select_agent(agent=None, agent_name: str = "rules", max_turns: int | None = None):
    if agent is not None:
        if isinstance(agent, RulesAgent):
            return agent, "rules"
        if isinstance(agent, OfflineAgent):
            return agent, agent.condition
        if isinstance(agent, ClaudeAgent):
            return agent, "snippets_only" if agent.snippets_only else "claude"
        return agent, type(agent).__name__
    if agent_name in CLAUDE_CONDITIONS:
        options = {} if max_turns is None else {"max_turns": max_turns}
        return ClaudeAgent(snippets_only=agent_name == "snippets_only", **options), agent_name
    if agent_name == "rules":
        return RulesAgent(), "rules"
    if agent_name in CONDITIONS:
        return OfflineAgent(agent_name), agent_name
    raise ValueError(f"agent_name must be one of: {', '.join(('rules',) + CLAUDE_CONDITIONS + CONDITIONS)}")


def claude_credentials_available(agent=None) -> bool:
    """Honor Agent(api_key=...), not only the process environment."""
    if agent is not None and isinstance(agent, ClaudeAgent):
        return bool(getattr(agent, "api_key", None))
    if agent is not None:
        # Custom agents may carry their own key; env is the fallback for named Claude.
        return True
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def validate_experiment(task: TaskDefinition | None = None, tasks: dict[str, TaskDefinition] | None = None,
                        agent=None, agent_name: str = "rules"):
    """Reject incompatible agent/surface/credentials before a trial writes output."""
    selected, name = select_agent(agent, agent_name)
    surface_tasks = list(tasks.values()) if tasks is not None else ([task] if task is not None else [])
    if name == "rules" and any(t.agent_surface == "nl" for t in surface_tasks):
        raise ValueError("Rules agent requires structured tasks; use --tasks data/tasks/harness or --agent claude.")
    if name in CLAUDE_CONDITIONS and not claude_credentials_available(selected):
        raise ValueError("ANTHROPIC_API_KEY is required for a live Claude benchmark; no trials were run.")
    return selected, name


def failure_record(task, trial_number, reason, duration, trace, error, config) -> TrialResult:
    return TrialResult(
        task_id=task.task_id,
        **config["agent"],
        trial_number=trial_number,
        mode=config.get("transport", "api"),
        browser_actions=list(config.get("browser_actions", {}).values()),
        browser_action_count=sum(event["kind"] != "read_dom" for event in config.get("browser_actions", {}).values()),
        selected_product_ids=[],
        response_text="Trial interrupted before a final result.",
        constraints_satisfied=0,
        total_constraints=sum(c.hard for c in task.request.constraints),
        tool_calls=len(trace),
        duration_seconds=duration,
        termination_reason=reason,
        is_successful=False,
        difficulty=task.difficulty,
        expected_kind=task.expected.kind,
        tool_trace=trace,
        error=error,
        run_metadata=config,
    )


def _build_store(catalog: CatalogExample | IngestCatalog, task: TaskDefinition):
    """Build a store for one trial from a private copy of the catalog.

    The store already deep-copies its own state on reset, but it also keeps a
    reference to the catalog it was handed. Copying here means a store bug, or a
    future in-place mutation, cannot leak one condition's state into the next.
    """
    create_app, Store, MultiStore, _, _ = load_store_modules()
    trial_catalog = catalog.model_copy(deep=True)
    if isinstance(trial_catalog, IngestCatalog):
        store = MultiStore(trial_catalog, {task.task_id: task})
    else:
        store = Store(trial_catalog, {task.task_id: task})
    store.reset(task.task_id)
    return create_app, store


@contextmanager
def transport_session(app, transport, artifact_dir, headed, on_action):
    if transport == "browser":
        from shopping_agent.tools.browser import browser_session
        with browser_session(app, artifact_dir, headed=headed, on_action=on_action) as tools:
            yield tools
    elif transport == "api":
        with warnings.catch_warnings():
            from starlette.exceptions import StarletteDeprecationWarning

            warnings.filterwarnings(
                "ignore",
                message=r"Using `httpx` with `starlette\.testclient` is deprecated; install `httpx2` instead\.",
                category=StarletteDeprecationWarning,
            )
            from starlette.testclient import TestClient
        with TestClient(app) as client:
            yield CatalogAPI(client)
    else:
        raise ValueError("transport must be api or browser")


def run_trial(
    catalog: CatalogExample | IngestCatalog,
    task: TaskDefinition,
    trial_number: int = 1,
    max_calls: int = 20,
    seconds: float = 60,
    agent=None,
    on_trace=None,
    max_turns: int | None = None,
    transport="api",
    artifact_dir=None,
    headed=False,
    on_action=None,
    on_started=None,
    on_finished=None,
) -> TrialResult:
    """Worker core; suite's parent process supplies the noncooperative deadline."""
    create_app, store = _build_store(catalog, task)
    selected_agent, agent_name = validate_experiment(task=task, agent=agent)
    config = metadata(max_calls, seconds, agent_name, max_turns)
    config["transport"] = transport
    if transport == "browser":
        artifact_dir = Path(artifact_dir or ROOT / "results/browser-artifacts" / uuid.uuid4().hex)
        config["browser_artifacts"] = str(artifact_dir.resolve())
    if getattr(selected_agent, "max_turns", None) is not None:
        config["max_model_turns"] = selected_agent.max_turns
    config["agent"] = agent_metadata(selected_agent)
    config["agent_surface"] = task.agent_surface
    config["task_sha256"] = hashlib.sha256(task.model_dump_json().encode()).hexdigest()
    config["catalog_sha256"] = hashlib.sha256(catalog.model_dump_json().encode()).hexdigest()

    with transport_session(create_app(store), transport, artifact_dir, headed, on_action) as adapter:
        if transport == "browser":
            from shopping_agent.tools.browser import DIST
            frontend_hash = hashlib.sha256()
            for path in sorted(DIST.rglob("*")):
                if path.is_file():
                    frontend_hash.update(str(path.relative_to(DIST)).encode())
                    frontend_hash.update(path.read_bytes())
            config.update(frontend_sha256=frontend_hash.hexdigest(),
                          playwright=version("playwright"), chromium=adapter.browser_version,
                          headed=headed, viewport={"width": 1440, "height": 1000})
        tools = BudgetedTools(
            adapter,
            max_calls=max_calls,
            seconds=seconds,
            on_trace=on_trace,
        )
        start = monotonic()
        if on_started:
            on_started()
        error = None

        try:
            output = selected_agent.run(agent_input_for_task(task), tools)
            output = AgentOutput.model_validate(output)

            if monotonic() >= tools.deadline:
                raise BudgetExceeded("timeout")

        except BudgetExceeded as exc:
            error = exc.reason
            output = AgentOutput(response_text="Trial budget exhausted.", termination_reason=exc.reason)

        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            output = AgentOutput(response_text="Trial failed.", termination_reason="unrecoverable_failure")

        duration = monotonic() - start
        if hasattr(selected_agent, "model_turns"):
            config["model_turns"] = selected_agent.model_turns
        if on_finished:
            on_finished()
        snapshot = store.snapshot()
        success, satisfied, total = score(task, output, snapshot)

        return TrialResult(
            task_id=task.task_id,
            **agent_metadata(selected_agent),
            input_tokens=getattr(selected_agent, "input_tokens", None),
            output_tokens=getattr(selected_agent, "output_tokens", None),
            trial_number=trial_number,
            mode=config.get("transport", "api"),
            selected_product_ids=output.selected_product_ids,
            selected_listing_ids=output.selected_listing_ids,
            response_text=output.response_text,
            evidence=output.evidence,
            claims=[claim.model_dump(mode="json") for claim in output.claims],
            cart_items=[
                CartSelection(
                    product_id=row["product_id"],
                    quantity=row["quantity"],
                    store_id=row.get("store_id"),
                    listing_id=row.get("listing_id"),
                )
                for row in snapshot["cart"]["items"]
            ],
            constraints_satisfied=satisfied,
            total_constraints=total,
            tool_calls=len(tools.trace),
            duration_seconds=duration,
            termination_reason=output.termination_reason,
            is_successful=success,
            difficulty=task.difficulty,
            expected_kind=task.expected.kind,
            tool_trace=[event.model_dump(mode="json") for event in tools.trace],
            final_state=snapshot,
            error=error,
            agent_diagnostics=output.diagnostics,
            browser_actions=getattr(adapter, "actions", []),
            browser_action_count=sum(event["kind"] != "read_dom" for event in getattr(adapter, "actions", [])),
            run_metadata=config,
        )


def _worker(send, catalog, task, trial_number, max_calls, seconds, agent, transport, artifact_dir, headed, max_turns=None):
    try:
        if transport == "browser" and os.name == "posix":
            os.setsid()  # Chromium and Playwright inherit this worker's process group.

        def on_trace(event):
            send.send(("trace", event.model_dump(mode="json")))

        result = run_trial(
            catalog, task, trial_number, max_calls, seconds, agent, on_trace,
            max_turns=max_turns,
            transport=transport, artifact_dir=artifact_dir, headed=headed,
            on_action=lambda event: send.send(("browser_action", event)),
            on_started=lambda: send.send(("started", None)),
            on_finished=lambda: send.send(("finished", None)),
        )
        send.send(("result", result.model_dump(mode="json")))

    except Exception as exc:
        send.send(("error", f"{type(exc).__name__}: {exc}"))

    finally:
        send.close()


def isolated_trial(
    catalog: CatalogExample | IngestCatalog,
    task: TaskDefinition,
    trial_number: int = 1,
    max_calls: int = 20,
    seconds: float = 60,
    agent=None,
    max_turns: int | None = None,
    transport="api",
    artifact_dir=None,
    headed=False,
) -> TrialResult:
    if max_calls < 1 or seconds <= 0:
        raise ValueError("budgets must be positive")

    selected_agent, selected_name = validate_experiment(task=task, agent=agent)
    if transport not in {"api", "browser"}:
        raise ValueError("transport must be api or browser")
    if transport == "browser":
        artifact_dir = Path(artifact_dir or ROOT / "results/browser-artifacts" / uuid.uuid4().hex)
        artifact_dir.mkdir(parents=True, exist_ok=True)
    context = multiprocessing.get_context("spawn")
    receive, send = context.Pipe(duplex=False)
    process = context.Process(
        target=_worker,
        args=(send, catalog, task, trial_number, max_calls, seconds, selected_agent, transport, artifact_dir, headed),
        kwargs={"max_turns": max_turns},
    )
    config = metadata(max_calls, seconds, selected_name, max_turns)
    if getattr(selected_agent, "max_turns", None) is not None:
        config["max_model_turns"] = selected_agent.max_turns
    config["agent"] = agent_metadata(selected_agent)
    config["transport"] = transport
    if transport == "browser":
        config["browser_artifacts"] = str(Path(artifact_dir).resolve())
    config["agent_surface"] = task.agent_surface
    config["task_sha256"] = hashlib.sha256(task.model_dump_json().encode()).hexdigest()
    config["catalog_sha256"] = hashlib.sha256(catalog.model_dump_json().encode()).hexdigest()
    process.start()
    send.close()

    start = monotonic()
    deadline = start + 60  # Separate bounded worker-startup allowance.
    traces = {}
    browser_actions = {}
    config["browser_actions"] = browser_actions

    try:
        while True:
            remaining = deadline - monotonic()

            if remaining <= 0 or not receive.poll(remaining):
                return failure_record(
                    task,
                    trial_number,
                    "timeout",
                    monotonic() - start,
                    list(traces.values()),
                    "Worker exceeded wall-clock budget; final state unavailable.",
                    config,
                )

            try:
                kind, payload = receive.recv()
            except EOFError:
                return failure_record(
                    task,
                    trial_number,
                    "unrecoverable_failure",
                    monotonic() - start,
                    list(traces.values()),
                    "Worker exited without a result.",
                    config,
                )

            if kind == "started":
                start = monotonic()
                deadline = start + seconds

            elif kind == "finished":
                deadline = monotonic() + 15  # bounded scoring/artifact/teardown allowance

            elif kind == "browser_action":
                browser_actions[payload["sequence"]] = payload

            elif kind == "trace":
                traces[payload["sequence"]] = payload

            elif kind == "result":
                return TrialResult.model_validate(payload)

            elif kind == "error":
                return failure_record(
                    task,
                    trial_number,
                    "unrecoverable_failure",
                    monotonic() - start,
                    list(traces.values()),
                    payload,
                    config,
                )

    finally:
        if process.is_alive():
            if transport == "browser" and os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    process.terminate()
            elif transport == "browser" and os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
            else:
                process.terminate()

        process.join(timeout=2)

        if process.is_alive():
            if transport == "browser" and os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.kill()
            process.join()

        receive.close()


def run_suite(
    catalog: CatalogExample | IngestCatalog,
    tasks: dict[str, TaskDefinition],
    output: Path | None = None,
    repetitions: int = 3,
    seed: int = 498,
    max_calls: int = 20,
    seconds: float = 60,
    agent_name: str = "rules",
    seeds: list[int] | None = None,
    on_result=None,
    max_turns: int | None = None,
    transport="api",
    artifact_root=None,
    headed=False,
) -> list[TrialResult]:
    if seeds is None:
        if repetitions < 1:
            raise ValueError("repetitions must be positive")
        seeds = [seed] * repetitions
    elif not seeds:
        raise ValueError("seeds must not be empty")

    validate_experiment(tasks=tasks, agent_name=agent_name)
    effective_turns = (
        max_turns if max_turns is not None
        else model_turns_for_tool_budget(max_calls)
    )
    if transport not in {"api", "browser"}:
        raise ValueError("transport must be api or browser")
    if headed and transport != "browser":
        raise ValueError("--headed requires --transport browser")
    if transport == "browser":
        from shopping_agent.tools.browser import require_browser
        require_browser()
        if artifact_root is not None:
            artifact_root = Path(artifact_root)
        elif output is not None:
            artifact_root = output.with_name(f"{output.stem}-artifacts")
        else:
            artifact_root = ROOT / "results/browser-artifacts"
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
    results: list[TrialResult] = []

    # Refuse to overwrite previous experiments silently.
    output_context = output.open("x", encoding="utf-8") if output is not None else nullcontext(None)
    with output_context as stream:
        for trial_number, trial_seed in enumerate(seeds, start=1):
            rng = random.Random(trial_seed)
            order = sorted(tasks)
            rng.shuffle(order)

            for position, task_id in enumerate(order):
                agent, _ = select_agent(agent_name=agent_name, max_turns=effective_turns)
                result = isolated_trial(
                    catalog, tasks[task_id], trial_number, max_calls, seconds, agent,
                    max_turns=effective_turns, transport=transport, headed=headed,
                    artifact_dir=(
                        artifact_root / f"{trial_number}-{task_id}-{uuid.uuid4().hex[:8]}"
                        if transport == "browser" else None
                    ),
                )
                result.run_metadata.update(
                    seed=trial_seed,
                    seeds=list(seeds),
                    trial_number=trial_number,
                    task_order=order,
                    task_position=position,
                )
                if stream is not None:
                    stream.write(result.model_dump_json() + "\n")
                    stream.flush()
                results.append(result)
                if on_result is not None:
                    on_result(result)

    return results
