import sys
from pathlib import Path

import yaml
from worktree_gate import config, preverify


def test_state_dir_precedence(tmp_path):
    root = tmp_path / "hermes"
    assert config.resolve_state_dir({}, {}, root) == root / "worktree-gate"
    assert config.resolve_state_dir({}, {"state_dir": str(tmp_path / "shared")}, root) == tmp_path / "shared"
    assert (
        config.resolve_state_dir(
            {"HERMES_GATE_STATE_DIR": str(tmp_path / "env")}, {"state_dir": str(tmp_path / "shared")}, root
        )
        == tmp_path / "env"
    )


def test_state_dir_is_not_inside_worker_scratch(tmp_path):
    resolved = config.resolve_state_dir({}, {}, tmp_path / "hermes")
    assert "cache" not in resolved.parts


def test_hermes_root_strips_profile(tmp_path):
    home = tmp_path / "hermes" / "profiles" / "reviewer"
    assert (
        config.hermes_root(str(home)) == (tmp_path / "hermes").resolve()
        or config.hermes_root(str(home)) == tmp_path / "hermes"
    )


def test_load_settings_reads_shared_and_legacy_key(tmp_path):
    root = tmp_path / "hermes"
    root.mkdir()
    (root / "worktree-gate.yaml").write_text(
        f"state_dir: {tmp_path / 'shared'}\ncmd_timeout_seconds: 120\n", encoding="utf-8"
    )
    settings = config.load_settings({"HERMES_REVIEW_EVIDENCE_KEY_FILE": "/tmp/k"}, root=root)
    assert settings.state_dir == tmp_path / "shared"
    assert settings.cmd_timeout_seconds == 120
    assert settings.evidence_key_file == "/tmp/k"


def test_plugin_manifest_declares_only_settings_the_module_reads_through_host_config():
    manifest = yaml.safe_load((Path(__file__).resolve().parents[1] / "plugin.yaml").read_text(encoding="utf-8"))
    declared = set(manifest.get("config_schema") or {})
    assert declared == set(preverify.HOST_CONFIG_KEYS) == {"enforce"}


def test_hermes_root_uses_windows_localappdata_without_hermes_home(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", "/srv/LocalAppData")
    assert config.hermes_root() == Path("/srv/LocalAppData/hermes")


def test_hermes_root_windows_fallback_without_localappdata(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(Path, "home", lambda: Path("/home/alice"))
    assert config.hermes_root() == Path("/home/alice/AppData/Local/hermes")
