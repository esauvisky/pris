"""The web chat's conversation list: searching messages, how each person arranged it and what its rows say."""
import asyncio

from pris.core import db, runtime


def _conversation(user, title: str, *texts: str) -> str:
    conversation_id = f"list-{title}"
    db.create_conversation(conversation_id, "web", user.id, title, "m")
    for text in texts:
        db.append_event(conversation_id, {"type": "user", "text": text, "images": [], "files": [], "at": 0})
    return conversation_id


def _found(client, words: str) -> dict[str, str | None]:
    return {row["id"]: row["snippet"] for row in client.get("/api/conversations", params={"q": words}).json()}


def test_search_finds_parts_of_words_whatever_their_case_and_accents(admin, admin_client, member_client):
    cid = _conversation(admin, "readings", "The soil moisture of the Álamo bed is 40% today.")
    _conversation(admin, "other", "Nothing about it.")
    for words in ("moistu", "OISTUR", "oistur bed", "álam", "alamo", "lamo", "40%"):
        assert list(_found(admin_client, words)) == [cid], words
    assert "m[oistur]e" in _found(admin_client, "oistur")[cid]
    assert "[Álamo]" in _found(admin_client, "alamo")[cid]
    # Every word has to be there, and a LIKE wildcard is only a character.
    assert _found(admin_client, "moistu absent") == {}
    assert _found(admin_client, "m_isture") == {}
    assert _found(member_client, "oistur") == {}


def test_a_long_message_found_inside_a_word_is_cut_around_it(admin, admin_client):
    cid = _conversation(admin, "long", "before " * 40 + "thermostat " + "after " * 40)
    snippet = _found(admin_client, "rmosta")[cid]
    assert snippet.startswith("...") and snippet.endswith("...") and "the[rmosta]t" in snippet and len(snippet) < 140


def test_a_search_lists_an_old_favorite_past_the_newest_matches(admin, admin_client, monkeypatch):
    old = _conversation(admin, "old-gutter", "clean the gutter")
    unkept = _conversation(admin, "older-gutter", "gutter again")
    new = _conversation(admin, "new-gutter", "gutter once more")
    db.set_favorite(old, "star")
    monkeypatch.setitem(db.search_conversations.__kwdefaults__, "limit", 1)
    assert list(_found(admin_client, "utte")) == [new, old]
    assert unkept not in _found(admin_client, "utte")


def test_list_prefs_are_each_persons_own_and_change_field_by_field(admin_client, member_client, unlinked_client):
    nothing = {"source": "", "favorites": False, "unread": False, "collapsed": []}
    assert admin_client.get("/api/list-prefs").json() == nothing
    assert admin_client.put("/api/list-prefs", json={"source": "cron", "favorites": True}).status_code == 204
    assert admin_client.put("/api/list-prefs", json={"collapsed": ["recent", "needs"]}).status_code == 204
    assert admin_client.put("/api/list-prefs", json={"favorites": False}).status_code == 204
    saved = {"source": "cron", "favorites": False, "unread": False, "collapsed": ["recent", "needs"]}
    assert admin_client.get("/api/list-prefs").json() == saved
    assert admin_client.put("/api/list-prefs", json={"collapsed": []}).status_code == 204
    assert admin_client.get("/api/list-prefs").json() == saved | {"collapsed": []}
    assert member_client.get("/api/list-prefs").json() == nothing
    assert admin_client.put("/api/list-prefs", json={"collapsed": ["elsewhere"]}).status_code == 422
    assert admin_client.put("/api/list-prefs", json={"source": None}).status_code == 422
    assert unlinked_client.get("/api/list-prefs").status_code == 403
    assert unlinked_client.put("/api/list-prefs", json={"unread": True}).status_code == 403


def test_a_row_says_since_when_it_waits_and_what_it_is_doing(admin, admin_client):
    waiting = _conversation(admin, "waits", "Ask me")
    first = db.create_pending_question(waiting, "One?", None, False)
    db.create_pending_question(waiting, "Two?", None, False)
    working = _conversation(admin, "works", "Do it")
    seen = []

    def row(conversation_id: str) -> dict:
        return next(r for r in admin_client.get("/api/conversations").json() if r["id"] == conversation_id)

    class FakeTurn:
        conversation = runtime.ensure_conv_dirs(working)
        channel = "web"
        finished = False
        failed = None
        started_at = 1000.0
        pending = ()

        async def events(self):
            seen.append(row(working))
            yield {"type": "tool_use", "agent": None, "id": "t1", "name": "Bash", "input": {}}
            # A subagent's calls are not what the conversation is doing.
            yield {"type": "tool_use", "agent": "t1", "id": "t2", "name": "Read", "input": {}}
            seen.append(row(working))

    async def run() -> None:
        entry = runtime.RUNS[working] = runtime.Run(FakeTurn())
        await runtime._drive(working, entry)

    asyncio.run(run())
    assert [(r["state"], r["activity"]) for r in seen] == [
        ("running", {"started_at": 1000.0, "last_tool": None}),
        ("running", {"started_at": 1000.0, "last_tool": "Bash"}),
    ]
    assert row(working)["activity"] is None and row(working)["waiting_since"] is None
    assert row(waiting)["waiting_since"] == first["created_at"] and row(waiting)["activity"] is None
