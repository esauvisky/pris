import json
import re
import uuid

import httpx
import pytest

from pris.core import config, db, deep_search


def conversation(user, title: str, *messages: str, source: str = "web") -> str:
    conversation_id = str(uuid.uuid4())
    db.create_conversation(conversation_id, source, user.id, title, "m")
    for text in messages:
        db.append_event(conversation_id, {"type": "user", "text": text, "at": 1.0})
    return conversation_id


@pytest.fixture
def deep_on():
    before = config.load_config().raw
    config.update_config_sections({"deep_search": {"role": "fast"}})
    yield
    config.save_raw_config(before)


@pytest.fixture
def model(monkeypatch):
    """The gateway. `answer` maps the listed conversations to the model's reply text; `calls` keeps each list."""
    state = type("Model", (), {"calls": [], "prompts": [], "answer": staticmethod(lambda listed: "[]")})()

    def handler(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["messages"][0]["content"]
        listed = json.loads(re.search(r"^Conversations:\n(.*)$", prompt, re.MULTILINE).group(1))
        state.prompts.append(prompt)
        state.calls.append(listed)
        return httpx.Response(200, json={"content": [{"type": "text", "text": state.answer(listed)}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return state


def pick(*titles: str):
    """A model reply naming the listed conversations with these titles, in this order."""
    def answer(listed: list[dict]) -> str:
        positions = {row["title"]: row["i"] for row in listed}
        return json.dumps([positions[title] for title in titles])

    return answer


def search(client, description: str = "the one about plums"):
    return client.post("/api/deep-search", json={"description": description})


def test_off_by_default_and_no_model_is_asked(admin_client, model):
    assert admin_client.get("/api/meta").json()["deep_search"] is False
    assert search(admin_client).status_code == 409
    assert model.calls == []


def test_the_found_conversations_come_in_the_models_order(admin, admin_client, deep_on, model):
    older = conversation(admin, "plum jam", "boil the plums", source="telegram")
    newer = conversation(admin, "plum tart", "one", "two " + "x" * 300, "three", "four")
    db.mark_unread(older, 1)
    model.answer = lambda listed: "```json\n" + pick("plum jam", "plum tart", "plum jam")(listed) + "\n```"
    assert admin_client.get("/api/meta").json()["deep_search"] is True
    rows = search(admin_client).json()
    assert [row["id"] for row in rows] == [older, newer]
    assert rows[0]["unread"] == 1 and rows[1]["unread"] is None and rows[0]["state"] == "idle"
    listed = {row["title"]: row for row in model.calls[0]}
    assert listed["plum jam"]["channel"] == "telegram" and listed["plum jam"]["first"] == ["boil the plums"]
    assert listed["plum tart"]["first"] == ["one"]
    assert listed["plum tart"]["last"] == [("two " + "x" * 300)[:160], "three", "four"]
    assert model.prompts[0].endswith("the one about plums")
    # Every test shares one root: an unread conversation left behind would be listed by the others.
    db.mark_read(older)


def test_only_the_callers_conversations_reach_the_model(admin, member, admin_client, member_client, unlinked_client, deep_on, model):
    conversation(admin, "admin secret fig", "the admin's fig")
    own = conversation(member, "member fig", "my fig")
    resume = conversation(member, "resume fig", "/resume fig")
    db.start_resume_search(resume)
    model.answer = pick("member fig")
    assert [row["id"] for row in search(member_client).json()] == [own]
    assert "admin secret fig" not in model.prompts[0] and "the admin's fig" not in model.prompts[0]
    assert "resume fig" not in model.prompts[0]
    assert search(unlinked_client).status_code == 403
    assert len(model.calls) == 1


def test_only_the_newest_conversations_are_listed(admin, admin_client, deep_on, model, monkeypatch):
    monkeypatch.setattr(deep_search, "CONVERSATIONS", 2)
    for title in ("kiwi one", "kiwi two", "kiwi three"):
        conversation(admin, title)
    assert search(admin_client).json() == []
    assert [row["title"] for row in model.calls[0]] == ["kiwi three", "kiwi two"]


def test_a_rewound_conversation_keeps_its_messages_in_order(admin):
    conversation_id = conversation(admin, "rewound", "first", "second", "third")
    db.delete_events_from(conversation_id, 3)
    db.append_event(conversation_id, {"type": "user", "text": "third again", "at": 1.0})
    assert db.user_texts([conversation_id])[conversation_id] == ["first", "second", "third again"]


@pytest.mark.parametrize("answer", ["none of them", '{"i": 0}', "[999999]", "[-1]", "[true]"])
def test_an_answer_that_is_not_a_list_of_listed_conversations_fails(admin, admin_client, deep_on, model, answer):
    conversation(admin, "date")
    model.answer = lambda listed: answer
    with pytest.raises(ValueError):
        search(admin_client)


def test_plain_search_never_asks_a_model(admin, admin_client, deep_on, model):
    conversation(admin, "lime pie", "lime")
    assert admin_client.get("/api/conversations", params={"q": "lime"}).json()
    assert model.calls == []
    assert search(admin_client, "   ").status_code == 422
    assert model.calls == []


def test_the_admin_panel_sets_the_role(admin_client, member_client):
    before = config.load_config().raw
    url = "/api/admin/config"
    try:
        assert admin_client.get(url).json()["deep_search"] is None
        assert admin_client.put(url, json={"deep_search": {"role": "fast"}}).json()["deep_search"] == {"role": "fast"}
        assert admin_client.put(url, json={"deep_search": {"role": "nope"}}).status_code == 400
        assert member_client.put(url, json={"deep_search": None}).status_code == 403
        assert config.load_config().deep_search.role == "fast"
        assert admin_client.put(url, json={"deep_search": None}).json()["deep_search"] is None
        assert "deep_search" not in config.load_config().raw
    finally:
        config.save_raw_config(before)
