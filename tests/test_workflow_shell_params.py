"""Guard: no committed workflow may contain a malformed shell parameter
expansion.

`${OMNI...KEY}` is accepted by the YAML parser and by GitHub, and fails only at
RUNTIME, inside the job, as `bad substitution` -- and only once the job is
actually reached. ci.yml:174 shipped exactly that form, and the corruption was
invisible for as long as the runner-liveness gate skipped the whole job.

A scrubbed name keeps an identifier's shape but loses the middle of it, so the
reliable discriminator is an EMPTY dot-segment (`a...b`), which is never valid
JavaScript and never valid bash. Plain member access (`${obj.prop}`, legal in a
JavaScript template literal embedded in a `run:` block) is deliberately allowed:
that is a documented hole, because the two languages share the `${...}` syntax.

Bash parameter names match `[A-Za-z_][A-Za-z0-9_]*`. Legal bodies beyond a bare
name: `${!NAME}` (indirect), `${#NAME}` (length), `${NAME:-default}`, `${NAME:=x}`,
`${NAME:?msg}`, `${NAME:+x}`, `${NAME#pat}`, `${NAME%pat}`, `${NAME/a/b}`,
`${NAME//a/b}`, `${NAME:offset:length}`, `${NAME[@]}`.
"""

import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

# GitHub expressions are a different language and never reach the shell.
_GITHUB_EXPRESSION = re.compile(r"\$\{\{.*?\}\}", re.DOTALL)
_SHELL_EXPANSION = re.compile(r"\$\{([^{}]*)\}")

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_BARE_NAME = re.compile(rf"^{_NAME}$")
_BASH_MODIFIER = re.compile(
    rf"^{_NAME}(:[-=+?]|\[[^]]*\]|#{{1,2}}|%{{1,2}}|/{{1,2}}|\^|,|\:[0-9]+(:[0-9]+)?)"
)
_BASH_SPECIAL = re.compile(rf"^[!#]{_NAME}$")
# JavaScript member access / template-literal interpolation.
_JS_CHAIN = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*(\.[A-Za-z_$][A-Za-z0-9_$]*)*$")


def _is_allowed(body: str) -> bool:
    if _BARE_NAME.match(body) or _BASH_MODIFIER.match(body) or _BASH_SPECIAL.match(body):
        return True
    # Legal JavaScript inside a `run:` block -- a documented hole.
    return bool(_JS_CHAIN.match(body))


def test_no_workflow_has_a_malformed_shell_parameter_expansion():
    offenders = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        text = _GITHUB_EXPRESSION.sub("", path.read_text())
        for lineno, line in enumerate(text.splitlines(), 1):
            for match in _SHELL_EXPANSION.finditer(line):
                body = match.group(1)
                if not _is_allowed(body):
                    offenders.append(f"{path.name}:{lineno}: ${{{body}}}")
    assert not offenders, (
        "malformed shell parameter expansion(s) in committed workflows; bash "
        "rejects these at runtime with 'bad substitution', which surfaces only "
        "when the job is actually reached:\n" + "\n".join(offenders)
    )
