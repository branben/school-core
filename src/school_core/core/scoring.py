import json
import fcntl
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Any, Optional

from school_core.sensors.execution_scorer import ExecutionScorer
from school_core.sensors.heuristic_scorer import HeuristicScorer

SEED_AGENTS = {
    # Cloud models (via OmniRoute)
    "gemini-3-flash-preview": {"_default": 30},
    "mistral/codestral-latest": {"_default": 30},
    "gemma-4-31b-it:free": {"_default": 30},
    "owl-alpha": {"_default": 25, "agentic-coding": 30},
    "agy/gemini-3.5-flash-high": {"_default": 30},
    "kimi-k2.6:free": {"_default": 20},
    "always-on-max": {"_default": 35},
    "always-on-free": {"_default": 20},
    "north-coding": {"_default": 30, "python-coding": 35},
    # Local models (via Foundry Local — GPU-accelerated)
    "foundry-coder-0.5b": {"_default": 15},
    "foundry-coder-1.5b": {"_default": 20},
    "foundry-coder-7b": {"_default": 25},
    "foundry-smollm3-3b": {"_default": 10},
    "foundry-phi4": {"_default": 10},
}

# Repo namespace for the score store. When the school runs against a single
# repo (no per-repo teacher pairs), scores stay in the legacy global file.
# When multi-repo dispatch is enabled, each repo gets its OWN scores file so a
# role's learned capacity on one repo does not leak/pollute another repo.
REPO_GLOBAL = "__global__"


def _scores_file_for(repo: str) -> Path:
    """Resolve the per-repo scores.json path.

    Global (default) → ``data/scores.json`` (legacy filename, preserved).
    Per-repo         → ``data/scores-<safe_repo>.json`` (filesystem-safe).
    """
    base = Path(__file__).parent.parent.parent.parent / "data"
    if repo == REPO_GLOBAL:
        return base / "scores.json"
    safe = repo.replace("/", "__")
    return base / f"scores-{safe}.json"


GATES = {"easy": 0, "medium": 25, "hard": 50, "diploma": 75}

MAX_DELTA = 15.0
HUMAN_CONFIRM_THRESHOLD = 10.0


@dataclass
class GroundedScore:
    """Combined grounded score from three tiers."""
    execution_score: Optional[float]
    heuristic_score: float
    llm_score: Optional[float]
    combined: float
    details: Dict[str, Any] = field(default_factory=dict)


class GroundedScoreCalculator:
    """Combines Tier 1 (execution) + Tier 2 (heuristic) + Tier 3 (LLM) scoring.

    Combined formula: (exec or 0.5) * 0.5 + heuristic * 0.3 + (llm or 0.5) * 0.2
    Missing tiers default to 0.5 (neutral) so they don't skew results.
    """

    def __init__(self):
        self._execution_scorer = ExecutionScorer()
        self._heuristic_scorer = HeuristicScorer()

    def calculate(
        self,
        output: str,
        codebase_context: str = "",
        llm_score: Optional[float] = None,
    ) -> GroundedScore:
        """Calculate the combined grounded score."""
        exec_score = self._execution_scorer.score(output, codebase_context)
        heur_score = self._heuristic_scorer.score(output, codebase_context)

        exec_normalized = (exec_score / 100.0) if exec_score is not None else 0.5
        llm_normalized = (llm_score / 100.0) if llm_score is not None else 0.5

        combined = (
            exec_normalized * 0.5
            + (heur_score / 100.0) * 0.3
            + llm_normalized * 0.2
        ) * 100.0

        return GroundedScore(
            execution_score=exec_score,
            heuristic_score=heur_score,
            llm_score=llm_score,
            combined=round(combined, 2),
            details={
                "exec_weight": 0.5,
                "heuristic_weight": 0.3,
                "llm_weight": 0.2,
                "exec_used": exec_score is not None,
                "llm_used": llm_score is not None,
            },
        )


@dataclass
class ScoreRecommendation:
    agent: str
    domain: str
    suggested_delta: float
    reason: str
    source_plugin: str

class ScoreStore:
    def __init__(self, file_path: str = None, repo: str = "__global__"):
        if file_path is not None:
            self.file_path = Path(file_path)
        else:
            self.file_path = _scores_file_for(repo)
        self.repo = repo
        self.scores: Dict[str, Dict[str, float]] = {}
        self._audit_log: list = []
        self._difficulty_weights: Dict[str, Dict[str, float]] = {}
        self.load()

    @contextmanager
    def _scores_lock(self):
        """Serialize score read/modify/write like the crew registry lock.

        F6-concurrency / worst-day-ever N5.2: ScoreStore.save() previously did
        open("w") + json.dump with NO lock, so two concurrent graders (the
        concurrency-2+ goal) could torn-write scores.json; on reload the
        JSONDecodeError re-seeded from SEED_AGENTS and WIPED the leaderboard.
        This mirrors crew_dispatch._registry_lock (fcntl.flock).
        """
        lock_path = self.file_path.with_suffix(self.file_path.suffix + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def load(self) -> None:
        if not self.file_path.exists():
            # seed and save
            self.scores = {agent: {domain: float(val) for domain, val in domains.items()} for agent, domains in SEED_AGENTS.items()}
            self.save()
        else:
            with self._scores_lock():
                with self.file_path.open("r", encoding="utf-8") as f:
                    data = json.load(f)
            self.scores = {}
            self._difficulty_weights = {}
            for agent, domains in data.items():
                self.scores[agent] = {}
                self._difficulty_weights[agent] = {}
                for key, val in domains.items():
                    if key.startswith("_difficulty_"):
                        domain_key = key[len("_difficulty_"):]
                        self._difficulty_weights[agent][domain_key] = float(val)
                    else:
                        self.scores[agent][key] = float(val)

    def save(self) -> None:
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        merged = {}
        for agent, domains in self.scores.items():
            merged[agent] = dict(domains)
            if agent in self._difficulty_weights:
                for domain, weight in self._difficulty_weights[agent].items():
                    merged[agent][f"_difficulty_{domain}"] = weight
        # Atomic write under the store lock: a temp file + os.replace, so a
        # crashed writer can never leave a half-written scores.json behind.
        import tempfile
        import os
        with self._scores_lock():
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.file_path.parent,
                prefix=f".{self.file_path.name}.", suffix=".tmp", delete=False,
            ) as temp:
                json.dump(merged, temp, indent=4, sort_keys=True)
                temp_path = Path(temp.name)
            os.replace(temp_path, self.file_path)

    def _save_unlocked(self) -> None:
        """Persist without re-acquiring the store lock (caller holds it)."""
        import tempfile
        import os
        merged = {}
        for agent, domains in self.scores.items():
            merged[agent] = dict(domains)
            if agent in self._difficulty_weights:
                for domain, weight in self._difficulty_weights[agent].items():
                    merged[agent][f"_difficulty_{domain}"] = weight
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.file_path.parent,
            prefix=f".{self.file_path.name}.", suffix=".tmp", delete=False,
        ) as temp:
            json.dump(merged, temp, indent=4, sort_keys=True)
            temp_path = Path(temp.name)
        os.replace(temp_path, self.file_path)

    def get_score(self, agent_name: str, domain: str) -> float:
        return self.scores.get(agent_name, {}).get(domain, self.scores.get(agent_name, {}).get("_default", 0.0))

    def set_score(self, agent_name: str, domain: str, value: float) -> None:
        if agent_name not in self.scores:
            self.scores[agent_name] = {}
        self.scores[agent_name][domain] = max(0.0, min(100.0, float(value)))
        self.save()

    # EMA score update — new score = 70% old + 30% task
    def update_score(self, agent_name: str, domain: str, task_score: float, difficulty_weight: float = 1.0) -> float:
        # F6-concurrency / worst-day-ever N5.2: the read-modify-write-save must
        # be ONE critical section. The lock guards the file write, but without
        # holding it across the get_score→compute→save the in-memory dict is
        # shared and a concurrent caller would clobber our update (lost update).
        # We hold _scores_lock for the whole RMW and persist via _save_unlocked
        # (no re-entrant fcntl.flock on a fresh fd, which would deadlock).
        with self._scores_lock():
            old = self.get_score(agent_name, domain)
            new = old * 0.7 + task_score * 0.3
            new = max(0.0, min(100.0, new))
            if agent_name not in self.scores:
                self.scores[agent_name] = {}
            self.scores[agent_name][domain] = new
            if agent_name not in self._difficulty_weights:
                self._difficulty_weights[agent_name] = {}
            self._difficulty_weights[agent_name][domain] = max(0.0, min(2.0, float(difficulty_weight)))
            self._save_unlocked()
        return new

    def set_difficulty_weight(self, agent_name: str, domain: str, weight: float) -> None:
        if agent_name not in self._difficulty_weights:
            self._difficulty_weights[agent_name] = {}
        self._difficulty_weights[agent_name][domain] = max(0.0, min(2.0, float(weight)))
        self.save()

    def get_difficulty_weight(self, agent_name: str, domain: str) -> float:
        return self._difficulty_weights.get(agent_name, {}).get(domain, 1.0)

    def add_agent(self, agent_name: str, initial_scores: Dict[str, float] = None) -> None:
        if agent_name in self.scores:
            return
        self.scores[agent_name] = {}
        if initial_scores:
            for d, v in initial_scores.items():
                self.scores[agent_name][d] = max(0.0, min(100.0, float(v)))
        self.save()

    def list_agents(self) -> List[str]:
        return list(self.scores.keys())

    def get_all_scores(self) -> Dict[str, Dict[str, float]]:
        return self.scores

    def leaderboard(self, domain: str = "_default") -> List[tuple]:
        lst = [(agent, self.get_score(agent, domain)) for agent in self.list_agents()]
        lst.sort(key=lambda x: x[1], reverse=True)
        return lst

    def gate_for_score(self, score: float) -> str:
        # return highest gate name the score qualifies for
        qualified = [name for name, thr in GATES.items() if score >= thr]
        return max(qualified, key=lambda n: GATES[n]) if qualified else "easy"

    def qualifying_agents(self, domain: str, gate_name: str) -> List[str]:
        thr = GATES.get(gate_name, 0)
        return [agent for agent in self.list_agents() if self.get_score(agent, domain) >= thr]

    def domains(self) -> List[str]:
        doms = set()
        for scores in self.scores.values():
            doms.update(scores.keys())
        return list(doms)

    def apply_recommendation(self, rec: ScoreRecommendation) -> Optional[float]:
        if abs(rec.suggested_delta) > MAX_DELTA:
            raise ValueError(f"Delta {rec.suggested_delta} exceeds max {MAX_DELTA}")
        if abs(rec.suggested_delta) > HUMAN_CONFIRM_THRESHOLD:
            self._queue_for_confirmation(rec)
            return None
        old = self.get_score(rec.agent, rec.domain)
        new = max(0.0, min(100.0, old + rec.suggested_delta))
        self.set_score(rec.agent, rec.domain, new)
        self._audit_log.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "plugin": rec.source_plugin,
            "agent": rec.agent,
            "domain": rec.domain,
            "old": old,
            "new": new,
            "reason": rec.reason,
        })
        return new

    def _queue_for_confirmation(self, rec: ScoreRecommendation):
        pass


@dataclass
class EFCScore:
    """Decomposed EFC (Informative \u00d7 Valid \u00d7 Retained) trajectory score.

    Each trajectory gets scored on three factors:
    - informative (I): task_score relative to max (0-1)
    - valid (V): binary — was the task completed? (0 or 1)
    - retained (R): response length relative to 5000-char reference (0-1)
    - composite: I \u00d7 V \u00d7 R, scaled to 0-100
    """
    informative: float
    valid: float
    retained: float
    composite: float


class EFCScorer:
    """Score a trajectory using the EFC formula.

    EFC = Informative \u00d7 Valid \u00d7 Retained, scaled to 0-100.

    - I = min(task_score / 100, 1.0) \u2014 informativeness relative to max
    - V = 1.0 if task_score > 0 else 0.0 \u2014 validity: binary pass/fail gate
    - R = min(len(response) / 3000, 1.0) \u2014 retention: longer responses retain better.
      Reference length 3000 chars: concise code solutions (~500-1500 chars) get
      moderate R (0.17-0.5), full explanations get max R.

    A zero task_score (failed task) produces V=0, which zeroes the composite
    regardless of I or R. Empty responses produce R=0, also zeroing the composite.
    """

    @staticmethod
    def score(task_score: float, response: str) -> EFCScore:
        i_factor = min(task_score / 100.0, 1.0)
        v_factor = 1.0 if task_score > 0 else 0.0
        r_factor = min(len(response) / 3000.0, 1.0)
        composite = round(i_factor * v_factor * r_factor * 100.0, 2)
        return EFCScore(
            informative=round(i_factor, 4),
            valid=v_factor,
            retained=round(r_factor, 4),
            composite=composite,
        )


# ── Cost tiers for cost-aware routing (U2) ──────────────────────────────────
# Lower tier = cheaper to run. Used by routing.py to prefer cheaper models
# for easy/medium tasks where quality difference is marginal.

COST_TIERS: dict[str, int] = {
    # Free / very small local models (tier 0)
    "foundry-smollm3-3b": 0,
    "foundry-phi4": 0,
    "foundry-coder-0.5b": 0,
    # Small local models (tier 1)
    "foundry-coder-1.5b": 1,
    # Mid-size local models (tier 2)
    "foundry-coder-7b": 2,
    # Auto-routed / best-free (tier 3) — OmniRoute picks cheapest capable
    "auto/best-free": 3,
    # Cloud models (tier 4) — most expensive
    "gemini-3-flash-preview": 4,
    "mistral/codestral-latest": 4,
    "gemma-4-31b-it:free": 4,
    "owl-alpha": 4,
    "agy/gemini-3.5-flash-high": 4,
    "kimi-k2.6:free": 4,
    "always-on-max": 4,
    "always-on-free": 4,
    "north-coding": 4,
    "mistral/mistral-small-latest": 4,
    "agy/claude-sonnet-4-6": 4,
    "a2a/antigravity": 4,
}

# Cost penalty per difficulty level.
# Higher penalty = stronger preference for cheaper models.
# Hard and blocker tasks get no penalty (quality over cost).
COST_PENALTY_BY_DIFFICULTY: dict[str, int] = {
    "easy": 10,
    "medium": 5,
    "hard": 0,
    "blocker": 0,
}
