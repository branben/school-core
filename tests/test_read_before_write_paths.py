"""The STRONG read-before-implement rule: did it read the file it patched?

`tests/test_read_before_write.py` pins the order/outcome semantics of the
weaker rule -- "did it successfully read ANYTHING before it wrote". That rule
is satisfiable by reading an unrelated file, or by `list_dir` of the repo
root, which makes it nearly free to satisfy.

The prompt already asks for the STRONGER thing, in its own forbidden list:

    phase_prompts.py:105   - Modify files you haven't read
    phase_prompts.py:107   - Use apply_patch without first reading the target file

`read_before_write.py:16-24` recorded that this was "not checkable from this
record, and this module does not pretend otherwise". `tool_paths` makes it
checkable (school-core-vkwt).

## The certification relation

A write to path W is certified by a SERVED read whose target P overlaps W:

  * `read_file(P)`  -- P == W (the file itself), or
                       dirname(P) == dirname(W) (a neighbour in the same dir,
                       which is how a NEW file gets inspected)
  * `list_dir(D)`   -- D == dirname(W) (the directory the written file is in)
  * `search`        -- never: it names no path

`list_dir` deliberately certifies only the directory it names, NOT its whole
subtree. `list_dir(".")` certifying every path in the repo would be the
loophole that made the weak rule free to satisfy.

## The neighbour clause is a CREATION escape hatch, and it is deliberately loose

The same-directory clause exists because a file being CREATED cannot be
`read_file`'d -- it does not exist yet -- so an exact-match-only rule would
reject every patch that adds a file. Measured cost: a read of any file in a
directory also certifies MODIFYING any other file in that directory, which for
a directory of 15 modules is 15x looser than the rule intends.

The record cannot tell the two apart because `tool_paths` carries only the
path. The extractor already PARSES the signal -- `--- /dev/null` in a patch
header marks a creation -- so the tightening is available: carry created-vs-
modified per target, require an EXACT read for a modification, and allow the
neighbour clause only for a creation. That is the next unit, not this one.

Every target of a multi-file patch must be certified: the prompt forbids
"modify files you haven't read", and a patch is one atomic write.
"""
from __future__ import annotations


from src.crew.read_before_write import violation

A = "src/crew/alpha.py"
B = "src/core/beta.py"


def _patch_of(*paths: str) -> str:
    """A unified diff whose headers name `paths`."""
    return "".join(f"--- a/{p}\n+++ b/{p}\n@@ -1 +1 @@\n-old\n+new\n" for p in paths)


# --- the happy directions ---------------------------------------------------

def test_reading_the_exact_file_then_patching_it_is_accepted():
    assert violation(["read_file", "apply_patch"], ["ok", "ok"],
                     [[A], [A]]) is None


def test_reading_a_neighbour_in_the_same_directory_is_accepted():
    """A new file cannot be read -- it does not exist yet.

    Reading a sibling is how the model learns the conventions it is about to
    match, and `read_file` on the target would be refused.
    """
    assert violation(["read_file", "apply_patch"], ["ok", "ok"],
                     [["src/crew/other.py"], [A]]) is None


def test_listing_the_directory_that_holds_the_file_is_accepted():
    assert violation(["list_dir", "apply_patch"], ["ok", "ok"],
                     [["src/crew"], [A]]) is None


def test_listing_the_repo_root_certifies_a_top_level_file():
    """`list_dir(".")` really does inspect the top level, so a top-level
    write is certified by it. The rule is scoped, not merely strict."""
    assert violation(["list_dir", "apply_patch"], ["ok", "ok"],
                     [["."], ["setup.py"]]) is None


def test_a_multi_file_patch_whose_targets_were_all_read_is_accepted():
    assert violation(
        ["read_file", "read_file", "apply_patch"],
        ["ok", "ok", "ok"],
        [[A], [B], [A, B]],
    ) is None


# --- the cases the weak rule could not catch --------------------------------

def test_reading_an_unrelated_file_then_patching_is_rejected():
    """THE guard case (AC-1).

    The weak rule passes this: a served read happened. The strong rule must
    not -- reading `src/other/thing.py` says nothing about `src/crew/alpha.py`.
    """
    reason = violation(["read_file", "apply_patch"], ["ok", "ok"],
                       [["src/other/thing.py"], [A]])
    assert reason is not None
    assert A in reason


def test_listing_the_repo_root_does_not_certify_a_nested_file():
    """THE loophole this slice closes.

    `list_dir(".")` is one call that satisfied the weak rule for EVERY path in
    the repo, which made "read before you implement" nearly free to satisfy.
    It inspects the top level, not `src/crew/alpha.py`.
    """
    assert violation(["list_dir", "apply_patch"], ["ok", "ok"],
                     [["."], [A]]) is not None


def test_a_search_alone_does_not_certify_a_patch():
    """`search` takes only a pattern and walks the whole repo.

    It is a real read tool -- the prompt names it, and `read_tools_used` goes
    True -- but it names no path, so it cannot certify one. This is the
    distinction `tool_paths` exists to make: "grepped for a string somewhere"
    is not "read the file".
    """
    assert violation(["search", "apply_patch"], ["ok", "ok"],
                     [[], [A]]) is not None


def test_reading_a_file_in_a_different_directory_is_rejected():
    assert violation(["read_file", "apply_patch"], ["ok", "ok"],
                     [["src/core/director.py"], [A]]) is not None


def test_one_unread_target_rejects_a_multi_file_patch():
    """A patch is ONE atomic write. If any file in it was not read, the model
    is modifying a file it has not read (AC: prompt line 105)."""
    reason = violation(
        ["read_file", "apply_patch"], ["ok", "ok"],
        [[A], [A, B]],
    )
    assert reason is not None
    assert B in reason, "the reason must name the file that was not read"


def test_the_reason_names_the_file_that_was_not_read():
    reason = violation(["read_file", "apply_patch"], ["ok", "ok"],
                       [["src/other/thing.py"], [A]])
    assert reason is not None
    assert A in reason


# --- order and outcome still govern ----------------------------------------

def test_reading_the_right_file_AFTER_the_write_is_rejected():
    """Overlap does not excuse order. The read must PRECEDE the write."""
    assert violation(["apply_patch", "read_file"], ["ok", "ok"],
                     [[A], [A]]) is not None


def test_a_refused_read_of_the_right_file_does_not_certify():
    """Reaching for the right file and getting nothing back is not reading
    it. The path is right; the outcome is not."""
    assert violation(["read_file", "apply_patch"], ["error", "ok"],
                     [[A], [A]]) is not None


def test_a_refused_read_does_not_certify_even_with_a_served_neighbour_read():
    assert violation(["read_file", "read_file", "apply_patch"],
                     ["error", "ok", "ok"],
                     [[A], ["src/crew/other.py"], [A]]) is None


def test_a_write_with_no_resolvable_target_is_rejected():
    """A patch whose headers could not be parsed names no target.

    The gate cannot certify a target it cannot name, so it fails CLOSED
    rather than passing a write whose destination is unknown. The reason says
    so, distinctly from "you did not read it", because the fix is different.
    """
    reason = violation(["read_file", "apply_patch"], ["ok", "ok"],
                       [[A], []])
    assert reason is not None
    assert "target" in reason.lower()


def test_a_truncated_path_list_does_not_certify_a_later_write():
    """A short path list must not shift a write out of view -- the zip trap
    on the third parallel list."""
    assert violation(["read_file", "apply_patch"], ["ok", "ok"], [[A]]) is not None


def test_no_write_is_never_a_violation():
    assert violation(["read_file", "list_dir"], ["ok", "ok"],
                     [[A], ["src/crew"]]) is None
