import sys
from pathlib import Path

import pytest

from src.crew.execution_sandbox import sandbox_exec_path, write_sandbox_profile


def test_verify_profile_denies_network_and_confines_writes(tmp_path):
    workspace = tmp_path / 'scratch "quoted"'
    workspace.mkdir()
    profile = workspace / "sandbox.sb"

    write_sandbox_profile(
        profile,
        writable_paths=[workspace],
        allow_network=False,
        denied_read_paths=[Path.home() / ".ssh"],
    )

    text = profile.read_text()
    assert "(deny network*)" in text
    assert "(deny file-write*)" in text
    assert '(allow file-write* (subpath "' in text
    assert "quoted\\\"" in text
    assert '(deny file-read* (subpath "' in text


def test_install_profile_allows_network_but_confines_writes(tmp_path):
    profile = tmp_path / "install.sb"
    write_sandbox_profile(profile, writable_paths=[tmp_path], allow_network=True)

    text = profile.read_text()
    assert "(allow network*)" in text
    assert "(deny file-write*)" in text
    assert "(deny network*)" not in text


def test_profile_requires_a_writable_scratch_path(tmp_path):
    with pytest.raises(ValueError, match="writable path"):
        write_sandbox_profile(tmp_path / "invalid.sb", writable_paths=[], allow_network=False)


def test_read_confined_profile_allows_toolchain_and_scratch_only(tmp_path):
    profile = tmp_path / "confined.sb"
    write_sandbox_profile(
        profile,
        writable_paths=[tmp_path],
        allow_network=False,
        confine_reads=True,
        readable_paths=[Path("/nix/store"), Path("/usr")],
    )
    text = profile.read_text()
    assert "(deny file-read*)" in text
    assert '(allow file-read* (subpath "/nix/store"))' in text
    assert '(allow file-read* (subpath "/usr"))' in text
    assert f'(allow file-read* (subpath "{tmp_path}"))' in text
    assert "(deny network*)" in text


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt integration test")
def test_profile_grants_ancestor_entries_so_path_resolvers_can_walk(tmp_path):
    """Every ancestor of a granted path must be stat-able.

    A `(subpath X)` grant covers X and everything beneath it, but NOT the
    directory entry for X's parent. A resolver that walks a path component
    by component -- node's `realpathSync` does, via `fs.lstat` on each
    ancestor -- dies with EPERM on the first ancestor it cannot stat,
    before it ever reaches the granted subtree.

    Measured live, in this order: granting `/nix/store` without `/nix` gave
    "EPERM ... lstat '/nix'"; adding `/nix` moved the identical failure to
    `/var`; adding `/var` moved it to the scratch TMPDIR. One ancestor
    entry per level is the general fix; adding paths one at a time is not.
    That live measurement is history, not a precondition: the property
    under test is general, so the granted paths here are temporary
    directories and this test runs on any macOS host, nix or no nix.

    This guards `write_sandbox_profile` -- the builder was the bug site.
    """
    import subprocess

    granted = tmp_path / "granted"
    granted.mkdir()
    executable = sandbox_exec_path()
    assert executable is not None
    profile = tmp_path / "ancestors.sb"

    write_sandbox_profile(
        profile,
        writable_paths=[tmp_path],
        allow_network=False,
        confine_reads=True,
        readable_paths=[granted, Path("/usr")],
    )
    text = profile.read_text()
    # tmp_path.parent is an ancestor of the granted path but is NOT itself
    # granted, so only its ENTRY may be granted, as a metadata literal.
    outside_ancestor = str(tmp_path.parent.resolve())
    assert f'(allow file-read-metadata (literal "{outside_ancestor}"))' in text, (
        "the parent entry of a granted path must be granted as a literal"
    )
    assert f'(allow file-read* (literal "{outside_ancestor}"))' not in text, (
        "ancestor entries must NOT be granted with file-read*: a "
        "(literal DIR) under file-read* also permits readdir of DIR, so "
        "every ancestor would become listable"
    )

    # Every ancestor of every granted path must be stat-able. `/` is always
    # granted by the builder and is skipped here.
    ancestors: set[str] = set()
    for base in (granted, Path("/usr")):
        current = Path(base).resolve()
        while current.parent != current:
            ancestors.add(str(current.parent))
            current = current.parent

    for ancestor in sorted(a for a in ancestors if a != "/"):
        result = subprocess.run(
            [executable, "-f", str(profile), "/bin/ls", "-d", ancestor],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, (
            f"ancestor {ancestor} is not stat-able under the read-confined "
            f"profile (rc={result.returncode}: {result.stderr.strip()}); a "
            f"component-walking resolver (node's realpathSync) dies here with "
            f"EPERM before reaching any granted subtree"
        )

    # The ancestor grant must be metadata-only. tmp_path.parent is an
    # ancestor of the writable scratch path but is NOT itself granted, so
    # its ENTRY must be stat-able while its CONTENTS stay unlistable.
    listed = subprocess.run(
        [executable, "-f", str(profile), "/bin/ls", outside_ancestor],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert listed.returncode != 0, (
        f"ancestor {outside_ancestor} is LISTABLE under the read-confined "
        f"profile; ancestor grants must use file-read-metadata, not "
        f"file-read*, so that granting a directory entry does not also "
        f"expose its contents"
    )


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt integration test")
@pytest.mark.skipif(
    not Path("/nix/store").is_dir(),
    reason="/nix/store is not present on this host",
)
def test_verify_gate_readable_paths_allow_stat_of_the_nix_parent(tmp_path):
    """The verify gate's OWN readable set must permit stat('/nix').

    This is the regression that blocked every live run: the sandbox granted
    `(subpath "/nix/store")` but not `/nix`, so node's module resolver died
    at startup with "EPERM: operation not permitted, lstat '/nix'". The
    verify gate then reported CRITICAL verify_failed for `pnpm lint` and
    `pnpm test`, which vetoed acceptance in `src/core/director.py`
    (`has_blocking_finding`) even when both judges returned PASS.

    Guarding the caller's path set alone would NOT catch this, and neither
    would guarding the builder alone catch the caller's set: both layers
    were implicated. `write_sandbox_profile` did not grant ancestor
    entries (the general defect). This test pins the caller's set
    end-to-end; `test_profile_grants_ancestor_entries_so_path_resolvers_can_walk`
    pins the builder.

    `/nix` itself is still NOT in `VERIFY_READABLE_PATHS` — listing it would
    grant a recursive read of the nix daemon's state (see
    `test_verify_gate_does_not_grant_recursive_read_of_the_nix_parent`). The
    entry that makes `stat('/nix')` succeed comes from the builder's
    ancestor grant, which is exactly what this test proves end-to-end.
    """
    import subprocess

    from src.review.verify_gate import VERIFY_READABLE_PATHS

    executable = sandbox_exec_path()
    assert executable is not None
    profile = tmp_path / "verify.sb"

    write_sandbox_profile(
        profile,
        writable_paths=[tmp_path],
        allow_network=False,
        confine_reads=True,
        readable_paths=list(VERIFY_READABLE_PATHS),
    )
    result = subprocess.run(
        [executable, "-f", str(profile), "/bin/ls", "-d", "/nix"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        f"the verify gate's sandbox cannot stat '/nix' "
        f"(rc={result.returncode}: {result.stderr.strip()}); node/pnpm "
        f"verify commands will fail with EPERM before they run"
    )

    # The store itself must still be readable — the parent grant is
    # additive, not a replacement for the toolchain path.
    store = subprocess.run(
        [executable, "-f", str(profile), "/bin/ls", "/nix/store"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert store.returncode == 0, (
        f"granting /nix must not break the store grant "
        f"(rc={store.returncode}: {store.stderr.strip()})"
    )


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt integration test")
def test_verify_gate_does_not_grant_recursive_read_of_the_nix_parent(tmp_path):
    """The verify gate must NOT grant a RECURSIVE read of `/nix`.

    `/nix/store` is the toolchain and must stay readable. `/nix` is a
    different thing: it is the nix installation's state directory, and
    `/nix/var/nix/db` holds the store DATABASE. The verify gate runs
    commands declared by the CANDIDATE's repo (`project_verify.yaml`,
    `package.json` scripts) as the runner user, so this profile is the only
    read boundary for untrusted code.

    A `(subpath "/nix")` entry is a `file-read*` grant, so it permits both
    readdir and read of everything beneath it - a strictly larger surface
    than the toolchain needs. The path-walk EPERM this PR fixes needs only
    the directory ENTRY, which `_ancestor_entries` grants as
    `file-read-metadata`; the recursive grant is not needed for the fix
    either, and it contradicts the invariant that ancestors stay
    metadata-only.

    Measured on this host with the pre-fix list: `ls /nix`, `ls /nix/var`
    and `ls /nix/var/nix/db` all succeed under the verify profile.
    """
    import subprocess

    from src.review.verify_gate import VERIFY_READABLE_PATHS

    executable = sandbox_exec_path()
    assert executable is not None
    profile = tmp_path / "verify.sb"

    write_sandbox_profile(
        profile,
        writable_paths=[tmp_path],
        allow_network=False,
        confine_reads=True,
        readable_paths=list(VERIFY_READABLE_PATHS),
    )
    text = profile.read_text()
    assert '(allow file-read* (subpath "/nix"))' not in text, (
        "the verify gate grants a recursive read of /nix; /nix/var holds the "
        "nix daemon state (profiles, gcroots, the store database) and "
        "candidate-declared verify commands must not be able to read it"
    )

    if not Path("/nix/var").is_dir():
        pytest.skip("/nix/var is not present on this host")

    listed = subprocess.run(
        [executable, "-f", str(profile), "/bin/ls", "/nix/var"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert listed.returncode != 0, (
        "candidate verify commands can LIST /nix/var under the verify gate's "
        f"profile (rc={listed.returncode}: {listed.stdout.strip()[:200]}); "
        "the read surface must stop at /nix/store"
    )


def test_sandbox_exec_is_only_advertised_on_supported_macos():
    path = sandbox_exec_path()
    if sys.platform == "darwin":
        assert path is not None
    else:
        assert path is None


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt integration test")
def test_seatbelt_blocks_network_and_writes_outside_workspace(tmp_path):
    import shutil
    import subprocess

    executable = sandbox_exec_path()
    assert executable is not None
    workspace = Path("/tmp") / f"school-core-seatbelt-{tmp_path.name}"
    outside = Path("/tmp") / f"school-core-seatbelt-outside-{tmp_path.name}"
    workspace.mkdir(exist_ok=True)
    profile = workspace / "sandbox.sb"
    write_sandbox_profile(profile, writable_paths=[workspace], allow_network=False)

    try:
        result = subprocess.run(
            [
                executable, "-f", str(profile), "/bin/bash", "-c",
                "touch inside; touch \"$1\" 2>outside.err; "
                "/usr/bin/curl -sS -m 3 https://example.com 2>network.err",
                "sandbox-test", str(outside),
            ],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert (workspace / "inside").exists()
        assert not outside.exists()
        assert "Operation not permitted" in (workspace / "outside.err").read_text()
        assert "Could not resolve host" in (workspace / "network.err").read_text()
        assert result.returncode != 0
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
        outside.unlink(missing_ok=True)
