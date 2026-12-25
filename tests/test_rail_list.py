"""The web chat's conversation list: searching messages, how each person arranged it and what its rows say."""
from pris.core import db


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
