from pathlib import Path

import kanban_ops_plugin as plugin
import pytest


class RecordingCtx:
    def __init__(self, settings=None, config_raises=False):
        self.skills = []
        self.cli = []
        self.sections = []
        self.settings = settings or {}
        self.config_raises = config_raises

    def register_cli_command(self, *args, **kwargs):
        self.cli.append((args, kwargs))

    def register_skill(self, name, path, description="", frontmatter=None):
        self.skills.append({"name": name, "path": Path(path), "description": description})

    def register_system_prompt_section(self, id, content, **kwargs):
        self.sections.append({"id": id, "content": content, "kwargs": kwargs})

    def get_config(self, key, default=None):
        if self.config_raises:
            raise RuntimeError("unreadable config")
        return self.settings.get(key, default)


class CliOnlyCtx(RecordingCtx):
    def __getattribute__(self, name):
        if name in {"register_skill", "register_system_prompt_section"}:
            raise AttributeError(name)
        return object.__getattribute__(self, name)


def test_register_registers_flow_cli():
    ctx = RecordingCtx()
    plugin.register(ctx)
    assert [args[0] for args, _ in ctx.cli] == ["flow"]


def test_bundled_skills_are_registered_by_default():
    ctx = RecordingCtx()
    plugin.register(ctx)
    assert [skill["name"] for skill in ctx.skills] == ["observe-board", "scaffold-profiles", "setup-host"]
    for skill in ctx.skills:
        assert skill["path"].is_file()
        assert skill["path"].name == "SKILL.md"
        assert skill["description"]


def test_skills_can_be_switched_off_while_the_cli_stays():
    ctx = RecordingCtx(settings={"auto_register_skills": False})
    plugin.register(ctx)
    assert ctx.skills == []
    assert [args[0] for args, _ in ctx.cli] == ["flow"]


def test_unreadable_config_keeps_the_skills_on():
    ctx = RecordingCtx(config_raises=True)
    plugin.register(ctx)
    assert [skill["name"] for skill in ctx.skills] == ["observe-board", "scaffold-profiles", "setup-host"]


def test_host_without_skill_surface_is_tolerated():
    ctx = CliOnlyCtx()
    plugin.register(ctx)
    assert [args[0] for args, _ in ctx.cli] == ["flow"]


def test_register_skills_reports_what_it_registered():
    ctx = RecordingCtx()
    assert plugin.register_skills(ctx) == ("observe-board", "scaffold-profiles", "setup-host")


@pytest.mark.parametrize("name", ["observe-board", "scaffold-profiles", "setup-host"])
def test_skill_files_are_procedures_with_matching_frontmatter(name):
    path = plugin.SKILLS_DIR / name / "SKILL.md"
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    frontmatter = text.split("---", 2)[1]
    assert f"name: {name}" in frontmatter
    assert "description:" in frontmatter
    assert "hermes flow" in text


def test_skill_registry_names_have_no_colon_and_are_unique():
    names = [name for name, _ in plugin.SKILLS]
    assert len(names) == len(set(names))
    assert all(":" not in name for name in names)


def test_setup_host_skill_is_procedure_only_and_forbids_self_configuration():
    text = (plugin.SKILLS_DIR / "setup-host" / "SKILL.md").read_text(encoding="utf-8")
    for policy_token in (
        "allow_push",
        "unmapped_profile_policy",
        "operator_profiles",
        "CONFIG_INVALID",
        "UNMAPPED_PROFILE",
        "write_globs",
    ):
        assert policy_token not in text
    assert "Never pass `--apply`" in text
    assert "hermes plugins enable" in text and "--check" in text
    assert "unmapped profile" in text.lower()


def test_verification_contract_section_is_registered_and_bounded():
    ctx = RecordingCtx()
    plugin.register(ctx)
    assert [section["id"] for section in ctx.sections] == [plugin.SYSTEM_PROMPT_SECTION_ID]
    section = ctx.sections[0]
    assert isinstance(section["content"], str)
    assert 0 < len(section["content"]) <= plugin.VERIFICATION_CONTRACT_MAX_CHARS
    assert plugin.VERIFICATION_CONTRACT_MAX_CHARS <= 4000
    assert section["kwargs"]["max_chars"] == plugin.VERIFICATION_CONTRACT_MAX_CHARS


def test_verification_contract_is_static_and_holds_no_per_task_state():
    content = plugin.verification_contract()
    assert content == plugin.verification_contract()
    assert "{{" not in content
    assert "HERMES_KANBAN_TASK" not in content
    assert "t_acc029de" not in content
    assert "verify" in content.lower()


def test_section_id_is_lowercase_and_valid():
    section_id = plugin.SYSTEM_PROMPT_SECTION_ID
    assert section_id == section_id.lower()
    assert len(section_id) <= 128
    assert all(char.isalnum() or char in "._-" for char in section_id)


def test_contract_can_be_switched_off_while_skills_stay():
    ctx = RecordingCtx(settings={"auto_register_contract": False})
    plugin.register(ctx)
    assert ctx.sections == []
    assert [skill["name"] for skill in ctx.skills] == ["observe-board", "scaffold-profiles", "setup-host"]


def test_host_without_prompt_section_surface_is_tolerated():
    ctx = CliOnlyCtx()
    plugin.register_verification_contract(ctx)
    assert ctx.sections == []
