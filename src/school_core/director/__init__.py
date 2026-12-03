"""Director package — task selection, classification, review, and scoring.

This package splits the monolithic director.py into single-responsibility
modules. The legacy director.py re-exports everything from here for backward
compatibility.
"""

from school_core.director.classification import triage_issue
from school_core.director.scoring import (
    evaluate_and_update,
    _resolve_capability_metadata,
    _attach_teacher_evidence,
    _agent_role,
    _load_escalation_thresholds,
    _get_threshold,
    _check_readiness,
    _acceptance_checks_from_spec,
    _synthesize_judge_narratives,
    _record_acrouter_outcome,
    BLOCKING_CLASSES,
)
from school_core.director.review import (
    _run_two_judge_review,
    _resolve_repo_path,
)
from school_core.director.selection import (
    _track_session_start,
    _track_session_activity,
    _should_auto_sleep,
    _get_anchor_registry,
    _anchor_context,
    resolve_role,
    build_system_prompt,
    inject_context,
    auto_sleep_check,
    gate_and_readiness,
    _try_a2a_fallback,
    sleep,
    wake,
    _active_sessions,
    SLEEP_TIMEOUT_MINUTES,
    SLEEP_CONTEXT_PRESSURE_THRESHOLD,
    SYSTEM_PROMPTS,
    DEFAULT_SYSTEM_PROMPT,
    ROLE_SYSTEM_PROMPTS,
    ROLE_ANCHOR_DOMAINS,
)


__all__ = [
    # classification
    "triage_issue",
    # scoring
    "evaluate_and_update",
    "_resolve_capability_metadata",
    "_attach_teacher_evidence",
    "_agent_role",
    "_load_escalation_thresholds",
    "_get_threshold",
    "_check_readiness",
    "_acceptance_checks_from_spec",
    "_synthesize_judge_narratives",
    "_record_acrouter_outcome",
    # review
    "_run_two_judge_review",
    "_resolve_repo_path",
    # blocking veto classes (see src/core/director.py)
    "BLOCKING_CLASSES",
    # selection
    "_track_session_start",
    "_track_session_activity",
    "_should_auto_sleep",
    "_get_anchor_registry",
    "_anchor_context",
    "resolve_role",
    "build_system_prompt",
    "inject_context",
    "auto_sleep_check",
    "gate_and_readiness",
    "_try_a2a_fallback",
    "sleep",
    "wake",
    "_active_sessions",
    "SLEEP_TIMEOUT_MINUTES",
    "SLEEP_CONTEXT_PRESSURE_THRESHOLD",
    "SYSTEM_PROMPTS",
    "DEFAULT_SYSTEM_PROMPT",
    "ROLE_SYSTEM_PROMPTS",
    "ROLE_ANCHOR_DOMAINS",
    "run_task",
    "TaskRunner",
    "get_training_data",
    "available_combos",
    "run_staff",
    "_validate_role_output",
    "staff_list",
    "_is_missing_context_failure",
    "_fix_code_block_languages",
    # legacy compat (moved from src/core/director.py shim)
    "ScoreStore", "GATES", "route_task", "execute_sleep", "execute_wake",
    "load_session", "SessionNotFoundError", "call_model", "COMBO_MAP",
    "ExecutorError", "get_role_for_domain", "capture_trajectory",
    "trajectories_for_training", "engram_available", "has_adapter",
    "DEFAULT_VAULT", "enrich_prompt", "_REPO_CACHE_DIR", "get_log",
    "get_decision_log", "DecisionType", "EscalationLog", "write_bookbag",
    "update_bookbag", "read_bookbag", "bead_path", "REPO_GLOBAL",
    "build_teacher_evidence", "persist_teacher_evidence", "routing_signal",
    "AdversarialReviewer", "LensType", "Verdict", "Finding", "Severity",
    "OrcaExecutionManager", "CodeExtractor", "OrcaUnavailableError",
    "check_dod", "_load_spec", "run_verify_gate", "PipelineMetrics",
    "ReviewPacket", "finalize_score", "json", "os", "re", "sys", "yaml",
    "ThreadPoolExecutor", "datetime", "timezone", "Path", "Optional",
]

# ── Legacy module-level helpers (kept for backward compatibility) ────────────
def _is_missing_context_failure(stderr: str) -> bool:
    """True if this stderr is a missing-context runtime error (not a real failure)."""
    import re
    return bool(re.search(r"\b(ModuleNotFoundError|ImportError|EOFError)\b", stderr or ""))


def _fix_code_block_languages(text: str) -> str:
    """Fix code fences whose language doesn't match the file-extension hint."""
    if text is None:
        return None
    import re
    _FENCE_RE = re.compile(r"```(\w*)\n(#[^```\n]*?\.(?:rs|go|ts|yaml|json|toml|sh|py)[^```]*)\n")
    def _relabel(match):
        hint = match.group(2)
        hint_langs = {"rs": "rust", "go": "go", "ts": "typescript",
                      "yaml": "yaml", "json": "json", "toml": "toml",
                      "sh": "bash", "py": "python"}
        m = re.search(r"\.([a-zA-Z]+)", hint)
        ext = m.group(1).lower() if m else ""
        target = hint_langs.get(ext)
        if target:
            return f"```{target}\n" + match.group(2).split("\n", 1)[1]
        return match.group(0)
    return _FENCE_RE.sub(_relabel, text)

# Task runner (moved out of the legacy src/core/director.py monolith).
from school_core.director.runner import (
    TaskRunner,
    run_task,
    get_training_data,
    available_combos,
    run_staff,
    _validate_role_output,
    staff_list,
)


# ── Legacy module-level re-exports (moved from src/core/director.py shim) ─────
# These keep `director.X` / `school_core.director.X` working for the remaining
# legacy callers until they are migrated to import from the owning modules.
import json  # noqa: F401
import os  # noqa: F401
import re  # noqa: F401
import sys  # noqa: F401
import yaml  # noqa: F401
from concurrent.futures import ThreadPoolExecutor  # noqa: F401
from datetime import datetime, timezone  # noqa: F401
from pathlib import Path  # noqa: F401
from typing import Optional  # noqa: F401

from school_core.core.scoring import ScoreStore, GATES  # noqa: F401
from school_core.core.routing import route_task  # noqa: F401
from school_core.crew.sleep_state import execute_sleep, execute_wake, load_session, SessionNotFoundError  # noqa: F401
from school_core.crew.executor import call_model, COMBO_MAP, ExecutorError, get_role_for_domain  # noqa: F401
from school_core.sensors.trajectory import capture_trajectory, trajectories_for_training  # noqa: F401
from school_core.tools.engram_adapter import engram_available  # noqa: F401
from training.lora_pipeline import has_adapter  # noqa: F401
from school_core.core.context_orchestrator import DEFAULT_VAULT, enrich_prompt  # noqa: F401
from school_core.core.repo_reader import CACHE_DIR as _REPO_CACHE_DIR  # noqa: F401
from school_core.sensors.activity_log import get_log  # noqa: F401
from school_core.sensors.decision_log import get_decision_log, DecisionType  # noqa: F401
from school_core.sensors.escalation_log import EscalationLog  # noqa: F401
from bookbag import write_bookbag, update_bookbag, read_bookbag, bead_path, REPO_GLOBAL  # noqa: F401
from school_core.tools.teacher_feedback import build_teacher_evidence, persist_teacher_evidence, routing_signal  # noqa: F401
from school_core.review.adversarial_reviewer import AdversarialReviewer, LensType, Verdict, Finding, Severity  # noqa: F401
from school_core.crew.orca_executor import OrcaExecutionManager, CodeExtractor, OrcaUnavailableError  # noqa: F401
from scripts.spec_gate import check_dod, _load_spec  # noqa: F401
from school_core.review.verify_gate import run_verify_gate  # noqa: F401
from school_core.tools.pipeline_metrics import PipelineMetrics  # noqa: F401
from review_packet import ReviewPacket  # noqa: F401
from school_core.sensors.score_finalizer import finalize_score  # noqa: F401
