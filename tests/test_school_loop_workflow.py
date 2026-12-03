"""Structural checks for the GitHub Actions school-loop workflow."""

import re
from pathlib import Path

import yaml


WORKFLOW = Path(__file__).parents[1] / ".github" / "workflows" / "school-loop.yml"
CI_WORKFLOW = WORKFLOW.with_name("ci.yml")


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _ci_workflow() -> dict:
    return yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))


def test_hosted_matrix_excludes_live_tests_by_marker():
    ci = _ci_workflow()
    test_step = next(step for step in ci["jobs"]["test"]["steps"] if step.get("name") == "Run tests with coverage")

    assert '-m "not live"' in test_step["run"]


def test_self_hosted_integration_selects_live_tests_explicitly():
    ci = _ci_workflow()
    integration = ci["jobs"]["integration"]
    test_step = next(
        step for step in integration["steps"]
        if step.get("name") == "Run live-Orca + OmniRoute integration tests"
    )

    assert integration["env"]["ORCA_LIVE_TESTS"] == "1"
    assert "-m live" in test_step["run"]
    assert "test_orca_execution.py" in test_step["run"]


def test_school_loop_targets_sound_royale_explicitly():
    """The scheduled school loop must consume Sound Royale, not school-core issues."""
    workflow = _workflow()
    assert workflow["env"]["SCHOOL_REPO"] == "branben/sound-royale-ny"


def test_school_loop_serializes_runs_without_cancelling_active_work():
    workflow = _workflow()
    assert workflow["concurrency"] == {
        "group": "school-loop",
        "cancel-in-progress": False,
    }


def test_live_orca_jobs_share_a_cross_workflow_lock():
    """CI integration and School Loop execute must never use Orca together.

    N6.3 (worst-day-ever): the School Loop execute job now keys its lock on the
    Orca daemon identity (school-core-live-orca-<daemon>) so a fleet of N daemons
    runs N execute jobs without mutual lock-out; a single stalled job only
    blocks its own daemon. The CI integration job keeps the GLOBAL
    school-core-live-orca group — the shared-resource guard that prevents
    integration tests from using Orca at the same time as ANY execute job.
    """
    school_loop = _workflow()
    ci = _ci_workflow()
    expected_loop = {
        "group": "school-core-live-orca-${{ inputs.orca_daemon || 'default' }}",
        "cancel-in-progress": False,
    }
    expected_ci = {
        "group": "school-core-live-orca",
        "cancel-in-progress": False,
    }
    assert school_loop["jobs"]["execute"]["concurrency"] == expected_loop
    assert ci["jobs"]["integration"]["concurrency"] == expected_ci


def test_default_github_tokens_are_read_only_and_writes_are_job_scoped():
    school_loop = _workflow()
    ci = _ci_workflow()

    assert ci["permissions"] == {"contents": "read"}
    assert school_loop["permissions"] == {"contents": "read"}
    assert school_loop["jobs"]["execute"]["permissions"] == {
        "contents": "write",
        "issues": "write",
    }
    assert school_loop["jobs"]["loop"]["permissions"] == {
        "contents": "write",
        "issues": "read",
    }


def _paths_containing(value, needle: str, path=()):
    """Return parsed-YAML paths whose string values contain ``needle``."""
    if isinstance(value, dict):
        matches = []
        for key, child in value.items():
            matches.extend(_paths_containing(child, needle, path + (str(key),)))
        return matches
    if isinstance(value, list):
        matches = []
        for index, child in enumerate(value):
            matches.extend(_paths_containing(child, needle, path + (str(index),)))
        return matches
    if isinstance(value, str) and needle in value:
        return [path]
    return []


def test_runner_admin_token_is_used_only_by_runner_liveness_gates():
    school_loop = _workflow()
    ci = _ci_workflow()
    expected = "${{ secrets.RUNNER_ADMIN_TOKEN }}"

    ci_gate = ci["jobs"]["integration-gate"]["steps"][0]
    school_gate = school_loop["jobs"]["gate"]["steps"][0]
    assert ci_gate["env"]["GH_TOKEN"] == expected
    assert school_gate["env"]["GH_TOKEN"] == expected
    assert "actions/runners" in ci_gate["run"]
    assert "actions/runners" in school_gate["run"]

    # Keep the secret confined to the two explicit GH_TOKEN bindings. This
    # recursively scans parsed YAML rather than only checking selected job
    # environments, so a future step-level leak is caught.
    assert _paths_containing(ci, expected) == [
        ("jobs", "integration-gate", "steps", "0", "env", "GH_TOKEN"),
    ]
    assert _paths_containing(school_loop, expected) == [
        ("jobs", "gate", "steps", "0", "env", "GH_TOKEN"),
    ]


def test_blocker_alert_is_isolated_from_gate_and_board_publish():
    workflow = _workflow()
    alert = workflow["jobs"]["pipeline-alert"]
    assert alert["needs"] == "gate"
    assert alert["continue-on-error"] is True
    assert "needs.gate.outputs.runner_online == 'false'" in alert["if"]
    assert workflow["jobs"]["loop"]["if"] == "always()"


def test_missing_verify_toolchain_fails_execute_job():
    workflow = _workflow()
    step = next(
        step
        for step in workflow["jobs"]["execute"]["steps"]
        if step.get("name") == "Verify toolchain preflight (nix + verifyShell)"
    )
    assert "::error::nix not found" in step["run"]
    assert "::error::flake.nix#verifyShell did not evaluate" in step["run"]
    assert step["run"].count("exit 1") == 2


def test_verify_preflight_eval_uses_full_devshell_attr_path():
    """Regression (2026-08-12): the preflight eval must use the full attr path.

    verifyShell is a devShell (devShells.aarch64-darwin.verifyShell). The
    `.#verifyShell.name` shorthand resolves for `nix develop` but NOT for
    `nix eval`, so the old check always returned empty and hard-failed every
    live cycle after the U3 preflight landed.
    """
    workflow = _workflow()
    step = next(
        step
        for step in workflow["jobs"]["execute"]["steps"]
        if step.get("name") == "Verify toolchain preflight (nix + verifyShell)"
    )
    assert "#devShells.aarch64-darwin.verifyShell.name" in step["run"]
    assert ".#verifyShell.name" not in step["run"]


def test_checkpoint_sanitizes_and_stages_only_owned_consolidations():
    workflow = _workflow()
    step = next(
        step
        for step in workflow["jobs"]["execute"]["steps"]
        if step.get("name") == "Sanitize + commit board state (durable, PII-free)"
    )
    command = step["run"]
    assert "--trim-consolidations" in command
    assert "data/sessions/consolidation/*/*.yaml" in command
    assert "unexpected non-YAML file under data/sessions/consolidation" in command
    assert "git add -f data/last_run.json" in command
    assert "git add -f data/sessions/consolidation\n" not in command


def test_workflow_preflight_is_distinct_from_library_soft_skip():
    workflow = _workflow()
    step = next(
        step
        for step in workflow["jobs"]["execute"]["steps"]
        if step.get("name") == "Verify toolchain preflight (nix + verifyShell)"
    )
    assert "cannot run verify gate" in step["run"]
    steps = workflow["jobs"]["execute"]["steps"]
    preflight_index = next(
        i for i, item in enumerate(steps)
        if item.get("name") == "Verify toolchain preflight (nix + verifyShell)"
    )
    bridge_index = next(
        i for i, item in enumerate(steps)
        if item.get("name") == "Run bridge loop (executes issues)"
    )
    assert preflight_index < bridge_index
    # The hosted board job does not depend on execute success.
    assert workflow["jobs"]["loop"]["if"] == "always()"


def test_orca_precondition_is_blocked_env_and_never_skips_the_bridge():
    """SCH-11 defect 2: a runtime_unavailable Orca must not kill the job.

    The old step ran `set -euo pipefail` around `orca repo add`; a
    {"code":"runtime_unavailable"} response failed the whole execute job and
    steps 6-11 (including the bridge loop) were SKIPPED. 21 of the last 30 runs
    died this way. The step must now classify the condition as BLOCKED_ENV and
    the bridge loop must run regardless.
    """
    workflow = _workflow()
    steps = workflow["jobs"]["execute"]["steps"]

    orca_step = next(
        step for step in steps
        if step.get("name") == "Register checkout with Orca (BLOCKED_ENV-aware)"
    )
    # Non-fatal by design: the environment condition must not kill the job.
    assert orca_step["continue-on-error"] is True
    assert orca_step.get("id") == "orca_precondition"
    assert "orca_precondition.py" in orca_step["run"]
    # The inline bash precondition that hard-failed is gone.
    assert "set -euo pipefail" not in orca_step["run"]
    assert "orca repo add" not in orca_step["run"]

    # The bridge loop is downstream of it and must never be silently skipped.
    orca_index = next(
        i for i, item in enumerate(steps)
        if item.get("name") == "Register checkout with Orca (BLOCKED_ENV-aware)"
    )
    bridge_index = next(
        i for i, item in enumerate(steps)
        if item.get("name") == "Run bridge loop (executes issues)"
    )
    assert orca_index < bridge_index

    bridge_step = steps[bridge_index]
    assert "orca_precondition" in bridge_step["run"]
    assert "BLOCKED_ENV" in bridge_step["run"]


def test_u8_crew_dispatch_wired_into_execute_job():
    """U8: crew path is enabled in the live workflow, bounded per cycle.

    The bridge reads CREW_ENABLED once per cycle; the execute job must set it
    so the FirstMate -> Orca crew path runs before the direct model path, with
    a per-cycle cap that fits the 30-min job timeout.
    """
    workflow = _workflow()
    env = workflow["jobs"]["execute"]["env"]
    assert env.get("CREW_ENABLED") in ("1", 1), "crew dispatch must be on"
    assert int(env.get("CREW_MAX_PER_CYCLE", 1)) >= 1


def test_grading_queue_is_seeded_and_checkpointed():
    """Pending and dead-letter jobs must survive each fresh workflow checkout."""
    workflow = _workflow()
    steps = workflow["jobs"]["execute"]["steps"]
    seed = next(step for step in steps if step.get("name") == "Seed retry/board state from board-publish")
    checkpoint = next(
        step for step in steps
        if step.get("name") == "Sanitize + commit board state (durable, PII-free)"
    )

    assert "data/grading_queue.jsonl" in seed["run"]
    assert "git cat-file -e origin/board-publish:data/grading_queue.jsonl" in seed["run"]
    assert "touch data/grading_queue.jsonl" in seed["run"]
    assert ": > data/grading_queue.jsonl" not in seed["run"]
    assert "data/grading_queue.jsonl" in checkpoint["run"]
    assert "data/grading_queue.jsonl" in checkpoint["run"].split("git add -f", 1)[1]


def test_u8_crew_registry_is_checkpointed():
    """U8: data/crew_runs.json must survive the fresh checkout each cycle.

    The registry powers the cross-cycle in-flight skip + stale sweep; if it is
    not sanitized + committed, every cycle starts empty and an interrupted
    crew can double-spawn next cycle.
    """
    workflow = _workflow()
    step = next(
        step
        for step in workflow["jobs"]["execute"]["steps"]
        if step.get("name") == "Sanitize + commit board state (durable, PII-free)"
    )
    command = step["run"]
    assert "data/crew_runs.json" in command  # sanitizer input
    assert "data/crew_runs.json" in command.split("git add -f", 1)[1]  # staged


# --- reorg invariant: a script invoked BY PATH cannot use `src.*` imports ---

_PATH_INVOCATION = re.compile(
    r"(?:^|[\s;&|(])(?:\.venv/bin/|venv/bin/)?"
    r"(?:python3?|python[\d.]+)\s+((?:src|scripts|tools)/[\w./-]+\.py)"
)
_DOTTED_SRC_IMPORT = re.compile(r"^(?:from|import)\s+src[.\s]", re.M)


def _all_run_scripts() -> dict[str, set[str]]:
    """Map every workflow file to the .py paths its `run:` steps invoke by path."""
    found: dict[str, set[str]] = {}
    for wf in sorted((Path(__file__).parents[1] / ".github" / "workflows").glob("*.y*ml")):
        doc = yaml.safe_load(wf.read_text(encoding="utf-8")) or {}
        commands = [
            step["run"]
            for job in doc.get("jobs", {}).values()
            for step in job.get("steps", [])
            if isinstance(step.get("run"), str)
        ]
        paths = {m.group(1) for c in commands for m in _PATH_INVOCATION.finditer(c)}
        if paths:
            found[wf.name] = paths
    return found


def test_scripts_invoked_by_path_do_not_use_dotted_src_imports():
    """A script run by path gets its OWN dir on sys.path[0], not the repo root.

    `python src/tools/populate_board_cache.py` puts `src/tools/` on sys.path[0],
    so its module-level `from school_core.tools.repo_default import default_repo` raised
    ModuleNotFoundError and the board cache was never written — while the step
    still exited non-zero for a reason unrelated to the board. Run such scripts
    as `python -m school_core.tools.<name>` from the repo root, or keep them stdlib-only.
    """
    root = Path(__file__).parents[1]
    offenders = []
    for wf_name, paths in _all_run_scripts().items():
        for rel in sorted(paths):
            src = root / rel
            if not src.is_file():
                continue
            if _DOTTED_SRC_IMPORT.search(src.read_text(encoding="utf-8")):
                offenders.append(f"{wf_name} runs `{rel}` by path")
    assert not offenders, (
        "scripts invoked by path that carry a dotted `src.*` import "
        f"(run them with `-m` instead): {offenders}"
    )


def test_board_cache_step_uses_module_invocation():
    """Regression guard for the exact 2026-10-23 break.

    `populate_board_cache` moved to src/tools/ in the reorg; its by-path
    invocation silently stopped populating data/issues_cache.json.
    """
    workflow = _workflow()
    runs = [
        step["run"]
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if isinstance(step.get("run"), str)
    ]
    assert any("-m school_core.tools.populate_board_cache" in r for r in runs), (
        "no step runs populate_board_cache as a module"
    )
    assert not any(
        re.search(r"python[\d.]*\s+src/tools/populate_board_cache\.py", r) for r in runs
    ), "a step still invokes populate_board_cache.py by path"


# --- reorg invariant: inline `python -c` scripts must not import a module the
# --- reorg moved under src/ (a flat import resolves on NEITHER checkout) ---

_INLINE_FLAT_IMPORT = re.compile(r"^\s*from\s+([A-Za-z_][\w]*)\s+import\s+", re.M)


def _inline_flat_imports() -> dict[str, set[str]]:
    """Map each workflow file to top-level modules its inline `python -c` blocks import.

    The by-path guards above cannot see these: they scan `.py` files that a step
    invokes, and an inline `-c` string has no file to scan.
    """
    found: dict[str, set[str]] = {}
    for wf in sorted((Path(__file__).parents[1] / ".github" / "workflows").glob("*.y*ml")):
        doc = yaml.safe_load(wf.read_text(encoding="utf-8")) or {}
        mods: set[str] = set()
        for job in doc.get("jobs", {}).values():
            for step in job.get("steps", []):
                run = step.get("run")
                if not isinstance(run, str) or "python" not in run:
                    continue
                mods |= {m.group(1) for m in _INLINE_FLAT_IMPORT.finditer(run)}
        if mods:
            found[wf.name] = mods
    return found


def test_inline_python_c_imports_resolve_on_the_checked_out_tree():
    """An inline `python -c` block runs on whatever tree its step checked out.

    The publish-board step resets to `origin/board-publish` (school-loop.yml:628),
    so a flat import of a module the reorg moved under `src/` resolves on neither
    the stale branch nor the current one — `ModuleNotFoundError: No module named
    'board'` at school-loop.yml:642, red on every publish-board run.
    """
    root = Path(__file__).parents[1]
    moved: set[str] = set()
    for wf_name, mods in _inline_flat_imports().items():
        for mod in sorted(mods):
            if (root / f"{mod}.py").is_file() or (root / mod).is_dir():
                continue  # still a top-level module/package — fine
            if list((root / "src").rglob(f"{mod}.py")):
                moved.add(f"{wf_name}: `from {mod} import ...` (module now lives under src/)")
    assert not moved, (
        "inline `python -c` scripts import a module the reorg moved under src/ "
        "(repoint to its `src.` path): " + "; ".join(sorted(moved))
    )
