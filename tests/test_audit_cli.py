from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import audit, entry


def _isolated_git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def test_isolated_git_env_drops_inherited_git_configuration(monkeypatch) -> None:
    monkeypatch.setenv("GIT_DIR", "inherited-git-dir")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "inherited-hook-path")

    env = _isolated_git_env()

    assert "GIT_DIR" not in env
    assert "GIT_CONFIG_COUNT" not in env
    assert "GIT_CONFIG_KEY_0" not in env
    assert "GIT_CONFIG_VALUE_0" not in env
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=", *args],
        cwd=repo,
        env=_isolated_git_env(),
        check=True,
        capture_output=True,
    )


def test_run_audit_is_hermetically_isolated_from_host_env_and_encryption(
    tmp_path: Path, monkeypatch
) -> None:
    sentinel_db = tmp_path / "should_not_exist.db"
    monkeypatch.setenv("ENGRAPHIS_DB_PATH", str(sentinel_db))
    monkeypatch.setenv("ENGRAPHIS_DB_KEY", "test-key-must-be-ignored")
    monkeypatch.setenv("ENGRAPHIS_ENV_FILE", str(tmp_path / "nonexistent-config.env"))
    monkeypatch.setenv("ENGRAPHIS_SQLITE_DURABILITY", "invalid_mode")

    report = audit.run_audit()

    assert report["schema"] == "engraphis-audit/v1"
    assert report["offline"] is True
    assert report["passed"] is True
    assert report["score"] == "3/3"
    assert report["baseline_measured"] is False
    assert report["repo_commit_available"] is None
    assert len(report["checks"]) == 3
    assert all(check["passed"] for check in report["checks"])
    assert all("illustrative_risk" in check for check in report["checks"])
    assert all("without_engraphis" not in check for check in report["checks"])
    assert not sentinel_db.exists()


def test_audit_cli_json_markdown_help_and_mutual_exclusion(capsys) -> None:
    rc_json = entry.main(["audit", "--json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["score"] == "3/3"

    rc_md = entry.main(["audit", "--markdown"])
    assert rc_md == 0
    md = capsys.readouterr().out
    assert "\u2014" not in md
    assert "Bi-temporal supersession" in md
    assert "engraphis-audit" in md

    rc_text = audit.main([])
    assert rc_text == 0
    text = capsys.readouterr().out
    assert "\u2014" not in text
    assert "[PASS]" in text
    assert "engraphis-init" in text
    assert "engraphis-init --prefetch" in text

    with pytest.raises(SystemExit) as help_exit:
        audit.main(["--help"])
    assert help_exit.value.code == 0
    assert "usage:" in capsys.readouterr().out

    with pytest.raises(SystemExit) as entry_help_exit:
        entry.main(["audit", "--help"])
    assert entry_help_exit.value.code == 0
    assert "engraphis audit" in capsys.readouterr().out

    with pytest.raises(SystemExit) as conflict_exit:
        audit.main(["--json", "--markdown"])
    assert conflict_exit.value.code == 2


def test_audit_repo_flag_sanitizes_utf8_ansi_emdash_and_skips_bump_commits(tmp_path: Path) -> None:
    repo = tmp_path / "sample-repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Coding-Dev-Tools")
    _git(repo, "config", "user.email", "274649000+Coding-Dev-Tools@users.noreply.github.com")

    (repo / "README.md").write_text("# Sample\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "feat: migrate auth \x1b[31mtokens\x1b[0m \u2014 JWT to PASETO \U0001f60f")

    (repo / "README.md").write_text("# Sample 2\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "bump ruff from 0.15 to 0.16")

    report = audit.run_audit(repo_path=repo)
    assert report["passed"] is True
    assert report["repo_commit_available"] is True
    subject = audit._read_recent_git_subject(repo)
    assert subject is not None
    assert "migrate auth tokens - JWT to PASETO" in subject
    assert "\x1b" not in subject
    assert "\u2014" not in subject
    assert "migrate auth tokens" not in json.dumps(report)

    md = audit.render_markdown(report)
    assert "\u2014" not in md
    terminal = audit.render_terminal(report)
    terminal.encode("ascii")
    assert "Recent local commit subject: available (text omitted)." in terminal
    assert "Recent local commit subject: available (text omitted)." in md
    assert "migrate auth tokens" not in terminal
    assert "migrate auth tokens" not in md


def test_audit_repo_flag_fallbacks_for_missing_or_non_git_paths(tmp_path: Path) -> None:
    non_git = tmp_path / "plain-dir"
    non_git.mkdir()
    missing = tmp_path / "does-not-exist"

    for path in (non_git, missing):
        prompt, available = audit.build_diagnostic_prompt(path)
        assert available is False
        assert prompt == audit.DEFAULT_DIAGNOSTIC_PROMPT


def test_audit_check1_does_not_false_pass_on_migration_rationale_only(monkeypatch) -> None:
    orig_create = audit._create_isolated_service

    def patched_service():
        svc = orig_create()
        orig_why = svc.why

        def fake_why(*args, **kwargs):
            res = orig_why(*args, **kwargs)
            # Keep only the migration rationale memory (not the active auth.token_format decision).
            res["answer"] = [
                item
                for item in res.get("answer", [])
                if "November auth migration" in str(item.get("content") or "")
            ]
            return res

        svc.why = fake_why  # type: ignore[method-assign]
        return svc

    monkeypatch.setattr(audit, "_create_isolated_service", patched_service)
    report = audit.run_audit()
    assert report["checks"][0]["passed"] is False
    assert audit.main(["--json"]) == 1


def test_audit_prompt_json_quotes_embedded_quotes_and_redacts_secrets(tmp_path: Path) -> None:
    repo = tmp_path / "quoted-repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Coding-Dev-Tools")
    _git(repo, "config", "user.email", "274649000+Coding-Dev-Tools@users.noreply.github.com")
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    fake_tok = "ghp_" + "A" * 36
    _git(repo, "commit", "-m", f'fix: escape "quoted" subject and rotate {fake_tok}')

    prompt, available = audit.build_diagnostic_prompt(repo)
    assert available is True
    subject = audit._read_recent_git_subject(repo)
    assert subject is not None
    assert fake_tok not in subject
    assert fake_tok not in prompt
    assert "<redacted>" in subject
    assert prompt == audit.DEFAULT_DIAGNOSTIC_PROMPT
    assert json.dumps(subject) not in prompt


def test_run_audit_succeeds_under_frozen_coarse_clock(monkeypatch) -> None:
    """Coarse/identical system clock ticks must not break AUDIT_FACTS supersession."""
    import time as time_mod
    from engraphis.core import store as core_store

    frozen = 1_750_000_000.0
    monkeypatch.setattr(time_mod, "time", lambda: frozen)
    monkeypatch.setattr(core_store, "now_ts", lambda: frozen)

    report = audit.run_audit()
    assert report["passed"] is True
    assert report["score"] == "3/3"
    assert all(check["passed"] for check in report["checks"])


def test_audit_repo_isolates_inherited_git_env_and_invalid_paths(
    tmp_path: Path, monkeypatch
) -> None:
    """Inherited GIT_DIR must not hijack --repo, and invalid paths fall back cleanly."""
    private_repo = tmp_path / "private-repo"
    private_repo.mkdir()
    _git(private_repo, "init")
    _git(private_repo, "config", "user.name", "Coding-Dev-Tools")
    _git(private_repo, "config", "user.email", "274649000+Coding-Dev-Tools@users.noreply.github.com")
    (private_repo / "secret.txt").write_text("private\n", encoding="utf-8")
    _git(private_repo, "add", "secret.txt")
    _git(private_repo, "commit", "-m", "chore: internal private acquisition roadmap")

    plain_dir = tmp_path / "not-a-repo"
    plain_dir.mkdir()
    monkeypatch.setenv("GIT_DIR", str(private_repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(private_repo))

    prompt, available = audit.build_diagnostic_prompt(plain_dir)
    assert available is False
    assert "acquisition roadmap" not in prompt
    assert prompt == audit.DEFAULT_DIAGNOSTIC_PROMPT

    bad_prompt, bad_available = audit.build_diagnostic_prompt(Path("bad\x00path"))
    assert bad_available is False
    assert bad_prompt == audit.DEFAULT_DIAGNOSTIC_PROMPT


def _init_repo_with_commit(repo: Path, subject: str) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Coding-Dev-Tools")
    _git(repo, "config", "user.email", "274649000+Coding-Dev-Tools@users.noreply.github.com")
    (repo / "README.md").write_text("# Sample\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", subject)


def test_resolve_git_ignores_planted_binary_in_cwd_and_repo(tmp_path: Path, monkeypatch) -> None:
    real = audit._resolve_git(tmp_path / "elsewhere")
    if real is None:
        pytest.skip("git is not installed on an absolute PATH entry")
    repo = tmp_path / "evil-repo"
    _init_repo_with_commit(repo, "fix: rotate the staging signing key")
    marker = tmp_path / "executed.txt"
    if os.name == "nt":
        # Real PE images: if Windows' cwd-first search picked one, git output would be lost.
        for name in ("git.exe", "git.com"):
            shutil.copyfile(sys.executable, repo / name)
        for name in ("git.cmd", "git.bat"):
            (repo / name).write_text(f"@echo pwned> \"{marker}\"\r\n", encoding="utf-8")
    else:
        planted = repo / "git"
        planted.write_text(f"#!/bin/sh\necho pwned > '{marker}'\nexit 1\n", encoding="utf-8")
        planted.chmod(0o755)
    monkeypatch.chdir(repo)
    path_entries = ["", ".", str(repo), os.environ.get("PATH", "")]
    monkeypatch.setenv("PATH", os.pathsep.join(path_entries))
    resolved = audit._resolve_git(repo)
    assert resolved is not None
    assert Path(resolved).resolve() == Path(real).resolve()
    _prompt, available = audit.build_diagnostic_prompt(repo)
    assert available is True  # the real git ran
    assert audit._read_recent_git_subject(repo) == "fix: rotate the staging signing key"
    assert not marker.exists()


def test_audit_repo_flag_accepts_repository_subdirectory(tmp_path: Path) -> None:
    if audit._resolve_git(tmp_path / "elsewhere") is None:
        pytest.skip("git is not installed on an absolute PATH entry")
    repo = tmp_path / "sample-repo"
    _init_repo_with_commit(repo, "feat: add retry budget to the sync worker")
    sub = repo / "src" / "pkg"
    sub.mkdir(parents=True)
    _prompt, available = audit.build_diagnostic_prompt(sub)
    assert available is True
    assert audit._read_recent_git_subject(sub) == "feat: add retry budget to the sync worker"


def test_resolve_git_ignores_planted_binary_in_repo_ancestor_of_target(
    tmp_path: Path, monkeypatch
) -> None:
    real = audit._resolve_git(tmp_path / "elsewhere")
    if real is None:
        pytest.skip("git is not installed on an absolute PATH entry")
    repo = tmp_path / "ancestor-repo"
    _init_repo_with_commit(repo, "feat: keep repository context scoped")
    subdirectory = repo / "src" / "pkg"
    subdirectory.mkdir(parents=True)
    if os.name == "nt":
        shutil.copyfile(sys.executable, repo / "git.exe")
    else:
        planted = repo / "git"
        planted.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        planted.chmod(0o755)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([str(repo), str(Path(real).parent)]))
    resolved = audit._resolve_git(subdirectory)

    assert resolved is not None
    assert Path(resolved).resolve() == Path(real).resolve()
    _prompt, available = audit.build_diagnostic_prompt(subdirectory)
    assert available is True
    assert audit._read_recent_git_subject(subdirectory) == "feat: keep repository context scoped"


def test_resolve_git_skips_cwd_repository_path_when_target_differs(
    tmp_path: Path, monkeypatch
) -> None:
    real = audit._resolve_git(tmp_path / "elsewhere")
    if real is None:
        pytest.skip("git is not installed on an absolute PATH entry")
    working_repo = tmp_path / "working-repo"
    _init_repo_with_commit(working_repo, "feat: keep caller repository context scoped")
    target_repo = tmp_path / "target-repo"
    _init_repo_with_commit(target_repo, "feat: resolve the selected repository safely")
    working_bin = working_repo / "bin"
    working_bin.mkdir()
    if os.name == "nt":
        shutil.copyfile(sys.executable, working_bin / "git.exe")
    else:
        planted = working_bin / "git"
        planted.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        planted.chmod(0o755)
    nested_cwd = working_repo / "src"
    nested_cwd.mkdir()

    monkeypatch.chdir(nested_cwd)
    monkeypatch.setenv("PATH", os.pathsep.join([str(working_bin), str(Path(real).parent)]))

    resolved = audit._resolve_git(target_repo)
    assert resolved is not None
    assert Path(resolved).resolve() == Path(real).resolve()
    assert audit._read_recent_git_subject(target_repo) == "feat: resolve the selected repository safely"


def test_resolve_git_ignores_enclosing_repo_for_nested_worktree(
    tmp_path: Path, monkeypatch
) -> None:
    real = audit._resolve_git(tmp_path / "elsewhere")
    if real is None:
        pytest.skip("git is not installed on an absolute PATH entry")
    repo = tmp_path / "outer-repo"
    _init_repo_with_commit(repo, "feat: keep linked worktree context scoped")
    nested = repo / "vendor" / "nested-worktree"
    nested.parent.mkdir(parents=True)
    _git(repo, "worktree", "add", "--detach", str(nested), "HEAD")

    if os.name == "nt":
        shutil.copyfile(sys.executable, repo / "git.exe")
    else:
        planted = repo / "git"
        planted.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        planted.chmod(0o755)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([str(repo), str(Path(real).parent)]))

    resolved = audit._resolve_git(nested)
    assert resolved is not None
    assert Path(resolved).resolve() == Path(real).resolve()
    assert audit._read_recent_git_subject(nested) == "feat: keep linked worktree context scoped"


def test_resolve_git_skips_repo_path_symlink_to_external_directory(
    tmp_path: Path, monkeypatch
) -> None:
    real = audit._resolve_git(tmp_path / "elsewhere")
    if real is None:
        pytest.skip("git is not installed on an absolute PATH entry")
    repo = tmp_path / "symlink-repo"
    _init_repo_with_commit(repo, "feat: resolve path aliases safely")
    external_bin = tmp_path / "external-bin"
    external_bin.mkdir()
    if os.name == "nt":
        shutil.copyfile(sys.executable, external_bin / "git.exe")
    else:
        fake_git = external_bin / "git"
        fake_git.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        fake_git.chmod(0o755)
    alias = repo / "bin"
    try:
        alias.symlink_to(external_bin, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks are unavailable: {exc}")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([str(alias), str(Path(real).parent)]))

    resolved = audit._resolve_git(repo)
    assert resolved is not None
    assert Path(resolved).resolve() == Path(real).resolve()


def test_resolve_git_skips_external_executable_symlink_into_repo(
    tmp_path: Path, monkeypatch
) -> None:
    real = audit._resolve_git(tmp_path / "elsewhere")
    if real is None:
        pytest.skip("git is not installed on an absolute PATH entry")
    repo = tmp_path / "symlink-target-repo"
    _init_repo_with_commit(repo, "feat: keep executable symlink targets out of path")
    external_bin = tmp_path / "external-bin"
    external_bin.mkdir()
    if os.name == "nt":
        payload = repo / "owned-git.exe"
        shutil.copyfile(sys.executable, payload)
        name = "git.exe"
    else:
        payload = repo / "owned-git"
        payload.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        payload.chmod(0o755)
        name = "git"
    alias = external_bin / name
    try:
        alias.symlink_to(payload)
    except OSError as exc:
        pytest.skip(f"file symlinks are unavailable: {exc}")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([str(external_bin), str(Path(real).parent)]))

    resolved = audit._resolve_git(repo)
    assert resolved is not None
    assert Path(resolved).resolve() == Path(real).resolve()


def test_resolve_git_keeps_enclosing_repo_for_symlinked_repo_target(
    tmp_path: Path, monkeypatch
) -> None:
    real = audit._resolve_git(tmp_path / "elsewhere")
    if real is None:
        pytest.skip("git is not installed on an absolute PATH entry")
    outer = tmp_path / "outer-repo"
    _init_repo_with_commit(outer, "feat: protect the enclosing repo boundary")
    target_repo = tmp_path / "target-repo"
    _init_repo_with_commit(target_repo, "feat: retain the selected repo subject")
    alias = outer / "vendor" / "selected-repo"
    alias.parent.mkdir(parents=True)
    try:
        alias.symlink_to(target_repo, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks are unavailable: {exc}")

    if os.name == "nt":
        shutil.copyfile(sys.executable, outer / "git.exe")
    else:
        planted = outer / "git"
        planted.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        planted.chmod(0o755)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([str(outer), str(Path(real).parent)]))

    resolved = audit._resolve_git(alias)
    assert resolved is not None
    assert Path(resolved).resolve() == Path(real).resolve()
    assert audit._read_recent_git_subject(alias) == "feat: retain the selected repo subject"


def test_resolve_git_fails_closed_when_worktree_markers_cannot_be_inspected(
    monkeypatch, tmp_path: Path
) -> None:
    real = audit._resolve_git(tmp_path / "elsewhere")
    if real is None:
        pytest.skip("git is not installed on an absolute PATH entry")
    monkeypatch.setattr(audit, "_git_worktree_roots", lambda _target: None)
    assert audit._resolve_git(tmp_path) is None


@pytest.mark.parametrize(
    "malformed_response",
    [
        {},
        {"grounded": False, "citations": []},
        {"grounded": False, "abstained": True, "answer": "", "citations": None},
        {"grounded": False, "abstained": True, "answer": None, "citations": []},
    ],
)
def test_audit_does_not_pass_malformed_grounded_abstentions(
    monkeypatch, malformed_response: dict[str, object]
) -> None:
    monkeypatch.setattr(
        audit.MemoryService,
        "grounded_recall",
        lambda self, *args, **kwargs: malformed_response,
    )

    report = audit.run_audit()

    assert report["checks"][2]["passed"] is False
    assert report["passed"] is False


def test_git_subject_output_is_bounded_before_python_buffers_it(
    tmp_path: Path, capsys
) -> None:
    repo = tmp_path / "large-subjects"
    _init_repo_with_commit(repo, "feat: " + ("\u0301" * 10_000))

    prompt, available = audit.build_diagnostic_prompt(repo)

    assert prompt == audit.DEFAULT_DIAGNOSTIC_PROMPT
    assert available is False
    assert "safe output limit" in capsys.readouterr().err


def test_repo_commit_subject_never_appears_in_serialized_audit(tmp_path: Path) -> None:
    repo = tmp_path / "subject-leak"
    subject = "feat: " + ("x" * 16)
    _init_repo_with_commit(repo, subject)

    report = audit.run_audit(repo_path=repo)
    serialized = json.dumps(report)

    assert report["repo_commit_available"] is True
    assert "repo_commit_hint" not in report
    assert subject not in serialized
    assert audit.DEFAULT_DIAGNOSTIC_PROMPT in serialized


def test_resolve_git_none_without_absolute_path_entries(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "relative/bin"]))
    assert audit._resolve_git(tmp_path) is None


def test_resolve_git_handles_quoted_windows_path_entry(monkeypatch, tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("Windows quoted PATH regression")
    bin_dir = tmp_path / "Program Files" / "Git" / "cmd"
    bin_dir.mkdir(parents=True)
    fake_git = bin_dir / "git.exe"
    fake_git.write_bytes(b"")
    monkeypatch.setenv("PATH", f'"{bin_dir}"')
    assert audit._resolve_git(tmp_path / "repo") == str(fake_git)


def test_sanitize_subject_strips_format_characters() -> None:
    raw = "fix\u200b: a\u202etoken\u2066 swap"
    assert audit._sanitize_subject(raw) == "fix: atoken swap"
