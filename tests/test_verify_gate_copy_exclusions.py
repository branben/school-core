"""Regression: the scratch copy must skip media assets and tool caches.

Measured 2026-12-31 on sound-royale-ny: the gate's scratch copy is 4.2 GB, of
which `backend/media` is 1.5 GB -- 1,340 MB of it in just 307 `.mp3` files.
Typecheck, lint and test commands do not read audio assets, and the gate already
skips `.git`, `.venv`, `.envit` and `.agents` on exactly that stated ground
(`verify_gate.py:196-207`).

The exclusion keys on EXTENSION, never on `.gitignore`: this repo gitignores
live source (`backend/gaia/*.py`, `scripts/*.sh`), so an ignore-file-based policy
would silently stop verifying code. The failure direction here is a loud failing
check, not a silent pass.
"""

from pathlib import Path

import src.review.verify_gate as verify_gate


def _make_repo_with_media(root: Path) -> Path:
    repo = root / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.ts").write_text("export const a = 1\n")
    # A source file whose NAME contains a media word must survive: the
    # exclusion keys on the extension, not on a substring of the name.
    (repo / "src" / "audio.ts").write_text("export const b = 2\n")
    (repo / "media").mkdir()
    (repo / "media" / "song.mp3").write_bytes(b"\x00" * 2048)
    (repo / "media" / "note.wav").write_bytes(b"\x00" * 1024)
    (repo / ".cocoindex_code").mkdir()
    (repo / ".cocoindex_code" / "index.bin").write_bytes(b"\x00" * 4096)
    (repo / "package.json").write_text('{"name":"x","scripts":{"lint":"true"}}\n')
    return repo


def test_media_and_tool_caches_are_not_copied_but_source_is(monkeypatch, tmp_path):
    repo = _make_repo_with_media(tmp_path)
    captured = {}

    def fake_run(command, **kwargs):
        cwd = Path(kwargs["cwd"])
        captured["mp3"] = (cwd / "media" / "song.mp3").exists()
        captured["wav"] = (cwd / "media" / "note.wav").exists()
        captured["cocoindex"] = (cwd / ".cocoindex_code" / "index.bin").exists()
        # Controls: the copy must still carry what the checks actually read.
        captured["ts"] = (cwd / "src" / "a.ts").exists()
        captured["audio_named_ts"] = (cwd / "src" / "audio.ts").exists()
        output = "__SCHOOL_VERIFY_START_0__\n__SCHOOL_VERIFY_END_0__0\n"
        return verify_gate.subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(verify_gate, "_find_nix", lambda: "/usr/bin/true")
    monkeypatch.setattr(verify_gate, "sandbox_exec_path", lambda: "/usr/bin/true")
    monkeypatch.setattr(verify_gate.subprocess, "run", fake_run)
    monkeypatch.setattr(verify_gate, "_flake_ref", lambda _: tmp_path)
    monkeypatch.setattr(
        verify_gate, "_discover_commands", lambda *a, **k: [{"cmd": "true", "cwd": "."}]
    )
    (tmp_path / "flake.nix").write_text("{}\n")
    contract = verify_gate.freeze_verification_contract(repo)

    result = verify_gate.run_verify_gate(repo, flake_path=tmp_path, trusted_contract=contract)

    assert result["passed"] is True
    assert captured == {
        "mp3": False,
        "wav": False,
        "cocoindex": False,
        "ts": True,
        "audio_named_ts": True,
    }
    # Exclusion is not deletion: the original repo keeps its assets.
    assert (repo / "media" / "song.mp3").is_file()
    assert (repo / ".cocoindex_code" / "index.bin").is_file()
    # The saving is the point: 7,168 bytes of payload must not be copied.
    assert result["telemetry"]["copied_bytes"] < 1024
