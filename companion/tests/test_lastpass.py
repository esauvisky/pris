import asyncio
import json

import pytest

from pris_bridge.parts import Locked
from pris_bridge.sources.lastpass import LastPass


@pytest.fixture
def lpass(tmp_path, monkeypatch):
    """A stand-in for the lpass command. unlocked: whether its agent has the key."""
    def install(unlocked: bool) -> LastPass:
        entry = json.dumps([{"id": "42", "name": "Shop", "username": "emi", "password": "p w'\"é"}])
        (tmp_path / "entry").write_text(entry)
        command = tmp_path / "lpass"
        command.write_text(
            f'#!/bin/sh\necho "$LPASS_HOME $LPASS_DISABLE_PINENTRY $*" >> {tmp_path}/calls\n'
            f'case "$1" in status) exit {0 if unlocked else 1};; show) cat {tmp_path}/entry;; esac\n')
        command.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
        return LastPass(tmp_path / "home-emi")

    return install


def test_reads_an_entry_of_its_own_account(lpass, tmp_path):
    secret = asyncio.run(lpass(True).read("42"))
    assert secret["username"] == "emi" and secret["password"] == "p w'\"é"
    assert "p w" not in repr(secret) and "p w" not in f"{secret}"
    assert (tmp_path / "calls").read_text().splitlines() == [
        f"{tmp_path}/home-emi 1 status --quiet", f"{tmp_path}/home-emi 1 show --json 42"]


def test_a_locked_vault_is_not_asked_for_an_entry(lpass, tmp_path):
    with pytest.raises(Locked):
        asyncio.run(lpass(False).read("42"))
    assert len((tmp_path / "calls").read_text().splitlines()) == 1
