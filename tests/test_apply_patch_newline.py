"""A well-formed unified diff with no trailing newline must still apply.

git apply reports "corrupt patch at line N" when a patch's final line is not
newline-terminated. Models routinely emit a diff without a trailing newline, so
the tool must normalise the patch instead of blaming the model's diff.
"""
import json
import pathlib
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from src.tools.omni_relay_tools import ToolRegistry

PATCH_NO_NEWLINE = (
    "--- a/greet.py\n"
    "+++ b/greet.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def greet():\n"
    "-    return 'hi'\n"
    "+    return 'hello'"
)


def _repo(tmp_path):
    (tmp_path / "greet.py").write_text("def greet():\n    return 'hi'\n")
    for c in (["git", "init"], ["git", "config", "user.email", "t@t.t"],
              ["git", "config", "user.name", "t"], ["git", "add", "."],
              ["git", "commit", "-m", "init"]):
        subprocess.run(c, cwd=tmp_path, capture_output=True, check=True)
    return tmp_path


def _apply(tmp_path, text):
    reg = ToolRegistry(root=_repo(tmp_path), read_only=False)
    calls = [{"id": "1", "type": "function",
              "function": {"name": "apply_patch",
                           "arguments": json.dumps({"patch": text})}}]
    return json.loads(reg.turn(calls)[0]["content"])


def test_diff_without_trailing_newline_applies(tmp_path):
    res = _apply(tmp_path, PATCH_NO_NEWLINE)
    assert res["success"] is True, res.get("error")
    assert (tmp_path / "greet.py").read_text() == "def greet():\n    return 'hello'\n"


def test_diff_with_trailing_newline_still_applies(tmp_path):
    res = _apply(tmp_path, PATCH_NO_NEWLINE + "\n")
    assert res["success"] is True, res.get("error")
    assert (tmp_path / "greet.py").read_text() == "def greet():\n    return 'hello'\n"
