"""Guard: no committed workflow may contain a malformed shell parameter
expansion.

`${OMNI...KEY}` is accepted by the YAML parser and by GitHub, and fails only at
RUNTIME, inside the job, as `bad substitution`. ci.yml:174 shipped exactly that
form (introduced 2026-11-01, commit 8113d35).

WHY THE DISCRIMINATOR IS A DOT
Bash parameter names match `[A-Za-z_][A-Za-z0-9_]*` and cannot contain a dot, so
an expansion whose body begins `NAME.` is not a bash expansion at all. It is
either

  (a) a corrupted / scrubbed name -- the class this guard exists to catch, or
  (b) JavaScript member access inside a heredoc that bash does not expand.

(b) is legitimate, so QUOTED heredocs (`<<'EOF'`, which suppress expansion) are
skipped. Closing that hole costs nothing here: the only real member-access
instances in this repo live inside `node <<'NODE'` in codex-security.yml.

A dot anywhere else in the body is fine -- `${file%.*}` is legal bash, because
the dot sits inside the `%` pattern and not in the parameter name.

Forms that must NOT be flagged (all legal bash): `${NAME}`, `${!NAME}`,
`${#NAME}`, `${NAME:-default}`, `${NAME:=x}`, `${NAME:?msg}`, `${NAME:+x}`,
`${NAME#pat}`, `${NAME%pat}`, `${NAME/a/b}`, `${NAME//a/b}`,
`${NAME:offset:length}`, `${NAME[@]}`, `${#NAME[@]}`, `${1}`, `${@}`, `${?}`,
`${0}`.
"""

import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

# GitHub expressions are a different language and never reach the shell.
_GITHUB_EXPRESSION = re.compile(r"\$\{\{.*?\}\}", re.DOTALL)
_SHELL_EXPANSION = re.compile(r"\$\{([^{}]*)\}")

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
# `NAME.` -- a dotted parameter name. Bash rejects it; JavaScript member access
# looks identical, so context (a quoted heredoc) decides.
_DOTTED_NAME = re.compile(rf"^{_NAME}\.")

# A QUOTED heredoc delimiter means bash performs no expansion inside it.
_QUOTED_HEREDOC = re.compile(r"<<-?\s*(['\"])([A-Za-z_][A-Za-z0-9_]*)\1")


def _non_expanding_lines(text: str) -> set:
    """Line numbers inside quoted heredocs, where bash never expands."""
    skip = set()
    tag = None
    for lineno, line in enumerate(text.splitlines(), 1):
        if tag is not None:
            skip.add(lineno)
            if line.strip() == tag:
                tag = None
            continue
        found = _QUOTED_HEREDOC.search(line)
        if found:
            tag = found.group(2)
    return skip


def test_no_workflow_has_a_malformed_shell_parameter_expansion():
    offenders = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        text = _GITHUB_EXPRESSION.sub("", path.read_text())
        skipped = _non_expanding_lines(text)
        for lineno, line in enumerate(text.splitlines(), 1):
            if lineno in skipped:
                continue
            for match in _SHELL_EXPANSION.finditer(line):
                body = match.group(1)
                if _DOTTED_NAME.match(body):
                    offenders.append(f"{path.name}:{lineno}: ${{{body}}}")
    assert not offenders, (
        "malformed shell parameter expansion(s) in committed workflows; bash "
        "rejects these at runtime with 'bad substitution', which surfaces only "
        "when the job is actually reached:\n" + "\n".join(offenders)
    )
