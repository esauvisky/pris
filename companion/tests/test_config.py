import json

import pytest

from pris_bridge import config


def test_owner_and_requesters_come_from_the_configuration(cfg):
    use = cfg.actions["jazz.echo"]
    assert use.owner.name == "jazz" and use.requesters == {"u-emi"}


def test_an_action_cannot_use_a_source_of_somebody_else(raw, parse):
    raw["actions"]["emi.echo"]["secrets"]["login"]["source"] = "jazz-stub"
    with pytest.raises(ValueError, match="does not belong to emi"):
        parse(raw)


@pytest.mark.parametrize("change", [
    lambda raw: raw["actions"].update(unknown=raw["actions"]["emi.echo"]),
    lambda raw: raw["sources"]["emi-stub"].update(type="unknown"),
    lambda raw: raw["sources"]["emi-stub"].update(owner="nobody"),
    lambda raw: raw["actions"]["emi.echo"].update(requesters=["nobody"]),
    lambda raw: raw["actions"]["emi.echo"].update(secrets={}),
    lambda raw: raw["actions"]["emi.echo"]["secrets"]["login"].update(ref="--help"),
    lambda raw: raw["pris"].update(url="http://pris.example"),
    lambda raw: raw["pris"].update(url="https://pris.example/"),
    lambda raw: raw.update(extra=1),
])
def test_a_wrong_configuration_does_not_load(raw, parse, change):
    change(raw)
    with pytest.raises((ValueError, KeyError)):
        parse(raw)


def test_a_readable_file_is_refused_and_a_passkey_is_added(tmp_path, raw):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(raw))
    path.chmod(0o644)
    with pytest.raises(PermissionError):
        config.read_raw(path)
    path.chmod(0o600)
    config.add_passkey("jazz", config.Passkey("new", "key"), path)
    assert config.read_raw(path)["people"]["jazz"]["passkeys"][-1] == {"id": "new", "public_key": "key"}
    assert path.stat().st_mode & 0o777 == 0o600
