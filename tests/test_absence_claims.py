"""Tests for scripts/absence_claims.py — absence claims that carry no witness.

The historical claim these must catch is real and was asserted for months:

    "0 of 14 real runs succeeded"

It was false, and nothing flagged it, because it was backed by a CONSUMER's
ledger rather than the PRODUCER's own artifacts (45 bookbags, 59 pipeline
PRs, a merged PR for a real issue). An absence claim cannot be checked by
reading the thing it denies — it has to name something a reader can go look
at. That is what a WITNESS is: a command, a file, a file:line, or a URL.

These tests import `scripts.absence_claims`, which does not exist yet; they
are RED until the module lands.
"""
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.absence_claims import find_unsupported_absence_claims


def test_historical_absence_claim_is_flagged():
    """The exact claim that framed months of work must be caught."""
    claims = find_unsupported_absence_claims("0 of 14 real runs succeeded")
    assert claims, "the historical absence claim must be flagged"
    assert "0 of 14" in claims[0]["sentence"]


def test_claim_with_backticked_path_has_a_witness():
    claims = find_unsupported_absence_claims(
        "0 of 14 runs succeeded; the producer's own bookbags at `~/.hermes/bookbag/` show 7 green"
    )
    assert not claims, f"a witness in the same sentence must clear the claim: {claims}"


def test_claim_with_backticked_command_has_a_witness():
    assert not find_unsupported_absence_claims("the gate never ran `pytest -q`")


def test_claim_with_file_reference_has_a_witness():
    assert not find_unsupported_absence_claims("the check never ran (verify_gate.py:453)")


def test_claim_with_home_relative_path_has_a_witness():
    assert not find_unsupported_absence_claims(
        "nothing was recorded under ~/.hermes/bookbag/branben__school-core/"
    )


def test_ordinary_prose_is_not_a_claim():
    assert not find_unsupported_absence_claims(
        "the review failed and the gate rejected the PR"
    )


def test_absence_word_in_a_verb_position_is_not_a_claim():
    """'nothing to see here' style prose must not trip the gate."""
    assert not find_unsupported_absence_claims("nothing to see here — see the report")


def test_flagged_claim_carries_a_shape_hint():
    claims = find_unsupported_absence_claims("0 of 14 real runs succeeded")
    assert claims[0]["shape_hint"], "a flagged claim must name the evidence shape it resembles"


def test_every_flagged_claim_records_its_trigger():
    claims = find_unsupported_absence_claims("the crew never ran")
    assert claims and claims[0]["trigger"]
