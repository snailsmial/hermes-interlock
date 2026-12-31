import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from worktree_gate import manifest
from worktree_gate.errors import ContractError

FIXTURES = Path(__file__).parent / "fixtures"
REPO_ROOT = str(Path(__file__).resolve().parent / "demo-repo")


def write(tmp_path, data, name="orchestration.json"):
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def base(**extra):
    data = {
        "schema_version": 2,
        "board_slug": "demo",
        "repo_root": REPO_ROOT,
        "base_ref": "refs/heads/dev",
        "presets": {"unit": {"command": "pytest -q"}},
    }
    data.update(extra)
    return data


def load(tmp_path, **extra):
    return manifest.load_manifest(write(tmp_path, base(**extra)))


def test_defaults_are_materialized(tmp_path):
    loaded = manifest.load_manifest(write(tmp_path, base()))
    assert loaded.worktree_dir == ".worktrees"
    assert loaded.branch_prefix == "wt/"
    assert loaded.presets["unit"].lock_free is False
    assert loaded.presets["unit"].source == "host"
    assert loaded.overlay_used is False


def test_schema_v1_still_loads(tmp_path):
    data = base()
    data["schema_version"] = 1
    data["presets"]["unit"]["env_by_profile"] = {
        "orchestrator": [],
        "builder": [],
        "reviewer": [],
        "scout": [],
    }
    loaded = manifest.load_manifest(write(tmp_path, data))
    assert loaded.schema_version == 2
    assert set(loaded.presets["unit"].env_by_profile) == {"orchestrator", "builder", "reviewer", "scout"}


def test_overlay_adds_preset(tmp_path):
    loaded = manifest.load_manifest(write(tmp_path, base()), overlay={"presets": {"lint": {"command": "ruff check ."}}})
    assert loaded.presets["lint"].source == "overlay"
    assert loaded.overlay_used is True


def test_overlay_name_conflict_fails_closed(tmp_path):
    with pytest.raises(ContractError) as exc:
        manifest.load_manifest(write(tmp_path, base()), overlay={"presets": {"unit": {"command": "false"}}})
    assert exc.value.code == "PRESET_CONFLICT"


@pytest.mark.parametrize(
    "forbidden",
    [
        {"command": "x", "env_by_profile": {"builder": ["GH_TOKEN"]}},
        {"command": "x", "cleanup_hooks": ["rm -rf /"]},
        {"command": "x", "lock_free": True},
    ],
)
def test_overlay_cannot_escalate(tmp_path, forbidden):
    with pytest.raises(ContractError) as exc:
        manifest.load_manifest(write(tmp_path, base()), overlay={"presets": {"extra": forbidden}})
    assert exc.value.code == "OVERLAY_FORBIDDEN"


def test_path_traversal_rejected(tmp_path):
    with pytest.raises(ContractError) as exc:
        manifest.load_manifest(write(tmp_path, base(worktree_dir="../outside")))
    assert exc.value.code == "MANIFEST_INVALID"


def test_empty_host_manifest_rejected(tmp_path):
    with pytest.raises(ContractError) as exc:
        manifest.load_manifest(write(tmp_path, base(presets={})))
    assert exc.value.code == "MANIFEST_INVALID"


def test_unsupported_version_rejected(tmp_path):
    with pytest.raises(ContractError) as exc:
        manifest.load_manifest(write(tmp_path, base(schema_version=3)))
    assert exc.value.code == "MANIFEST_UNSUPPORTED_VERSION"


def test_timeout_bounds(tmp_path):
    with pytest.raises(ContractError):
        manifest.load_manifest(write(tmp_path, base(presets={"u": {"command": "x", "timeout_seconds": 5}})))


def test_v1_and_v2_fixtures_normalize_identically(tmp_path):
    def fixture(name):
        data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
        data["repo_root"] = REPO_ROOT
        return write(tmp_path, data, name)

    v1 = manifest.load_manifest(fixture("manifest_v1.json"))
    v2 = manifest.load_manifest(fixture("manifest_v2.json"))
    assert v1.schema_version == v2.schema_version == 2
    assert v1.to_dict() == v2.to_dict()


def test_schema_repo_root_accepts_posix_and_windows_absolute_paths():
    import re

    pattern = manifest.load_schema("orchestration")["properties"]["repo_root"]["pattern"]
    for path in ("/tmp/demo-repo", "C:/demo-repo", "C:\\demo-repo", "\\\\server\\share\\repo"):
        assert re.search(pattern, path), path
    for path in ("relative/demo-repo", "C:demo-repo", "\\foo"):
        assert re.search(pattern, path) is None, path


@pytest.mark.parametrize("bad", ["", "/abs/", "../escape", "wt/../escape"])
def test_branch_prefix_rejected(tmp_path, bad):
    with pytest.raises(ContractError) as exc:
        manifest.load_manifest(write(tmp_path, base(branch_prefix=bad)))
    assert exc.value.code == "MANIFEST_INVALID"


def test_v1_manifest_is_not_rewritten_on_disk(tmp_path):
    path = write(tmp_path, {**base(), "schema_version": 1})
    before = path.read_bytes()
    manifest.load_manifest(path)
    assert path.read_bytes() == before
    assert json.loads(path.read_text(encoding="utf-8"))["schema_version"] == 1


def test_materialized_main_emits_path_only(tmp_path):
    out = load(tmp_path).to_dict()
    assert set(out) == manifest.HOST_KEYS | {"main"}
    assert set(out["main"]) == {"path"}
    assert out["main"]["path"] == REPO_ROOT
    for body in out["presets"].values():
        assert set(body) == manifest.HOST_PRESET_KEYS
        assert "serial" not in body


def test_overlay_never_loosens_serial_flags(tmp_path):
    loaded = manifest.load_manifest(
        write(tmp_path, base(presets={"unit": {"command": "x", "lock_free": True}})),
        overlay={"presets": {"lint": {"command": "ruff check ."}}},
    )
    assert loaded.presets["unit"].serial is False
    assert loaded.presets["lint"].serial is True


def test_docstring_lists_v2_keys_and_merge_order():
    doc = manifest.__doc__ or ""
    for key in sorted(manifest.HOST_KEYS | manifest.HOST_PRESET_KEYS | {"main"}):
        assert key in doc, key
    assert "Merge order" in doc


@pytest.mark.parametrize(
    ("extra", "key"),
    [
        ({"tests": []}, "tests"),
        ({"presets": {"unit": {"command": "x", "commandd": "y"}}}, "commandd"),
    ],
)
def test_unknown_host_key_is_named(tmp_path, extra, key):
    with pytest.raises(ContractError) as exc:
        manifest.load_manifest(write(tmp_path, base(**extra)))
    assert exc.value.code == "MANIFEST_UNKNOWN_KEY"
    assert key in exc.value.detail


def test_unknown_overlay_key_is_named(tmp_path):
    with pytest.raises(ContractError) as exc:
        manifest.load_manifest(write(tmp_path, base()), overlay={"presets": {"extra": {"command": "x"}}, "checks": {}})
    assert exc.value.code == "MANIFEST_UNKNOWN_KEY"
    assert "checks" in exc.value.detail


def test_overlay_requires_the_presets_key(tmp_path):
    with pytest.raises(ContractError) as exc:
        manifest.load_manifest(write(tmp_path, base()), overlay={"unit": {"command": "x"}})
    assert exc.value.code == "MANIFEST_UNKNOWN_KEY"
    assert "unit" in exc.value.detail


def test_preset_conflict_names_both_sources(tmp_path):
    path = write(tmp_path, base())
    with pytest.raises(ContractError) as exc:
        manifest.load_manifest(path, overlay={"presets": {"unit": {"command": "false"}}})
    assert exc.value.code == "PRESET_CONFLICT"
    assert "orchestration.json" in exc.value.detail
    assert "overlay" in exc.value.detail


def test_preset_conflict_reports_the_overlay_spec(tmp_path):
    overlay = manifest.Overlay(data={"presets": {"unit": {"command": "false"}}}, source="dev:.hermes/presets/demo.json")
    path = write(tmp_path, base())
    with pytest.raises(ContractError) as exc:
        manifest.load_manifest(path, overlay=overlay)
    assert exc.value.code == "PRESET_CONFLICT"
    assert "dev:.hermes/presets/demo.json" in exc.value.detail
    assert str(path) in exc.value.detail


def test_skip_names_are_sorted_and_duplicates_rejected(tmp_path):
    loaded = load(
        tmp_path,
        presets={
            "a": {"command": "x", "skip_names": ["c", "b"]},
            "b": {"command": "x"},
            "c": {"command": "x"},
        },
    )
    assert loaded.presets["a"].skip_names == ("b", "c")
    with pytest.raises(ContractError) as exc:
        load(
            tmp_path,
            presets={
                "a": {"command": "x", "skip_names": ["b", "b"]},
                "b": {"command": "x"},
            },
        )
    assert exc.value.code == "MANIFEST_INVALID"


def test_skip_names_must_name_a_declared_preset(tmp_path):
    with pytest.raises(ContractError) as exc:
        load(tmp_path, presets={"a": {"command": "x", "skip_names": ["ghost"]}})
    assert exc.value.code == "PRESET_UNKNOWN"
    assert "ghost" in exc.value.detail


def test_skip_names_cannot_skip_itself(tmp_path):
    with pytest.raises(ContractError) as exc:
        load(tmp_path, presets={"a": {"command": "x", "skip_names": ["a"]}})
    assert exc.value.code == "MANIFEST_INVALID"


def test_skip_names_cycles_are_rejected(tmp_path):
    with pytest.raises(ContractError) as two_cycle:
        load(
            tmp_path,
            presets={
                "a": {"command": "x", "skip_names": ["b"]},
                "b": {"command": "x", "skip_names": ["a"]},
                "c": {"command": "x"},
            },
        )
    assert two_cycle.value.code == "MANIFEST_INVALID"
    assert "a -> b -> a" in two_cycle.value.detail

    with pytest.raises(ContractError) as three_cycle:
        load(
            tmp_path,
            presets={
                "a": {"command": "x", "skip_names": ["b"]},
                "b": {"command": "x", "skip_names": ["c"]},
                "c": {"command": "x", "skip_names": ["a"]},
            },
        )
    assert three_cycle.value.code == "MANIFEST_INVALID"
    assert "a -> b -> c -> a" in three_cycle.value.detail

    loaded = load(
        tmp_path,
        presets={
            "a": {"command": "x", "skip_names": ["b", "c"]},
            "b": {"command": "x", "skip_names": ["d"]},
            "c": {"command": "x", "skip_names": ["d"]},
            "d": {"command": "x"},
        },
    )
    assert manifest.effective_required(loaded.presets) == ("a",)


def test_skip_names_may_reference_an_overlay_preset(tmp_path):
    loaded = manifest.load_manifest(
        write(tmp_path, base(presets={"unit": {"command": "x", "skip_names": ["lint"]}})),
        overlay={"presets": {"lint": {"command": "ruff check ."}}},
    )
    assert loaded.presets["unit"].skip_names == ("lint",)


def test_run_option_defaults(tmp_path):
    preset = load(tmp_path).presets["unit"]
    assert preset.fail_fast is True
    assert preset.max_attempts == 1
    assert preset.skip_names == ()


@pytest.mark.parametrize("bad", [0, 11, "3", True])
def test_max_attempts_bounds(tmp_path, bad):
    with pytest.raises(ContractError) as exc:
        load(tmp_path, presets={"unit": {"command": "x", "max_attempts": bad}})
    assert exc.value.code == "MANIFEST_INVALID"


def test_fail_fast_must_be_a_boolean(tmp_path):
    with pytest.raises(ContractError) as exc:
        load(tmp_path, presets={"unit": {"command": "x", "fail_fast": "yes"}})
    assert exc.value.code == "MANIFEST_INVALID"


def test_preset_identity_is_preset_colon_task(tmp_path):
    preset = load(tmp_path).presets["unit"]
    assert preset.identity("t_ab12") == "unit:t_ab12"
    assert manifest.preset_identity("unit", "t_ab12") == "unit:t_ab12"


@pytest.mark.parametrize("task", ["", "t:ab", "t ab", None])
def test_preset_identity_rejects_ambiguous_task(task):
    with pytest.raises(ContractError):
        manifest.preset_identity("unit", task)


@pytest.mark.parametrize("kind", ["orchestration", "overlay"])
def test_schema_files_fail_closed(kind):
    schema = manifest.load_schema(kind)
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False


def test_schema_keys_match_the_validator():
    host = manifest.load_schema("orchestration")
    assert set(host["properties"]) == manifest.HOST_KEYS
    assert set(host["required"]) == set(manifest.REQUIRED)
    preset = host["$defs"]["preset"]
    assert preset["additionalProperties"] is False
    assert set(preset["properties"]) == manifest.HOST_PRESET_KEYS


def test_overlay_schema_forbids_host_only_keys():
    overlay = manifest.load_schema("overlay")
    assert set(overlay["properties"]) == manifest.OVERLAY_KEYS
    preset = overlay["$defs"]["preset"]
    assert preset["additionalProperties"] is False
    assert set(preset["properties"]) == manifest.OVERLAY_PRESET_KEYS
    assert manifest.OVERLAY_PRESET_KEYS < manifest.HOST_PRESET_KEYS


def test_cli_load_board_reads_a_v1_manifest(tmp_path):
    from worktree_gate import cli

    root = tmp_path / "host"
    board_dir = root.joinpath(*cli.BOARDS_SUBDIR, "demo")
    board_dir.mkdir(parents=True)
    write(board_dir, {**base(), "schema_version": 1})
    loaded = cli.load_board("demo", None, root=root)
    assert loaded.schema_version == 2
    assert sorted(loaded.presets) == ["unit"]
    assert loaded.presets["unit"].serial is True


def test_load_overlay_ignores_repository_selecting_git_env(tmp_path, monkeypatch):
    def make_repo(name: str, command: str) -> Path:
        repo = tmp_path / name
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, capture_output=True)
        overlay = repo / ".hermes" / "presets" / "demo.json"
        overlay.parent.mkdir(parents=True)
        overlay.write_text(json.dumps({"presets": {"lint": {"command": command}}}), encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=gate",
                "-c",
                "user.email=gate@example.invalid",
                "commit",
                "-qm",
                "base",
            ],
            check=True,
            capture_output=True,
        )
        return repo

    target = make_repo("target", "true")
    other = make_repo("other", "false")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))

    overlay = manifest.load_overlay(target, "main", "demo")
    assert overlay is not None
    assert overlay.data["presets"]["lint"]["command"] == "true"


def test_manifest_digest_hashes_exact_host_and_overlay_bytes(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, capture_output=True)
    overlay_path = repo / ".hermes" / "presets" / "demo.json"
    overlay_path.parent.mkdir(parents=True)
    overlay_path.write_text(json.dumps({"presets": {"lint": {"command": "true"}}}), encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=gate",
            "-c",
            "user.email=gate@example.invalid",
            "commit",
            "-qm",
            "base",
        ],
        check=True,
        capture_output=True,
    )
    host = tmp_path / "host.json"
    host.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "board_slug": "demo",
                "repo_root": str(repo),
                "base_ref": "refs/heads/main",
                "presets": {"unit": {"command": "true"}},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    host_only = manifest.load_manifest(host)
    assert host_only.digest == "sha256:" + hashlib.sha256(host.read_bytes()).hexdigest()
    overlay = manifest.load_overlay(repo, "refs/heads/main", "demo")
    assert overlay is not None
    merged = manifest.load_manifest(host, overlay=overlay)
    assert merged.digest != host_only.digest

    overlay_path.write_bytes(overlay_path.read_bytes() + b"\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=gate",
            "-c",
            "user.email=gate@example.invalid",
            "commit",
            "-qm",
            "same json, different blob bytes",
        ],
        check=True,
        capture_output=True,
    )
    changed = manifest.load_overlay(repo, "refs/heads/main", "demo")
    assert changed is not None
    merged_again = manifest.load_manifest(host, overlay=changed)
    assert merged_again.digest != merged.digest


def test_load_overlay_refuses_unresolvable_ref_and_allows_absent_path(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, capture_output=True)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=gate",
            "-c",
            "user.email=gate@example.invalid",
            "commit",
            "-qm",
            "base",
        ],
        check=True,
        capture_output=True,
    )

    assert manifest.load_overlay(repo, "refs/heads/main", "demo") is None
    with pytest.raises(ContractError) as exc:
        manifest.load_overlay(repo, "refs/heads/missing", "demo")
    assert exc.value.code == "REF_UNRESOLVED"


def test_load_overlay_reads_root_overlay_when_repo_root_is_a_subdirectory(tmp_path):
    repo = tmp_path / "repo"
    sub = repo / "sub"
    sub.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, capture_output=True)
    overlay_path = repo / ".hermes" / "presets" / "demo.json"
    overlay_path.parent.mkdir(parents=True)
    overlay_path.write_text(json.dumps({"presets": {"lint": {"command": "true"}}}), encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=gate",
            "-c",
            "user.email=gate@example.invalid",
            "commit",
            "-qm",
            "base",
        ],
        check=True,
        capture_output=True,
    )

    overlay = manifest.load_overlay(sub, "refs/heads/main", "demo")
    assert overlay is not None
    assert overlay.data["presets"]["lint"]["command"] == "true"
    assert manifest.load_overlay(sub, "refs/heads/main", "missing") is None


def test_empty_overlay_requires_presets(tmp_path):
    with pytest.raises(ContractError) as exc:
        manifest.load_manifest(write(tmp_path, base()), overlay={})
    assert exc.value.code == "MANIFEST_INVALID"


@pytest.mark.parametrize(
    "patch",
    [
        {"max_attempts": None},
        {"fail_fast": None},
        {"timeout_seconds": False},
        {"timeout_seconds": None},
        {"workdir": None},
        {"lock_free": None},
        {"cleanup_hooks": None},
        {"env_by_profile": None},
        {"skip_names": None},
    ],
)
def test_null_or_bool_optional_preset_fields_rejected(tmp_path, patch):
    with pytest.raises(ContractError) as exc:
        load(tmp_path, presets={"unit": {"command": "x", **patch}})
    assert exc.value.code == "MANIFEST_INVALID"


@pytest.mark.parametrize(
    "extra",
    [
        {"project_id": None},
        {"project_id": False},
        {"integrate": None},
        {"integrate": []},
        {"repo_root": 123},
    ],
)
def test_invalid_optional_host_fields_rejected(tmp_path, extra):
    with pytest.raises(ContractError) as exc:
        load(tmp_path, **extra)
    assert exc.value.code == "MANIFEST_INVALID"


def test_trailing_newline_rejected_in_identifiers_and_paths(tmp_path):
    with pytest.raises(ContractError) as exc:
        manifest.preset_identity("unit", "t_ab12\n")
    assert exc.value.code == "MANIFEST_INVALID"
    for bad in (
        {"board_slug": "demo\n"},
        {"worktree_dir": "wt\n"},
        {"presets": {"unit": {"command": "x", "workdir": "sub\n"}}},
    ):
        with pytest.raises(ContractError) as exc:
            load(tmp_path, **bad)
        assert exc.value.code == "MANIFEST_INVALID"


def test_v2_fixture_workdir_matches_both_schema_patterns():
    import re

    v2 = json.loads((FIXTURES / "manifest_v2.json").read_text(encoding="utf-8"))
    for kind in ("orchestration", "overlay"):
        schema = manifest.load_schema(kind)
        pattern = schema["$defs"]["preset"]["properties"]["workdir"]["pattern"]
        for preset in v2["presets"].values():
            assert re.fullmatch(pattern, preset["workdir"]) is not None


@pytest.mark.parametrize(
    "patch",
    [
        {"presets": {"unit": {"command": "   "}}},
        {"presets": {"unit": {"command": "x"}}, "branch_prefix": "   "},
    ],
)
def test_whitespace_only_command_and_branch_prefix_rejected(tmp_path, patch):
    with pytest.raises(ContractError) as exc:
        manifest.load_manifest(write(tmp_path, base(**patch)))
    assert exc.value.code == "MANIFEST_INVALID"


@pytest.mark.parametrize(
    "bad",
    [r"..\..\\", "C:/Windows", r"C:\Windows", r"\\server\share", r"sub\..\..\outside", "sub/../../outside"],
)
def test_windows_style_and_drive_workdir_rejected(tmp_path, bad):
    with pytest.raises(ContractError) as exc:
        load(tmp_path, presets={"unit": {"command": "x", "workdir": bad}})
    assert exc.value.code == "MANIFEST_INVALID"


@pytest.mark.parametrize(
    "bad",
    [r"..\..\\", "C:/Windows", r"C:\Windows", r"\\server\share", r"sub\..\..\outside", "sub/../../outside"],
)
def test_windows_style_and_drive_worktree_dir_rejected(tmp_path, bad):
    with pytest.raises(ContractError) as exc:
        load(tmp_path, worktree_dir=bad)
    assert exc.value.code == "MANIFEST_INVALID"


@pytest.mark.parametrize("bad", [r"..\..\\", "C:/Windows", r"C:\Windows", r"\\server\share", "../escape"])
def test_both_schemas_reject_windows_and_drive_escapes(bad):
    import re

    host = manifest.load_schema("orchestration")
    overlay = manifest.load_schema("overlay")
    assert re.fullmatch(host["$defs"]["preset"]["properties"]["workdir"]["pattern"], bad) is None
    assert re.fullmatch(overlay["$defs"]["preset"]["properties"]["workdir"]["pattern"], bad) is None
    assert re.fullmatch(host["properties"]["worktree_dir"]["pattern"], bad) is None


def test_both_schemas_accept_relative_paths_with_either_separator():
    import re

    host = manifest.load_schema("orchestration")
    overlay = manifest.load_schema("overlay")
    for good in ("sub/dir", r"sub\dir", "."):
        assert re.fullmatch(host["$defs"]["preset"]["properties"]["workdir"]["pattern"], good) is not None
        assert re.fullmatch(overlay["$defs"]["preset"]["properties"]["workdir"]["pattern"], good) is not None
        assert re.fullmatch(host["properties"]["worktree_dir"]["pattern"], good) is not None


def test_effective_required_applies_skip_names(tmp_path):
    loaded = load(
        tmp_path,
        presets={
            "a": {"command": "x", "skip_names": ["b"]},
            "b": {"command": "y"},
            "c": {"command": "z"},
        },
    )
    assert manifest.effective_required(loaded.presets) == ("a", "c")


def test_effective_required_does_not_apply_skip_names_of_unselected_presets(tmp_path):
    loaded = load(
        tmp_path,
        presets={
            "a": {"command": "x", "skip_names": ["b"]},
            "b": {"command": "y"},
        },
    )
    assert manifest.effective_required(loaded.presets, ("b",)) == ("b",)
