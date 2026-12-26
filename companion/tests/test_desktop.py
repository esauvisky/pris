import asyncio

import pytest

from pris_bridge.desktop import notify


@pytest.fixture
def notify_send(tmp_path, monkeypatch):
    """A stand-in for notify-send that writes down its arguments, one per line."""
    def install(code: int) -> None:
        command = tmp_path / "notify-send"
        command.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {tmp_path}/args\necho 7\necho broken >&2\nexit {code}\n')
        command.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")

    return install


def test_text_cannot_be_an_option_or_markup(notify_send, tmp_path):
    notify_send(0)
    assert asyncio.run(notify("--help", "<b>x</b> & y", None)) == "7"
    args = (tmp_path / "args").read_text().splitlines()
    assert args[-3:] == ["--", "--help", "&lt;b&gt;x&lt;/b&gt; &amp; y"]
    asyncio.run(notify("t", "x", "7"))
    assert "--replace-id=7" in (tmp_path / "args").read_text().splitlines()


def test_a_failure_says_why(notify_send):
    notify_send(1)
    with pytest.raises(RuntimeError, match="broken"):
        asyncio.run(notify("t", "x", None))
