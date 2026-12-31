import sys
from pathlib import Path

import pytest
import yaml
from worktree_gate import cli, config, preverify
from worktree_gate.errors import ContractError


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


def _settings(tmp_path, text):
    root = tmp_path / "hermes"
    root.mkdir(exist_ok=True)
    (root / "worktree-gate.yaml").write_text(text, encoding="utf-8")
    return config.load_settings({}, root=root)


@pytest.mark.parametrize("value", ['"false"', "false", '"no"', "0", '"off"'])
def test_allow_repo_overlay_false_values_disable_overlays(tmp_path, value):
    assert _settings(tmp_path, f"allow_repo_overlay: {value}\n").allow_repo_overlay is False


@pytest.mark.parametrize("value", ['"true"', "true", '"yes"', "1", '"on"'])
def test_allow_repo_overlay_true_values_enable_overlays(tmp_path, value):
    assert _settings(tmp_path, f"allow_repo_overlay: {value}\n").allow_repo_overlay is True


@pytest.mark.parametrize(
    "text",
    [
        "allow_repo_overlay: maybe\n",
        "allow_repo_overlay: 2\n",
        "state_dir: [unclosed\n",
        "lock_timeout_seconds: 10m\n",
        "lock_timeout_seconds: true\n",
        "cmd_timeout_seconds: -1\n",
        "tty_approval_timeout_seconds: []\n",
        "extra_safe_env: PATH\n",
        "extra_safe_env: [PATH, 1]\n",
        "state_dir: 123\n",
        "state_dir: 2026-13-45\n",
        "evidence_key_file: []\n",
        "enforce: maybe\n",
        "just-a-list\n",
    ],
)
def test_bad_config_yaml_and_types_raise_config_invalid(tmp_path, text):
    with pytest.raises(ContractError) as exc:
        _settings(tmp_path, text)
    assert exc.value.code == "CONFIG_INVALID"


def test_unexpandable_configured_paths_raise_config_invalid(tmp_path, monkeypatch):
    """``~user`` with no such user is CONFIG_INVALID for every path key.

    On Windows ``ntpath.expanduser`` guesses a sibling home only when ``USERNAME``
    matches the last part of ``USERPROFILE``; otherwise it leaves ``~user``
    unexpanded and ``Path.expanduser`` raises.  Keep that mismatch explicit so
    this test does not depend on the runner's profile layout.
    """
    monkeypatch.setenv("USERNAME", "builder")
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profiles" / "someone-else"))
    for text in ("state_dir: ~nosuchuser/x\n", "evidence_key_file: ~nosuchuser/k\n"):
        with pytest.raises(ContractError) as exc:
            _settings(tmp_path, text)
        assert exc.value.code == "CONFIG_INVALID"
        assert "worktree-gate.yaml" in str(exc.value)


def test_null_config_values_mean_the_default(tmp_path):
    settings = _settings(tmp_path, "state_dir:\nevidence_key_file:\nlock_timeout_seconds:\nallow_repo_overlay:\n")
    assert settings.state_dir == tmp_path / "hermes" / "worktree-gate"
    assert settings.evidence_key_file == ""
    assert settings.lock_timeout_seconds == 600
    assert settings.allow_repo_overlay is False


def test_config_invalid_error_names_the_shared_file_without_blaming_role_guard(tmp_path):
    with pytest.raises(ContractError) as exc:
        _settings(tmp_path, "allow_repo_overlay: maybe\n")
    text = str(exc.value)
    assert "worktree-gate.yaml" in text
    assert "role-guard.yaml" not in text


def test_cli_keygen_refuses_to_overwrite_even_when_force_is_passed(tmp_path, monkeypatch, capsys):
    key = tmp_path / "receipt.key"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_GATE_STATE_DIR", str(tmp_path / "state"))
    assert cli.main(["keygen", "--out", str(key)]) == 0
    before = key.read_bytes()
    assert cli.main(["keygen", "--out", str(key)]) == 2
    assert "RECEIPT_KEY_UNAVAILABLE" in capsys.readouterr().err
    assert key.read_bytes() == before
    with pytest.raises(SystemExit):
        cli.main(["keygen", "--out", str(key), "--force"])
    assert key.read_bytes() == before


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
