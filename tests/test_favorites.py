import uuid

from pris.core import db


def conversation(user, title: str, source: str = "web") -> str:
    conversation_id = str(uuid.uuid4())
    db.create_conversation(conversation_id, source, user.id, title, "m")
    return conversation_id


def test_a_favorite_is_kept_for_its_owner(admin, admin_client, member_client):
    conversation_id = conversation(admin, "starred plan")
    url = f"/api/conversations/{conversation_id}/favorite"
    assert conversation_id not in admin_client.get("/api/favorites").json()
    assert admin_client.put(url).status_code == 204 and admin_client.put(url).status_code == 204
    assert admin_client.get("/api/favorites").json().count(conversation_id) == 1
    assert conversation_id not in member_client.get("/api/favorites").json()
    assert admin_client.delete(url).status_code == 204 and admin_client.delete(url).status_code == 204
    assert conversation_id not in admin_client.get("/api/favorites").json()


def test_favorite_routes_serve_only_the_callers_conversations(admin, admin_client, member_client, unlinked_client):
    conversation_id = conversation(admin, "not yours")
    url = f"/api/conversations/{conversation_id}/favorite"
    assert member_client.put(url).status_code == 404
    assert admin_client.put("/api/conversations/nope/favorite").status_code == 404
    assert conversation_id not in admin_client.get("/api/favorites").json()
    assert admin_client.put(url).status_code == 204
    assert member_client.delete(url).status_code == 404
    assert conversation_id in admin_client.get("/api/favorites").json()
    assert unlinked_client.get("/api/favorites").status_code == 403
    assert unlinked_client.put(url).status_code == 403 and unlinked_client.delete(url).status_code == 403
    admin_client.delete(url)


def test_a_favorite_is_listed_however_old_it_is(admin, admin_client, monkeypatch):
    old = conversation(admin, "ancient walnut")
    db.append_event(old, {"type": "user", "text": "the quince harvest"})
    db._conn.execute("UPDATE conversations SET last_activity_at = 1 WHERE id = ?", (old,))
    newer = conversation(admin, "fresh walnut")
    db.append_event(newer, {"type": "user", "text": "another quince"})
    # Lists and searches that stop at their newest row.
    monkeypatch.setattr(db.list_conversations, "__defaults__", (1,))
    monkeypatch.setitem(db.search_conversations.__kwdefaults__, "limit", 1)

    def listed(**params) -> list[str]:
        return [row["id"] for row in admin_client.get("/api/conversations", params=params).json()]

    # In a message and in a title.
    queries = [{}, {"q": "quince"}, {"q": "walnut"}, {"source": "web"}]
    for params in queries:
        assert listed(**params) == [newer], params
    assert admin_client.put(f"/api/conversations/{old}/favorite").status_code == 204
    for params in queries:
        ids = listed(**params)
        assert ids.index(newer) < ids.index(old) and len(ids) == len(set(ids)), params
    assert old not in listed(source="cron") and old not in listed(q="nothing-like-it")
    admin_client.delete(f"/api/conversations/{old}/favorite")
