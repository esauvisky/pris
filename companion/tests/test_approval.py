import asyncio

import pytest

from conftest import ORIGIN
from pris_bridge import approval
from pris_bridge.approval import Approvals, Decision, Refused


def run(cfg, answer, owner="emi"):
    """Opens a request, lets answer(approvals, pending) act on it and returns the decision."""
    async def go():
        approvals = Approvals(ORIGIN, "pris.example")
        pending = approvals.open("r1", cfg.people[owner])
        waiting = asyncio.create_task(approvals.wait("r1"))
        await asyncio.sleep(0)
        answer(approvals, pending)
        return await asyncio.wait_for(waiting, 5)

    return asyncio.run(go())


def test_passkey_approves(cfg, keys):
    assert run(cfg, lambda a, p: a.passkey("r1", keys["emi"].sign(p.challenge))) == Decision("approved", "web")


def test_telegram_approves_and_denies(cfg):
    assert run(cfg, lambda a, p: a.telegram(p.token, 111, True)) == Decision("approved", "telegram")
    assert run(cfg, lambda a, p: a.telegram(p.token, 111, False)) == Decision("denied", "telegram")


@pytest.mark.parametrize("attempt", [
    lambda a, p, k: a.passkey("r1", k["emi"].sign(b"another challenge of 32 bytes...")),
    lambda a, p, k: a.passkey("r1", k["emi"].sign(p.challenge, origin="https://evil.example")),
    lambda a, p, k: a.passkey("r1", k["emi"].sign(p.challenge, rp_id="evil.example")),
    lambda a, p, k: a.passkey("r1", k["emi"].sign(p.challenge, verified=False)),
    lambda a, p, k: a.passkey("r1", k["jazz"].sign(p.challenge)),
    lambda a, p, k: a.passkey("r1", k["jazz"].sign(p.challenge) | {"id": k["emi"].id, "rawId": k["emi"].id}),
    lambda a, p, k: a.passkey("r1", {}),
    lambda a, p, k: a.passkey("r2", k["emi"].sign(p.challenge)),
    lambda a, p, k: a.telegram(p.token, 222, True),
    lambda a, p, k: a.telegram("r1", 111, True),
])
def test_what_does_not_count_leaves_the_request_open(cfg, keys, attempt):
    def answer(approvals, pending):
        with pytest.raises(Refused):
            attempt(approvals, pending, keys)
        assert not pending.decided.done()
        approvals.withdraw("r1", "denied", "web")

    assert run(cfg, answer).outcome == "denied"


def test_the_first_answer_wins(cfg, keys):
    def answer(approvals, pending):
        approvals.telegram(pending.token, 111, False)
        with pytest.raises(Refused):
            approvals.passkey("r1", keys["emi"].sign(pending.challenge))

    assert run(cfg, answer) == Decision("denied", "telegram")


def test_a_signature_is_good_for_one_request_only(cfg, keys):
    async def go():
        approvals = Approvals(ORIGIN, "pris.example")
        old = approvals.open("r1", cfg.people["emi"])
        signed = keys["emi"].sign(old.challenge)
        approvals.passkey("r1", signed)
        await approvals.wait("r1")
        with pytest.raises(Refused):
            approvals.passkey("r1", signed)
        approvals.open("r1", cfg.people["emi"])
        with pytest.raises(Refused):
            approvals.passkey("r1", signed)

    asyncio.run(go())


def test_no_answer_expires(cfg, keys, monkeypatch):
    monkeypatch.setattr(approval, "APPROVAL_SECONDS", 0.05)
    assert run(cfg, lambda a, p: None) == Decision("expired", "system")


def test_pris_cannot_withdraw_into_an_approval(cfg):
    def answer(approvals, pending):
        with pytest.raises(ValueError):
            approvals.withdraw("r1", "approved", "web")
        approvals.withdraw("r1", "cancelled", "system")

    assert run(cfg, answer).outcome == "cancelled"
