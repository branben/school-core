"""Tests for heuristic_scorer.py (Tier 2).

Run: python -m pytest tests/test_heuristic_scorer.py -v
"""

import pytest
import time

from src.sensors.heuristic_scorer import HeuristicScorer


@pytest.fixture
def scorer():
    return HeuristicScorer()


class TestHeuristicScorerGrounding:
    def test_grounded_output_scores_high(self, scorer):
        context = "Files: src/main.py src/utils.py README.md"
        output = "I modified src/main.py and updated src/utils.py for this fix."
        result = scorer.score(output, context)
        assert result > 50.0

    def test_ungrounded_output_scores_lower(self, scorer):
        context = "Files: src/main.py src/utils.py"
        output = "I modified foo.py and bar.js for this fix."
        result = scorer.score(output, context)
        assert result < 70.0

    def test_no_context_returns_neutral(self, scorer):
        output = "Here is my solution: import os\nprint(os.getcwd())"
        result = scorer.score(output, "")
        assert 0.0 <= result <= 100.0

    def test_empty_output_returns_zero(self, scorer):
        result = scorer.score("", "")
        assert result == 0.0


class TestHeuristicScorerSyntax:
    def test_valid_syntax_scores_bonus(self, scorer):
        code = "def hello():\n    return 'world'"
        context = ""
        base = scorer._score_syntax(code)
        assert base == 100.0

    def test_invalid_syntax_scores_zero(self, scorer):
        code = "def hello(\n    return"
        base = scorer._score_syntax(code)
        assert base == 0.0


class TestHeuristicScorerComplexity:
    def test_short_output_scores_full(self, scorer):
        code = "x = 1\ny = 2\nz = x + y"
        assert scorer._score_complexity(code) == 100.0

    def test_very_long_output_scores_low(self, scorer):
        code = "\n".join([f"line_{i} = {i}" for i in range(600)])
        score = scorer._score_complexity(code)
        assert score < 100.0

    def test_500_lines_is_full_score(self, scorer):
        code = "\n".join([f"x_{i} = {i}" for i in range(500)])
        assert scorer._score_complexity(code) == 100.0

    def test_1000_lines_is_penalized(self, scorer):
        code = "\n".join([f"x_{i} = {i}" for i in range(1000)])
        score = scorer._score_complexity(code)
        assert score < 50.0


class TestHeuristicScorerWeights:
    def test_score_always_in_range(self, scorer):
        outputs = [
            "",
            "short",
            "def foo(): pass",
            "x" * 10000,
            "import src.main\nfrom src.utils import helper",
        ]
        for output in outputs:
            result = scorer.score(output, "src/main.py src/utils.py")
            assert 0.0 <= result <= 100.0, f"Score {result} out of range for: {output[:50]}"

    def test_perfect_output_near_max(self, scorer):
        context = "module.py utils.py"
        code = (
            "import module\n"
            "from utils import helper\n"
            "def solve():\n"
            "    return helper(module.data)\n"
        )
        result = scorer.score(code, context)
        assert result > 60.0


class TestHeuristicScorerFileRefs:
    """The reference extractor must stay linear on long inputs.

    It used to run ten ``[\\w./-]+\\.ext`` regexes over the whole text. None
    of them starts with a literal, so CPython's engine retried every start
    position and backtracked quadratically: ~8s of CPU for a 10k-character
    input, which is enough to blow a test-suite timeout under load.
    """

    def test_extracts_paths_with_extensions(self, scorer):
        text = "see src/main.py and utils.js plus notes.md and data.json in a/b/c.yaml"
        refs = scorer._extract_file_refs(text)
        # Subset, not equality: the extractor has no word-boundary check, so
        # "data.json" ALSO yields the phantom "data.js". That wart predates
        # this change and changes scoring, so it is deliberately NOT frozen
        # here (and not silently "fixed" in a perf change) -- see the bead.
        for expected in (
            "src/main.py",
            "utils.js",
            "notes.md",
            "data.json",
            "a/b/c.yaml",
        ):
            assert expected in refs

    def test_extracts_multiple_refs_from_one_path(self, scorer):
        # The greedy character class spans dots, so "a.py.txt" yields BOTH
        # "a.py" and "a.py.txt".
        assert scorer._extract_file_refs("a.py.txt") == {"a.py", "a.py.txt"}

    def test_bare_extension_is_not_a_ref(self, scorer):
        assert scorer._extract_file_refs("ends with .py") == set()

    def test_large_input_is_scanned_in_linear_time(self, scorer):
        text = "x" * 20000
        start = time.monotonic()
        scorer._extract_file_refs(text)
        elapsed = time.monotonic() - start
        assert elapsed < 5.0, f"file-ref scan took {elapsed:.1f}s on 20k chars"
