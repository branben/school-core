"""Worktree GC tests — pin the fail-closed janitor boundary.

The janitor's one job: remove ONLY provably-dead worktrees. Every test here
encodes a way a careless GC could destroy work. The None/fail-closed contract
is the thing under test.
"""

import subprocess

import pytest

from src.tools.worktree_gc import (
    ACTION_KEEP,
    ACTION_PRUNE,
    ACTION_REMOVE,
    EPHEMERAL_MIN_AGE_HOURS,
    WorktreeEntry,
    decide,
    grace_for,
    is_ephemeral,
    parse_worktree_list,
)


def _e(**kw) -> WorktreeEntry:
    return WorktreeEntry(path="/w/x", **kw)


class TestEphemeralFamily:
    """Automated per-run scratch worktrees (the teacher-* dispatch family) leak
    a workspace every run, because the human 48h 'fresh work' grace keeps them
    forever. They are scratch BY CONSTRUCTION - a dispatch creates one per run -
    so the grace is the wrong policy for them. Every OTHER rail still applies:
    they are only reaped when clean, merged and unattended.
    """

    BASE = {"is_main": False, "dirty": False, "merged": True, "age_hours": 100.0,
            "active": False, "git_ok": True}

    def test_detected_by_directory_name(self):
        assert is_ephemeral(WorktreeEntry(path="/w/teacher-cto-branben__sound-royale-ny-4")) is True

    def test_detected_by_branch_name(self):
        assert is_ephemeral(
            WorktreeEntry(path="/w/x", branch="branben/teacher-coo-a-2")
        ) is True

    def test_a_human_worktree_is_not_ephemeral(self):
        assert is_ephemeral(WorktreeEntry(path="/w/my-feature")) is False

    def test_grace_is_shorter_for_the_family(self):
        assert grace_for(WorktreeEntry(path="/w/teacher-cto-x"), 48.0) == EPHEMERAL_MIN_AGE_HOURS
        assert grace_for(WorktreeEntry(path="/w/my-feature"), 48.0) == 48.0

    def test_young_ephemeral_is_reaped_where_a_human_worktree_is_kept(self):
        """The exact leak: 3 minutes old. Same facts, different family."""
        young = {**self.BASE, "age_hours": 0.05}
        e = WorktreeEntry(path="/w/teacher-cto-x")
        assert decide(e, **young)[0] == ACTION_KEEP          # human grace
        assert decide(
            e, **{**young, "min_age_hours": grace_for(e, 48.0)}
        )[0] == ACTION_REMOVE

    def test_the_family_still_obeys_every_safety_rail(self):
        """Never weaken the rails to fix a leak: dirty / unmerged / active / None."""
        e = WorktreeEntry(path="/w/teacher-cto-x")
        g = {"min_age_hours": grace_for(e, 48.0)}
        for override in (
            {"dirty": True},
            {"merged": False},
            {"active": True},
            {"age_hours": None},
            {"git_ok": False},
            {"is_main": True},
        ):
            action, reason = decide(e, **{**self.BASE, **g, **override})
            assert action == ACTION_KEEP, f"{override} must KEEP, got {action} ({reason})"


class TestParseWorktreeList:
    def test_parses_porcelain_v1(self):
        text = (
            "worktree /repo\nHEAD abc1111\nbranch refs/heads/main\n\n"
            "worktree /w/a\nHEAD abc2222\nbranch refs/heads/feat/a\n\n"
            "worktree /w/b\nHEAD abc3333\nprunable\n\n"
            "worktree /w/c\nbranch refs/heads/x\nlocked\n\n"
            "worktree /w/d\nbare\n\n"
        )
        es = parse_worktree_list(text)
        assert [e.path for e in es] == ["/repo", "/w/a", "/w/b", "/w/c", "/w/d"]
        by_path = {e.path: e for e in es}
        assert by_path["/repo"].branch == "main"
        assert by_path["/w/b"].prunable is True
        assert by_path["/w/c"].locked is True
        assert by_path["/w/d"].bare is True

    def test_empty_text(self):
        assert parse_worktree_list("") == []


class TestDecide:
    """decide() with all facts explicit — the pure contract."""

    BASE = dict(is_main=False, dirty=False, merged=True, age_hours=100.0,
                active=False, git_ok=True)

    def test_removes_provably_dead(self):
        action, reason = decide(_e(), **self.BASE)
        assert action == ACTION_REMOVE
        assert "clean" in reason

    def test_prunable_wins_over_everything(self):
        action, _ = decide(_e(prunable=True), **self.BASE)
        assert action == ACTION_PRUNE

    def test_never_touches_main_bare_locked(self):
        cases = [(_e(bare=True), {}), (_e(), dict(is_main=True)),
                 (_e(locked=True), {})]
        for e, kw in cases:
            action, reason = decide(e, **{**self.BASE, **kw})
            assert action == ACTION_KEEP
            assert "never touched" in reason or "bare" in reason

    def _decide(self, **overrides):
        return decide(_e(), **{**self.BASE, **overrides})

    def test_dirty_keeps(self):
        action, reason = self._decide(dirty=True)
        assert action == ACTION_KEEP
        assert "uncommitted" in reason

    def test_unmerged_keeps(self):
        action, reason = self._decide(merged=False)
        assert action == ACTION_KEEP
        assert "not fully merged" in reason

    def test_young_keeps(self):
        action, reason = self._decide(age_hours=1.0)
        assert action == ACTION_KEEP
        assert "grace" in reason

    def test_active_keeps(self):
        action, reason = self._decide(active=True)
        assert action == ACTION_KEEP
        assert "live process" in reason

    def test_none_facts_fail_closed(self):
        # every unverifiable fact → KEEP, the fail-closed contract
        for kw in [dict(dirty=None), dict(merged=None), dict(age_hours=None),
                   dict(git_ok=False)]:
            action, _ = self._decide(**kw)
            assert action == ACTION_KEEP, kw

    def test_boundary_exactly_at_grace_is_removable(self):
        action, _ = self._decide(age_hours=48.0)
        assert action == ACTION_REMOVE

    def test_dirty_beats_merged(self):
        """Order matters: dirty worktree that is also merged must KEEP."""
        action, reason = self._decide(dirty=True, merged=True)
        assert action == ACTION_KEEP
        assert "uncommitted" in reason


class TestDecideOrdering:
    def test_locked_prunable_priority(self):
        # prunable beats locked (prune is safe even if locked flag stale)
        action, _ = decide(_e(prunable=True, locked=True),
                           **TestDecide.BASE)
        assert action == ACTION_PRUNE


# ── gather_facts / sweep integration (light, with fakes) ────────────────────

class FakeRunner:
    """Routes canned responses by command prefix."""

    def __init__(self, responses: dict[tuple, subprocess.CompletedProcess]):
        self.responses = responses
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        key = tuple(cmd[:4])
        return self.responses.get(key, subprocess.CompletedProcess(cmd, 1, "", "no fake"))


class TestGatherFacts:
    def _wt(self, tmp_path):
        wt = tmp_path / "wt"
        wt.mkdir()
        (wt / ".git").write_text("gitdir: /elsewhere\n")
        return wt

    def test_clean_merged_old_inactive(self, tmp_path):
        import time as _t
        wt = self._wt(tmp_path)
        old = _t.time() - 100 * 3600
        import os
        os.utime(wt, (old, old))
        os.utime(wt / ".git", (old, old))
        fake = FakeRunner({
            ("git", "-C", str(wt), "status"): subprocess.CompletedProcess(
                [], 0, "", ""),
            ("git", "-C", str(wt), "merge-base"): subprocess.CompletedProcess(
                [], 0, "", ""),
        })
        from src.tools.worktree_gc import gather_facts
        facts = gather_facts(
            tmp_path / "repo", WorktreeEntry(path=str(wt)),
            now=_t.time(), live_paths=set(), run=fake)
        assert facts["dirty"] is False
        assert facts["merged"] is True
        assert facts["age_hours"] >= 48
        assert facts["active"] is False
        assert facts["git_ok"] is True

    def test_status_failure_fails_closed(self, tmp_path):
        wt = self._wt(tmp_path)
        fake = FakeRunner({
            ("git", "-C", str(wt), "status"): subprocess.CompletedProcess(
                [], 128, "", "fatal: not a working tree"),
        })
        from src.tools.worktree_gc import gather_facts
        facts = gather_facts(
            tmp_path / "repo", WorktreeEntry(path=str(wt)),
            now=0, live_paths=set(), run=fake)
        assert facts["git_ok"] is False

    def test_active_cwd_inside_keeps(self, tmp_path):
        import time as _t, os
        wt = self._wt(tmp_path)
        old = _t.time() - 100 * 3600
        os.utime(wt, (old, old))
        os.utime(wt / ".git", (old, old))
        fake = FakeRunner({
            ("git", "-C", str(wt), "status"): subprocess.CompletedProcess(
                [], 0, "", ""),
            ("git", "-C", str(wt), "merge-base"): subprocess.CompletedProcess(
                [], 0, "", ""),
        })
        from src.tools.worktree_gc import gather_facts
        facts = gather_facts(
            tmp_path / "repo", WorktreeEntry(path=str(wt)),
            now=_t.time(), live_paths={str(wt.resolve())}, run=fake)
        assert facts["active"] is True

    def test_live_cwds_none_means_unknown_fails_closed(self, tmp_path):
        """live_paths=None (lsof failed) must yield active=None, not False."""
        import time as _t
        wt = self._wt(tmp_path)
        fake = FakeRunner({
            ("git", "-C", str(wt), "status"): subprocess.CompletedProcess(
                [], 0, "", ""),
            ("git", "-C", str(wt), "merge-base"): subprocess.CompletedProcess(
                [], 0, "", ""),
        })
        from src.tools.worktree_gc import gather_facts, decide
        facts = gather_facts(
            tmp_path / "repo", WorktreeEntry(path=str(wt)),
            now=_t.time(), live_paths=None, run=fake)
        assert facts["active"] is None
        action, reason = decide(
            WorktreeEntry(path=str(wt)),
            is_main=False, dirty=facts["dirty"], merged=facts["merged"],
            age_hours=100.0, active=facts["active"], git_ok=facts["git_ok"])
        assert action == ACTION_KEEP


class TestUnlaunchableBinaries:
    def test_run_never_raises_on_missing_binary(self):
        from src.tools.worktree_gc import _run
        r = _run(["/nonexistent/binary-xyz", "arg"])
        assert r.returncode != 0
        assert "unlaunchable" in r.stderr

    def test_git_failure_degrades_to_keep(self, tmp_path):
        """Every git probe returning failure → git_ok False → KEEP, no crash."""
        wt = TestGatherFacts()._wt(tmp_path)
        fake = FakeRunner({})  # every lookup misses → returncode 1
        from src.tools.worktree_gc import gather_facts
        facts = gather_facts(
            tmp_path / "repo", WorktreeEntry(path=str(wt)),
            now=0, live_paths=set(), run=fake)
        assert facts["git_ok"] is False


class TestHungProbe:
    """A probe that never returns must degrade to KEEP, not wedge the sweep.

    Measured 2026-12-31: the hourly worktree-gc LaunchAgent was wedged 2d21h
    with 0.09s of CPU, blocked on a `git status --porcelain` child, and wrote no
    log line for 70h — because _run had no timeout and launchd's
    StartCalendarInterval never respawns a process that never exits. A hang is
    not a failure: it is the ABSENCE of an answer, so without a bound this
    module's documented "every unverifiable condition fails CLOSED to KEEP"
    contract cannot be honoured.
    """

    def test_hung_git_status_fails_closed_to_keep(self, tmp_path, monkeypatch):
        """END-TO-END: a `git status` that never returns → git_ok False → KEEP.

        Uses a real `git` stub that hangs, so the whole _run → gather_facts →
        decide chain runs against a genuinely hung probe, with NO timeout
        injected by the caller — the bound must come from _run itself.
        """
        import os
        import src.tools.worktree_gc as gc

        # Shrink the module's default bound so the test is fast. raising=False
        # so an UNPATCHED module fails on the assertion, not on the fixture.
        monkeypatch.setattr(gc, "PROBE_TIMEOUT_SECONDS", 2, raising=False)

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        fake_git = bin_dir / "git"
        fake_git.write_text("#!/bin/sh\nsleep 5\n")
        fake_git.chmod(0o755)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = str(bin_dir) + os.pathsep + old_path
        try:
            wt = tmp_path / "wt"
            wt.mkdir()
            (wt / ".git").write_text("gitdir: /elsewhere\n")

            facts = gc.gather_facts(
                tmp_path / "repo", WorktreeEntry(path=str(wt)),
                now=0, live_paths=set())
            assert facts["git_ok"] is False, (
                "a hung git status must read as a FAILED probe, not a clean one")
            action, reason = gc.decide(
                WorktreeEntry(path=str(wt)),
                is_main=False, dirty=facts["dirty"], merged=facts["merged"],
                age_hours=facts["age_hours"], active=facts["active"],
                git_ok=facts["git_ok"])
            assert action == ACTION_KEEP
            assert "fail closed" in reason
        finally:
            os.environ["PATH"] = old_path

    def test_every_probe_gets_a_bound_by_default(self, monkeypatch):
        """No probe may run unbounded — the default must be present and finite."""
        import src.tools.worktree_gc as gc

        seen = {}

        def fake_run(cmd, **kw):
            seen["timeout"] = kw.get("timeout")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(gc.subprocess, "run", fake_run)
        gc._run(["git", "status"])
        assert seen["timeout"] is not None, "probe ran unbounded"
        assert seen["timeout"] == gc.PROBE_TIMEOUT_SECONDS
        assert seen["timeout"] > 0

    def test_a_hung_command_is_bounded_and_its_child_killed(self):
        """A real hang, really bounded: `sleep 30` must not take 30s."""
        import time as _t
        import src.tools.worktree_gc as gc

        started = _t.time()
        r = gc._run(["sleep", "30"], timeout=0.5)
        elapsed = _t.time() - started
        assert elapsed < 10, f"probe was not bounded (took {elapsed:.1f}s)"
        assert r.returncode != 0
        assert "timed out" in r.stderr
        assert "unlaunchable" not in r.stderr, (
            "a timeout is not an unlaunchable binary — they need different words")

    def test_a_timeout_and_a_missing_binary_do_not_share_a_returncode(self):
        """Two different diagnoses must not collapse into one signal."""
        import src.tools.worktree_gc as gc

        timed_out = gc._run(["sleep", "30"], timeout=0.5)
        unlaunchable = gc._run(["/nonexistent/binary-xyz"])
        assert timed_out.returncode == gc.RETURNCODE_TIMEOUT
        assert unlaunchable.returncode == gc.RETURNCODE_UNLAUNCHABLE
        assert timed_out.returncode != unlaunchable.returncode
        # both must still be non-zero, or gather_facts would treat them as success
        assert timed_out.returncode != 0 and unlaunchable.returncode != 0

    def test_mutating_git_calls_get_the_long_bound(self, tmp_path):
        """MAJOR-1: `worktree remove`/`prune` MUTATE state. Killing one at the
        PROBE bound leaves a PARTIALLY DELETED directory that git then reports
        as dirty, so the janitor KEEPs that entry — possibly forever — which is
        the exact rot this module exists to prevent. They must still be bounded
        (an unbounded mutation re-creates the wedge), just not tightly.

        This drives the REAL sweep call sites, not _run in isolation.
        """
        import src.tools.worktree_gc as gc

        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        live = tmp_path / "wt"
        live.mkdir()
        (live / ".git").write_text("gitdir: /elsewhere\n")
        gone = tmp_path / "gone"

        listing = (
            f"worktree {live}\nHEAD {'a' * 40}\nbranch refs/heads/feat\n\n"
            f"worktree {gone}\nHEAD {'b' * 40}\n"
            f"prunable gitdir file points to non-existent location\n\n"
        )
        seen = []

        def recording_run(cmd, **kw):
            seen.append((list(cmd), kw.get("timeout")))
            if "worktree" in cmd and "list" in cmd:
                return subprocess.CompletedProcess(cmd, 0, listing, "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        gc.sweep(repo, apply=True, min_age_hours=-1, run=recording_run)

        mutations = [(c, t) for c, t in seen if "prune" in c or "remove" in c]
        kinds = sorted({"prune" if "prune" in c else "remove" for c, _ in mutations})
        assert kinds == ["prune", "remove"], (
            f"sweep did not exercise both mutating calls (got {kinds}); "
            f"this test would then pass without pinning anything")
        for c, t in mutations:
            assert t == gc.MUTATION_TIMEOUT_SECONDS, (
                f"{c} got bound {t}, not the mutation bound")
        assert gc.MUTATION_TIMEOUT_SECONDS > gc.PROBE_TIMEOUT_SECONDS

    def test_our_own_kill_is_not_logged_as_a_git_refusal(self, tmp_path):
        """A removal WE killed must not read as 'git refused' — that was the
        whole point of separating the diagnoses."""
        import src.tools.worktree_gc as gc

        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        live = tmp_path / "wt"
        live.mkdir()
        (live / ".git").write_text("gitdir: /elsewhere\n")
        listing = f"worktree {live}\nHEAD {'a' * 40}\nbranch refs/heads/feat\n\n"

        def killed_run(cmd, **kw):
            if "worktree" in cmd and "list" in cmd:
                return subprocess.CompletedProcess(cmd, 0, listing, "")
            if "remove" in cmd:
                return subprocess.CompletedProcess(
                    cmd, gc.RETURNCODE_TIMEOUT, "", "timed out after 900.0s")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        result = gc.sweep(repo, apply=True, min_age_hours=-1, run=killed_run)
        joined = " | ".join(result.errors)
        assert "KILLED by our own" in joined, joined
        assert "refused" not in joined, (
            "our own kill must not be reported as a git refusal: " + joined)
