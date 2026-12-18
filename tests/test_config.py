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
