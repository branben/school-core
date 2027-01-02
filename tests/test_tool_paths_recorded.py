"""The transport records WHICH path each tool call targeted (school-core-vkwt).

`tools_used` and `tool_outcomes` answer "which tool, and did it work". They
cannot answer "which FILE" -- and that is the strong form of the
read-before-implement rule, which the implement prompt already states:

    phase_prompts.py:105   - Modify files you haven't read
    phase_prompts.py:107   - Use apply_patch without first reading the target file

`read_before_write.py:16-24` says that reading is "not checkable from this
record, and this module does not pretend otherwise". These tests make it
checkable: the path is already parsed at `omni_relay.py:743`, so this is about
CARRYING it, not discovering it.

Driven through the REAL transport with a fake upstream (`t._open` is the
module's own documented injection point), same as `test_omni_relay_tool_loop.py`.
"""
import json


from src.crew.tool_metrics import ToolCallMetrics
from src.tools.omni_relay import OmniRouteTransport
from src.tools.omni_relay_tools import ToolRegistry


class FakeUpstream:
    def __init__(self, responses):
        self.responses = list(responses)

    def open(self, req, timeout=None):
        class Responder:
            status = 200

            def __init__(self, payload):
                self._payload = payload

            def read(self):
                return json.dumps(self._payload).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return Responder(self.responses.pop(0))


def _transport(upstream):
    t = OmniRouteTransport(
        api_key="test-key-not-real",
        model="openrouter/some/model:free",
        base_url="http://localhost:20128",
    )
    t._open = upstream.open
    return t


def _wants_tool(call_id, name, args):
    return {"choices": [{"message": {"content": None, "tool_calls": [
        {"id": call_id, "type": "function",
         "function": {"name": name, "arguments": json.dumps(args)}}]},
        "finish_reason": "tool_calls"}]}


def _wants_tools(*calls):
    return {"choices": [{"message": {"content": None, "tool_calls": [
        {"id": f"c{i}", "type": "function",
         "function": {"name": n, "arguments": json.dumps(a)}}
        for i, (n, a) in enumerate(calls)]},
        "finish_reason": "tool_calls"}]}


def _answers(text):
    return {"model": "some/model:free",
            "choices": [{"message": {"content": text},
                         "finish_reason": "stop"}]}


def _drive(tmp_path, responses, *, read_only=True):
    """Run one tool loop and hand back the sink the transport filled."""
    up = FakeUpstream(responses)
    t = _transport(up)
    sink = ToolCallMetrics()
    t.complete_with_tools("go", ToolRegistry(root=tmp_path, read_only=read_only),
                          metrics=sink)
    return sink


# --- a path tool names its path ---------------------------------------------

def test_read_file_records_the_path_it_targeted(tmp_path):
    (tmp_path / "f.py").write_text("x = 1\n")
    sink = _drive(tmp_path, [
        _wants_tool("c1", "read_file", {"path": "f.py"}),
        _answers("done"),
    ])
    assert sink.tool_paths == [["f.py"]]


def test_list_dir_records_the_directory_it_targeted(tmp_path):
    (tmp_path / "sub").mkdir()
    sink = _drive(tmp_path, [
        _wants_tool("c1", "list_dir", {"path": "sub"}),
        _answers("done"),
    ])
    assert sink.tool_paths == [["sub"]]


# --- search names NO path, so it records none -------------------------------

def test_search_records_no_path_because_its_arguments_have_none(tmp_path):
    """`search` walks the whole repo and takes only a pattern.

    It is still a read tool -- `read_tools_used` goes True, and the weak gate
    is satisfied. But it certifies no PATH, which is exactly the distinction
    that lets the strong gate reject "grepped, then patched".
    """
    (tmp_path / "f.py").write_text("needle = 1\n")
    sink = _drive(tmp_path, [
        _wants_tool("c1", "search", {"pattern": "needle"}),
        _answers("done"),
    ])
    assert sink.tool_paths == [[]]
    assert sink.read_tools_used is True


# --- a write names its target inside the patch ------------------------------

def test_apply_patch_records_the_patched_path(tmp_path):
    (tmp_path / "f.py").write_text("old\n")
    patch = ("--- a/f.py\n+++ b/f.py\n@@ -1 +1 @@\n-old\n+new\n")
    sink = _drive(tmp_path, [
        _wants_tool("c1", "apply_patch", {"patch": patch}),
        _answers("done"),
    ], read_only=False)
    assert sink.tool_paths == [["f.py"]]


def test_a_multi_file_patch_records_every_target(tmp_path):
    (tmp_path / "a.py").write_text("old\n")
    (tmp_path / "b.py").write_text("old\n")
    patch = ("--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
             "--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-old\n+new\n")
    sink = _drive(tmp_path, [
        _wants_tool("c1", "apply_patch", {"patch": patch}),
        _answers("done"),
    ], read_only=False)
    assert sink.tool_paths == [["a.py", "b.py"]]


# --- the invariant: one entry per call, in call order -----------------------

def test_the_paths_stay_index_aligned_with_the_other_lists(tmp_path):
    """All four lists are parallel. A drift here silently misattributes
    evidence, which is the bug this whole slice exists to avoid.
    """
    (tmp_path / "f.py").write_text("needle = 1\n")
    sink = _drive(tmp_path, [
        _wants_tools(
            ("search", {"pattern": "needle"}),
            ("read_file", {"path": "f.py"}),
            ("list_dir", {"path": "."}),
        ),
        _answers("done"),
    ])
    assert sink.tool_calls == 3
    assert len(sink.tools_used) == 3
    assert len(sink.tool_outcomes) == 3
    assert len(sink.tool_paths) == 3
    assert sink.tools_used == ["search", "read_file", "list_dir"]
    assert sink.tool_paths == [[], ["f.py"], ["."]]


def test_paths_are_recorded_for_an_attempt_the_registry_refuses(tmp_path):
    """A REFUSED write still records its target.

    The rule is about the attempt -- "did it reach for the pen before
    reading" -- so the evidence must survive a refusal, exactly as the name
    does. Otherwise a phase that was refused still leaves no trace of what it
    tried to write.
    """
    patch = ("--- a/secret.py\n+++ b/secret.py\n@@ -1 +1 @@\n-old\n+new\n")
    sink = _drive(tmp_path, [
        _wants_tool("c1", "apply_patch", {"patch": patch}),
        _answers("done"),
    ], read_only=True)  # read-only: the registry refuses apply_patch
    assert sink.tool_paths == [["secret.py"]]
    assert sink.tool_outcomes == ["error"]
