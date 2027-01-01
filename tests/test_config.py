import pytest

from pris.core.config import load_config, masked_config_view, update_config_sections


def test_voice_admin_defaults_off_and_survives_a_channel_save():
    cfg = load_config()
    assert cfg.voice.admin is False
    original = dict(cfg.raw["voice"])
    try:
        cfg = update_config_sections({"voice": original | {"admin": True}})
        assert cfg.voice.admin is True
        assert masked_config_view(cfg)["voice"]["admin"] is True
    finally:
        update_config_sections({"voice": original})


def test_voice_admin_must_be_a_boolean():
    voice = dict(load_config().raw["voice"]) | {"admin": "yes"}
    with pytest.raises(ValueError, match="voice.admin"):
        update_config_sections({"voice": voice})


def test_a_channel_hides_tools_and_skills_only_where_it_says_so():
    original = load_config().raw["channels"]
    voice = dict(original["voice"])
    try:
        cfg = update_config_sections({"channels": dict(original) | {"voice": voice | {"hide_tools": ["Workflow"], "hide_skills": ["a"]}}})
        assert cfg.channels["voice"].hide_tools == ("Workflow",) and cfg.channels["voice"].hide_skills == ("a",)
        assert cfg.channels["web"].hide_tools == () and cfg.channels["web"].hide_skills == ()
        with pytest.raises(ValueError, match="hide_tools"):
            update_config_sections({"channels": dict(original) | {"voice": voice | {"hide_tools": "Workflow"}}})
    finally:
        update_config_sections({"channels": original})
