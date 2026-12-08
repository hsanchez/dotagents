import json
import os
import shutil
import tomllib
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event

import pytest
from helpers import make_lock_stale, make_manifest_stale, write_compiled_manifest

import dotagents.runtime as runtime_module
from dotagents.assets import asset_root
from dotagents.compiler import BuildGroup, BuildManifest
from dotagents.doctor import doctor
from dotagents.errors import DotagentsError
from dotagents.lockfile import (
  DEFAULT_AUTONOMY_LEVEL,
  LockedAsset,
  LockedLink,
  backup_fingerprint,
  read_lock,
  sha256_file,
  write_lock,
)
from dotagents.manifest import SyncEntry
from dotagents.runtime import (
  BackupRecord,
  OperationLog,
  add_provider,
  build_context,
  capability_compiled_groups,
  copy_file,
  effective_skills,
  expected_managed_policy_content,
  init_runtime,
  merge_autonomy_fragment,
  migrate_legacy_backup,
  remove_locked_asset,
  remove_provider,
  resolve_within_root,
  restore_backup,
  restore_runtime_backup,
  rollback_created_backups,
  runtime_destination,
  set_provider_autonomy,
  set_rule_languages,
  sync_existing,
  sync_runtime,
  uninstall_existing,
  update_existing,
)


def write_fixture_asset_root(root: Path) -> Path:
  """A minimal asset root with one provider entry that is scope="global" only.

  Unlike every real provider entry, this fixture has no repo-scope sibling at
  all for the same destination, proving scope filtering handles that shape
  without depending on a real provider (e.g. Antigravity) ever using it.
  """
  root.mkdir()
  (root / "rules").mkdir()
  (root / "rules" / "rules.md").write_text("shared rules\n", encoding="utf-8")
  (root / "skills" / "dotagents-discovery").mkdir(parents=True)
  (root / "skills" / "dotagents-discovery" / "SKILL.md").write_text(
    "# Dotagents Skill Discovery\n", encoding="utf-8"
  )
  (root / "fixture").mkdir()
  (root / "fixture" / "fixture-global-only.txt").write_text("fixture content", encoding="utf-8")
  (root / "agents.toml").write_text(
    """
version = 1

[providers]

[providers.fixture]
sync = [
  { source = "fixture/fixture-global-only.txt", destination = ".fixture/only-global.txt", scope = "global" }
]
""",
    encoding="utf-8",
  )
  return root


def write_source_checkout(root: Path) -> Path:
  assets = asset_root()
  root.mkdir()
  (root / "pyproject.toml").write_text(
    '[project]\nname = "dotagents"\nversion = "0.0.0"\n', encoding="utf-8"
  )
  for name in (
    "agents.toml",
    "agy",
    "claude",
    "codex",
    "copilot",
    "gemini",
    "hooks",
    "presets",
    "rules",
    "scripts",
    "skills",
  ):
    source = assets / name
    destination = root / name
    if source.is_dir():
      shutil.copytree(source, destination)
    else:
      shutil.copy2(source, destination)
  return root


def test_self_host_keeps_source_scripts_regular_and_persists_mode(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)

  init_runtime(source_checkout, ("claude",), self_host=True)

  source_script = source_checkout / "scripts" / "review-code"
  runtime_script = source_checkout / ".agents" / "scripts" / "review-code"
  runtime_lock = read_lock(source_checkout / ".agents" / "dotagents.lock")
  assert source_script.is_file()
  assert not source_script.is_symlink()
  assert runtime_script.is_file()
  assert not runtime_script.is_symlink()
  assert runtime_lock.self_host is True
  for script_name in ("simplify-code", "gh-issue", "memlog", "review-branch", "review-code"):
    source_script = source_checkout / "scripts" / script_name
    runtime_script = source_checkout / ".agents" / "scripts" / script_name
    assert source_script.is_file()
    assert not source_script.is_symlink()
    assert runtime_script.is_file()
    assert not runtime_script.is_symlink()
    assert source_script.read_bytes() == runtime_script.read_bytes()
    assert not any(link.destination == f"scripts/{script_name}" for link in runtime_lock.links)

  sync_existing(source_checkout)
  update_existing(source_checkout)
  assert not source_script.is_symlink()
  assert doctor(source_checkout).passed


def test_self_host_backs_up_and_uninstalls_preexisting_runtime_files(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)
  (source_checkout / ".agents").mkdir()
  (source_checkout / ".agents" / "legacy.txt").write_text("legacy runtime\n", encoding="utf-8")
  (source_checkout / ".rules").write_text("human rules\n", encoding="utf-8")
  (source_checkout / "AGENTS.md").write_text("human agents\n", encoding="utf-8")

  init_runtime(source_checkout, ("claude",), self_host=True)

  assert (source_checkout / ".agents.bak" / "legacy.txt").read_text(encoding="utf-8") == (
    "legacy runtime\n"
  )
  assert (source_checkout / ".rules.bak").read_text(encoding="utf-8") == "human rules\n"
  assert (source_checkout / "AGENTS.md.bak").read_text(encoding="utf-8") == "human agents\n"
  lock = read_lock(source_checkout / ".agents" / "dotagents.lock")
  assert lock.runtime_backup == ".agents.bak"
  assert lock.runtime_backup_fingerprint is not None

  uninstall_existing(source_checkout)

  assert (source_checkout / ".agents" / "legacy.txt").read_text(encoding="utf-8") == (
    "legacy runtime\n"
  )
  assert (source_checkout / ".rules").read_text(encoding="utf-8") == "human rules\n"
  assert (source_checkout / "AGENTS.md").read_text(encoding="utf-8") == "human agents\n"
  assert not (source_checkout / ".agents.bak").exists()
  assert not (source_checkout / ".rules.bak").exists()
  assert not (source_checkout / "AGENTS.md.bak").exists()


def test_self_host_restores_preexisting_correct_provider_symlinks(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)
  (source_checkout / ".rules").write_text("human rules\n", encoding="utf-8")
  for name in ("AGENTS.md", "CLAUDE.md", "CODEX.md"):
    (source_checkout / name).symlink_to(".rules")

  init_runtime(source_checkout, ("claude", "codex"), self_host=True)

  for name in ("AGENTS.md", "CLAUDE.md", "CODEX.md"):
    backup = source_checkout / f"{name}.bak"
    assert backup.is_symlink()
    assert backup.readlink() == Path(".rules")
    assert (source_checkout / name).is_symlink()
    assert (source_checkout / name).readlink() == Path(".rules")

  uninstall_existing(source_checkout)

  for name in ("AGENTS.md", "CLAUDE.md", "CODEX.md"):
    restored = source_checkout / name
    assert restored.is_symlink()
    assert restored.readlink() == Path(".rules")
    assert not (source_checkout / f"{name}.bak").exists()


def test_self_host_uninstall_preserves_changed_runtime_instead_of_restoring_over_it(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)
  (source_checkout / ".agents").mkdir()
  (source_checkout / ".agents" / "legacy.txt").write_text("legacy runtime\n", encoding="utf-8")

  init_runtime(source_checkout, ("claude",), self_host=True)
  (source_checkout / ".agents" / "scripts" / "review-code").write_text(
    "maintainer changes\n", encoding="utf-8"
  )

  operation_log = uninstall_existing(source_checkout)

  assert (source_checkout / ".agents" / "scripts" / "review-code").read_text(
    encoding="utf-8"
  ) == "maintainer changes\n"
  assert (source_checkout / ".agents.bak" / "legacy.txt").exists()
  assert any("still contains managed or changed files" in line for line in operation_log.lines)


def test_self_host_rejects_preexisting_runtime_backup(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)
  (source_checkout / ".agents").mkdir()
  (source_checkout / ".agents" / "legacy.txt").write_text("legacy runtime\n", encoding="utf-8")
  (source_checkout / ".agents.bak").mkdir()

  with pytest.raises(DotagentsError, match="backup already exists"):
    init_runtime(source_checkout, ("claude",), self_host=True)

  assert (source_checkout / ".agents" / "legacy.txt").read_text(encoding="utf-8") == (
    "legacy runtime\n"
  )


def test_self_host_dry_run_does_not_move_preexisting_runtime_files(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)
  (source_checkout / ".agents").mkdir()
  (source_checkout / ".agents" / "legacy.txt").write_text("legacy runtime\n", encoding="utf-8")
  (source_checkout / ".rules").write_text("human rules\n", encoding="utf-8")

  operation_log = init_runtime(source_checkout, ("claude",), dry_run=True, self_host=True)

  assert (source_checkout / ".agents" / "legacy.txt").exists()
  assert (source_checkout / ".rules").read_text(encoding="utf-8") == "human rules\n"
  assert not (source_checkout / ".agents.bak").exists()
  assert not (source_checkout / ".rules.bak").exists()
  assert any("would back up .agents" in line for line in operation_log.lines)

  init_runtime(source_checkout, ("claude",), self_host=True)
  uninstall_log = uninstall_existing(source_checkout, dry_run=True)

  assert any("would restore .agents.bak -> .agents" in line for line in uninstall_log.lines)
  assert (source_checkout / ".agents" / "dotagents.lock").exists()


def test_self_host_uninstall_skips_tampered_runtime_backup(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)
  (source_checkout / ".agents").mkdir()
  (source_checkout / ".agents" / "legacy.txt").write_text("legacy runtime\n", encoding="utf-8")

  init_runtime(source_checkout, ("claude",), self_host=True)
  (source_checkout / ".agents.bak" / "legacy.txt").write_text("tampered\n", encoding="utf-8")

  operation_log = uninstall_existing(source_checkout)

  assert not (source_checkout / ".agents" / "scripts" / "review-code").exists()
  assert (source_checkout / ".agents.bak" / "legacy.txt").read_text(encoding="utf-8") == (
    "tampered\n"
  )
  assert any("backup fingerprint mismatch .agents.bak" in line for line in operation_log.lines)


def test_self_host_uninstall_skips_symlinked_runtime_directory(tmp_path: Path) -> None:
  destination = tmp_path / ".agents"
  target = tmp_path / "target"
  target.mkdir()
  (target / "keep.txt").write_text("keep\n", encoding="utf-8")
  destination.symlink_to(target, target_is_directory=True)
  backup = tmp_path / ".agents.bak"
  backup.mkdir()
  (backup / "legacy.txt").write_text("legacy\n", encoding="utf-8")

  operation_log = OperationLog()
  restore_runtime_backup(tmp_path, backup, destination, operation_log, backup_fingerprint(backup))

  assert destination.is_symlink()
  assert (target / "keep.txt").exists()
  assert backup.exists()
  assert any("still contains managed or changed files" in line for line in operation_log.lines)


def test_init_runtime_rejects_source_checkout_without_self_host(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)

  with pytest.raises(DotagentsError, match="requires the maintainer-only --self-host option"):
    init_runtime(source_checkout, ("claude",))

  assert not (source_checkout / ".agents").exists()


def test_sync_runtime_rejects_source_checkout_without_self_host(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)

  with pytest.raises(DotagentsError, match="requires the maintainer-only --self-host option"):
    sync_existing(source_checkout)

  assert not (source_checkout / ".agents").exists()


def test_update_runtime_rejects_source_checkout_without_self_host(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)

  with pytest.raises(DotagentsError, match="requires the maintainer-only --self-host option"):
    update_existing(source_checkout)

  assert not (source_checkout / ".agents").exists()


def test_existing_runtime_rejects_self_host_lock_in_consumer_repository(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  lock_path = tmp_path / ".agents" / "dotagents.lock"
  lock_path.write_text(
    lock_path.read_text(encoding="utf-8").replace(
      "generated_at =", "self_host = true\ngenerated_at =", 1
    ),
    encoding="utf-8",
  )

  with pytest.raises(DotagentsError, match="lockfile self_host=true is only valid"):
    sync_existing(Path.cwd())

  result = doctor(Path.cwd())
  assert not result.passed
  assert (
    "runtime: error: lockfile self_host=true is only valid when targeting the dotagents source checkout"
    in result.lines
  )


def test_self_host_provider_operations_preserve_mode(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)

  init_runtime(source_checkout, ("claude",), self_host=True)
  add_provider(source_checkout, "codex")
  remove_provider(source_checkout, "codex")

  lock = read_lock(source_checkout / ".agents" / "dotagents.lock")
  assert lock.self_host is True
  assert lock.providers == ("claude",)
  assert not (source_checkout / "scripts" / "review-code").is_symlink()


def test_doctor_reports_self_host_source_drift(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)
  init_runtime(source_checkout, ("claude",), self_host=True)

  source_script = source_checkout / "scripts" / "review-code"
  source_script.write_text(
    source_script.read_text(encoding="utf-8") + "\nchanged\n", encoding="utf-8"
  )

  result = doctor(source_checkout)

  assert not result.passed
  assert "source differs from runtime: scripts/review-code" in result.lines


def test_init_dry_run_does_not_write_runtime(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)

  operation_log = init_runtime(Path.cwd(), ("claude",), dry_run=True)

  assert not (tmp_path / ".agents").exists()
  assert "would create .agents" in operation_log.lines


def test_init_creates_managed_runtime_without_harness_internals(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)

  init_runtime(Path.cwd(), ("claude", "copilot"))

  assert (tmp_path / ".agents" / "dotagents.lock").exists()
  assert (tmp_path / ".agents" / "skills" / "audit").is_dir()
  assert (tmp_path / ".agents" / "skills" / "clarify").is_dir()
  assert (tmp_path / ".agents" / "skills" / "council").is_dir()
  assert (tmp_path / ".agents" / "skills" / "create-pr").is_dir()
  assert (tmp_path / ".agents" / "skills" / "cross-critique").is_dir()
  assert (tmp_path / ".agents" / "skills" / "git-guardrails").is_dir()
  assert (tmp_path / ".agents" / "skills" / "handoff").is_dir()
  assert (tmp_path / ".agents" / "skills" / "research").is_dir()
  assert (tmp_path / ".agents" / "skills" / "resume-handoff").is_dir()
  assert not (tmp_path / ".agents" / "skills" / "review-saga").exists()
  assert not (tmp_path / ".agents" / "skills" / "saga").exists()
  assert (tmp_path / ".agents" / "skills" / "startup").is_dir()
  assert (tmp_path / ".agents" / "skills" / "dotagents-discovery").is_dir()
  assert (tmp_path / ".agents" / "skills" / "unpack").is_dir()
  assert (tmp_path / ".agents" / "providers" / "copilot" / "review.prompt.md").exists()
  assert not (tmp_path / ".agents" / "agent").exists()
  assert not (tmp_path / ".agents" / "README.md").exists()
  assert not (tmp_path / "skills").exists()
  assert (tmp_path / "AGENTS.md").is_symlink()
  assert (tmp_path / "scripts" / "review-code").is_symlink()
  assert (tmp_path / ".agents" / "skills" / "council" / "scripts" / "run-agents").exists()
  assert (tmp_path / ".claude" / "commands").is_symlink()
  assert (tmp_path / ".claude" / "commands").readlink() == Path("../.agents/scripts")
  assert (tmp_path / ".claude" / "skills").is_symlink()
  assert (tmp_path / ".claude" / "skills").readlink() == Path("../.agents/skills")
  assert (tmp_path / ".claude" / "hooks" / "session-start.sh").is_symlink()
  assert (tmp_path / ".github" / "hooks" / "dotagents-discovery.json").is_symlink()
  assert not (tmp_path / ".github" / "hooks" / "block-dangerous-git").exists()
  runtime_lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  link_destinations = {link.destination for link in runtime_lock.links}
  assert "AGENTS.md" in link_destinations
  assert "CLAUDE.md" in link_destinations
  assert ".claude/skills" in link_destinations
  assert "skills" not in link_destinations
  assert ".github/copilot-instructions.md" in link_destinations


def test_init_at_global_root_skips_repo_only_provider_entries(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))

  init_runtime(tmp_path, ("copilot",))

  assert not (tmp_path / ".github").exists()


def test_init_at_global_root_applies_global_scope_entries(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))

  init_runtime(tmp_path, ("claude",))

  assert (tmp_path / ".claude" / "CLAUDE.md").is_symlink()
  assert not (tmp_path / "CLAUDE.md").exists()
  runtime_lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  link_destinations = {link.destination for link in runtime_lock.links}
  assert ".claude/CLAUDE.md" in link_destinations
  assert "CLAUDE.md" not in link_destinations


def test_init_at_global_root_copies_scripts_without_symlinking_out(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))

  init_runtime(tmp_path, ("claude",))

  assert (tmp_path / ".agents" / "scripts" / "review-code").exists()
  assert not (tmp_path / "scripts").exists()


def test_init_at_global_root_logs_path_guidance(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))

  operation_log = init_runtime(tmp_path, ("claude",))

  assert f"add to PATH: {tmp_path / '.agents' / 'scripts'}" in operation_log.lines


def test_init_at_repo_root_does_not_apply_global_only_entries(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)

  operation_log = init_runtime(Path.cwd(), ("claude",))

  assert (tmp_path / "CLAUDE.md").is_symlink()
  assert not (tmp_path / ".claude" / "CLAUDE.md").exists()
  assert not any("add to PATH" in line for line in operation_log.lines)


def test_build_context_is_global_for_home_root(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))

  context = build_context(tmp_path, ("claude",))

  assert context.is_global
  assert context.repo_root == tmp_path.resolve()
  assert context.runtime_dir == tmp_path.resolve() / ".agents"


def test_build_context_is_not_global_for_arbitrary_root(tmp_path: Path) -> None:
  context = build_context(tmp_path, ("claude",))

  assert not context.is_global


def test_init_applies_both_scope_entries_at_global_scope(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))

  init_runtime(tmp_path, ("claude",))

  assert (tmp_path / ".claude" / "commands").readlink() == Path("../.agents/scripts")
  assert (tmp_path / ".claude" / "skills").readlink() == Path("../.agents/skills")
  assert (tmp_path / ".claude" / "settings.json").is_symlink()


def test_sync_applies_synthetic_global_only_entry_with_no_repo_sibling(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))
  fixture_assets = write_fixture_asset_root(tmp_path / "fixture-assets")
  monkeypatch.setattr("dotagents.runtime.asset_root", lambda: fixture_assets)

  init_runtime(tmp_path, ("fixture",))

  destination = tmp_path / ".fixture" / "only-global.txt"
  assert destination.is_symlink()
  assert destination.read_text(encoding="utf-8") == "fixture content"


def test_sync_skips_synthetic_global_only_entry_at_repo_scope(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  fixture_assets = write_fixture_asset_root(tmp_path / "fixture-assets")
  monkeypatch.setattr("dotagents.runtime.asset_root", lambda: fixture_assets)

  init_runtime(Path.cwd(), ("fixture",))

  assert not (tmp_path / ".fixture").exists()


def test_repo_scoped_and_global_scoped_runs_do_not_cross_contaminate_lockfiles(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  home_root = tmp_path / "home"
  home_root.mkdir()
  repo_root = tmp_path / "repo"
  repo_root.mkdir()
  monkeypatch.setenv("HOME", str(home_root))

  init_runtime(home_root, ("claude",))
  init_runtime(repo_root, ("claude", "copilot"))

  home_lock = read_lock(home_root / ".agents" / "dotagents.lock")
  repo_lock = read_lock(repo_root / ".agents" / "dotagents.lock")

  assert home_lock.providers == ("claude",)
  assert repo_lock.providers == ("claude", "copilot")
  assert not (home_root / ".github").exists()
  assert (repo_root / ".github" / "copilot-instructions.md").is_symlink()

  uninstall_existing(home_root)

  assert not (home_root / ".agents").exists()
  assert (repo_root / ".agents" / "dotagents.lock").exists()
  assert (repo_root / "CLAUDE.md").is_symlink()


def test_init_materializes_explicit_opt_in_skills(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  (tmp_path / "Skillfile").write_text("skill saga\nskill review-saga\n", encoding="utf-8")

  init_runtime(Path.cwd(), ("claude",))

  assert (tmp_path / ".agents" / "skills" / "saga").is_dir()
  assert (tmp_path / ".agents" / "skills" / "review-saga").is_dir()


def test_capability_compiled_groups_uses_single_manifest_snapshot(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  manifest_path = tmp_path / ".agents" / "build" / "manifest.json"
  manifest_path.parent.mkdir(parents=True)
  manifest_path.write_text("{}", encoding="utf-8")
  build_group = BuildGroup(
    id="skill:generated",
    compiler="template",
    output_prefix=".agents/skills/generated",
    artifacts=(),
    sources=(),
  )
  build_manifest = BuildManifest(artifacts=(), sources=(), groups=(build_group,))
  calls = 0

  def read_build_manifest_once(path: Path) -> BuildManifest:
    nonlocal calls
    calls += 1
    if calls > 1:
      raise AssertionError("build manifest read more than once")
    return build_manifest

  monkeypatch.setattr(runtime_module, "read_build_manifest", read_build_manifest_once)

  groups = capability_compiled_groups(tmp_path)

  assert calls == 1
  assert groups[0].id == "skill:generated"
  assert groups[0].compiler == "template"
  assert groups[0].output_prefix == ".agents/skills/generated"


def test_effective_skills_fails_loudly_when_required_asset_missing(tmp_path: Path) -> None:
  # A required skill's asset directory missing from the package is a broken
  # or incomplete package -- it must fail compilation, not silently produce
  # a valid-looking runtime with the skill quietly absent.
  broken_assets = tmp_path / "broken-assets"
  (broken_assets / "skills").mkdir(parents=True)

  with pytest.raises(DotagentsError, match="dotagents-discovery"):
    effective_skills(broken_assets, ())


def test_effective_skills_passes_selection_through_unchanged(tmp_path: Path) -> None:
  assets = tmp_path / "assets"
  (assets / "skills" / "dotagents-discovery").mkdir(parents=True)
  (assets / "skills" / "other").mkdir(parents=True)

  assert effective_skills(assets, ("other",)) == ("other",)
  assert effective_skills(assets, ()) == ()


def test_dotagents_discovery_survives_sync_with_no_skillfile(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  assert (tmp_path / ".agents" / "skills" / "dotagents-discovery").is_dir()

  sync_existing(Path.cwd())

  assert (tmp_path / ".agents" / "skills" / "dotagents-discovery").is_dir()


def test_dotagents_discovery_survives_sync_with_preset_skillfile(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  (tmp_path / "Skillfile").write_text("use dev\n", encoding="utf-8")
  init_runtime(Path.cwd(), ("claude",))
  assert (tmp_path / ".agents" / "skills" / "dotagents-discovery").is_dir()

  sync_existing(Path.cwd())

  assert (tmp_path / ".agents" / "skills" / "dotagents-discovery").is_dir()


def test_dotagents_discovery_survives_update(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  assert (tmp_path / ".agents" / "skills" / "dotagents-discovery").is_dir()

  update_existing(Path.cwd())

  assert (tmp_path / ".agents" / "skills" / "dotagents-discovery").is_dir()


def test_dotagents_discovery_survives_preset_change(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  (tmp_path / "Skillfile").write_text("use safety\n", encoding="utf-8")
  init_runtime(Path.cwd(), ("claude",))
  assert (tmp_path / ".agents" / "skills" / "dotagents-discovery").is_dir()

  (tmp_path / "Skillfile").write_text("use full\n", encoding="utf-8")
  sync_existing(Path.cwd())

  assert (tmp_path / ".agents" / "skills" / "dotagents-discovery").is_dir()


def test_dotagents_discovery_removed_cleanly_on_uninstall(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  assert (tmp_path / ".agents" / "skills" / "dotagents-discovery").is_dir()

  uninstall_existing(Path.cwd())

  assert not (tmp_path / ".agents").exists()
  assert not (tmp_path / ".claude" / "hooks" / "session-start.sh").exists()


def test_init_materializes_only_skillfile_selection(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  (tmp_path / "Skillfile").write_text("skill research\n", encoding="utf-8")

  init_runtime(Path.cwd(), ("claude", "copilot"))

  assert (tmp_path / ".agents" / "skills" / "research").is_dir()
  assert not (tmp_path / ".agents" / "skills" / "git-guardrails").exists()
  assert not (tmp_path / ".github" / "hooks" / "block-dangerous-git").exists()
  assert not (tmp_path / ".claude" / "hooks" / "block-dangerous-git").exists()
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  # A Skillfile is explicit, opt-in control -- omitting dotagents-discovery
  # here is respected the same as omitting any other skill, not overridden.
  assert lock.skills == ("research",)
  assert lock.skillfile_sha256 is not None


def test_sync_reconciles_manual_skillfile_edit(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  skillfile = tmp_path / "Skillfile"
  skillfile.write_text("skill research\n", encoding="utf-8")
  init_runtime(Path.cwd(), ("claude",))

  skillfile.write_text("use safety\n", encoding="utf-8")

  before_sync = doctor(Path.cwd())
  assert not before_sync.passed
  assert (
    "Skillfile: selection differs from lockfile; run: dotagents sync "
    "(or uv run dotagents sync for a project dependency)"
  ) in before_sync.lines

  sync_existing(Path.cwd())

  assert not (tmp_path / ".agents" / "skills" / "research").exists()
  assert (tmp_path / ".agents" / "skills" / "git-guardrails").is_dir()
  assert doctor(Path.cwd()).passed


def test_sync_locks_compiled_build_manifest_and_artifacts(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  write_compiled_manifest(
    tmp_path,
    {".agents/skills/generated/SKILL.md": "# generated\n"},
  )

  operation_log = sync_existing(Path.cwd())

  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assets = {asset.destination: asset for asset in lock.assets}
  assert ".agents/build/manifest.json" in assets
  assert ".agents/skills/generated/SKILL.md" in assets
  assert assets[".agents/skills/generated/SKILL.md"].source.startswith("compiled:")
  assert "ok .agents/build/manifest.json" in operation_log.lines
  assert "ok .agents/skills/generated/SKILL.md" in operation_log.lines
  assert doctor(Path.cwd()).passed


def test_sync_rejects_changed_compiled_artifact(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  write_compiled_manifest(
    tmp_path,
    {".agents/skills/generated/SKILL.md": "# generated\n"},
  )
  (tmp_path / ".agents" / "skills" / "generated" / "SKILL.md").write_text(
    "changed\n", encoding="utf-8"
  )

  with pytest.raises(DotagentsError, match="compiled artifact changed since build manifest"):
    sync_existing(Path.cwd())


def test_sync_rejects_missing_manifest_when_lock_has_compiled_artifacts(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  write_compiled_manifest(
    tmp_path,
    {".agents/skills/generated/SKILL.md": "# generated\n"},
  )
  sync_existing(Path.cwd())

  (tmp_path / ".agents" / "build" / "manifest.json").unlink()

  with pytest.raises(DotagentsError, match="compiled build manifest missing"):
    sync_existing(Path.cwd())

  assert (tmp_path / ".agents" / "skills" / "generated" / "SKILL.md").exists()


def test_sync_does_not_mutate_runtime_when_compiled_artifact_changed(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  write_compiled_manifest(
    tmp_path,
    {".agents/skills/generated/SKILL.md": "# generated\n"},
  )
  sync_existing(Path.cwd())
  lock_before = read_lock(tmp_path / ".agents" / "dotagents.lock")

  (tmp_path / ".agents" / "agents.toml").unlink()
  (tmp_path / ".agents" / "skills" / "generated" / "SKILL.md").write_text(
    "changed\n", encoding="utf-8"
  )

  with pytest.raises(DotagentsError, match="compiled artifact changed since build manifest"):
    sync_existing(Path.cwd())

  assert not (tmp_path / ".agents" / "agents.toml").exists()
  lock_after = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock_after.generated_at == lock_before.generated_at


def test_sync_rejects_compiled_artifact_outside_agents(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  write_compiled_manifest(
    tmp_path,
    {"README.md": "# generated\n"},
  )

  with pytest.raises(DotagentsError, match="compiled artifact must be under .agents"):
    sync_existing(Path.cwd())


def test_sync_rejects_compiled_artifact_conflicting_with_selected_skill(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  write_compiled_manifest(
    tmp_path,
    {".agents/skills/research/SKILL.md": "# generated\n"},
  )

  with pytest.raises(DotagentsError, match="compiled artifact conflicts with managed skill"):
    sync_existing(Path.cwd())


def test_sync_rejects_compiled_artifact_destination_collision(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  write_compiled_manifest(
    tmp_path,
    {".agents/agents.toml": "# generated\n"},
  )

  with pytest.raises(DotagentsError, match="managed asset destination collision"):
    sync_existing(Path.cwd())


def test_uninstall_removes_locked_compiled_artifacts(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  write_compiled_manifest(
    tmp_path,
    {".agents/skills/generated/SKILL.md": "# generated\n"},
  )
  sync_existing(Path.cwd())

  uninstall_existing(Path.cwd())

  assert not (tmp_path / ".agents").exists()


def test_doctor_reports_skillfile_hash_drift(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  skillfile = tmp_path / "Skillfile"
  skillfile.write_text("skill research\n", encoding="utf-8")
  init_runtime(Path.cwd(), ("claude",))

  skillfile.write_text("# comment changed\nskill research\n", encoding="utf-8")

  result = doctor(Path.cwd())

  assert not result.passed
  assert (
    "Skillfile: changed since lockfile; run: dotagents sync "
    "(or uv run dotagents sync for a project dependency)"
  ) in result.lines


def test_init_locked_rejects_skillfile_hash_drift(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  skillfile = tmp_path / "Skillfile"
  skillfile.write_text("skill research\n", encoding="utf-8")
  init_runtime(Path.cwd(), ("claude",))
  skillfile.write_text("# comment changed\nskill research\n", encoding="utf-8")

  with pytest.raises(DotagentsError, match="Skillfile changed since lockfile"):
    init_runtime(Path.cwd(), ("claude",), locked=True)


def test_sync_locked_rejects_missing_lockfile(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  (tmp_path / "Skillfile").write_text("use safety\n", encoding="utf-8")

  with pytest.raises(DotagentsError, match="cannot sync --locked"):
    sync_existing(Path.cwd(), locked=True)


def test_doctor_reports_changed_managed_asset(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)

  init_runtime(Path.cwd(), ("claude",))
  managed_script = tmp_path / ".agents" / "scripts" / "review-code"
  managed_script.write_text("changed\n", encoding="utf-8")

  result = doctor(Path.cwd())

  assert not result.passed
  assert "runtime changed: .agents/scripts/review-code" in result.lines


def test_rules_local_is_composed_into_generated_rules(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  (tmp_path / ".rules.local").write_text("Use project-specific guidance.\n", encoding="utf-8")

  init_runtime(Path.cwd(), ("claude",))

  rules = (tmp_path / ".rules").read_text(encoding="utf-8")
  assert "Local repo rules from .rules.local" in rules
  assert "Use project-specific guidance." in rules


@pytest.mark.parametrize("command", ["init", "sync", "update"])
def test_runtime_rejects_symlinked_local_rules(tmp_path: Path, command: str) -> None:
  repo_root = tmp_path / "repo"
  repo_root.mkdir()
  external_file = tmp_path / "outside.md"
  external_file.write_text("Outside the repository.\n", encoding="utf-8")
  rules_path = repo_root / ".rules"
  if command != "init":
    init_runtime(repo_root, ("claude",))
  original_rules = rules_path.read_bytes() if rules_path.exists() else None
  (repo_root / ".rules.local").symlink_to(external_file)

  with pytest.raises(DotagentsError, match="symlinked local rules file"):
    if command == "init":
      init_runtime(repo_root, ("claude",))
    elif command == "sync":
      sync_existing(repo_root)
    else:
      update_existing(repo_root)

  if original_rules is None:
    assert not rules_path.exists()
  else:
    assert rules_path.read_bytes() == original_rules


def test_init_backs_up_existing_non_symlink_and_creates_link(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("CLAUDE.md").write_text("human-owned\n", encoding="utf-8")

  init_runtime(Path.cwd(), ("claude",))

  assert (tmp_path / "AGENTS.md").is_symlink()
  assert (tmp_path / "CLAUDE.md").is_symlink()
  assert (tmp_path / "CLAUDE.md.bak").read_text(encoding="utf-8") == "human-owned\n"


def test_init_records_backup_path_in_lockfile(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("CLAUDE.md").write_text("human-owned\n", encoding="utf-8")

  init_runtime(Path.cwd(), ("claude",))

  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  claude_link = next(link for link in lock.links if link.destination == "CLAUDE.md")
  assert claude_link.backup == "CLAUDE.md.bak"


def test_init_backs_up_pre_existing_directory_before_linking(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  skills = tmp_path / ".claude" / "skills"
  skills.mkdir(parents=True)
  (skills / "user-skill.md").write_text("user-owned\n", encoding="utf-8")

  init_runtime(Path.cwd(), ("claude",))

  assert (tmp_path / ".claude" / "skills").is_symlink()
  assert (tmp_path / ".claude" / "skills.bak" / "user-skill.md").read_text(
    encoding="utf-8"
  ) == "user-owned\n"
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  skills_link = next(link for link in lock.links if link.destination == ".claude/skills")
  assert skills_link.backup_fingerprint == backup_fingerprint(tmp_path / ".claude" / "skills.bak")

  uninstall_existing(Path.cwd())

  assert (tmp_path / ".claude" / "skills" / "user-skill.md").read_text(
    encoding="utf-8"
  ) == "user-owned\n"


def test_uninstall_restores_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.chdir(tmp_path)
  Path("CLAUDE.md").write_text("human-owned\n", encoding="utf-8")
  init_runtime(Path.cwd(), ("claude",))

  uninstall_existing(Path.cwd())

  assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8") == "human-owned\n"
  assert not (tmp_path / "CLAUDE.md.bak").exists()


def test_init_dry_run_logs_would_back_up_without_moving(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("CLAUDE.md").write_text("human-owned\n", encoding="utf-8")

  operation_log = init_runtime(Path.cwd(), ("claude",), dry_run=True)

  assert not (tmp_path / "CLAUDE.md.bak").exists()
  assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8") == "human-owned\n"
  assert any("would back up" in line and "CLAUDE.md" in line for line in operation_log.lines)


def test_init_raises_when_backup_file_already_exists(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("CLAUDE.md").write_text("human-owned\n", encoding="utf-8")
  Path("CLAUDE.md.bak").write_text("pre-existing backup\n", encoding="utf-8")

  with pytest.raises(DotagentsError, match="backup already exists"):
    init_runtime(Path.cwd(), ("claude",))


def test_init_rolls_back_earlier_backup_when_a_later_entry_fails(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("CLAUDE.md").write_text("human-owned claude notes\n", encoding="utf-8")
  (tmp_path / ".claude").mkdir()
  Path(".claude/skills").write_text("blocks the skills symlink\n", encoding="utf-8")
  Path(".claude/skills.bak").write_text("unrelated colliding backup\n", encoding="utf-8")

  with pytest.raises(DotagentsError, match="backup already exists"):
    init_runtime(Path.cwd(), ("claude",))

  assert not Path("CLAUDE.md").is_symlink()
  assert Path("CLAUDE.md").read_text(encoding="utf-8") == "human-owned claude notes\n"
  assert not Path("CLAUDE.md.bak").exists()
  assert not (tmp_path / ".agents" / "dotagents.lock").exists()

  Path(".claude/skills.bak").unlink()
  init_runtime(Path.cwd(), ("claude",))

  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  claude_link = next(link for link in lock.links if link.destination == "CLAUDE.md")
  assert claude_link.backup == "CLAUDE.md.bak"
  assert claude_link.backup_fingerprint is not None
  assert Path("CLAUDE.md.bak").read_text(encoding="utf-8") == "human-owned claude notes\n"


def test_init_global_records_rules_backup_in_lockfile(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))
  (tmp_path / ".rules").write_text("human-owned rules\n", encoding="utf-8")

  init_runtime(tmp_path, ("claude",))

  assert (tmp_path / ".rules.bak").read_text(encoding="utf-8") == "human-owned rules\n"
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.rules_backup == ".rules.bak"


def test_uninstall_restores_global_rules_backup(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))
  (tmp_path / ".rules").write_text("human-owned rules\n", encoding="utf-8")
  init_runtime(tmp_path, ("claude",))

  uninstall_existing(tmp_path)

  assert (tmp_path / ".rules").read_text(encoding="utf-8") == "human-owned rules\n"
  assert not (tmp_path / ".rules.bak").exists()


@pytest.mark.parametrize("original_rules", [None, "Personal rules\n"])
def test_global_language_change_preserves_only_original_rules(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, original_rules: str | None
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))
  rules_path = tmp_path / ".rules"
  if original_rules is not None:
    rules_path.write_text(original_rules, encoding="utf-8")
  init_runtime(tmp_path, ("claude",))

  preview = set_rule_languages(tmp_path, ("rust",), dry_run=True)
  assert preview.planned_backups == []
  set_rule_languages(tmp_path, ("rust",))
  assert "# Rust coding guidelines" in rules_path.read_text(encoding="utf-8")
  lock = read_lock(tmp_path / ".agents/dotagents.lock")

  uninstall_existing(tmp_path)

  assert not (tmp_path / ".rules.bak").exists()
  if original_rules is None:
    assert lock.rules_backup is None
    assert not rules_path.exists()
  else:
    assert lock.rules_backup == ".rules.bak"
    assert rules_path.read_text(encoding="utf-8") == original_rules


def test_sync_preserves_rules_backup_across_unrelated_changes(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))
  (tmp_path / ".rules").write_text("human-owned rules\n", encoding="utf-8")
  init_runtime(tmp_path, ("claude",))

  sync_existing(tmp_path)

  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.rules_backup == ".rules.bak"
  assert (tmp_path / ".rules.bak").read_text(encoding="utf-8") == "human-owned rules\n"


def test_sync_rewrites_rules_content_after_backup_already_tracked(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))
  (tmp_path / ".rules").write_text("human-owned rules\n", encoding="utf-8")
  init_runtime(tmp_path, ("claude",))

  (tmp_path / ".rules.local").write_text("new local guidance\n", encoding="utf-8")
  sync_existing(tmp_path)

  assert "new local guidance" in (tmp_path / ".rules").read_text(encoding="utf-8")
  assert (tmp_path / ".rules.bak").read_text(encoding="utf-8") == "human-owned rules\n"
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.rules_backup == ".rules.bak"


def test_uninstall_restores_rules_backup_when_rules_already_missing(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))
  (tmp_path / ".rules").write_text("human-owned rules\n", encoding="utf-8")
  init_runtime(tmp_path, ("claude",))
  (tmp_path / ".rules").unlink()

  uninstall_existing(tmp_path)

  assert (tmp_path / ".rules").read_text(encoding="utf-8") == "human-owned rules\n"
  assert not (tmp_path / ".rules.bak").exists()


def test_init_does_not_adopt_unrelated_preexisting_rules_backup(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))
  (tmp_path / ".rules.bak").write_text("unrelated stray backup\n", encoding="utf-8")

  init_runtime(tmp_path, ("claude",))

  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.rules_backup is None
  assert (tmp_path / ".rules.bak").read_text(encoding="utf-8") == "unrelated stray backup\n"


def test_init_backs_up_existing_symlink_pointing_elsewhere_and_creates_link(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("elsewhere.md").write_text("unrelated file\n", encoding="utf-8")
  Path("CLAUDE.md").symlink_to("elsewhere.md")

  init_runtime(Path.cwd(), ("claude",))

  assert (tmp_path / "CLAUDE.md").is_symlink()
  assert os.readlink(tmp_path / "CLAUDE.md") != "elsewhere.md"
  backup = tmp_path / "CLAUDE.md.bak"
  assert backup.is_symlink()
  assert os.readlink(backup) == "elsewhere.md"


def test_init_backs_up_broken_symlink_and_creates_link(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("CLAUDE.md").symlink_to("does-not-exist.md")

  init_runtime(Path.cwd(), ("claude",))

  assert (tmp_path / "CLAUDE.md").is_symlink()
  backup = tmp_path / "CLAUDE.md.bak"
  assert backup.is_symlink()
  assert os.readlink(backup) == "does-not-exist.md"


def test_init_records_backup_path_in_lockfile_for_replaced_symlink(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("elsewhere.md").write_text("unrelated file\n", encoding="utf-8")
  Path("CLAUDE.md").symlink_to("elsewhere.md")

  init_runtime(Path.cwd(), ("claude",))

  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  claude_link = next(link for link in lock.links if link.destination == "CLAUDE.md")
  assert claude_link.backup == "CLAUDE.md.bak"


def test_uninstall_restores_backup_for_replaced_symlink(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("elsewhere.md").write_text("unrelated file\n", encoding="utf-8")
  Path("CLAUDE.md").symlink_to("elsewhere.md")
  init_runtime(Path.cwd(), ("claude",))

  uninstall_existing(Path.cwd())

  assert os.readlink(tmp_path / "CLAUDE.md") == "elsewhere.md"
  assert not (tmp_path / "CLAUDE.md.bak").exists()


def test_uninstall_restores_backup_symlink_pointing_outside_root(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  repo = tmp_path / "repo"
  repo.mkdir()
  outside = tmp_path / "outside"
  outside.mkdir()
  external_notes = outside / "notes.md"
  external_notes.write_text("my external notes\n", encoding="utf-8")
  monkeypatch.chdir(repo)
  Path("CLAUDE.md").symlink_to(external_notes)
  init_runtime(Path.cwd(), ("claude",))

  uninstall_existing(Path.cwd())

  assert os.readlink(repo / "CLAUDE.md") == str(external_notes)
  assert not (repo / "CLAUDE.md.bak").exists()


def test_init_records_backup_fingerprint_in_lockfile(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("CLAUDE.md").write_text("human-owned\n", encoding="utf-8")

  init_runtime(Path.cwd(), ("claude",))

  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  claude_link = next(link for link in lock.links if link.destination == "CLAUDE.md")
  assert claude_link.backup_fingerprint == f"sha256:{sha256_file(tmp_path / 'CLAUDE.md.bak')}"


def test_init_records_symlink_backup_fingerprint_in_lockfile(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("elsewhere.md").write_text("unrelated file\n", encoding="utf-8")
  Path("CLAUDE.md").symlink_to("elsewhere.md")

  init_runtime(Path.cwd(), ("claude",))

  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  claude_link = next(link for link in lock.links if link.destination == "CLAUDE.md")
  assert claude_link.backup_fingerprint == "symlink:elsewhere.md"


def test_init_global_records_rules_backup_fingerprint_in_lockfile(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))
  (tmp_path / ".rules").write_text("human-owned rules\n", encoding="utf-8")

  init_runtime(tmp_path, ("claude",))

  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.rules_backup_fingerprint == f"sha256:{sha256_file(tmp_path / '.rules.bak')}"


def test_init_does_not_adopt_unrelated_preexisting_link_backup(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("CLAUDE.md.bak").write_text("unrelated stray backup\n", encoding="utf-8")

  init_runtime(Path.cwd(), ("claude",))

  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  claude_link = next(link for link in lock.links if link.destination == "CLAUDE.md")
  assert claude_link.backup is None
  assert claude_link.backup_fingerprint is None
  assert (tmp_path / "CLAUDE.md.bak").read_text(encoding="utf-8") == "unrelated stray backup\n"


def test_uninstall_skips_restoring_link_backup_with_tampered_fingerprint(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("CLAUDE.md").write_text("human-owned\n", encoding="utf-8")
  init_runtime(Path.cwd(), ("claude",))
  expected_fingerprint = f"sha256:{sha256_file(tmp_path / 'CLAUDE.md.bak')}"
  (tmp_path / "CLAUDE.md.bak").write_text("tampered content\n", encoding="utf-8")
  actual_fingerprint = f"sha256:{sha256_file(tmp_path / 'CLAUDE.md.bak')}"

  operation_log = uninstall_existing(Path.cwd())

  assert (tmp_path / "CLAUDE.md.bak").read_text(encoding="utf-8") == "tampered content\n"
  assert not (tmp_path / "CLAUDE.md").exists()
  assert any(
    f"fingerprint mismatch CLAUDE.md.bak; expected {expected_fingerprint}, "
    f"found {actual_fingerprint}" in line
    for line in operation_log.lines
  )


def test_uninstall_skips_external_symlink_for_locked_asset(
  tmp_path: Path,
) -> None:
  outside = tmp_path / "outside.txt"
  outside.write_text("outside\n", encoding="utf-8")
  asset = tmp_path / "managed.txt"
  asset.symlink_to(outside)
  operation_log = OperationLog()

  removed = remove_locked_asset(tmp_path, asset, "unused", operation_log)

  assert not removed
  assert asset.is_symlink()
  assert any("skip unexpected managed.txt" in line for line in operation_log.lines)


def test_uninstall_skips_restoring_rules_backup_with_tampered_fingerprint(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))
  (tmp_path / ".rules").write_text("human-owned rules\n", encoding="utf-8")
  init_runtime(tmp_path, ("claude",))
  expected_fingerprint = f"sha256:{sha256_file(tmp_path / '.rules.bak')}"
  (tmp_path / ".rules.bak").write_text("tampered rules\n", encoding="utf-8")
  actual_fingerprint = f"sha256:{sha256_file(tmp_path / '.rules.bak')}"

  operation_log = uninstall_existing(tmp_path)

  assert (tmp_path / ".rules.bak").read_text(encoding="utf-8") == "tampered rules\n"
  assert not (tmp_path / ".rules").exists()
  assert any(
    f"fingerprint mismatch .rules.bak; expected {expected_fingerprint}, "
    f"found {actual_fingerprint}" in line
    for line in operation_log.lines
  )


def test_restore_backup_rejects_directory_at_backup_path(tmp_path: Path) -> None:
  destination = tmp_path / "CLAUDE.md"
  backup_path = tmp_path / "CLAUDE.md.bak"
  backup_path.mkdir()
  (backup_path / "not-a-backup.txt").write_text("payload", encoding="utf-8")
  operation_log = OperationLog()

  restore_backup(tmp_path, backup_path, destination, operation_log)

  assert backup_path.is_dir()
  assert not destination.exists()
  assert any("not a file or symlink" in line for line in operation_log.lines)


def test_uninstall_rejects_directory_swapped_for_link_backup(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("CLAUDE.md").write_text("human-owned\n", encoding="utf-8")
  init_runtime(Path.cwd(), ("claude",))
  backup = tmp_path / "CLAUDE.md.bak"
  backup.unlink()
  backup.mkdir()

  operation_log = uninstall_existing(Path.cwd())

  assert backup.is_dir()
  assert not (tmp_path / "CLAUDE.md").exists()
  assert any("not a file or symlink" in line for line in operation_log.lines)


def test_restore_backup_accepts_directory_created_as_a_backup(
  tmp_path: Path,
) -> None:
  destination = tmp_path / "skills"
  backup_path = tmp_path / "skills.bak"
  backup_path.mkdir()
  (backup_path / "user-skill.md").write_text("payload", encoding="utf-8")
  operation_log = OperationLog()
  expected_fingerprint = backup_fingerprint(backup_path)

  restore_backup(tmp_path, backup_path, destination, operation_log, expected_fingerprint)

  assert destination.is_dir()
  assert (destination / "user-skill.md").read_text(encoding="utf-8") == "payload"


def test_restore_backup_skips_changed_directory_backup(tmp_path: Path) -> None:
  destination = tmp_path / "skills"
  backup_path = tmp_path / "skills.bak"
  backup_path.mkdir()
  (backup_path / "original.md").write_text("original", encoding="utf-8")
  expected_fingerprint = backup_fingerprint(backup_path)
  (backup_path / "original.md").write_text("changed", encoding="utf-8")
  actual_fingerprint = backup_fingerprint(backup_path)
  operation_log = OperationLog()

  restore_backup(tmp_path, backup_path, destination, operation_log, expected_fingerprint)

  assert backup_path.is_dir()
  assert not destination.exists()
  assert any(
    f"fingerprint mismatch skills.bak; expected {expected_fingerprint}, "
    f"found {actual_fingerprint}" in line
    for line in operation_log.lines
  )


def test_restore_backup_rechecks_fingerprint_immediately_before_rename(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Simulates a race: the backup is swapped after the first fingerprint check passes but
  before the rename. The second (pre-rename) check must catch the swap rather than trusting
  the now-stale first result.
  """
  destination = tmp_path / "CLAUDE.md"
  backup_path = tmp_path / "CLAUDE.md.bak"
  backup_path.write_text("original content\n", encoding="utf-8")
  expected_fingerprint = backup_fingerprint(backup_path)
  operation_log = OperationLog()

  real_backup_fingerprint = backup_fingerprint
  call_count = 0

  def fingerprint_and_swap_after_first_call(path: Path) -> str:
    nonlocal call_count
    call_count += 1
    result = real_backup_fingerprint(path)
    if call_count == 1:
      path.write_text("swapped content\n", encoding="utf-8")
    return result

  monkeypatch.setattr(runtime_module, "backup_fingerprint", fingerprint_and_swap_after_first_call)

  restore_backup(tmp_path, backup_path, destination, operation_log, expected_fingerprint)

  assert call_count == 2
  assert not destination.exists()
  assert backup_path.read_text(encoding="utf-8") == "swapped content\n"
  actual_fingerprint = f"sha256:{sha256_file(backup_path)}"
  assert any(
    f"fingerprint mismatch CLAUDE.md.bak; expected {expected_fingerprint}, "
    f"found {actual_fingerprint}" in line
    for line in operation_log.lines
  )


def test_legacy_backup_migration_rejects_symlinked_parent_escape(tmp_path: Path) -> None:
  outside = tmp_path / "outside"
  outside.mkdir()
  (outside / "backup").write_text("outside", encoding="utf-8")
  root = tmp_path / "root"
  root.mkdir()
  (root / "escape").symlink_to(outside, target_is_directory=True)

  with pytest.raises(DotagentsError, match="path escapes root via symlink"):
    migrate_legacy_backup(
      root,
      BackupRecord("escape/backup", None),
      root / "escape" / "backup",
    )


def test_legacy_backup_migration_preserves_directory_backup(tmp_path: Path) -> None:
  backup_path = tmp_path / "skills.bak"
  backup_path.mkdir()
  (backup_path / "user-skill.md").write_text("user-owned", encoding="utf-8")

  migrated = migrate_legacy_backup(
    tmp_path,
    BackupRecord("skills.bak", None),
    backup_path,
  )

  assert migrated is not None
  assert migrated.path == "skills.bak"
  assert migrated.fingerprint == backup_fingerprint(backup_path)


def test_copy_file_rejects_symlinked_destination_parent_escape(tmp_path: Path) -> None:
  root = tmp_path / "root"
  root.mkdir()
  outside = tmp_path / "outside"
  outside.mkdir()
  (root / "escape").symlink_to(outside, target_is_directory=True)
  source = root / "source.txt"
  source.write_text("managed", encoding="utf-8")
  operation_log = OperationLog()

  with pytest.raises(DotagentsError, match="path escapes root via symlink"):
    copy_file(root, source, root / "escape" / "destination.txt", operation_log)


def test_rollback_continues_after_one_backup_failure(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  first_destination = tmp_path / "first"
  first_backup = tmp_path / "first.bak"
  first_backup.write_text("first", encoding="utf-8")
  second_destination = tmp_path / "second"
  second_backup = tmp_path / "second.bak"
  second_backup.write_text("second", encoding="utf-8")
  operation_log = OperationLog()
  operation_log.created_backups.extend(
    [(first_destination, first_backup), (second_destination, second_backup)]
  )
  original_rename = Path.rename

  def fail_second_backup(self: Path, target: Path) -> Path:
    if self == second_backup:
      raise OSError("simulated rollback failure")
    return original_rename(self, target)

  monkeypatch.setattr(Path, "rename", fail_second_backup)

  with pytest.raises(DotagentsError, match="rollback failed second.bak"):
    rollback_created_backups(tmp_path, operation_log)

  assert first_destination.read_text(encoding="utf-8") == "first"
  assert second_backup.read_text(encoding="utf-8") == "second"
  assert any("rollback failed second.bak" in line for line in operation_log.lines)


def test_rollback_preserves_destination_when_restore_fails(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """A failed `backup.rename(destination)` must not leave `destination` empty.

  Regression test: the prior implementation unlinked `destination` before attempting the
  rename, so a rename failure after the unlink lost the destination's current content
  entirely, with the backup stranded and the caller none the wiser.
  """
  destination = tmp_path / "managed"
  destination.write_text("post-sync content", encoding="utf-8")
  backup = tmp_path / "managed.bak"
  backup.write_text("pre-sync content", encoding="utf-8")
  operation_log = OperationLog()
  operation_log.created_backups.append((destination, backup))
  original_rename = Path.rename

  def fail_backup_rename(self: Path, target: Path) -> Path:
    if self == backup:
      raise OSError("simulated disk failure")
    return original_rename(self, target)

  monkeypatch.setattr(Path, "rename", fail_backup_rename)

  with pytest.raises(DotagentsError, match="rollback failed managed.bak"):
    rollback_created_backups(tmp_path, operation_log)

  assert destination.read_text(encoding="utf-8") == "post-sync content"
  assert backup.read_text(encoding="utf-8") == "pre-sync content"


def test_rollback_restores_directory_backup_and_removes_directory_aside(tmp_path: Path) -> None:
  destination = tmp_path / "managed"
  destination.mkdir()
  (destination / "post-sync.txt").write_text("post-sync", encoding="utf-8")
  backup = tmp_path / "managed.bak"
  backup.mkdir()
  (backup / "pre-sync.txt").write_text("pre-sync", encoding="utf-8")
  operation_log = OperationLog()
  operation_log.created_backups.append((destination, backup))

  rollback_created_backups(tmp_path, operation_log)

  assert (destination / "pre-sync.txt").read_text(encoding="utf-8") == "pre-sync"
  assert not (destination / "post-sync.txt").exists()
  assert not backup.exists()
  assert not list(tmp_path.glob("managed.rollback-*"))


def test_rollback_surfaces_leftover_aside_cleanup_failure(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """A successful restore whose leftover aside file can't be deleted must still be reported.

  Regression test: the prior implementation only logged this case, never raised — so the
  stray `.rollback-<uuid>` file (holding the discarded post-sync content) went unmentioned in
  the exception the caller actually sees.
  """
  destination = tmp_path / "managed"
  destination.write_text("post-sync content", encoding="utf-8")
  backup = tmp_path / "managed.bak"
  backup.write_text("pre-sync content", encoding="utf-8")
  operation_log = OperationLog()
  operation_log.created_backups.append((destination, backup))
  original_unlink = Path.unlink

  def fail_aside_unlink(self: Path) -> None:
    if ".rollback-" in self.name:
      raise OSError("simulated cleanup failure")
    return original_unlink(self)

  monkeypatch.setattr(Path, "unlink", fail_aside_unlink)

  with pytest.raises(DotagentsError, match="could not remove leftover"):
    rollback_created_backups(tmp_path, operation_log)

  assert destination.read_text(encoding="utf-8") == "pre-sync content"
  assert any("could not remove leftover" in line for line in operation_log.lines)


def test_sync_runtime_surfaces_rollback_failure(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """When both the sync body and the resulting rollback fail, the caller must see both.

  Regression test: `sync_runtime` used to re-raise only the original failure, silently
  discarding a `rollback_created_backups` failure recorded in `operation_log` — an
  `OperationLog` the exception path never returns to the caller.
  """
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  runtime_context = build_context(Path.cwd())

  def failing_sync_body(
    context: runtime_module.RuntimeContext,
    dry_run: bool,
    locked: bool,
    operation_log: OperationLog,
  ) -> None:
    destination = tmp_path / "managed"
    destination.write_text("post-sync content", encoding="utf-8")
    backup = tmp_path / "managed.bak"
    backup.write_text("pre-sync content", encoding="utf-8")
    operation_log.created_backups.append((destination, backup))
    raise DotagentsError("simulated sync failure")

  monkeypatch.setattr(runtime_module, "_sync_runtime_body", failing_sync_body)
  original_rename = Path.rename

  def fail_backup_rename(self: Path, target: Path) -> Path:
    if self.name == "managed.bak":
      raise OSError("simulated rollback failure")
    return original_rename(self, target)

  monkeypatch.setattr(Path, "rename", fail_backup_rename)

  with pytest.raises(DotagentsError) as excinfo:
    sync_runtime(runtime_context)

  message = str(excinfo.value)
  assert "simulated sync failure" in message
  assert "rollback failed managed.bak" in message


def test_sync_runtime_surfaces_rollback_failure_for_non_dotagents_error(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """The rollback failure must reach the caller even when the original failure isn't a
  `DotagentsError` — e.g. a raw `OSError` from `ensure_dir`'s unguarded `path.mkdir()`.

  Regression test: the prior implementation only folded the rollback failure into the raised
  exception when `isinstance(exc, DotagentsError)` was true, so a plain `OSError` (or any
  other exception type) from `_sync_runtime_body` reached the caller with no mention that
  rollback also failed.
  """
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  runtime_context = build_context(Path.cwd())

  def failing_sync_body(
    context: runtime_module.RuntimeContext,
    dry_run: bool,
    locked: bool,
    operation_log: OperationLog,
  ) -> None:
    destination = tmp_path / "managed"
    destination.write_text("post-sync content", encoding="utf-8")
    backup = tmp_path / "managed.bak"
    backup.write_text("pre-sync content", encoding="utf-8")
    operation_log.created_backups.append((destination, backup))
    raise OSError("simulated mkdir failure")

  monkeypatch.setattr(runtime_module, "_sync_runtime_body", failing_sync_body)
  original_rename = Path.rename

  def fail_backup_rename(self: Path, target: Path) -> Path:
    if self.name == "managed.bak":
      raise OSError("simulated rollback failure")
    return original_rename(self, target)

  monkeypatch.setattr(Path, "rename", fail_backup_rename)

  with pytest.raises(DotagentsError) as excinfo:
    sync_runtime(runtime_context)

  message = str(excinfo.value)
  assert "simulated mkdir failure" in message
  assert "rollback failed managed.bak" in message


def test_sync_repairs_missing_provider_link(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  (tmp_path / ".claude" / "settings.json").unlink()

  sync_existing(Path.cwd())

  assert (tmp_path / ".claude" / "settings.json").is_symlink()


def test_sync_rejects_version_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  make_lock_stale(tmp_path)

  with pytest.raises(DotagentsError, match="Run: dotagents update"):
    sync_existing(Path.cwd())


def test_sync_rejects_manifest_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  make_manifest_stale(tmp_path)

  with pytest.raises(DotagentsError, match="Run: dotagents update"):
    sync_existing(Path.cwd())


def test_update_refreshes_changed_managed_asset(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  managed_script = tmp_path / ".agents" / "scripts" / "review-code"
  original = managed_script.read_text(encoding="utf-8")
  managed_script.write_text("changed\n", encoding="utf-8")

  update_existing(Path.cwd())

  assert managed_script.read_text(encoding="utf-8") == original


def test_update_refreshes_manifest_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  make_manifest_stale(tmp_path)

  update_existing(Path.cwd())

  runtime_lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert runtime_lock.manifest_sha256 != "0" * 64


def test_update_removes_stale_managed_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  stale_link = tmp_path / "skills"
  stale_link.symlink_to(".agents/skills")
  lock_path = tmp_path / ".agents" / "dotagents.lock"
  runtime_lock = read_lock(lock_path)
  write_lock(
    lock_path,
    runtime_lock.manifest_sha256,
    runtime_lock.providers,
    list(runtime_lock.assets),
    [*runtime_lock.links, LockedLink("skills", ".agents/skills")],
    languages=runtime_lock.languages,
  )

  update_existing(Path.cwd())

  assert not stale_link.exists()
  runtime_lock = read_lock(lock_path)
  assert "skills" not in {link.destination for link in runtime_lock.links}


def test_sync_restores_backup_for_stale_managed_link(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  stale_link = tmp_path / "skills"
  stale_link.symlink_to(".agents/skills")
  backup_path = tmp_path / "skills.bak"
  backup_path.write_text("human-owned skills file\n", encoding="utf-8")
  lock_path = tmp_path / ".agents" / "dotagents.lock"
  runtime_lock = read_lock(lock_path)
  write_lock(
    lock_path,
    runtime_lock.manifest_sha256,
    runtime_lock.providers,
    list(runtime_lock.assets),
    [
      *runtime_lock.links,
      LockedLink(
        "skills",
        ".agents/skills",
        backup="skills.bak",
        backup_fingerprint=backup_fingerprint(backup_path),
      ),
    ],
    languages=runtime_lock.languages,
  )

  sync_existing(Path.cwd())

  assert not stale_link.is_symlink()
  assert stale_link.read_text(encoding="utf-8") == "human-owned skills file\n"
  assert not backup_path.exists()


def test_update_migrates_legacy_v1_lockfile(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  lock_path = tmp_path / ".agents" / "dotagents.lock"
  lock_path.write_text(
    lock_path.read_text(encoding="utf-8").replace("lockfile_version = 4", "lockfile_version = 1"),
    encoding="utf-8",
  )

  update_existing(Path.cwd())

  assert read_lock(lock_path).lockfile_version == 4


def test_uninstall_succeeds_on_legacy_v1_lockfile(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("CLAUDE.md").write_text("human-owned\n", encoding="utf-8")
  init_runtime(Path.cwd(), ("claude",))
  lock_path = tmp_path / ".agents" / "dotagents.lock"
  lock_path.write_text(
    lock_path.read_text(encoding="utf-8").replace("lockfile_version = 4", "lockfile_version = 1"),
    encoding="utf-8",
  )

  uninstall_existing(Path.cwd())

  assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8") == "human-owned\n"
  assert not (tmp_path / "CLAUDE.md.bak").exists()


def test_update_fingerprints_legacy_v1_link_backup(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("CLAUDE.md").write_text("human-owned\n", encoding="utf-8")
  init_runtime(Path.cwd(), ("claude",))
  lock_path = tmp_path / ".agents" / "dotagents.lock"
  lock = read_lock(lock_path)
  downgraded_links = [
    LockedLink(link.destination, link.target, link.provider, link.backup, None)
    if link.destination == "CLAUDE.md"
    else link
    for link in lock.links
  ]
  write_lock(
    lock_path,
    lock.manifest_sha256,
    lock.providers,
    list(lock.assets),
    downgraded_links,
    languages=lock.languages,
    skills=lock.skills,
    skillfile_sha256=lock.skillfile_sha256,
    rules_backup=lock.rules_backup,
    rules_backup_fingerprint=lock.rules_backup_fingerprint,
  )
  lock_path.write_text(
    lock_path.read_text(encoding="utf-8").replace("lockfile_version = 4", "lockfile_version = 1"),
    encoding="utf-8",
  )
  assert read_lock(lock_path).links[0].backup_fingerprint is None

  update_existing(Path.cwd())

  migrated = read_lock(lock_path)
  assert migrated.lockfile_version == 4
  migrated_link = next(link for link in migrated.links if link.destination == "CLAUDE.md")
  assert migrated_link.backup == "CLAUDE.md.bak"
  assert migrated_link.backup_fingerprint is not None

  update_existing(Path.cwd())


def test_sync_fingerprints_legacy_v1_rules_backup(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setenv("HOME", str(tmp_path))
  (tmp_path / ".rules").write_text("human-owned rules\n", encoding="utf-8")
  init_runtime(tmp_path, ("claude",))
  lock_path = tmp_path / ".agents" / "dotagents.lock"
  lock = read_lock(lock_path)
  write_lock(
    lock_path,
    lock.manifest_sha256,
    lock.providers,
    list(lock.assets),
    list(lock.links),
    languages=lock.languages,
    skills=lock.skills,
    skillfile_sha256=lock.skillfile_sha256,
    rules_backup=lock.rules_backup,
    rules_backup_fingerprint=None,
  )
  lock_path.write_text(
    lock_path.read_text(encoding="utf-8").replace("lockfile_version = 4", "lockfile_version = 1"),
    encoding="utf-8",
  )
  assert read_lock(lock_path).rules_backup_fingerprint is None

  sync_existing(tmp_path)

  migrated = read_lock(lock_path)
  assert migrated.lockfile_version == 4
  assert migrated.rules_backup == ".rules.bak"
  assert migrated.rules_backup_fingerprint is not None

  sync_existing(tmp_path)


def test_update_reports_matching_version_refresh(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))

  operation_log = update_existing(Path.cwd())
  runtime_lock = read_lock(tmp_path / ".agents" / "dotagents.lock")

  assert f"runtime at {runtime_lock.version}; refreshed managed files" in operation_log.lines


def test_update_reports_version_transition_and_rewrites_lock(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  make_lock_stale(tmp_path)

  operation_log = update_existing(Path.cwd())

  runtime_lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert f"updated runtime: 0.0.0 -> {runtime_lock.version}" in operation_log.lines


def test_init_all_providers_creates_expected_provider_outputs(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)

  init_runtime(Path.cwd(), ("all",))

  assert (tmp_path / "AGENTS.md").is_symlink()
  assert (tmp_path / "CODEX.md").is_symlink()
  assert (tmp_path / "CLAUDE.md").is_symlink()
  assert (tmp_path / "GEMINI.md").is_symlink()
  assert (tmp_path / ".codex" / "config.toml").is_symlink()
  assert (tmp_path / ".gemini" / "settings.json").is_symlink()
  assert (tmp_path / ".codex" / "hooks.json").is_symlink()
  assert (tmp_path / ".codex" / "hooks" / "session-start.sh").is_symlink()
  assert (tmp_path / ".gemini" / "hooks" / "session-start.sh").is_symlink()


def test_init_without_provider_selection_excludes_compatibility_providers(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)

  init_runtime(Path.cwd(), ())

  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert "agy" in lock.providers
  assert "gemini" not in lock.providers
  assert not (tmp_path / ".gemini").exists()


def test_explicit_all_includes_compatibility_providers(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)

  init_runtime(Path.cwd(), ("all",))

  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert "agy" in lock.providers
  assert "gemini" in lock.providers


def test_existing_gemini_lock_remains_configured(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("gemini",))

  sync_existing(Path.cwd())

  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.providers == ("gemini",)
  assert (tmp_path / ".gemini" / "settings.json").is_symlink()


def test_runtime_destination_rejects_unknown_source_root(tmp_path: Path) -> None:
  entry = SyncEntry(source="misc/file.txt", destination="misc/file.txt")

  with pytest.raises(DotagentsError, match="unsupported manifest source root"):
    runtime_destination(tmp_path / ".agents", entry)


def test_operation_logs_are_relative_to_repo_root_when_cwd_differs(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  work_dir = tmp_path / "work"
  repo_root = tmp_path / "repo"
  work_dir.mkdir()
  repo_root.mkdir()
  monkeypatch.chdir(work_dir)

  operation_log = init_runtime(repo_root, ("claude",), dry_run=True)

  assert "would create .agents" in operation_log.lines


def test_uninstall_dry_run_does_not_remove_files(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))

  operation_log = uninstall_existing(Path.cwd(), dry_run=True)

  assert (tmp_path / ".agents" / "dotagents.lock").exists()
  assert (tmp_path / "CLAUDE.md").is_symlink()
  assert "would remove CLAUDE.md" in operation_log.lines
  assert "would remove empty .agents" in operation_log.lines


def test_uninstall_removes_claude_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))

  uninstall_existing(Path.cwd())

  assert not (tmp_path / ".agents").exists()
  assert not (tmp_path / ".rules").exists()
  assert not (tmp_path / "AGENTS.md").exists()
  assert not (tmp_path / "CLAUDE.md").exists()
  assert not (tmp_path / ".claude").exists()
  assert not (tmp_path / "scripts").exists()


def test_uninstall_uses_lockfile_links_without_current_manifest(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  broken_assets = tmp_path / "broken-assets"
  broken_assets.mkdir()
  monkeypatch.setattr("dotagents.runtime.asset_root", lambda: broken_assets)

  uninstall_existing(Path.cwd())

  assert not (tmp_path / "AGENTS.md").exists()
  assert not (tmp_path / "CLAUDE.md").exists()
  assert not (tmp_path / ".claude").exists()


def test_uninstall_removes_multiple_provider_outputs(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude", "copilot"))

  uninstall_existing(Path.cwd())

  assert not (tmp_path / "AGENTS.md").exists()
  assert not (tmp_path / "CLAUDE.md").exists()
  assert not (tmp_path / ".claude").exists()
  assert not (tmp_path / ".github").exists()
  assert not (tmp_path / ".agents").exists()


def test_uninstall_all_providers_leaves_no_generated_outputs(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("all",))

  uninstall_existing(Path.cwd())

  generated_paths = [
    ".agents",
    ".rules",
    "AGENTS.md",
    "CODEX.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".claude",
    ".codex",
    ".gemini",
    ".github",
    "scripts",
  ]
  assert all(not (tmp_path / path).exists() for path in generated_paths)


def test_uninstall_preserves_rules_local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.chdir(tmp_path)
  (tmp_path / ".rules.local").write_text("Keep this.\n", encoding="utf-8")
  init_runtime(Path.cwd(), ("claude",))

  uninstall_existing(Path.cwd())

  assert (tmp_path / ".rules.local").read_text(encoding="utf-8") == "Keep this.\n"


def test_uninstall_skips_changed_managed_file(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  managed_script = tmp_path / ".agents" / "scripts" / "review-code"
  managed_script.write_text("changed\n", encoding="utf-8")

  operation_log = uninstall_existing(Path.cwd())

  assert managed_script.exists()
  assert (
    "skip changed .agents/scripts/review-code; remove manually after verifying"
    in operation_log.lines
  )


def test_uninstall_skips_user_owned_file_where_link_was_expected(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  claude_file = tmp_path / "CLAUDE.md"
  claude_file.unlink()
  claude_file.write_text("human-owned\n", encoding="utf-8")

  operation_log = uninstall_existing(Path.cwd())

  assert claude_file.read_text(encoding="utf-8") == "human-owned\n"
  assert "skip user-owned CLAUDE.md; remove manually after verifying" in operation_log.lines


def test_uninstall_requires_lockfile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.chdir(tmp_path)

  with pytest.raises(DotagentsError, match="cannot uninstall: missing"):
    uninstall_existing(Path.cwd())


def test_add_provider_requires_lockfile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.chdir(tmp_path)

  with pytest.raises(DotagentsError, match="cannot add provider: missing"):
    add_provider(Path.cwd(), "claude")


def test_add_provider_rejects_unknown_provider(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))

  with pytest.raises(DotagentsError, match="provider not approved"):
    add_provider(Path.cwd(), "cursor")


def test_add_provider_no_op_when_already_configured(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))

  operation_log = add_provider(Path.cwd(), "claude")

  assert "provider already configured: claude" in operation_log.lines
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.providers == ("claude",)


def test_add_provider_extends_configured_set(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))

  add_provider(Path.cwd(), "copilot")

  assert (tmp_path / ".agents" / "providers" / "copilot").is_dir()
  assert (tmp_path / ".github" / "copilot-instructions.md").is_symlink()
  assert (tmp_path / "CLAUDE.md").is_symlink()
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert "claude" in lock.providers
  assert "copilot" in lock.providers


def test_add_provider_dry_run_does_not_write(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))

  operation_log = add_provider(Path.cwd(), "copilot", dry_run=True)

  assert not (tmp_path / ".agents" / "providers" / "copilot").exists()
  assert any("would" in line for line in operation_log.lines)
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.providers == ("claude",)


def test_remove_provider_requires_lockfile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.chdir(tmp_path)

  with pytest.raises(DotagentsError, match="cannot remove provider: missing"):
    remove_provider(Path.cwd(), "claude")


def test_remove_provider_rejects_unconfigured_provider(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))

  with pytest.raises(DotagentsError, match="provider not configured: copilot"):
    remove_provider(Path.cwd(), "copilot")


def test_remove_provider_removes_outputs_leaves_others(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude", "copilot"))

  remove_provider(Path.cwd(), "copilot")

  assert not (tmp_path / ".github" / "copilot-instructions.md").exists()
  assert not (tmp_path / ".agents" / "providers" / "copilot").exists()
  assert (tmp_path / "CLAUDE.md").is_symlink()
  assert (tmp_path / ".agents" / "providers" / "claude").is_dir()
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.providers == ("claude",)
  assert "copilot" not in lock.providers
  assert all(link.provider != "copilot" for link in lock.links)


def test_remove_provider_rejects_current_manifest_change_before_cleanup(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude", "copilot"))
  make_manifest_stale(tmp_path)

  with pytest.raises(DotagentsError, match="Run: dotagents update"):
    remove_provider(Path.cwd(), "copilot")

  assert (tmp_path / ".github" / "copilot-instructions.md").is_symlink()


def test_remove_provider_dry_run_does_not_remove(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude", "copilot"))

  operation_log = remove_provider(Path.cwd(), "copilot", dry_run=True)

  assert (tmp_path / ".github" / "copilot-instructions.md").is_symlink()
  assert (tmp_path / ".agents" / "providers" / "copilot").is_dir()
  assert "would remove provider: copilot" in operation_log.lines
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert "copilot" in lock.providers


def test_remove_provider_skips_user_owned_file(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude", "copilot"))
  instructions = tmp_path / ".github" / "copilot-instructions.md"
  instructions.unlink()
  instructions.write_text("human-owned\n", encoding="utf-8")

  operation_log = remove_provider(Path.cwd(), "copilot")

  assert instructions.read_text(encoding="utf-8") == "human-owned\n"
  assert any("skip user-owned" in line for line in operation_log.lines)
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert ".github/copilot-instructions.md" in {link.destination for link in lock.links}


def test_remove_last_provider_leaves_shared_outputs(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))

  remove_provider(Path.cwd(), "claude")

  assert (tmp_path / ".rules").exists()
  assert (tmp_path / ".agents" / "scripts").is_dir()
  assert (tmp_path / ".agents" / "skills").is_dir()
  assert (tmp_path / "AGENTS.md").is_symlink()
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.providers == ()


def test_add_provider_rejects_version_drift(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  make_lock_stale(tmp_path)

  with pytest.raises(DotagentsError, match="Run: dotagents update"):
    add_provider(Path.cwd(), "copilot")


def test_add_provider_rejects_manifest_drift(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  make_manifest_stale(tmp_path)

  with pytest.raises(DotagentsError, match="Run: dotagents update"):
    add_provider(Path.cwd(), "copilot")


def test_remove_provider_rejects_version_drift(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude", "copilot"))
  make_lock_stale(tmp_path)

  with pytest.raises(DotagentsError, match="Run: dotagents update"):
    remove_provider(Path.cwd(), "copilot")


def test_remove_provider_rejects_manifest_drift(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude", "copilot"))
  make_manifest_stale(tmp_path)

  with pytest.raises(DotagentsError, match="Run: dotagents update"):
    remove_provider(Path.cwd(), "copilot")


def test_remove_provider_retains_skipped_changed_asset_in_lockfile(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude", "copilot"))
  changed = tmp_path / ".agents" / "providers" / "copilot" / "review.prompt.md"
  changed.write_text("user-modified\n", encoding="utf-8")

  remove_provider(Path.cwd(), "copilot")

  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  destinations = {a.destination for a in lock.assets}
  assert ".agents/providers/copilot/review.prompt.md" in destinations
  assert changed.exists()


def test_remove_provider_migrates_legacy_v1_backup_on_retained_link(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  Path("CLAUDE.md").write_text("human-owned\n", encoding="utf-8")
  init_runtime(Path.cwd(), ("claude", "copilot"))
  lock_path = tmp_path / ".agents" / "dotagents.lock"
  lock = read_lock(lock_path)
  downgraded_links = [
    LockedLink(link.destination, link.target, link.provider, link.backup, None)
    if link.destination == "CLAUDE.md"
    else link
    for link in lock.links
  ]
  write_lock(
    lock_path,
    lock.manifest_sha256,
    lock.providers,
    list(lock.assets),
    downgraded_links,
    languages=lock.languages,
    skills=lock.skills,
    skillfile_sha256=lock.skillfile_sha256,
    rules_backup=lock.rules_backup,
    rules_backup_fingerprint=lock.rules_backup_fingerprint,
  )
  lock_path.write_text(
    lock_path.read_text(encoding="utf-8").replace("lockfile_version = 4", "lockfile_version = 1"),
    encoding="utf-8",
  )
  downgraded_claude_link = next(
    link for link in read_lock(lock_path).links if link.destination == "CLAUDE.md"
  )
  assert downgraded_claude_link.backup_fingerprint is None

  remove_provider(Path.cwd(), "copilot")

  migrated = read_lock(lock_path)
  assert migrated.lockfile_version == 4
  claude_link = next(link for link in migrated.links if link.destination == "CLAUDE.md")
  assert claude_link.backup == "CLAUDE.md.bak"
  assert claude_link.backup_fingerprint is not None


def test_sync_merges_default_autonomy_level_into_claude_settings(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)

  init_runtime(Path.cwd(), ("claude",))

  settings = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
  assert settings["permissions"]["defaultMode"] == "default"
  assert "Bash(git push *)" in settings["permissions"]["deny"]
  assert "hooks" in settings
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.provider_autonomy == {"claude": DEFAULT_AUTONOMY_LEVEL}


def test_sync_merges_default_autonomy_level_into_codex_config(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)

  init_runtime(Path.cwd(), ("codex",))

  config = tomllib.loads((tmp_path / ".codex" / "config.toml").read_text(encoding="utf-8"))
  assert config["approval_policy"] == "on-request"
  assert config["sandbox_mode"] == "workspace-write"
  assert config["agents"]["max_threads"] == 6
  raw_text = (tmp_path / ".codex" / "config.toml").read_text(encoding="utf-8")
  assert raw_text.startswith("# Project-scoped Codex settings")


def test_sync_compiles_default_autonomy_hook_for_copilot(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)

  init_runtime(Path.cwd(), ("copilot",))

  hook = json.loads(
    (tmp_path / ".github" / "hooks" / "dotagents-autonomy.json").read_text(encoding="utf-8")
  )
  entry = hook["hooks"]["preToolUse"][0]
  assert entry["matcher"] == "bash|powershell|write_bash|write_powershell"
  assert "--provider copilot --level supervised" in entry["command"]
  assert (tmp_path / ".github" / "hooks" / "dotagents-autonomy-policy").is_symlink()
  assert (tmp_path / ".github" / "hooks" / "dangerous_commands.py").is_symlink()
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.provider_autonomy == {"copilot": DEFAULT_AUTONOMY_LEVEL}


def test_sync_compiles_default_autonomy_plugin_for_agy(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)

  init_runtime(Path.cwd(), ("agy",))

  plugin = tmp_path / ".agents" / "plugins" / "dotagents-autonomy"
  assert json.loads((plugin / "plugin.json").read_text(encoding="utf-8")) == {
    "name": "dotagents-autonomy"
  }
  hook = json.loads((plugin / "hooks.json").read_text(encoding="utf-8"))
  entry = hook["dotagents-autonomy"]["PreToolUse"][0]
  assert entry["matcher"] == "run_command"
  assert "--provider agy --level supervised" in entry["hooks"][0]["command"]
  assert (plugin / "dotagents-autonomy-policy").is_symlink()
  assert (plugin / "dangerous_commands.py").is_symlink()
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.provider_autonomy == {"agy": DEFAULT_AUTONOMY_LEVEL}


def test_agy_and_gemini_provider_assets_stay_separate(tmp_path: Path) -> None:
  gemini_root = tmp_path / "gemini"
  gemini_root.mkdir()
  agy_root = tmp_path / "agy"
  agy_root.mkdir()

  init_runtime(gemini_root, ("gemini",))
  init_runtime(agy_root, ("agy",))

  assert not (gemini_root / ".agents" / "plugins" / "dotagents-autonomy").exists()
  assert not (agy_root / ".gemini").exists()


@pytest.mark.parametrize(
  ("provider", "level", "destination", "expected"),
  (
    (
      "copilot",
      "assist",
      ".github/hooks/dotagents-autonomy.json",
      "--provider copilot --level assist",
    ),
    (
      "copilot",
      "scoped",
      ".github/hooks/dotagents-autonomy.json",
      "--provider copilot --level scoped",
    ),
    (
      "agy",
      "assist",
      ".agents/plugins/dotagents-autonomy/hooks.json",
      "--provider agy --level assist",
    ),
    (
      "agy",
      "scoped",
      ".agents/plugins/dotagents-autonomy/hooks.json",
      "--provider agy --level scoped",
    ),
  ),
)
def test_set_provider_autonomy_compiles_hook_provider_levels(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
  provider: str,
  level: str,
  destination: str,
  expected: str,
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), (provider,))

  set_provider_autonomy(Path.cwd(), provider, level)

  assert expected in (tmp_path / destination).read_text(encoding="utf-8")
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.provider_autonomy == {provider: level}


def test_set_provider_autonomy_updates_only_target_provider(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude", "codex"))

  set_provider_autonomy(Path.cwd(), "claude", "scoped")

  settings = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
  assert settings["permissions"]["defaultMode"] == "acceptEdits"
  config = tomllib.loads((tmp_path / ".codex" / "config.toml").read_text(encoding="utf-8"))
  assert config["approval_policy"] == "on-request"
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.provider_autonomy == {"claude": "scoped", "codex": "supervised"}


def test_remove_agy_provider_cleans_namespaced_plugin(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("agy", "claude"))

  remove_provider(Path.cwd(), "agy")

  assert not (tmp_path / ".agents" / "plugins" / "dotagents-autonomy").exists()
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.providers == ("claude",)
  assert lock.provider_autonomy == {"claude": DEFAULT_AUTONOMY_LEVEL}
  assert doctor(Path.cwd()).passed


def test_set_provider_autonomy_requires_lockfile(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)

  with pytest.raises(DotagentsError, match="cannot set autonomy: missing"):
    set_provider_autonomy(Path.cwd(), "claude", "scoped")


def test_set_provider_autonomy_rejects_unconfigured_provider(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))

  with pytest.raises(DotagentsError, match="provider not configured: codex"):
    set_provider_autonomy(Path.cwd(), "codex", "scoped")


def test_set_provider_autonomy_rejects_unknown_level(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))

  with pytest.raises(DotagentsError, match="autonomy level must be one of"):
    set_provider_autonomy(Path.cwd(), "claude", "unlimited")


def test_set_provider_autonomy_rejects_provider_without_fragments(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("gemini",))

  with pytest.raises(DotagentsError, match="provider has no permission fragments defined: gemini"):
    set_provider_autonomy(Path.cwd(), "gemini", "scoped")


def test_set_provider_autonomy_no_op_when_already_set(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))

  operation_log = set_provider_autonomy(Path.cwd(), "claude", DEFAULT_AUTONOMY_LEVEL)

  assert "autonomy already set: claude=supervised" in operation_log.lines


def test_set_provider_autonomy_dry_run_does_not_write(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.chdir(tmp_path)
  init_runtime(Path.cwd(), ("claude",))
  before = (tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8")

  operation_log = set_provider_autonomy(Path.cwd(), "claude", "scoped", dry_run=True)

  assert (tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8") == before
  assert any("would" in line for line in operation_log.lines)
  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  assert lock.provider_autonomy == {"claude": DEFAULT_AUTONOMY_LEVEL}


def test_init_dry_run_does_not_crash_computing_merged_settings_hash(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """`--dry-run` never writes the merged file, so hashing it must not depend on it existing."""
  monkeypatch.chdir(tmp_path)

  operation_log = init_runtime(Path.cwd(), ("claude", "codex"), dry_run=True)

  assert not (tmp_path / ".claude" / "settings.json").exists()
  assert any("would copy" in line and "settings.json" in line for line in operation_log.lines)


def test_doctor_detects_self_host_staleness_for_managed_provider_settings(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)
  init_runtime(source_checkout, ("claude",), self_host=True)
  assert doctor(source_checkout).passed

  (source_checkout / "claude" / "permissions" / "supervised.json").write_text(
    '{"permissions": {"defaultMode": "acceptEdits"}}\n', encoding="utf-8"
  )

  result = doctor(source_checkout)

  assert not result.passed
  assert "source differs from runtime: claude/settings.json" in result.lines


def test_doctor_reports_error_instead_of_crashing_on_missing_base(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """A base source file missing entirely is caught by manifest validation before doctor's
  per-asset loop ever runs — see the dedicated `expected_managed_policy_content` test below
  for the same guard exercised directly (it also protects callers where the base file
  disappears after manifest load, not just this doctor-at-rest snapshot)."""
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)
  init_runtime(source_checkout, ("claude",), self_host=True)

  (source_checkout / "claude" / "settings.json").unlink()

  result = doctor(source_checkout)

  assert not result.passed
  assert any("source does not exist: claude/settings.json" in line for line in result.lines)


def test_expected_managed_policy_content_rejects_missing_base_file(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)
  init_runtime(source_checkout, ("claude",), self_host=True)
  runtime_context = build_context(source_checkout, self_host=True)
  (source_checkout / "claude" / "settings.json").unlink()

  with pytest.raises(DotagentsError, match="missing base policy source"):
    expected_managed_policy_content(runtime_context, "claude/settings.json")


def test_doctor_reports_source_error_instead_of_crashing_on_malformed_fragment(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  source_checkout = write_source_checkout(tmp_path / "dotagents")
  monkeypatch.setattr(runtime_module, "asset_root", lambda: source_checkout)
  init_runtime(source_checkout, ("claude",), self_host=True)

  (source_checkout / "claude" / "permissions" / "supervised.json").write_text(
    "not valid json", encoding="utf-8"
  )

  result = doctor(source_checkout)

  assert not result.passed
  assert any(line.startswith("source error: claude/settings.json") for line in result.lines)


def test_sync_recorded_hash_matches_actual_bytes_for_managed_settings(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Regression: the lockfile hash is computed from the in-memory LF-only merged string, so
  the on-disk write must not apply platform newline translation (e.g. LF -> CRLF on Windows)
  or `sha256_file()` of the actual bytes would permanently diverge from the recorded hash."""
  monkeypatch.chdir(tmp_path)

  init_runtime(Path.cwd(), ("claude", "codex"))

  lock = read_lock(tmp_path / ".agents" / "dotagents.lock")
  for suffix in ("providers/claude/settings.json", "providers/codex/config.toml"):
    asset = next(a for a in lock.assets if a.destination.endswith(suffix))
    actual_path = tmp_path / asset.destination
    assert sha256_file(actual_path) == asset.sha256
    assert b"\r\n" not in actual_path.read_bytes()


def test_merge_autonomy_fragment_rejects_colliding_keys() -> None:
  with pytest.raises(DotagentsError, match="redefines existing key"):
    merge_autonomy_fragment('{"a": 1}', '{"a": 2}', "json")


@pytest.mark.parametrize("malformed_fragment", ["[]", "null", '"a string"', "1"])
def test_merge_autonomy_fragment_rejects_non_mapping_fragment(malformed_fragment: str) -> None:
  """Valid-but-wrong-shaped JSON (an array, null, a scalar) must not reach `{**base,
  **fragment}` — that raises an uncaught TypeError rather than the promised DotagentsError."""
  with pytest.raises(DotagentsError, match="must be a JSON/TOML object"):
    merge_autonomy_fragment('{"a": 1}', malformed_fragment, "json")


def test_merge_autonomy_fragment_rejects_non_mapping_base() -> None:
  with pytest.raises(DotagentsError, match="must be a JSON/TOML object"):
    merge_autonomy_fragment("[]", '{"a": 1}', "json")


def test_resolve_within_root_rejects_symlinked_parent_escape(tmp_path: Path) -> None:
  root = tmp_path / "root"
  root.mkdir()
  outside = tmp_path / "outside"
  outside.mkdir()
  (root / "escape-dir").symlink_to(outside)

  with pytest.raises(DotagentsError, match="path escapes root via symlink"):
    resolve_within_root(root, root / "escape-dir" / "file.txt")


def test_resolve_within_root_accepts_path_within_root(tmp_path: Path) -> None:
  root = tmp_path / "root"
  (root / "subdir").mkdir(parents=True)

  resolved = resolve_within_root(root, root / "subdir" / "file.txt")

  assert resolved == (root / "subdir" / "file.txt").resolve()


def test_uninstall_rejects_asset_destination_escaping_root_via_symlinked_parent(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  root = tmp_path / "repo"
  root.mkdir()
  monkeypatch.chdir(root)
  init_runtime(Path.cwd(), ("claude",))

  outside = tmp_path / "outside"
  outside.mkdir()
  secret = outside / "secret.txt"
  secret.write_text("do not touch\n", encoding="utf-8")
  (root / "escape-dir").symlink_to(outside)

  lock_path = root / ".agents" / "dotagents.lock"
  runtime_lock = read_lock(lock_path)
  write_lock(
    lock_path,
    runtime_lock.manifest_sha256,
    runtime_lock.providers,
    [*runtime_lock.assets, LockedAsset("fake", "escape-dir/secret.txt", sha256_file(secret))],
    list(runtime_lock.links),
    languages=runtime_lock.languages,
  )

  with pytest.raises(DotagentsError, match="path escapes root via symlink"):
    uninstall_existing(Path.cwd())

  assert secret.read_text(encoding="utf-8") == "do not touch\n"


def test_update_legacy_rules_preserves_python_guidance(tmp_path: Path) -> None:
  init_runtime(tmp_path, ("codex",))
  lock_path = tmp_path / ".agents/dotagents.lock"
  lock_path.write_text(
    lock_path.read_text(encoding="utf-8")
    .replace("lockfile_version = 4", "lockfile_version = 3")
    .replace("languages = []\n", ""),
    encoding="utf-8",
  )

  update_existing(tmp_path)

  assert read_lock(lock_path).languages == ("python",)
  rules_path = tmp_path / ".rules"
  rules = rules_path.read_text(encoding="utf-8")
  assert "# Python coding guidelines" in rules
  assert "uv run pytest" in rules
  uninstall_existing(tmp_path)
  assert not rules_path.exists()


def test_provider_operations_preserve_rules_selection(tmp_path: Path) -> None:
  init_runtime(tmp_path, ("codex",), languages=("python", "rust"))
  lock_path = tmp_path / ".agents/dotagents.lock"
  rules_path = tmp_path / ".rules"
  original_rules = rules_path.read_bytes()

  add_provider(tmp_path, "claude")
  assert read_lock(lock_path).languages == ("python", "rust")
  set_provider_autonomy(tmp_path, "codex", "assist")
  assert read_lock(lock_path).languages == ("python", "rust")
  remove_provider(tmp_path, "claude")
  assert read_lock(lock_path).languages == ("python", "rust")
  assert rules_path.read_bytes() == original_rules


def test_language_change_preserves_rules_when_link_update_fails(tmp_path: Path) -> None:
  init_runtime(tmp_path, ("codex",), languages=("python",))
  rules_path = tmp_path / ".rules"
  lock_path = tmp_path / ".agents/dotagents.lock"
  original_rules = rules_path.read_bytes()
  original_lock = lock_path.read_bytes()
  link = tmp_path / "AGENTS.md"
  link.unlink()
  link.write_text("Personal agent instructions.\n", encoding="utf-8")
  (tmp_path / "AGENTS.md.bak").touch()

  with pytest.raises(DotagentsError, match="backup already exists: AGENTS.md.bak"):
    set_rule_languages(tmp_path, ("rust",))

  assert rules_path.read_bytes() == original_rules
  assert lock_path.read_bytes() == original_lock


def test_invalid_rules_destination_does_not_install_provider_links(tmp_path: Path) -> None:
  target = tmp_path / "personal.md"
  target.touch()
  (tmp_path / ".rules").symlink_to(target)

  with pytest.raises(DotagentsError, match="refusing to replace symlink"):
    init_runtime(tmp_path, ("codex",), languages=("rust",))

  assert not (tmp_path / "AGENTS.md").is_symlink()
  assert not (tmp_path / "CODEX.md").is_symlink()


def test_failed_sync_preserves_rules_replaced_by_another_writer(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  init_runtime(tmp_path, ("codex",), languages=("python",))
  rules_path = tmp_path / ".rules"
  lock_path = tmp_path / ".agents/dotagents.lock"
  original_lock = lock_path.read_bytes()
  replacement_path = tmp_path / "new-rules"
  replacement_path.write_bytes(b"Rules from another writer.\n")
  original_replace = Path.replace

  def fail_after_rules_are_replaced(path: Path, destination: Path) -> Path:
    if destination == lock_path:
      original_replace(replacement_path, rules_path)
      raise OSError("simulated lockfile replacement failure")
    return original_replace(path, destination)

  monkeypatch.setattr(Path, "replace", fail_after_rules_are_replaced)

  with pytest.raises(DotagentsError, match="rules changed after this sync wrote them"):
    set_rule_languages(tmp_path, ("rust",))

  assert rules_path.read_bytes() == b"Rules from another writer.\n"
  assert lock_path.read_bytes() == original_lock


def test_overlapping_language_changes_serialize_through_lockfile_write(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  init_runtime(tmp_path, ("codex",), languages=("python",))
  first_rules_written = Event()
  release_first_writer = Event()
  second_writer_started = Event()
  original_replace = runtime_module.replace_file_atomically

  def pause_after_writing_rust_rules(path: Path, content: bytes) -> os.stat_result:
    written_file = original_replace(path, content)
    if b"# Rust coding guidelines" in content:
      first_rules_written.set()
      if not release_first_writer.wait(timeout=10):
        raise TimeoutError("test did not release the first writer")
    return written_file

  def clear_rules() -> OperationLog:
    second_writer_started.set()
    return set_rule_languages(tmp_path, ())

  monkeypatch.setattr(runtime_module, "replace_file_atomically", pause_after_writing_rust_rules)

  with ThreadPoolExecutor(max_workers=2) as pool:
    first = pool.submit(set_rule_languages, tmp_path, ("rust",))
    try:
      assert first_rules_written.wait(timeout=5)
      second = pool.submit(clear_rules)
      assert second_writer_started.wait(timeout=5)
      with pytest.raises(TimeoutError):
        second.result(timeout=0.2)
    finally:
      release_first_writer.set()
    first.result(timeout=5)
    second.result(timeout=5)

  assert read_lock(tmp_path / ".agents/dotagents.lock").languages == ()
  assert "Rules sections: common -->" in (tmp_path / ".rules").read_text(encoding="utf-8")


@pytest.mark.parametrize("command", [sync_existing, update_existing])
def test_sync_can_preview_and_create_a_missing_target(
  tmp_path: Path, command: Callable[..., OperationLog]
) -> None:
  root = tmp_path / "new" / "repo"

  command(root, dry_run=True)
  assert not root.parent.exists()

  command(root)
  assert (root / ".agents/dotagents.lock").is_file()


def test_rules_set_uses_the_same_resolved_root_for_locking_and_writing(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  root = tmp_path / "original"
  other = tmp_path / "other"
  root.mkdir()
  other.mkdir()
  init_runtime(root, ("codex",))
  init_runtime(other, ("codex",))
  alias = tmp_path / "alias"
  alias.symlink_to(root, target_is_directory=True)
  acquire_lock = runtime_module._runtime_writer_lock

  @contextmanager
  def retarget_alias(locked_root: Path) -> Iterator[None]:
    with acquire_lock(locked_root):
      alias.unlink()
      alias.symlink_to(other, target_is_directory=True)
      yield

  monkeypatch.setattr(runtime_module, "_runtime_writer_lock", retarget_alias)

  set_rule_languages(alias, ("rust",))

  assert read_lock(root / ".agents/dotagents.lock").languages == ("rust",)
  assert read_lock(other / ".agents/dotagents.lock").languages == ()


@pytest.mark.parametrize("existing_runtime", [False, True])
def test_failed_lockfile_replacement_rolls_back_rules(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing_runtime: bool
) -> None:
  rules_path = tmp_path / ".rules"
  lock_path = tmp_path / ".agents/dotagents.lock"
  if existing_runtime:
    init_runtime(tmp_path, ("codex",), languages=("python",))
  original_rules = rules_path.read_bytes() if existing_runtime else None
  original_lock = lock_path.read_bytes() if existing_runtime else None
  original_replace = Path.replace

  def fail_lockfile_replace(path: Path, destination: Path) -> Path:
    if destination == lock_path:
      raise OSError("simulated lockfile replacement failure")
    return original_replace(path, destination)

  monkeypatch.setattr(Path, "replace", fail_lockfile_replace)

  with pytest.raises(DotagentsError, match="cannot write lockfile"):
    init_runtime(tmp_path, ("codex",), languages=("rust",))

  assert list(lock_path.parent.glob(".dotagents.lock-*.tmp")) == []
  if existing_runtime:
    assert rules_path.read_bytes() == original_rules
    assert lock_path.read_bytes() == original_lock
  else:
    assert not rules_path.exists()
    assert not lock_path.exists()


def test_invalid_local_rules_are_rejected_before_applying_skillfile_changes(tmp_path: Path) -> None:
  skillfile_path = tmp_path / "Skillfile"
  skillfile_path.write_text("use dev\n", encoding="utf-8")
  init_runtime(tmp_path, ("codex",), languages=("python",))
  rules_path = tmp_path / ".rules"
  lock_path = tmp_path / ".agents/dotagents.lock"
  original_rules = rules_path.read_bytes()
  original_lock = lock_path.read_bytes()
  skillfile_path.write_text("use dev\nskill prek-bootstrap\n", encoding="utf-8")
  (tmp_path / ".rules.local").mkdir()

  with pytest.raises(DotagentsError, match="cannot read local rules file"):
    set_rule_languages(tmp_path, ("rust",))

  assert not (tmp_path / ".agents/skills/prek-bootstrap").exists()
  assert rules_path.read_bytes() == original_rules
  assert lock_path.read_bytes() == original_lock
