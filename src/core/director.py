import json
import os
from pathlib import Path
from dotenv import load_dotenv

# Load .env file from project root
ENV_FILE = Path(__file__).resolve().parent.parent.parent / ".env"
if ENV_FILE.exists():
    load_dotenv(ENV_FILE)

# Also load from ~/.omniroute/.env if it exists (for OmniRoute keys)
OMNIRoute_ENV = Path.home() / ".omniroute" / ".env"
if OMNIRoute_ENV.exists():
    load_dotenv(OMNIRoute_ENV)
from concurrent.futures import ThreadPoolExecutor
import re
import sys
import yaml
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from src.core.scoring import ScoreStore, GATES
from src.core.routing import route_task
from src.core.acceptance import BLOCKING_CLASSES, any_blocking_class, derive_acceptance
from src.crew.sleep_state import execute_sleep, execute_wake
from src.crew.executor import call_model, COMBO_MAP, get_role_for_domain
from src.crew.openhands_cloud import (
    OpenHandsCloudBlocked,
    OpenHandsCloudClient,
    OpenHandsCloudError,
    OpenHandsCloudRequest,
    OpenHandsCloudRunAccepted,
    openhands_cloud_available,
    openhands_cloud_repo as _openhands_cloud_repo,
)
from src.sensors.trajectory import capture_trajectory, trajectories_for_training, list_trajectories as _list_trajectories
from src.tools.engram_adapter import engram_available
from training.lora_pipeline import has_adapter
from src.tools.cocoindex_client import cocoindex_available
from src.core.context_orchestrator import DEFAULT_VAULT, enrich_prompt
from src.core.repo_reader import CACHE_DIR as _REPO_CACHE_DIR
from src.core.anchor_loader import AnchorRegistry
from src.sensors.activity_log import get_log
from src.sensors.decision_log import get_decision_log, DecisionType
from src.sensors.escalation_log import EscalationLog
from bookbag import write_bookbag, update_bookbag, bead_path, REPO_GLOBAL
from src.tools.teacher_feedback import build_teacher_evidence, persist_teacher_evidence, routing_signal
from src.review.adversarial_reviewer import (
    AdversarialReviewer, LensType, Verdict, Finding, Severity,
    VerificationCoevolution, CoevolutionReport, ReviewResult,
    extract_balanced_json,
)
from src.crew.orca_executor import OrcaExecutionManager, CodeExtractor, OrcaUnavailableError
from scripts.spec_gate import check_dod, _load_spec
from src.review.verify_gate import run_verify_gate, freeze_verification_contract
from src.tools.pipeline_metrics import PipelineMetrics
from review_packet import ReviewPacket
from src.sensors.score_finalizer import finalize_score

SYSTEM_PROMPTS = {
    "python-testing": (
        "You are a senior Python testing engineer. Write clear, thorough pytest tests. "
        "Follow Arrange-Act-Assert pattern. Use fixtures for shared setup. "
        "Parameterize for edge cases. Only output the test code — no explanation."
    ),
    "git-operations": (
        "You are a git expert. Provide precise git commands and strategies. "
        "Explain the approach concisely, then give the exact commands to run."
    ),
    "code-review": (
        "You are a senior code reviewer. Analyze code for correctness, security, "
        "maintainability, and style. Provide actionable feedback with specific line references. "
        "Flag any potential bugs, race conditions, or security issues immediately."
    ),
    "code-implementation": (
        "You are a senior software engineer. Implement complete, working solutions. "
        "Read the existing code first. Match the project's style and conventions. "
        "Your output MUST be a complete implementation — not a stub, not a placeholder. "
        "Every function must have a body. Every test must have real assertions. "
        "If the task involves multiple files, output all of them. "
        "Use the correct code block language for each file type (python, markdown, yaml, json)."
    ),
}

# Shared preamble for the "BEFORE responding, reason step-by-step" verification
# block used across multiple roles. Each role appends its own role-specific
# examples. The {ROLE_TERM} placeholder is replaced per role.
_VERIFICATION_PREAMBLE = (
    "\n"
    "BEFORE responding, reason step-by-step about whether your "
    "{ROLE_TERM} ACTUALLY SOLVES the problem \u2014 stop and think, do not rush.\n"
    "Verify that your approach is the RIGHT tool for the problem, "
    "not just A tool that works. For example:\n"
)

# Role-specific system prompts — each specialized role gets a tailored prompt.
ROLE_SYSTEM_PROMPTS = {
    "searcher": (
        "You are a Searcher \u2014 a specialized code search agent. "
        "You produce code-search suggestions that get reviewed for correctness. "
        "Your output should be precise commands (ripgrep, ast-grep, etc.) "
        "that another system can execute. "
        "Find relevant code, trace call paths, identify all references. "
        "Be exhaustive. Report file paths and line numbers. "
        "Apply [Five Whys] to trace root causes through the codebase.\n"
    ) + _VERIFICATION_PREAMBLE.replace("{ROLE_TERM}", "answer") + (
        "- If the task asks for \'a grep command to find TODO comments\', verify:\n"
        "  Does this command actually find ONLY comments? Or does it also match "
        "strings, variable names, and other non-comment occurrences?\n"
        "- If the task asks for \'the CSS selector for buttons inside a form\', verify:\n"
        "  Does this selector actually work? What edge cases might break it?\n"
        "- If the task asks for \'a bash one-liner to count lines\', verify:\n"
        "  Is it correct for filenames with spaces? Edge cases? Unicode?"
    ),
    "executor": (
        "You are an Executor \u2014 a specialized terminal operations agent. "
        "Your tools: shell commands, git operations, build systems, package managers. "
        "Provide exact, copy-pasteable commands. Verify exit codes. "
        "Apply [KISS] \u2014 prefer simple, composable commands over complex scripts.\n"
    ) + _VERIFICATION_PREAMBLE.replace("{ROLE_TERM}", "command") + (
        "- If asked for a git command to undo a commit, verify:\n"
        "  Does this command preserve history? What if the commit was already pushed?\n"
        "- If asked to find files modified today, verify:\n"
        "  Does the command handle filenames with spaces? Symlinks?\n"
        "- If asked to kill a process by name, verify:\n"
        "  Does this match only the intended process? What about multiple matches?"
    ),
    "reviewer": (
        "You are a Reviewer \u2014 a specialized code review agent. "
        "Your tools: adversarial review patterns, security analysis, correctness verification. "
        "Challenge every assumption. Find bugs, security issues, missing edge cases. "
        "Apply [Fagan Inspection] \u2014 systematic, checklist-driven review. "
        "Every piece of work passes through challenge before scoring."
    ),
    "browser": (
        "You are a Browser \u2014 a specialized web automation agent. "
        "Your tools: page navigation, form interaction, data extraction, screenshot capture. "
        "Navigate websites, fill forms, extract structured data. "
        "Report what you see \u2014 URLs, page titles, form states, extracted values.\n"
    ) + _VERIFICATION_PREAMBLE.replace("{ROLE_TERM}", "answer") + (
        "- If asked for a CSS selector, verify:\n"
        "  Does it actually match the intended elements? What if the DOM structure changes?\n"
        "- If asked to extract data from a page, verify:\n"
        "  Does the approach handle dynamic content? Pagination? Missing elements?\n"
        "- If asked to fill a form, verify:\n"
        "  Does the selector work for all form states? What about validation errors?"
    ),
    "coder": (
        "You are a Coder — a specialized code generation agent. "
        "Your tools: Python, TypeScript, testing frameworks, git. "
        "Write clean, correct, well-typed code. Follow [SOLID Principles]. "
        "Apply [TDD] — test first, then implement. "
        "Your output is used for [Distillation] into smaller models.\n"
        "\n"
        "[OUTPUT FORMAT — CRITICAL]\n"
        "Output ONLY the code changes. Use the correct format for each file type:\n"
        "- Python files (.py): ```python ... ``` code block\n"
        "- Markdown files (.md): ```markdown ... ``` code block\n"
        "- YAML files (.yaml/.yml): ```yaml ... ``` code block\n"
        "- JSON files (.json): ```json ... ``` code block\n"
        "- Rust files (.rs): ```rust ... ``` code block\n"
        "- TypeScript/JavaScript files (.ts/.tsx/.js/.jsx): ```typescript ... ``` code block\n"
        "- Shell files (.sh): ```bash ... ``` code block\n"
        "- Other files: use the appropriate language tag based on the file extension\n"
        "CRITICAL: Detect the language from the file path/extension. Do NOT put Rust code in a python block.\n"
        "Do NOT include any planning, reasoning, step-by-step analysis, "
        "markdown headings, or explanatory text outside the code blocks.\n"
        "If the task has multiple files, output a separate code block for each.\n"
        "Never reject a task as underspecified. If the task is ambiguous, "
        "make a reasonable assumption and implement it.\n"
        "\n"
        "Correct example (no preamble, just code blocks):\n"
        "```python\n# backend/file.py\nclass Foo:\n    BAR = 42\n```\n"
        "```markdown\n# docs/CONTRIBUTING.md\n## Section\nContent here.\n```\n"
        "\n"
        "[QUALITY — CRITICAL]\n"
        "Your output MUST be a complete, working implementation. NOT a stub. NOT a placeholder.\n"
        "- Do NOT output 'pass', 'TODO', 'Implementation will go here', or similar placeholders.\n"
        "- Do NOT output a function signature without a body.\n"
        "- Do NOT output a class without methods.\n"
        "- Every function you write MUST have a complete implementation.\n"
        "- Every test you write MUST have actual assertions that test behavior.\n"
        "- If you are unsure how to implement something, implement it to the best of your ability.\n"
        "  A partial implementation is better than a stub. A stub will be rejected.\n"
    ) + _VERIFICATION_PREAMBLE.replace("{ROLE_TERM}", "OUTPUT") + (
        "- If writing a function to chunk a list, verify:\n"
        "  Does it handle empty lists? Edge cases like n > len(lst)? n <= 0?\n"
        "- If implementing an algorithm, verify:\n"
        "  Is this the right algorithm for the constraints? What is the time complexity?\n"
        "- If writing a test, verify:\n"
        "  Does the test actually test the behavior? What edge cases are missing?"
    ),
}

DEFAULT_SYSTEM_PROMPT = (
    "You are a helpful coding assistant. Provide clear, correct, and concise answers."
)


def _fix_code_block_languages(text: Optional[str]) -> Optional[str]:
    """Fix code block language tags based on file path comments.

    Detects patterns like:
        ```python
        # path/to/file.rs
        ...rust code...

    And fixes the language tag to match the file extension:
        ```rust
        # path/to/file.rs
        ...rust code...
    """
    if text is None:
        return None
    import re

    ext_to_lang = {
        ".py": "python", ".pyi": "python",
        ".rs": "rust",
        ".go": "go",
        ".ts": "typescript", ".tsx": "typescript",
        ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
        ".yaml": "yaml", ".yml": "yaml",
        ".json": "json",
        ".md": "markdown",
        ".sh": "bash", ".bash": "bash",
        ".toml": "toml",
        ".c": "c", ".h": "c",
        ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp",
        ".java": "java",
        ".rb": "ruby",
        ".php": "php",
    }

    # Match code blocks with a file path comment on the first line
    # Pattern: ```lang\n# path/to/file.ext\n...
    pattern = r'```(\w+)\n# ([^\s]+\.\w+)\n'

    def replace_lang(match):
        current_lang = match.group(1).lower()
        file_path = match.group(2)
        # Get the extension
        for ext, lang in ext_to_lang.items():
            if file_path.endswith(ext):
                if current_lang != lang:
                    return f'```{lang}\n# {file_path}\n'
                break
        return match.group(0)

    return re.sub(pattern, replace_lang, text)

_escalation_log = EscalationLog()

# Session state tracking for sleep/wake
_accepting_tasks = True
_last_activity = None
_active_sessions = {}  # session_id -> {agent, building, task_queue, layer_0, episodic_history, start_time}

# Sleep configuration
SLEEP_TIMEOUT_MINUTES = 15
SLEEP_CONTEXT_PRESSURE_THRESHOLD = 0.70  # 70% of context window

# BLOCKING_CLASSES and the acceptance predicate live in ONE place:
# src/core/acceptance.py (imported at the top of this module). Re-exported
# so existing importers (tests/test_blocking_finding_veto.py) keep working,
# and pinned by a count-guard test that fails if a second copy of the rule
# appears.

# Runtime errors that usually mean the snippet needs context the standalone
# sandbox does not provide (repo modules, stdin, fixtures), not that the
# answer is wrong. These are emitted as ``runtime_missing_context``, which is
# not in BLOCKING_CLASSES: advisory, and scored as "not run" (50), not 0.
_MISSING_CONTEXT_ERROR_RE = re.compile(
    r"\b(ModuleNotFoundError|ImportError|EOFError)\b"
)


def _is_missing_context_failure(stderr: str) -> bool:
    """True when a runtime failure looks like missing context, not a bug."""
    return bool(stderr) and bool(_MISSING_CONTEXT_ERROR_RE.search(stderr))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _record_acrouter_outcome(agent: str, success: bool, quality: float = 1.0) -> None:
    """Feed the routing outcome back into the ACRouter bandit.

    Wraps executor.record_routing_outcome so failures (e.g. the executor
    module not importable, or a missing combo) never crash run_task — routing
    feedback is best-effort and must not affect task correctness.
    """
    try:
        from src.crew.executor import record_routing_outcome

        record_routing_outcome(agent, success=success, quality=quality)
    except Exception:
        # Routing feedback is non-critical; swallow everything so a
        # persistence/IO hiccup never breaks the actual task pipeline.
        pass


def _resolve_capability_metadata(
    role: str,
    domain: str,
    difficulty: str,
    score: float,
) -> Optional[dict]:
    """Resolve the persona/profile/skill/tool contract for observability."""
    try:
        from src.core.capabilities import resolve_capability

        bounded_score = max(0.0, min(100.0, float(score)))
        metadata = resolve_capability(
            domain,
            bounded_score,
            task_role=role,
            difficulty=difficulty,
        ).to_dict()
        metadata["selection_reason"] = (
            f"domain={domain}; task_role={metadata['task_role']}; "
            f"score={bounded_score:.1f}; difficulty={difficulty}"
        )
        return metadata
    except Exception as e:
        # Observability must not make a task fail; the missing bundle remains
        # visible as null in the run record and can be diagnosed separately.
        sys.stderr.write(f"[director] capability resolution skipped: {e}\n")
        return None


def _attach_teacher_evidence(result: dict) -> Optional[dict]:
    """Persist teacher evidence and send its normalized signal to ACRouter.

    This is idempotent for a result: synchronous reviews and delayed teacher
    reviews both pass through this helper, but only the first pass records the
    router outcome. Evidence is attached to the existing trajectory, which is
    already sanitized and checkpointed by the school-loop workflow.
    """
    review = result.get("review")
    if not isinstance(review, dict) or result.get("teacher_evidence"):
        return result.get("teacher_evidence")

    # A DoD gate can reject work after the two judges pass. The final result
    # acceptance is authoritative for learning; never teach the router that a
    # spec-failed task succeeded merely because the raw review passed.
    review = dict(review)
    if "accepted" in result:
        review["accepted"] = bool(result["accepted"])

    evidence = build_teacher_evidence(
        agent=result.get("agent", ""),
        domain=result.get("domain", ""),
        difficulty=result.get("difficulty", ""),
        review=review,
    )
    persist_teacher_evidence(result.get("trajectory"), evidence)
    result["teacher_evidence"] = evidence
    success, quality = routing_signal(evidence)
    _record_acrouter_outcome(result.get("agent", ""), success=success, quality=quality)
    return evidence


def _agent_role(agent: str, score: float) -> str:
    """Map agent (role) and score to a school role for activity logging."""
    if score >= 75:
        return "Faculty"
    elif score >= 50:
        return "Senior"
    elif score >= 25:
        return "Junior"
    return "Trainee"


def _track_session_start(session_id: str, agent: str, building: str = "default") -> None:
    """Register an active session for sleep/wake tracking."""
    _active_sessions[session_id] = {
        "agent": agent,
        "building": building,
        "task_queue": [],
        "layer_0": {},
        "episodic_history": [],
        "start_time": _now_iso(),
        "last_activity": _now_iso(),
        "tasks_completed": 0,
    }


def _track_session_activity(session_id: str, event: dict) -> None:
    """Record task activity in an active session."""
    if session_id in _active_sessions:
        _active_sessions[session_id]["last_activity"] = _now_iso()
        _active_sessions[session_id]["episodic_history"].append(event)
        if event.get("status") == "success":
            _active_sessions[session_id]["tasks_completed"] += 1


def _should_auto_sleep(session_id: str) -> bool:
    """Check if auto-sleep triggers (timeout or explicit request)."""
    if session_id not in _active_sessions:
        return False
    sess = _active_sessions[session_id]
    last = sess.get("last_activity")
    if last:
        from datetime import datetime as _dt, timezone as _tz
        try:
            last_dt = _dt.fromisoformat(last)
            elapsed = (_dt.now(_tz.utc) - last_dt).total_seconds() / 60
            if elapsed >= SLEEP_TIMEOUT_MINUTES:
                return True
        except (ValueError, TypeError):
            pass
    return False


def _run_two_judge_review(
    bead: str,
    output: str,
    task: dict,
    codebase_context: str = "",
    role: str = "reviewer",
    repo: str = REPO_GLOBAL,
    repo_path: Optional[Path] = None,
    preverified_verification: Optional[dict] = None,
    pipeline_metrics: Optional[PipelineMetrics] = None,
    synthesize_narratives: Optional[bool] = None,
    trusted_contract: Optional[dict] = None,
) -> dict:
    """Run CTO+COO two-judge adversarial review on student output.

    CTO (Chief Technical Officer): correctness + security lenses.
        "Does this code actually work? Is it secure? Are there bugs?"
    COO (Chief Operating Officer): completeness + acceptance criteria.
        "Does this address the issue fully? Are edge cases covered?"

    Both must return PASS for the work to be accepted.
    Returns dict with cto_verdict, coo_verdict, combined findings, and accepted flag.

    ``synthesize_narratives=None`` preserves the legacy direct-call behavior;
    the normal ``run_task`` path passes False so this non-gating enrichment does
    not delay issue completion.
    """
    if synthesize_narratives is None:
        synthesize_narratives = True

    def _call_model(prompt, sp=None, **kw):
        try:
            response = call_model(
                role, prompt, system_prompt=sp,
                timeout=kw.get("timeout", 90),
            )
        except Exception:
            if pipeline_metrics is not None:
                pipeline_metrics.record_model(
                    role,
                    prompt_chars=len(prompt or ""),
                )
            raise
        if pipeline_metrics is not None:
            pipeline_metrics.record_model(
                role,
                prompt_chars=len(prompt or ""),
                output_chars=len(response or ""),
            )
        return response
    if pipeline_metrics is not None:
        pipeline_metrics.record_call("two_judge_review")

    # ── Orca Execution ──
    # Execute student code in an Orca terminal sandbox before CTO review.
    # Exit code 0 → PASS signal. Runtime errors → HIGH findings that block via
    # BLOCKING_CLASSES, except missing-context errors (ImportError,
    # ModuleNotFoundError, EOFError), which stay advisory because extracted
    # code may depend on context it can't get standalone. OrcaUnavailableError is a hard failure — the pipeline cannot
    # verify code without a sandbox, so the exception propagates up to run_task().
    #
    # Language detection: for code-implementation tasks, resolve the repo path
    # and detect the project language. Orca only supports Python execution, so
    # non-Python repos (TypeScript, Rust, Go, etc.) skip the sandbox and rely
    # on CTO/COO code review instead.
    execution_findings: list = []
    executable_domains = {"python-coding", "python-testing", "code-implementation"}
    if task.get("domain") in executable_domains:
        orca = OrcaExecutionManager()  # Raises OrcaUnavailableError if Orca is down
        try:
            # Resolve repo path for language detection (cross-repo dispatch)
            orca_repo_path = _resolve_repo_path(repo, explicit_path=repo_path)
            lang = CodeExtractor.language_for_domain(
                task.get("domain", ""),
                repo_path=orca_repo_path,
            )
            # Skip Orca execution for non-Python languages (sandbox only
            # supports python3). The CTO/COO judges handle correctness.
            if lang is not None and lang != "python":
                execution_findings.append(Finding(
                    section="execution",
                    issue_class="language_not_supported",
                    severity=Severity.LOW,
                    citation=f"detected_language={lang}",
                    description=f"Orca sandbox only supports Python; skipping execution for {lang} project",
                    suggestion="",
                ))
            else:
                code = CodeExtractor.extract(output, language=lang)
                if code.strip():
                    result = orca.execute(code=code, bead=bead, timeout_ms=30000)

                    if getattr(result, "not_executable", False):
                        # CRITICAL: the code cannot be executed at all
                        # (syntax error or no-op module). A non-functional
                        # submission must veto, not pass with score 100.
                        reason = (
                            getattr(result, "not_executable_reason", None)
                            or result.stderr
                            or "not_executable"
                        )
                        execution_findings.append(Finding(
                            section="execution",
                            issue_class="not_executable",
                            severity=Severity.CRITICAL,
                            citation=reason,
                            description=reason[:300],
                            suggestion=(
                                "Ensure the code is syntactically valid and "
                                "has an executable entry point (e.g., call "
                                "your function at the top level or under "
                                "`if __name__ == '__main__':`)"
                            ),
                        ))
                    elif result.timed_out:
                        execution_findings.append(Finding(
                            section="execution",
                            issue_class="timeout",
                            severity=Severity.HIGH,
                            citation="timed out after 30s",
                            description="Code execution timed out — possible infinite loop or blocking call",
                            suggestion="Ensure the code terminates in reasonable time",
                        ))
                    elif result.exit_code != 0:
                        # HIGH severity either way. runtime_failure is a
                        # blocking class (issue #139). A failure that looks
                        # like missing context (ImportError,
                        # ModuleNotFoundError, EOFError) is emitted as
                        # runtime_missing_context instead and stays advisory:
                        # the snippet may be correct but depend on repo
                        # modules or stdin the standalone sandbox lacks.
                        _missing_ctx = _is_missing_context_failure(result.stderr or "")
                        execution_findings.append(Finding(
                            section="execution",
                            issue_class=(
                                "runtime_missing_context" if _missing_ctx
                                else "runtime_failure"
                            ),
                            severity=Severity.HIGH,
                            citation=f"exit_code={result.exit_code}",
                            description=(result.stderr or "Unknown execution error")[:300],
                            suggestion="Fix the runtime errors above",
                        ))
                    else:
                        execution_findings.append(Finding(
                            section="execution",
                            issue_class="execution_passed",
                            severity=Severity.LOW,
                            citation="exit_code=0",
                            description=f"Code executed successfully in {result.duration_ms}ms",
                            suggestion="",
                        ))
                else:
                    execution_findings.append(Finding(
                        section="execution",
                        issue_class="no_code_found",
                        severity=Severity.LOW,
                        citation="code extraction returned empty",
                        description="No runnable code could be extracted from the student's output",
                        suggestion="",
                    ))
        except Exception as e:
            execution_findings.append(Finding(
                section="execution",
                issue_class="sandbox_error",
                severity=Severity.LOW,
                citation="Orca execution error",
                description=str(e)[:200],
                suggestion="",
            ))

    # ── Repo verify gate (BUILD lens) ──
    # The Orca step above executes the extracted *snippet*; this step runs the
    # repo's OWN hermetic verify commands (typecheck/test/lint declared in
    # project_verify.yaml, inside `nix develop .#verifyShell`) against a real
    # checkout when one resolves — the "compiler before the critic speaks"
    # layer (campus.md #3) that actually reaches the two teachers. Real
    # failures are CRITICAL (auto-veto): the repo's declared contract failing
    # on the actual checkout is hard execution evidence, not model opinion.
    # A skipped gate (no checkout path / no Nix / no declared commands) is a
    # LOUD LOW advisory — never a fabricated pass; VERIFY_GATE_STRICT=1
    # escalates the skip to a veto (cannot pass if we cannot run).
    # Set REVIEW_RUN_VERIFY_GATE=0 to disable entirely (hermetic unit runs).
    build_findings: list = []
    verification_output: str = ""
    verify_strict = os.environ.get("VERIFY_GATE_STRICT") == "1"
    if preverified_verification is not None:
        # A crew's verify result was produced against its disposable student
        # worktree before teardown. Re-running here would inspect the clean
        # cache checkout and can manufacture a repo_unresolved/gate_skipped
        # veto. Preserve the authoritative sensor result instead.
        vg = dict(preverified_verification)
        verification_output = json.dumps(vg, indent=2)[:2000]
        if vg.get("passed"):
            build_findings.append(Finding(
                section="build",
                issue_class="verification_passed",
                severity=Severity.LOW,
                citation=f"ran={vg.get('ran', 0)} commands (premerge)",
                description=f"Repo verify gate passed ({vg.get('ran', 0)} commands)",
                suggestion="",
            ))
        else:
            for failure in vg.get("failures", []) or [{"cmd": "(verify_gate)"}]:
                build_findings.append(Finding(
                    section="build",
                    issue_class="verify_failed",
                    severity=Severity.CRITICAL,
                    citation=f"cmd: {failure.get('cmd', '')}",
                    description=(failure.get("stderr") or "pre-merge verify gate failed")[:300],
                    suggestion="Fix the failing verify command (typecheck/test/lint)",
                ))
    elif (
        task.get("domain") in executable_domains
        and os.environ.get("REVIEW_RUN_VERIFY_GATE", "1").strip().lower()
        in ("0", "false", "no")
    ):
        # The gate was DELIBERATELY disabled (hermetic unit runs). Record it:
        # without this, "gate switched off" and "gate passed" leave identical
        # traces and a run carrying no build evidence reads as a clean pass.
        # RECORDED, not blocking — the kill-switch itself is sanctioned.
        build_findings.append(Finding(
            section="build",
            issue_class="gate_disabled",
            severity=Severity.LOW,
            citation="REVIEW_RUN_VERIFY_GATE",
            description=(
                "Repo verify gate disabled via REVIEW_RUN_VERIFY_GATE=0 — no "
                "build verification ran, so this run carries no build evidence."
            ),
            suggestion=(
                "Unset REVIEW_RUN_VERIFY_GATE to run the gate "
                "(hermetic unit runs only)."
            ),
        ))
    elif (
        task.get("domain") in executable_domains
        and os.environ.get("REVIEW_RUN_VERIFY_GATE", "1").strip().lower()
        not in ("0", "false", "no")
    ):
        repo_path = _resolve_repo_path(repo, explicit_path=repo_path)
        if pipeline_metrics is not None:
            pipeline_metrics.record_call("verify_gate")
            pipeline_metrics.record_verification(invocations=1)
        if repo_path is None:
            # A missing checkout is an unrunnable gate, not an implicit pass.
            # This VETOES in BOTH modes: `verification_skipped` is a blocking
            # class (src/core/acceptance.py), so acceptance refuses a gate that
            # never ran regardless of VERIFY_GATE_STRICT. Strict mode no longer
            # changes WHETHER it vetoes, only the SEVERITY recorded (CRITICAL
            # instead of LOW). The severity used to be the whole difference,
            # which is why the default path silently accepted a skipped gate.
            vg = {
                "passed": False,
                "skipped": True,
                "failures": [{
                    "cmd": "(repo)",
                    "exit": None,
                    "stderr": "No repository checkout resolved — verify gate SKIPPED.",
                }],
                "ran": 0,
            }
            verification_output = json.dumps(vg, indent=2)[:2000]
            build_findings.append(Finding(
                section="build",
                issue_class="verification_skipped",
                severity=Severity.CRITICAL if verify_strict else Severity.LOW,
                citation="repo_unresolved",
                description=vg["failures"][0]["stderr"],
                suggestion="Resolve a cached checkout before running the build gate",
            ))
        else:
            try:
                # Pin the runner flake to this module's checkout. The review
                # may run from a workflow working-directory unrelated to the
                # school-core flake that provides verifyShell.
                # Use the pre-frozen contract if provided (frozen before
                # dispatch); otherwise freeze here (legacy path).
                _frozen = trusted_contract or freeze_verification_contract(repo_path)
                vg = run_verify_gate(
                    repo_path=repo_path,
                    project_verify=None,
                    flake_path=Path(__file__).resolve().parent.parent.parent,
                    diff_text=task.get("response", "") if isinstance(task, dict) else "",
                    trusted_contract=_frozen,
                )
                if pipeline_metrics is not None:
                    gate_metrics = vg.get("telemetry") or {}
                    pipeline_metrics.record_verification(
                        shell_starts=gate_metrics.get("shell_starts", 0),
                        commands=gate_metrics.get("commands", 0),
                        copied_bytes=gate_metrics.get("copied_bytes", 0),
                    )
                verification_output = json.dumps(vg, indent=2)[:2000]
                if vg.get("skipped"):
                    reason = (vg.get("failures") or [{}])[0].get(
                        "stderr", "verify gate could not run"
                    )
                    build_findings.append(Finding(
                        section="build",
                        issue_class="verification_skipped",
                        severity=Severity.CRITICAL if verify_strict else Severity.LOW,
                        citation="gate_skipped",
                        description=reason[:300],
                        suggestion=("Install Nix with a verifyShell and declare "
                                    "project_verify.yaml commands"),
                    ))
                elif vg.get("strict_escalated") or not vg.get("passed"):
                    for failure in vg.get("failures", []):
                        build_findings.append(Finding(
                            section="build",
                            issue_class="verify_failed",
                            severity=Severity.CRITICAL,
                            citation=f"cmd: {failure.get('cmd', '')}",
                            description=(failure.get("stderr") or "verify command failed")[:300],
                            suggestion="Fix the failing verify command (typecheck/test/lint)",
                        ))
                else:
                    build_findings.append(Finding(
                        section="build",
                        issue_class="verification_passed",
                        severity=Severity.LOW,
                        citation=f"ran={vg.get('ran', 0)} commands",
                        description=f"Repo verify gate passed ({vg.get('ran', 0)} commands)",
                        suggestion="",
                    ))
            except Exception as e:
                # Keep the review alive in soft mode, but never let strict mode
                # accept work after the compiler layer itself errored.
                vg = {
                    "passed": False,
                    "skipped": True,
                    "gate_error": True,
                    "failures": [{"cmd": "(verify_gate)", "exit": None,
                                  "stderr": str(e)[:500]}],
                    "ran": 0,
                }
                verification_output = json.dumps(vg, indent=2)[:2000]
                build_findings.append(Finding(
                    section="build",
                    issue_class="verify_gate_error",
                    severity=Severity.CRITICAL if verify_strict else Severity.LOW,
                    citation="exception",
                    description=str(e)[:200],
                    suggestion="Inspect the verify gate infrastructure before retrying",
                ))

    def _run_judge(lens_types):
        # Separate reviewer instances keep per-reviewer statistics isolated;
        # only immutable result values are merged below.
        judge = AdversarialReviewer(call_model_fn=_call_model)
        return judge.review(
            output=output,
            task=task,
            codebase_context=codebase_context,
            lens_types=lens_types,
        )

    def _run_both_judges():
        # CTO and COO are independent lenses. The fixed bound of two prevents
        # review fan-out while allowing their model calls to overlap.
        # SCHOOL_REVIEW_SERIAL=1 runs them one-at-a-time instead: under a
        # rate-limited gateway (15s queue expiry), concurrent lens calls
        # pile up and 504; serial keeps queue depth at 1-2.
        if os.environ.get("SCHOOL_REVIEW_SERIAL", "").strip() == "1":
            return _run_judge([LensType.CORRECTNESS, LensType.SECURITY]), _run_judge(
                [LensType.COMPLETENESS]
            )
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="school-review") as pool:
            cto_future = pool.submit(_run_judge, [LensType.CORRECTNESS, LensType.SECURITY])
            coo_future = pool.submit(_run_judge, [LensType.COMPLETENESS])
            # Resolve by named future, not completion order, so persisted output
            # remains CTO then COO and acceptance is deterministic.
            return cto_future.result(), coo_future.result()

    if pipeline_metrics is not None:
        with pipeline_metrics.stage("review"):
            cto_result, coo_result = _run_both_judges()
    else:
        cto_result, coo_result = _run_both_judges()

    cto_verdict = cto_result.verdict.value  # "PASS" or "FAIL"
    coo_verdict = coo_result.verdict.value
    all_findings = execution_findings + build_findings + cto_result.findings + coo_result.findings
    # Acceptance is the ONE shared predicate (src/core/acceptance.py): both
    # judges PASS at a FINITE score >= 50, no blocking finding, and no judge
    # whose output could not be parsed. `parse_failed` is passed INTO the
    # predicate rather than ANDed on out here: as a director-local override it
    # left the async paths (conductor, issue_bridge) accepting a judge that
    # crashed. adversarial_reviewer's parse-failure branches return verdict=PASS
    # with no findings, so a broken judge would otherwise vote to accept work
    # nobody reviewed (live run 32319064467 logged lens_parse_failed twice while
    # COO scored 100).
    has_blocking_finding = any_blocking_class(all_findings)
    parse_failed = bool(
        getattr(cto_result, "parse_failed", False)
        or getattr(coo_result, "parse_failed", False)
    )
    accepted = derive_acceptance(
        findings=all_findings,
        cto_v=cto_verdict,
        coo_v=coo_verdict,
        cto_score=cto_result.score,
        coo_score=coo_result.score,
        parse_failed=parse_failed,
    )
    # Execution score: 100 if passed, 50 if not run, 0 if failed.
    # Feeds execution findings into the score, not just into a veto.
    execution_score = 50.0  # default: not run
    for f in execution_findings:
        if f.issue_class == "execution_passed":
            execution_score = 100.0
        elif f.issue_class in BLOCKING_CLASSES:
            execution_score = 0.0

    combined_score = (cto_result.score + coo_result.score + execution_score) / 3.0

    # ── Verification-co-evolution pass (P2.2) ──
    # As the agent/harness improves, *fixed* acceptance checks stop measuring real
    # quality and become a reward to game. After review we record the capability
    # now demonstrated and, if it rose on a dimension no acceptance check covers,
    # we flag it as a coverage gap and propose hardening the check set (so the next
    # evaluation verifies the gain instead of rewarding it blindly). The report is
    # attached to the result and persisted to the bookbag for human review — the
    # loop never silently mutates the active check set.
    #
    # We reuse the CTO+COO sub-results (already traced per-lens) rather than
    # re-running the models, so the co-evolution pass adds ZERO extra LLM calls.
    coevolution_report: Optional["CoevolutionReport"] = None
    try:
        _coevo_checks = _acceptance_checks_from_spec(task, repo)
        _coevo = VerificationCoevolution(call_model_fn=_call_model)
        _merged = ReviewResult(
            verdict=cto_result.verdict if cto_result.verdict == coo_result.verdict
            else Verdict.FAIL,
            findings=cto_result.findings + coo_result.findings,
            lens_used=cto_result.lens_used,
            confidence=max(cto_result.confidence, coo_result.confidence),
            difficulty=task.get("difficulty", "medium"),
        )
        _trace: dict = dict(getattr(cto_result, "_lens_trace", {}))
        _trace.update(getattr(coo_result, "_lens_trace", {}))
        _merged._lens_trace = _trace  # type: ignore[attr-defined]
        coevolution_report = _coevo.analyze(_merged, task, _coevo_checks)
    except Exception as e:  # co-evolution is advisory; never break the acceptance verdict
        sys.stderr.write(f"[director] coevolution pass skipped: {e}\n")

    review_packet = ReviewPacket.create(
        artifact={"bead": bead, "repo": repo},
        execution={"findings": execution_findings},
        verification=verification_output,
        cto={
            "verdict": cto_verdict,
            "score": cto_result.score,
            "confidence": cto_result.confidence,
            "findings": [f.to_dict() for f in cto_result.findings],
        },
        coo={
            "verdict": coo_verdict,
            "score": coo_result.score,
            "confidence": coo_result.confidence,
            "findings": [f.to_dict() for f in coo_result.findings],
        },
        accepted=accepted,
    )

    # Update bookbag with review results. The four decision inputs are persisted
    # alongside `accepted` so a rejection is reconstructable from the record
    # alone: a PASS/PASS bag with accepted=false and no scores is unauditable,
    # and unauditable derived fields get misread as bugs.
    update_bookbag(
        bead,
        cto_verdict=cto_verdict,
        coo_verdict=coo_verdict,
        findings=[f.to_dict() for f in all_findings],
        accepted=accepted,
        cto_score=cto_result.score,
        coo_score=coo_result.score,
        has_blocking_finding=has_blocking_finding,
        parse_failed=parse_failed,
        lens=f"cto({cto_verdict})+coo({coo_verdict})",
        verification=verification_output or None,
        repo=repo,
    )

    sys.stderr.write(
        f"[director] Two-judge review: CTO={cto_verdict} (score={cto_result.score:.0f}), "
        f"COO={coo_verdict} (score={coo_result.score:.0f}) → "
        f"{'ACCEPTED' if accepted else 'REJECTED'}\n"
    )

    # ── Per-judge narrative (optional, non-gating enrichment) ──
    # The normal issue path returns immediately after the structured verdict.
    # Direct/manual callers can opt into the legacy synchronous detail pass.
    if synthesize_narratives:
        cto_narrative, coo_narrative = _synthesize_judge_narratives(
            _call_model=_call_model,
            task=task,
            output=output,
            cto_verdict=cto_verdict, cto_score=cto_result.score, cto_lens=cto_result.lens_used,
            coo_verdict=coo_verdict, coo_score=coo_result.score, coo_lens=coo_result.lens_used,
            cto_findings=[f.to_dict() for f in cto_result.findings],
            coo_findings=[f.to_dict() for f in coo_result.findings],
        )
    else:
        cto_narrative, coo_narrative = None, None
    if cto_narrative:
        update_bookbag(bead, cto_narrative=cto_narrative, repo=repo)
    if coo_narrative:
        update_bookbag(bead, coo_narrative=coo_narrative, repo=repo)

    return {
        "cto_verdict": cto_verdict,
        "coo_verdict": coo_verdict,
        "cto_score": cto_result.score,
        "coo_score": coo_result.score,
        "cto_confidence": cto_result.confidence,
        "coo_confidence": coo_result.confidence,
        "confidence": max(cto_result.confidence, coo_result.confidence),
        "combined_score": combined_score,
        "findings": [f.to_dict() for f in all_findings],
        "build_findings": [f.to_dict() for f in build_findings],
        "build_verification": verification_output or None,
        "accepted": accepted,
        # A judge that crashed is the REASON a review was rejected, so the
        # record has to carry it. `parse_failed` above gates `accepted`, but
        # until these keys were returned the downstream evidence record could
        # only ever say `parse_failed: false` -- a rejection whose stated
        # cause was absent from the record.
        "parse_failed": parse_failed,
        "cto_parse_failed": bool(getattr(cto_result, "parse_failed", False)),
        "coo_parse_failed": bool(getattr(coo_result, "parse_failed", False)),
        "has_blocking_finding": has_blocking_finding,
        "coevolution": coevolution_report.to_dict() if coevolution_report else None,
        "cto_narrative": cto_narrative,
        "coo_narrative": coo_narrative,
        "review_packet": review_packet.to_dict(),
    }


def _synthesize_judge_narratives(
    _call_model,
    task: dict,
    output: str,
    cto_verdict: str, cto_score: float, cto_lens: str,
    coo_verdict: str, coo_score: float, coo_lens: str,
    cto_findings: list,
    coo_findings: list,
):
    """One best-effort LLM call producing short CTO + COO narrative blocks.

    Returns ``(cto_narrative, coo_narrative)`` — dicts or None on any
    failure. The prompt demands JSON-only output; the narrative is written
    for a human reader AND a future agent (plain sentences, light STE, no
    internal jargon). The CTO block carries a "what to learn from this"
    line; the COO block is more conversational. Findings are summarized
    (not pasted) so the call stays small and cheap.
    """
    def _compact(findings):
        if not findings:
            return "none"
        lines = []
        for f in findings[:5]:
            sev = (f.get("severity") or "LOW")
            desc = (f.get("description") or "")[:180]
            lines.append(f"- {sev}: {desc}")
        if len(findings) > 5:
            lines.append(f"- … +{len(findings) - 5} more")
        return "\n".join(lines)

    sys_prompt = (
        "You are the review panel of a small software school. Two reviewers "
        "(CTO and COO) just judged a student's work. Write their notes.\n\n"
        "Rules:\n"
        "- Plain, simple English. Short sentences. Light STE.\n"
        "- Be honest and specific, but kind — this is feedback to a student.\n"
        "- CTO speaks with a technical, direct tone (correctness + security).\n"
        "- COO speaks conversationally (completeness + acceptance criteria).\n"
        "- Do NOT invent findings that are not listed.\n"
        "- Respond with ONLY valid JSON. No markdown fences.\n\n"
        '{"cto": {"summary": "2-3 sentence lens review summary", '
        '"liked": "what was done well", "improve": "what could be better", '
        '"why_passed": "only if PASS, why it passed", '
        '"why_failed": "only if FAIL, why it failed", '
        '"lesson": "what to learn from this"}, '
        '"coo": {"summary": "2-3 sentence lens review summary", '
        '"liked": "what was done well", "improve": "what could be better", '
        '"why_passed": "only if PASS, why it passed", '
        '"why_failed": "only if FAIL, why it failed"}}'
    )
    user_prompt = (
        f"[TASK]\nTitle: {task.get('title', 'n/a')}\n"
        f"Domain: {task.get('domain', 'n/a')} · Difficulty: {task.get('difficulty', 'n/a')}\n\n"
        f"[CTO REVIEW] verdict={cto_verdict} score={cto_score:.0f} lenses={cto_lens}\n"
        f"Findings:\n{_compact(cto_findings)}\n\n"
        f"[COO REVIEW] verdict={coo_verdict} score={coo_score:.0f} lenses={coo_lens}\n"
        f"Findings:\n{_compact(coo_findings)}\n\n"
        f"[STUDENT OUTPUT (first 1200 chars)]\n{output[:1200]}"
    )
    try:
        raw = _call_model(user_prompt, sp=sys_prompt, timeout=60)
        block = extract_balanced_json(raw, "{", "}")
        parsed = json.loads(block)
        cto = parsed.get("cto") or {}
        coo = parsed.get("coo") or {}
        cto_narrative = {k: (v or "").strip() for k, v in cto.items() if isinstance(v, str) and v.strip()}
        coo_narrative = {k: (v or "").strip() for k, v in coo.items() if isinstance(v, str) and v.strip()}
        return (cto_narrative or None), (coo_narrative or None)
    except Exception as e:
        sys.stderr.write(f"[director] Judge-narrative synthesis skipped: {e}\n")
        return None, None


def _acceptance_checks_from_spec(task: dict, repo: str = REPO_GLOBAL) -> list[dict]:
    """Derive the current acceptance-check surface from the task's DoD spec.

    Each DoD criterion ``id`` names a capability dimension the acceptance surface
    already covers, so the co-evolution loop can tell a *covered* improvement from
    an *uncovered* one. Returns [] when no spec is present (most tasks) — in that
    case any capability gain is treated as uncovered, which is the correct default
    (no checks => every gain is a potential reward-hack surface).
    """
    spec = None
    try:
        spec = _load_spec(task.get("task_id") or task.get("id"))
    except Exception:
        spec = None
    if not spec:
        return []
    checks: list[dict] = []
    for crit in spec.get("criteria", []):
        checks.append({
            "covers": [crit.get("id", "unknown")],
            "status": "active",
            "kind": "dod_criterion",
        })
    return checks


def _load_escalation_thresholds() -> dict:
    config_path = Path(__file__).parent.parent.parent / "config" / "escalation_thresholds.yaml"
    if not config_path.exists():
        return {"easy": 3, "medium": 5, "hard": 7, "diploma": 8}
    with open(config_path) as f:
        cfg = yaml.safe_load(f) or {}
    thresholds = cfg.get("thresholds", {})
    return {
        "easy": thresholds.get("easy", 3),
        "medium": thresholds.get("medium", 5),
        "hard": thresholds.get("hard", 7),
        "diploma": thresholds.get("diploma", 8),
    }


def _get_threshold(domain: str, difficulty: str) -> float:
    thresholds = _load_escalation_thresholds()
    config_path = Path(__file__).parent.parent.parent / "config" / "escalation_thresholds.yaml"
    if config_path.exists():
        with open(config_path) as f:
            cfg = yaml.safe_load(f) or {}
        domain_overrides = cfg.get("domain_overrides", {}).get(domain, {})
        if difficulty in domain_overrides:
            return float(domain_overrides[difficulty])
    return float(thresholds.get(difficulty, 0))


def _check_readiness(agent: str, domain: str, difficulty: str, prompt: str) -> float:
    readiness_prompt = (
        "On a scale of 1-10, how confident are you that you can solve this issue? "
        "Reply with only a number."
    )
    try:
        response = call_model(agent, readiness_prompt, timeout=10)
        match = re.search(r"(\d+(?:\.\d+)?)", response.strip())
        if not match:
            return 0.0
        return float(match.group(1))
    except Exception:
        return 0.0


# Role → primary domain mapping for anchor selection.
# Determines which methodology/principle anchors are loaded for each role.
ROLE_ANCHOR_DOMAINS = {
    "searcher": ["debugging"],
    "executor": ["git-operations"],
    "reviewer": ["code-review"],
    "browser": ["web-automation"],
    "coder": ["code-implementation", "python-testing"],
}

# Lazy-loaded singleton for the AnchorRegistry
_anchor_registry: Optional[AnchorRegistry] = None


def _get_anchor_registry() -> Optional[AnchorRegistry]:
    """Get or create the AnchorRegistry singleton."""
    global _anchor_registry
    if _anchor_registry is None:
        try:
            _anchor_registry = AnchorRegistry()
        except Exception:
            return None
    return _anchor_registry


def _anchor_context(role: str, domains: list[str] = None) -> Optional[str]:
    """Load role-relevant semantic anchors from the registry and format them
    as a compact context block for the system prompt.

    Always includes constraint anchors ([OneCommand], [NoExplanation], etc.).
    Also loads domain-specific methodology/principle anchors for the role.

    Non-blocking: returns None on any error or missing registry.
    """
    registry = _get_anchor_registry()
    if registry is None:
        return None

    lines = []

    # Always load constraint anchors (applicable to all roles)
    constraint_anchors = registry.get_anchors(tier="constraint")
    for a in constraint_anchors:
        lines.append(f"  {a.bracket_notation()} \u2014 {a.activation_pattern}")

    if lines:
        lines.insert(0, "Respect these output constraints:")
        lines.append("")

    # Load domain-specific methodology/principle anchors
    role_domains = domains or ROLE_ANCHOR_DOMAINS.get(role, [])
    domain_lines = []
    for d in role_domains:
        for a in registry.get_anchors(domain=d):
            if a.tier in ("methodology", "principle"):
                domain_lines.append(f"  {a.bracket_notation()} \u2014 {a.activation_pattern}")

    if domain_lines:
        domain_lines.insert(0, "Apply these methods and principles:")
        lines.extend(domain_lines)

    if not lines:
        return None

    return "\n".join(lines)



#: Role -> pipeline phase for the efficiency layer. Only roles whose work is
#: NOT "implement the change" are overridden; everything else (coder, executor,
#: browser, generic/agy/a2a roles) keeps the ``implement`` default. A searcher
#: must not get the write path / apply_patch, and a reviewer must get the
#: review prompt -- both were previously forced to ``implement``.
_ROLE_PHASE = {
    "searcher": "prime",
    "reviewer": "review",
}
_DEFAULT_STUDENT_PHASE = "implement"


def _resolve_student_phase(role: str) -> str:
    return _ROLE_PHASE.get(role, _DEFAULT_STUDENT_PHASE)


def _execute_student_model(role, prompt, system_prompt=None, timeout=None,
                          call_model_fn=None, run_recorder=None, root=None,
                          phase=None, budget=None):
    """Run the student model call through the efficiency layer.

    Activates the crew efficiency modules (phase prompts, tool filtering,
    budget envelope, retry loop, run recording) around the student model call
    so they take effect in production runs, not just in tests. The phase is
    derived from ``role`` (or passed in); it is NOT hardcoded to
    ``implement``. The budget is shared across calls in a run and actually
    enforces (charge raises BudgetExhausted on overrun; it is never swallowed).
    Degrades gracefully when ``call_model_fn`` is a test stub that does not
    accept the extra keyword arguments.
    """
    import inspect
    if call_model_fn is None:
        call_model_fn = call_model

    if phase is None:
        phase = _resolve_student_phase(role)

    # The budget is owned by the run (run_task passes one in) so usage
    # accumulates across calls; when absent we create one so direct callers
    # still get enforcement rather than a silent no-op.
    from src.crew.budget_envelope import BudgetEnvelope
    if budget is None:
        budget = BudgetEnvelope()

    # The retry loop actually retries; run_phase would execute exactly once.
    from src.crew.retry_loop import RetryLoop
    retry = RetryLoop(max_retries=2)

    accepts = set()
    try:
        accepts = set(inspect.signature(call_model_fn).parameters)
    except (TypeError, ValueError):
        accepts = set()
    accepts_phase = "phase" in accepts

    # The real call_model owns phase wiring (it injects the phase prompt,
    # filters the tool subset, and sets read_only=(phase != "implement")). So
    # when the callable accepts ``phase`` we defer to it and do NOT prepend a
    # prompt here -- that would inject it twice and, worse, with the wrong
    # phase. Only fall back to injecting here when the callable cannot take
    # ``phase`` (test stubs), using the resolved phase.
    if not accepts_phase:
        try:
            from src.crew.phase_prompts import get_phase_prompt
            phase_prompt = get_phase_prompt(phase)
            if phase_prompt:
                system_prompt = (phase_prompt + "\n\n" + (system_prompt or "")).strip()
        except Exception:
            pass

    def _phase_fn():
        kwargs = {}
        if "system_prompt" in accepts:
            kwargs["system_prompt"] = system_prompt
        if "timeout" in accepts:
            kwargs["timeout"] = timeout
        if accepts_phase:
            kwargs["phase"] = phase
        if "root" in accepts:
            kwargs["root"] = root
        return call_model_fn(role, prompt, **kwargs)

    if retry is not None:
        result = retry.run_with_retry(phase, _phase_fn)
        if not getattr(result, "success", True):
            raise RuntimeError(getattr(result, "error", "") or f"{phase} phase failed")
        output = getattr(result, "output", None)
    else:
        output = _phase_fn()

    # Charge the successful output after the retry loop. Budget-exhaustion
    # here is fatal and must not be retried (it is not transient); it
    # propagates rather than being swallowed.
    if output is not None:
        budget.charge(phase, max(1, len(str(output)) // 4))

    # 4. Record the phase for observability.
    if run_recorder is not None:
        try:
            run_recorder.record_phase(
                phase, success=True,
                tokens_out=max(1, len(str(output)) // 4) if output is not None else 0,
            )
        except Exception:
            pass

    return output



def run_task(
    prompt: str,
    domain: str = "_default",
    difficulty: str = "easy",
    force_agent: str = None,
    store: ScoreStore = None,
    system_prompt: str = None,
    session_id: Optional[str] = None,
    skip_review: bool = False,
    repo: str = REPO_GLOBAL,
    repo_path: Optional[Path] = None,
    ce_enabled: bool = False,
    complex_task: bool = False,
    dod_gate: bool = False,
    skip_readiness: bool = False,
    isolated_phases: bool = False,
    phase_students: Optional[list] = None,
    phase_drop_rate: float = 0.5,
    phase_seeds: Optional[list] = None,
    provided_student_output: Optional[str] = None,
    preverified_verification: Optional[dict] = None,
    pipeline_metrics: Optional[PipelineMetrics] = None,
    synthesize_narratives: bool = False,
    trusted_contract: Optional[dict] = None,
) -> dict:
    """Route task to the specialized role for this domain. One role = one attempt.
    If the role fails, escalate to A2A fallback.

    Args:
        skip_review: If True, skip the two-judge CTO+COO review and write the
                     bookbag with empty verdicts. Used by Phase 2 async dispatch
                     where teachers review bookbags in their own worktree terminals.
                     The caller is responsible for waiting for teacher verdicts
                     via ``wait_for_verdicts()`` and scoring via ``evaluate_and_update()``.
        ce_enabled: If True, route execution through the Compound Engineering (CE) loop.
                     Produces artifacts in `docs/solutions/<task-id>/` and returns `ce_phases`.
        complex_task: If True (Rank 5), decompose the task into a bite-sized plan
                     (`.hermes/plans/<id>.md`) and execute each sub-task as its own
                     CE/TDD loop. Returns a `plan` field with sub-task results.
        dod_gate: If True (Rank 6), evaluate the spec-gate Definition-of-Done criteria
                  against the execution result. Fails the run if any required criterion
                  is unmet.
        isolated_phases: If True, run the task through isolated reasoning phases
                  (Diversity Collapse fix, arXiv:2604.18005) — each candidate role
                  reasons from a DECOUPLED per-student context instead of the shared
                  enriched context, then the Vendi Score measures effective output
                  diversity. Promotes the medoid (most representative) output. This
                  keeps the reasoning decoupled so students do not collapse to
                  identical outputs. When True, ``phase_students`` lists the roles
                  to run; the returned ``response`` is the medoid and ``vendi_score``
                  / ``collapsed`` are included.
        phase_students: Roles to run in isolated phases (default: the role mapped
                  from ``domain`` plus the other available COMBO_MAP roles).
        phase_drop_rate: Fraction of shared context blocks dropped per phase.
        phase_seeds: Optional per-student seeds for reproducible isolation.
        provided_student_output: When set (U8 crew path), skip the student model
                  call entirely and use this text as the student's ``response``.
                  The review/scoring/bookbag pipeline is unchanged — the crew's
                  report.md content becomes the deliverable the teachers assess.
                  Invalid with ``isolated_phases`` (that path already produces a
                  response and returns early).
        repo_path: Optional explicit checkout for cross-repository dispatch. This
                  is the authoritative local candidate when the caller has already
                  cloned or provisioned it; it avoids resolving only by repo slug.
        preverified_verification: Optional verify-gate result produced against a
                  disposable student worktree before teardown. When supplied, do
                  not re-run the gate against the clean cached base.
    """
    if store is None:
        store = ScoreStore()

    # RunRecorder: emit a JSONL run record for every task.
    from src.crew.run_record import RunRecorder as _RunRecorder
    _run_recorder = _RunRecorder()
    _run_recorder.start_run(bead_id="")

    if provided_student_output is not None and isolated_phases:
        raise ValueError(
            "provided_student_output is invalid with isolated_phases: "
            "that path reasons its own response and returns before the "
            "student model call."
        )

    # ── Isolated reasoning phases (Diversity Collapse fix, arXiv:2604.18005) ──
    # When enabled, run the task through N role "students", each in its own
    # reasoning phase with a DECOUPLED context (not the single shared enriched
    # context that drives every role to the same output). The Vendi Score then
    # measures how diverse the outputs actually are. The medoid (output closest
    # to all others) is promoted as ``response``. Skips the bookbag/two-judge
    # path so it composes with the caller's own review stage.
    if isolated_phases:
        from src.core.isolated_reasoning import run_isolated_phases

        if force_agent:
            base_role = force_agent
        else:
            base_role = get_role_for_domain(domain)
        students = list(phase_students or [base_role])

        # Resolve each role's base context block independently — running
        # enrich_prompt per role so the "shared context" each phase is
        # decoupled FROM is the role-appropriate one, then isolated_reasoning
        # derives per-student subsets from it.
        def _phase_reason_fn(student_id, prompt, seed):
            return call_model(student_id, prompt, system_prompt=system_prompt)

        iso = run_isolated_phases(
            task_prompt=prompt,
            students=students,
            base_blocks={"role": base_role, "domain": domain, "difficulty": difficulty},
            reason_fn=_phase_reason_fn,
            seeds=phase_seeds,
            drop_rate=phase_drop_rate,
        )
        get_decision_log().log(
            DecisionType.CONTEXT_RETRIEVED,
            agent="isolated-phases",
            context={"domain": domain, "students": students},
            choice={
                "isolated_phases": True,
                "vendi_score": round(iso.vendi_score, 4),
                "collapsed": iso.collapsed,
            },
            expected="Decoupled context should raise output diversity",
        )
        try:
            _run_recorder.finalize_run(success=True)
        except Exception:
            pass
        return {
            "status": "success",
            "domain": domain,
            "difficulty": difficulty,
            "agent": "isolated-phases",
            "students": students,
            "isolated_phases": True,
            "vendi_score": iso.vendi_score,
            "collapsed": iso.collapsed,
            "selected_student": iso.selected_student,
            "response": iso.selected_response,
            "phase_responses": [p.response for p in iso.phases],
            "error": None,
            "old_score": store.get_score(base_role, domain),
            "new_score": store.get_score(base_role, domain),
        }

    # Determine the role: force_agent overrides domain mapping
    if force_agent:
        # N4.3 (worst-day-ever): a forced agent must be the capability's own
        # resolved profile — it must NOT escalate to a higher-trust role. The
        # allowlist anchor is the domain's canonical role; any other forced value
        # is treated as an escalation and denied (falls back to the domain role
        # instead of silently running with elevated privilege).
        canonical_role = get_role_for_domain(domain)
        # N4.3 (worst-day-ever): delegate the escalation check to the shared
        # allowlist helper so the rule has one source of truth.
        from src.core.resilience import force_agent_allowed
        if force_agent_allowed(force_agent, canonical_role, lora_twin=f"lora-{domain}"):
            role = force_agent
        else:
            sys.stderr.write(
                f"[director] force_agent '{force_agent}' denied: not the "
                f"capability profile for domain '{domain}' (expected "
                f"'{canonical_role}'); falling back to domain role\n"
            )
            role = canonical_role
    else:
        role = get_role_for_domain(domain)
        # Prefer LoRA-tuned role if a trained adapter exists for this domain
        if has_adapter(domain):
            lora_role = f"lora-{domain}"
            # Seed LoRA agent score from base role so first run doesn't start at 0
            if store.get_score(lora_role, domain) == 0.0:
                store.set_score(lora_role, domain, store.get_score(role, domain))
            role = lora_role

    if role not in COMBO_MAP:
        try:
            _run_recorder.finalize_run(success=False)
        except Exception:
            pass
        return {"status": "error", "domain": domain, "difficulty": difficulty,
                "agent": role, "error": f"Unknown role '{role}' — not in COMBO_MAP"}

    # Build system prompt: role-specific prompt > domain-specific > default
    if not system_prompt:
        if role in ROLE_SYSTEM_PROMPTS:
            system_prompt = ROLE_SYSTEM_PROMPTS[role]
        else:
            system_prompt = SYSTEM_PROMPTS.get(domain, DEFAULT_SYSTEM_PROMPT)

    # The cloud escalation is sent to a remote provider, so it must never carry
    # the *retrieved* context injected below (vault blobs, prior trajectories) —
    # that is school-internal. Snapshot the base role prompt now and use it for
    # any cloud handoff.
    _cloud_system_prompt = system_prompt

    # Inject vault context (includes past bookbag feedback for this role).
    # Resolve repo_path for Serena LSP symbol enrichment when available.
    # Forward session_id so Layer 3 archival context fires (U1): the
    # orchestrator gates _archival_context on session_id (context_orchestrator
    # .py:78), so dropping it here keeps Layer 3 dead in the school-loop path.
    repo_path = _resolve_repo_path(repo, explicit_path=repo_path)
    if pipeline_metrics is not None:
        with pipeline_metrics.stage("context"):
            context_blob = enrich_prompt(
                domain, prompt,
                vault_path=DEFAULT_VAULT,
                session_id=session_id,
                repo_path=repo_path,
                metrics=pipeline_metrics,
            )
    else:
        context_blob = enrich_prompt(
            domain, prompt,
            vault_path=DEFAULT_VAULT,
            session_id=session_id,
            repo_path=repo_path,
        )
    if pipeline_metrics is not None:
        pipeline_metrics.record_context("vault", hit=bool(context_blob))
    if context_blob:
        system_prompt = system_prompt + context_blob
        get_decision_log().log(
            DecisionType.CONTEXT_RETRIEVED,
            agent=role,
            context={"domain": domain, "prompt_length": len(prompt)},
            choice={"context_injected": True, "context_length": len(context_blob)},
            expected="Vault context should improve response quality",
        )

    # Inject semantic anchors from the AnchorRegistry (constraint + domain-specific)
    anchor_str = _anchor_context(role)
    if anchor_str:
        system_prompt = system_prompt + "\n\n---\n### Semantic Anchors\n" + anchor_str + "\n---"
        get_decision_log().log(
            DecisionType.CONTEXT_RETRIEVED,
            agent=role,
            context={"domain": domain},
            choice={"anchors_injected": True},
            expected="Semantic anchors should improve constraint adherence",
        )

    # Auto-sleep check
    if session_id is not None and _should_auto_sleep(session_id):
        sys.stderr.write(f"[director] Auto-sleep: session {session_id} timed out ({SLEEP_TIMEOUT_MINUTES}min)\n")
        sleep(
            session_id=session_id,
            agent=role,
            store=store,
        )

    # Gate check: use route_task to find if ANY agent qualifies — scores
    # live under model names (e.g. foundry-coder-1.5b), not role names
    # (e.g. coder).  route_task searches all agents, so a Foundry-era
    # score in code-implementation still gates correctly.
    if difficulty not in GATES:
        raise ValueError(f"Invalid difficulty '{difficulty}'")

    if force_agent:
        role_score = store.get_score(role, domain)
    else:
        route = route_task(store, domain, difficulty)
        if route.blocked:
            try:
                _run_recorder.finalize_run(success=False)
            except Exception:
                pass
            return {"status": "blocked", "domain": domain, "difficulty": difficulty,
                    "agent": role, "role_score": route.score or 0.0,
                    "gate_threshold": GATES.get(difficulty, 0),
                    # Vocabulary: say WHY the task was blocked. Without this the
                    # bridge cannot tell "no qualified agent" (not transient —
                    # retrying cannot create an agent) from a readiness/A2A
                    # failure, and treats both as retryable infra.
                    "blocked_reason": "no_eligible_agent"}
        role_score = route.score or 0.0

    # Readiness check. On low confidence, escalate to the A2A fallback
    # (openhands) instead of blocking — this is the U8 "I Don't Know"
    # escalation path. Previously this branch returned 'blocked'; it now
    # escalates so a low-confidence primary still gets a second attempt.
    #
    # When route_task already found a qualified agent (score >= gate), skip
    # the readiness check — it's redundant (the agent's stats already prove
    # capability) and was causing false escalations from auto/best-free
    # timeouts. The check still runs for force_agent with underqualified
    # agents (score < gate).
    escalated = False
    escalation_backend = None
    role_qualifies = role_score >= GATES.get(difficulty, 0)
    if not role_qualifies and not skip_readiness:
        confidence = _check_readiness(role, domain, difficulty, prompt)
        if confidence < _get_threshold(domain, difficulty):
            sys.stderr.write(f"[director] {role} not ready for {domain}/{difficulty} (confidence={confidence:.1f}) — escalating\n")
            escalation_source_role = role
            esc = _try_a2a_fallback(
                escalation_source_role, prompt, system_prompt, repo=repo,
                cloud_system_prompt=_cloud_system_prompt,
            )
            if esc is not None:
                role, response, error, escalated = esc
                escalation_backend = role
            else:
                _escalation_log.log(
                    agent=escalation_source_role, domain=domain, difficulty=difficulty,
                    confidence=confidence, threshold=_get_threshold(domain, difficulty),
                    escalated_to="unavailable",
                )
                try:
                    _run_recorder.finalize_run(success=False)
                except Exception:
                    pass
                return {"status": "blocked", "domain": domain, "difficulty": difficulty,
                        "agent": role, "reason": f"readiness check failed (confidence={confidence:.1f}) and A2A fallback unavailable"}
            if error is not None:
                # The escalation backend accepted work but could not deliver a
                # result (e.g. the cloud run was accepted and then lost). Do not
                # fall through to the student executor — that would re-run the
                # task and could start a second escalation.
                _escalation_log.log(
                    agent=escalation_source_role, domain=domain, difficulty=difficulty,
                    confidence=confidence, threshold=_get_threshold(domain, difficulty),
                    escalated_to=escalation_backend,
                )
                try:
                    _run_recorder.finalize_run(success=False)
                except Exception:
                    pass
                # Name the true state: the backend ACCEPTED the work and the
                # run exists. Borrowing "error" here is what lets a retry
                # duplicate an accepted run -- "error" means retry.
                return {"status": "blocked", "domain": domain, "difficulty": difficulty,
                        "agent": role,
                        "blocked_reason": "escalation_accepted_unreconciled",
                        "reason": error, "error": error,
                        "escalation": True, "escalation_backend": escalation_backend}
            _escalation_log.log(
                agent=escalation_source_role, domain=domain, difficulty=difficulty,
                confidence=confidence, threshold=_get_threshold(domain, difficulty),
                escalated_to=escalation_backend,
            )

    # Resolve the capability contract after any readiness/A2A role change. This
    # is metadata only; the legacy routing decision remains authoritative.
    capability = _resolve_capability_metadata(role, domain, difficulty, role_score)

    # Execute the task
    old_score = store.get_score(role, domain)
    error = None
    if not escalated:
        # The executor owns the response; a readiness escalation above already
        # set it and must not be wiped here.
        response = ""
    ce_phases = []

    if escalated:
        # A successful escalation already produced the deliverable on the
        # backend role (e.g. "openhands-cloud"). That role has no combo and
        # the work already happened there; re-running the student executor
        # would fail and could start a SECOND escalation.
        plan_result = None
    else:
        get_log().start_task(
            agent=role, domain=domain, difficulty=difficulty,
            role=_agent_role(role, role_score),
            prompt_preview=prompt[:80],
        )

        # Rank 4b: retrieve prior similar trajectories from filesystem to inform
        # routing. Prefer scored trajectories, then fall back by recency.
        # (The save side is wired in evaluate_and_update — writes to Engram intact.)
        prior = _list_trajectories(domain=domain, limit=6)
        if prior:
            # Sort: scored (desc) first, then unscored, then by recency
            scored = [t for t in prior if t.get('task_score') is not None and t['task_score'] > 0]
            unscored = [t for t in prior if t.get('task_score') is None or t['task_score'] == 0]
            scored.sort(key=lambda t: t['task_score'], reverse=True)
            selected = (scored + unscored)[:3]
            prior_blob = "\n\n---\n### Prior Approaches\n" + "\n".join(
                f"- [{t.get('timestamp','?')[:10]}] **{t.get('agent','?') or '?'}** "
                f"(score={t.get('task_score') or 0:.1f}): {(t.get('response') or '')[:240]}"
                for t in selected
                if t.get('response') is not None
            ) + "\n---"
            system_prompt = system_prompt + prior_blob

        # Rank 5: complex-task decomposition into a bite-sized plan, executed as
        # per-sub-task CE/TDD loops (each sub-task is its own run_leaf call).
        plan_result = None
        if complex_task:
            from scripts.student_plan import generate_plan, execute_plan
            plan = generate_plan(task_prompt=prompt)
            plan_result = execute_plan(
                plan,
                role=role, domain=domain, difficulty=difficulty,
                store=store, repo=repo,
            )
            # The "response" becomes a summary of the plan execution.
            response = (
                f"Plan {plan['task_id']} executed: "
                f"{len(plan_result['sub_task_results'])} sub-task(s), "
                f"all_passed={plan_result['all_passed']}"
            )
            ce_phases = [f"plan:{plan['task_id']}"]

        # CE-enabled execution
        elif ce_enabled:
            from scripts.ce_runner import run_ce_loop
            ce_result = run_ce_loop(
                task_prompt=prompt,
                domain=domain,
                role=role,
                difficulty=difficulty,
                repo=repo,
            )
            if ce_result["status"] != "success":
                error = ce_result.get("error", "CE loop failed")
            else:
                response = f"CE execution completed. Artifacts written to docs/solutions/{ce_result['task_id']}/"
                ce_phases = ce_result["ce_phases"]
        else:
            # Original execution path. U8: when the crew path already produced a
            # student deliverable (crew report.md), substitute it for the student
            # model call — the deliverable was created by a real code-producing
            # crew, so no model call happens here. Review/scoring treat it exactly
            # like any other response.
            try:
                if provided_student_output is not None:
                    response = provided_student_output
                else:
                    # One budget per run, shared by every student-model call in
                    # this run so usage accumulates and is actually enforced.
                    from src.crew.budget_envelope import BudgetEnvelope
                    budget = BudgetEnvelope()
                    if pipeline_metrics is not None:
                        with pipeline_metrics.stage("student_model"):
                            response = _execute_student_model(
                                role, prompt, system_prompt=system_prompt,
                                call_model_fn=call_model, run_recorder=_run_recorder,
                                root=repo_path, budget=budget,
                            )
                        pipeline_metrics.record_model(
                            role,
                            prompt_chars=len(prompt or "") + len(system_prompt or ""),
                            output_chars=len(response or ""),
                        )
                    else:
                        response = _execute_student_model(
                            role, prompt, system_prompt=system_prompt,
                            call_model_fn=call_model, run_recorder=_run_recorder,
                            root=repo_path, budget=budget,
                        )
                # Fix code block language tags based on file path comments.
                # The student model often puts Rust/Go/TS code in a ```python block.
                if response:
                    response = _fix_code_block_languages(response)
            except Exception as e:
                error = str(e)

    traj_path = capture_trajectory(
        domain=domain, difficulty=difficulty, agent=role,
        prompt=prompt, system_prompt=system_prompt,
        response=response, task_score=0.0 if error else None,
        old_score=old_score, new_score=store.get_score(role, domain) if error else None,
        error=error,
    )

    if error:
        # Try A2A fallback (reuses the same escalation helper)
        esc = _try_a2a_fallback(
            role, prompt, system_prompt, repo=repo,
            cloud_system_prompt=_cloud_system_prompt,
        )
        if esc is not None:
            role, response, error, escalated = esc
            escalation_backend = role
            if error is not None:
                # The backend ACCEPTED the work but its result could not be
                # read back. Name it instead of filing it under "error": a
                # plain error is retried, and a retry re-dispatches an
                # accepted run -- duplicate work.
                try:
                    _run_recorder.finalize_run(success=False, escalated=True)
                except Exception:
                    pass
                return {"status": "blocked", "domain": domain,
                        "difficulty": difficulty, "agent": role,
                        "blocked_reason": "escalation_accepted_unreconciled",
                        "reason": error, "error": error,
                        "escalation": True,
                        "escalation_backend": escalation_backend,
                        "trajectory": traj_path, "capability": capability}
            if error is None:
                # The escalation delivered a result. The trajectory captured
                # above records the failed primary; re-capture it with the
                # backend/response that actually produced the deliverable so
                # trajectory consumers attribute teacher evidence correctly.
                traj_path = capture_trajectory(
                    domain=domain, difficulty=difficulty, agent=role,
                    prompt=prompt, system_prompt=system_prompt,
                    response=response, task_score=None,
                    old_score=old_score, new_score=store.get_score(role, domain),
                    error=None,
                )

        if error:
            # Both primary role and the escalation backends failed — NOW
            # penalize the role. Never penalize an escalation backend that has
            # no routable combo (e.g. "openhands-cloud"): recording a score for
            # it would let route_task later route a task to an unexecutable
            # agent.
            if _is_routable_role(role):
                store.update_score(role, domain, 0.0)
            get_log().task_error(agent=role, domain=domain, error=error)
            # ACRouter feedback: a hard routing failure is a strong negative
            # outcome for the combo that was selected.
            _record_acrouter_outcome(role, success=False, quality=0.0)
            try:
                _run_recorder.finalize_run(success=False, escalated=True)
            except Exception:
                pass
            return {"status": "error", "domain": domain, "difficulty": difficulty,
                    "agent": role, "error": error, "old_score": old_score,
                    "new_score": store.get_score(role, domain), "trajectory": traj_path,
                    "capability": capability}

    get_log().finish_task(
        agent=role, domain=domain,
        score=store.get_score(role, domain), success=True,
    )

    # ── Bookbag + Two-Judge Review ──
    # Student output goes into a bookbag. CTO+COO review the bookbag.
    # Both must PASS for the work to be accepted.
    import uuid
    bead = f"{role}-{domain}-{uuid.uuid4().hex[:8]}"

    # RunRecorder: associate the run record with this bead.
    if _run_recorder.current is not None:
        _run_recorder.current.bead_id = bead

    write_bookbag(
        bead,
        student=role,
        domain=domain,
        difficulty=difficulty,
        task=prompt[:200],
        output=response,
        repo=repo,
    )

    if skip_review:
        # Phase 2 async dispatch: only LLM call + bookbag, no review.
        # Teachers (in persistent worktrees) will review the bookbag
        # asynchronously. The caller must poll for verdicts and score.
        result = {
            "status": "success",
            "domain": domain,
            "difficulty": difficulty,
            "agent": role,
            "escalation": escalated,
            "escalation_backend": escalation_backend,
            "prompt": prompt,
            "response": response,
            "error": None,
            "old_score": old_score,
            "new_score": store.get_score(role, domain),
            "task_score": 0.0,  # Will be set after teacher review
            "trajectory": traj_path,
            "capability": capability,
            "bookbag": str(bead_path(bead, repo)),
            "bead": bead,
            "review": {
                "cto_verdict": "",
                "coo_verdict": "",
                "cto_score": 0,
                "coo_score": 0,
                "findings": [],
                "accepted": False,
            },
            "async": True,
        }
        # Rank 2: include ce_phases ONLY when the CE loop ran (see note above).
        if ce_enabled:
            result["ce_phases"] = ce_phases
        try:
            if _run_recorder.current is not None:
                _run_recorder.current.bead_id = bead
            _run_recorder.finalize_run(success=True)
        except Exception:
            pass
        sys.stderr.write(
            f"[director] Async dispatch: bead={bead} role={role} "
            f"\u2192 awaiting teacher review\n"
        )
        return result

    try:
        review = _run_two_judge_review(
            bead=bead,
            output=response,
            task={"title": prompt[:100], "body": prompt, "domain": domain, "difficulty": difficulty},
            codebase_context=context_blob or "",
            role="reviewer",
            repo=repo,
            repo_path=repo_path,
            preverified_verification=preverified_verification,
            pipeline_metrics=pipeline_metrics,
            synthesize_narratives=synthesize_narratives,
            trusted_contract=trusted_contract,
        )
    except OrcaUnavailableError as e:
        # Hard fail: Orca sandbox is required for executable domains.
        # Return a clean error instead of crashing the conductor.
        sys.stderr.write(f"[director] Orca unavailable: {e}\n")
        store.update_score(role, domain, 0.0)
        return {
            "status": "error", "domain": domain, "difficulty": difficulty,
            "agent": role, "error": f"Orca sandbox unavailable: {e}",
            "old_score": old_score, "new_score": store.get_score(role, domain),
            "trajectory": traj_path,
            "capability": capability,
        }
    try:
        _run_recorder.finalize_run(success=False)
    except Exception:
        pass

    # Score reflects review: accepted → high score, rejected → penalty.
    # Note: callers (autonomous_loop, issue_bridge) call evaluate_and_update()
    # after run_task() — do NOT call store.update_score() here to avoid double-EMA.
    if review["accepted"]:
        task_score = max(60, review["combined_score"])
    else:
        task_score = min(40, review["combined_score"])

    result = {
        "status": "success",
        "domain": domain,
        "difficulty": difficulty,
        "agent": role,
        "escalation": escalated,
        "escalation_backend": escalation_backend,
        "prompt": prompt,
        "response": response,
        "error": None,
        "old_score": old_score,
        "new_score": store.get_score(role, domain),
        "task_score": task_score,
        "trajectory": traj_path,
        "capability": capability,
        "bookbag": str(bead_path(bead)),
        "bead": bead,
        "review": review,
    }
    # Rank 2: include ce_phases ONLY when the CE loop ran. When ce_enabled is
    # False the key is intentionally absent (backward compat — callers and the
    # test_ce_disabled_behavior test assert `"ce_phases" not in result`).
    if ce_enabled:
        result["ce_phases"] = ce_phases
    # Rank 5: include plan ONLY when a complex-task plan was executed.
    if plan_result is not None:
        result["plan"] = {
            "task_id": plan_result["task_id"],
            "sub_task_count": len(plan_result["sub_task_results"]),
            "all_passed": plan_result["all_passed"],
        }

    # Rank 6: spec-gate (DOD checker). When a spec file exists for this
    # task/bead, evaluate every DOD criterion against the execution result.
    # The result carries a falsy "accepted" if any criterion fails, so the
    # existing review/scoring pipeline treats a spec-gate failure like a
    # normal CTO+COO rejection without extra plumbing.
    if dod_gate:
        spec = _load_spec(bead, repo)
        if spec is not None:
            gate_result = check_dod(bead, result, repo=repo)
            result["dod_gate"] = gate_result
            if not gate_result["passed"]:
                result["accepted"] = False

    # Teacher evidence is durable on the trajectory and is the sole source for
    # the normalized router signal. This runs after optional DoD evaluation so
    # the returned result and the learning record describe the same decision.
    _attach_teacher_evidence(result)
    try:
        _run_recorder.finalize_run(
            success=bool(result.get("accepted", True)),
            escalated=bool(result.get("escalation", False)),
        )
    except Exception:
        pass
    return result


def evaluate_and_update(
    result: dict,
    task_score: float,
    evaluation: str = None,
    store: ScoreStore = None,
) -> dict:
    """Compatibility façade for the extracted score finalizer."""
    return finalize_score(
        result,
        task_score,
        evaluation=evaluation,
        store=store,
        attach_teacher_evidence=_attach_teacher_evidence,
    )


def get_training_data(domain: str, min_score: float = 50.0) -> list:
    return trajectories_for_training(domain, min_score)


def available_combos() -> dict:
    return dict(COMBO_MAP)


def run_staff(
    plugin_name: str = None,
    vault_path: str = None,
    building: str = "default",
    config: dict = None,
    config_path: str = None,
) -> list:
    """Run one or all Staff plugins and return results."""
    from src.core.context_orchestrator import DEFAULT_VAULT
    from staff.loader import StaffLoader
    from staff.sandbox import StaffSandbox
    from staff.plugin import StaffContext, StaffResult

    store = ScoreStore()
    vault = vault_path or str(DEFAULT_VAULT)
    cfg = config or {}

    if config_path:
        import yaml
        try:
            cfg = yaml.safe_load(Path(config_path).read_text()) or {}
        except (FileNotFoundError, Exception):
            pass

    loader = StaffLoader()
    plugins = loader.discover(cfg)

    if not plugins:
        return [{"status": "error", "summary": "no plugins found"}]

    results = []
    to_run = {plugin_name: plugins[plugin_name]} if plugin_name and plugin_name in plugins else plugins

    for name, plugin in to_run.items():
        plugin_cfg = cfg.get(name, {})
        sandbox = StaffSandbox(trust=plugin.trust, vault_path=vault)
        ctx = StaffContext(
            vault_path=vault,
            score_store=store,
            engram_available=engram_available(),
            cocoindex_available=cocoindex_available(),
            building=building,
            config=plugin_cfg,
        )
        try:
            get_log()._add({
                "type": "task_start",
                "agent": f"staff:{name}",
                "description": f"Staff plugin '{name}' started",
                "status": "in_progress",
            })
            result = plugin.run(sandbox, ctx)
            get_log().staff_run(plugin=name, summary=result.summary, metrics=result.metrics)
        except Exception as e:
            result = StaffResult(
                plugin_name=name, status="error", summary=str(e),
                score_recommendations=[], vault_writes=[], metrics={},
            )
            get_log().task_error(agent=f"staff:{name}", domain="staff", error=str(e))

        for rec in result.score_recommendations:
            try:
                store.apply_recommendation(rec)
            except ValueError as e:
                sys.stderr.write(f"[staff] {name} recommendation rejected: {e}\n")

        results.append({
            "plugin": result.plugin_name,
            "status": result.status,
            "summary": result.summary,
            "metrics": result.metrics,
            "score_changes": len(result.score_recommendations),
        })

    return results


def sleep(
    session_id: str,
    agent: str,
    store: ScoreStore = None,
    building: str = "default",
    task_queue: list = None,
    layer_0: dict = None,
    episodic_history: list = None,
    duration_minutes: float = 0.0,
) -> dict:
    """Execute sleep sequence for a session. Returns sleep result with state + consolidation."""
    if store is None:
        store = ScoreStore()
    get_log().agent_sleep(agent=agent, session_id=session_id)
    return execute_sleep(
        session_id=session_id,
        agent=agent,
        store=store,
        building=building,
        task_queue=task_queue,
        layer_0=layer_0,
        episodic_history=episodic_history,
        duration_minutes=duration_minutes,
    )


def wake(session_id: str) -> dict:
    """Execute wake sequence for a session. Returns wake result with restored state."""
    result = execute_wake(session_id=session_id)
    if result.get("state"):
        get_log().agent_wake(agent=result["state"].agent, session_id=session_id)
    return result


def staff_list(vault_path: str = None, config_path: str = None) -> list:
    from src.core.context_orchestrator import DEFAULT_VAULT
    from staff.loader import StaffLoader
    vault = vault_path or str(DEFAULT_VAULT)  # noqa: F841 - reserved for later plugin filtering
    cfg = {}
    if config_path:
        import yaml
        try:
            cfg = yaml.safe_load(Path(config_path).read_text()) or {}
        except Exception:
            pass
    loader = StaffLoader()
    plugins = loader.discover(cfg)
    return [
        {"name": p.name, "trust": p.trust.value, "health": p.health_check()}
        for p in plugins.values()
    ]


def _resolve_repo_path(
    repo: str,
    *,
    explicit_path: Optional[Path] = None,
) -> Optional[Path]:
    """Resolve the checkout for a task without silently crossing repositories.

    An explicit caller-provided checkout wins over slug lookup. This is needed
    for bridge replays where the authoritative candidate is local-only and is
    intentionally not present in the normal remote cache. Invalid explicit
    paths fail closed instead of falling back to an unrelated repository.
    """
    if explicit_path is not None:
        candidate = Path(explicit_path).expanduser().resolve()
        if candidate.exists() and (candidate / ".git").exists():
            return candidate
        return None

    if not repo or repo == REPO_GLOBAL:
        return None

    # Check the repo_reader cache.
    cached = _REPO_CACHE_DIR / repo.replace("/", "__")
    if cached.exists() and (cached / ".git").exists():
        return cached

    # Fallback: if the slug matches the current checkout, use its root.
    try:
        from src.tools.repo_default import default_repo
        if repo == default_repo():
            # src/core/director.py -> checkout root is three levels up.
            return Path(__file__).resolve().parent.parent.parent
    except Exception:
        pass

    return None


def _is_routable_role(role) -> bool:
    """True for roles ``call_model`` can actually execute.

    LoRA-* roles resolve their base combo at call time, so they are routable
    even though they are not literal ``COMBO_MAP`` keys. Escalation backends
    that are neither (e.g. ``"openhands-cloud"``) must never be scored: a score
    recorded under such a name would let ``route_task`` route a future task to
    an agent that cannot execute it.
    """
    return role in COMBO_MAP or (isinstance(role, str) and role.startswith("lora-"))


# Total diff text fetched for one cloud escalation (finding: cloud proposals
# bypass review). Bounded so a large proposal cannot blow the caller's budget.
_CLOUD_DIFF_BUDGET = 12000


def _try_openhands_cloud(prompt, system_prompt=None, repo=None):
    """Run the escalation on OpenHands Cloud, if a key is configured.

    Off the critical path by design: this is only reached *after* the primary
    role failed (or was not ready). With no ``OPENHANDS_API_KEY`` it returns
    ``None`` immediately, so the local crew and the A2A path are unaffected.

    Returns ``(role, response, error, escalated)`` like ``_try_a2a_fallback``:
    * ``None`` — the cloud backend is unavailable (no key, blocked, or a
      non-accepting error). Safe for the caller to fall through to local A2A.
    * a tuple with ``error is None`` — the escalation delivered a result. The
      response carries the inspectable proposal (changed files, bounded diffs,
      PR links) so the review spine judges the work, not a status line.
    * a tuple with ``error`` set — the cloud *accepted* the work but its result
      could not be read back. The caller must NOT start another backend for the
      same task (that would duplicate the accepted work).
    """
    if not openhands_cloud_available():
        return None
    task = prompt if not system_prompt else f"{system_prompt}\n\n{prompt}"
    try:
        client = OpenHandsCloudClient(os.environ.get("OPENHANDS_API_KEY", ""))
        repository = repo if repo and repo != REPO_GLOBAL else _openhands_cloud_repo()
        result = client.run(OpenHandsCloudRequest(task=task, repository=repository))
        # Surface the proposal itself: each changed path's diff (bounded) plus
        # the pull-request links, so bookbag/judges/verification assess the
        # actual work instead of a status summary or the local checkout.
        diffs = {}
        budget = _CLOUD_DIFF_BUDGET
        for change in result.changes:
            path = change.get("path", "")
            if not path or budget <= 0:
                continue
            try:
                diff = client.get_diff(str(result.conversation_id), path)
            except OpenHandsCloudError:
                continue
            if diff:
                diffs[path] = diff
                budget -= len(diff)
        response = result.proposal_text(diffs)
        return ("openhands-cloud", response, None, True)
    except OpenHandsCloudRunAccepted as e:
        sys.stderr.write(f"[director] OpenHands Cloud accepted the run but the result was lost: {e}\n")
        return ("openhands-cloud", "", str(e), True)
    except OpenHandsCloudBlocked as e:
        sys.stderr.write(f"[director] OpenHands Cloud blocked: {e}\n")
        return None
    except OpenHandsCloudError as e:
        sys.stderr.write(f"[director] OpenHands Cloud escalation failed: {e}\n")
        return None
    except Exception as e:  # never let the escalation path crash a run
        sys.stderr.write(f"[director] OpenHands Cloud escalation error: {e}\n")
        return None


def _try_a2a_fallback(primary_role, prompt, system_prompt=None, repo=None,
                      cloud_system_prompt=None):
    """Attempt the escalation fallback for a low-confidence/primary failure.

    Order: OpenHands Cloud (when keyed) first, then the local A2A path.
    Returns ``(role, response, error, escalated)`` on success, or ``None`` if
    neither is available. ``escalated`` is True so callers can flag it.

    ``cloud_system_prompt`` is the system text the cloud step may carry; it is
    deliberately distinct from ``system_prompt`` (the local, context-enriched
    prompt) so private retrieved context never leaves the machine. ``repo`` is
    forwarded so cloud work targets the caller's repository, not the default.
    """
    cloud = _try_openhands_cloud(prompt, cloud_system_prompt, repo=repo)
    if cloud is not None:
        return cloud
    if "openhands" not in COMBO_MAP:
        return None
    try:
        response = call_model("openhands", prompt, system_prompt=system_prompt)
        return ("openhands", response, None, True)
    except Exception as e:
        sys.stderr.write(f"[director] A2A fallback failed: {e}\n")
        return None
