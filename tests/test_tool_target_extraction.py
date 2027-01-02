"""Path extraction from a tool call's arguments (school-core-vkwt).

The read-before-implement gate can only ask "did it read the file it then
patched?" if something can say WHICH file each call targeted. The transport
already parses the arguments string (`omni_relay.py:743`), so the paths are in
hand -- they were simply never carried.

These tests pin the extractor in isolation, before anything wires it up. The
shapes are the ones `TOOL_DEFINITIONS` declares (`omni_relay_tools.py:97-159`):

    read_file    {"path": "src/foo.py"}     required: path
    list_dir     {"path": "src/crew"}       required: path
    search       {"pattern": "literal"}     required: pattern  -- NO path
    apply_patch  {"patch": "<unified diff>"} required: patch   -- paths are in
                                                                 the diff headers

`search` has no path argument at all, and `apply_patch` names its targets only
inside the patch text. Both facts shape the design, so both are pinned here.
"""
import json


from src.tools.omni_relay_tools import extract_tool_targets


def args(**kwargs) -> str:
    """A tool call's arguments string, the way the upstream sends it."""
    return json.dumps(kwargs)


# --- the two tools that carry a path directly --------------------------------

def test_read_file_targets_the_path_it_was_given():
    assert extract_tool_targets("read_file", args(path="src/crew/executor.py")) == [
        "src/crew/executor.py"]


def test_list_dir_targets_the_directory_it_was_given():
    assert extract_tool_targets("list_dir", args(path="src/crew")) == ["src/crew"]


# --- search carries NO path, so it can certify no path -----------------------

def test_search_has_no_target_because_its_arguments_have_no_path():
    """`search` takes only a pattern and searches the whole repo.

    It is a real inspection tool -- the prompt names it -- but it cannot say
    WHICH file was inspected, so it cannot certify a path. Returning [] here is
    what makes the gate able to distinguish "read this file" from "grepped for
    a string somewhere".
    """
    assert extract_tool_targets("search", args(pattern="def violation")) == []


# --- apply_patch: the targets live in the diff headers ----------------------

SINGLE_FILE_PATCH = """\
--- a/src/crew/read_before_write.py
+++ b/src/crew/read_before_write.py
@@ -1,3 +1,3 @@
-old line
+new line
"""


def test_apply_patch_reads_the_target_from_the_diff_headers():
    assert extract_tool_targets(
        "apply_patch", args(patch=SINGLE_FILE_PATCH)
    ) == ["src/crew/read_before_write.py"]


MULTI_FILE_PATCH = """\
--- a/src/crew/read_before_write.py
+++ b/src/crew/read_before_write.py
@@ -1,3 +1,3 @@
-old
+new
--- a/src/core/director.py
+++ b/src/core/director.py
@@ -9,3 +9,3 @@
-old
+new
"""


def test_apply_patch_reads_every_target_from_a_multi_file_diff():
    assert extract_tool_targets("apply_patch", args(patch=MULTI_FILE_PATCH)) == [
        "src/crew/read_before_write.py",
        "src/core/director.py",
    ]


NEW_FILE_PATCH = """\
--- /dev/null
+++ b/src/crew/new_thing.py
@@ -0,0 +1,2 @@
+line one
+line two
"""


def test_apply_patch_creating_a_file_targets_the_file_not_dev_null():
    """A new file has `--- /dev/null`. `/dev/null` is not a target."""
    assert extract_tool_targets("apply_patch", args(patch=NEW_FILE_PATCH)) == [
        "src/crew/new_thing.py"]


DELETE_FILE_PATCH = """\
--- a/src/crew/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-line one
-line two
"""


def test_apply_patch_deleting_a_file_still_targets_the_file():
    """A deletion has `+++ /dev/null`; the target is on the `---` side."""
    assert extract_tool_targets("apply_patch", args(patch=DELETE_FILE_PATCH)) == [
        "src/crew/gone.py"]


def test_a_path_appearing_on_both_headers_is_reported_once():
    assert extract_tool_targets(
        "apply_patch", args(patch=SINGLE_FILE_PATCH)
    ) == ["src/crew/read_before_write.py"]


TIMESTAMPED_PATCH = (
    "--- a/src/x.py\t2026-01-01 00:00:00 +0000\n"
    "+++ b/src/x.py\t2026-01-01 00:00:00 +0000\n"
    "@@ -1 +1 @@\n"
    "-a\n"
    "+b\n"
)


def test_a_header_timestamp_is_not_part_of_the_path():
    """Git emits a tab-separated timestamp after the path for some formats.

    The timestamp must not end up glued to the path, or the gate would look
    for a file named `src/x.py\\t2026-01-01 ...` and certify nothing.
    """
    assert extract_tool_targets("apply_patch", args(patch=TIMESTAMPED_PATCH)) == [
        "src/x.py"]


# --- fail-closed shapes: nothing resolvable -> no targets --------------------

def test_unparseable_arguments_yield_no_targets():
    """A call whose arguments are not JSON cannot name a target.

    Empty is the honest answer: the extractor knows nothing, and the gate
    treats "no target" as uncertified rather than as a pass.
    """
    assert extract_tool_targets("read_file", "{not json at all") == []


def test_a_missing_argument_yields_no_targets():
    assert extract_tool_targets("read_file", args()) == []


def test_a_patch_with_no_diff_headers_yields_no_targets():
    assert extract_tool_targets(
        "apply_patch", args(patch="this is not a diff")) == []


def test_an_unknown_tool_yields_no_targets():
    assert extract_tool_targets("delete_everything", args(path="src/")) == []


def test_arguments_that_are_not_an_object_yield_no_targets():
    assert extract_tool_targets("read_file", json.dumps(["src/foo.py"])) == []


def test_an_empty_arguments_string_yields_no_targets():
    assert extract_tool_targets("read_file", "") == []
