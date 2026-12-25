"""The question a conversation's rail row carries, so that it can be answered from the list."""
import pytest

from pris.core import db

OPTIONS = [{"label": "Now", "description": "Start at once"}, {"label": "Later", "description": ""}]


def _asking(user, *questions, title: str) -> tuple[str, list[str]]:
    conversation_id = f"rail-{title}"
    db.create_conversation(conversation_id, "web", user.id, title, "m")
    ids = [db.create_pending_question(conversation_id, text, options, multi)["id"] for text, options, multi in questions]
    return conversation_id, ids


def _row(client, conversation_id: str, **params) -> dict:
    [row] = [r for r in client.get("/api/conversations", params=params).json() if r["id"] == conversation_id]
    return row


def test_a_single_select_question_is_answered_from_its_row(admin, admin_client, member_client):
    conversation_id, [qid] = _asking(admin, ("When?", OPTIONS, False), title="single")
    row = _row(admin_client, conversation_id)
    assert row["state"] == "needs_you" and row["question"] == {"id": qid, "question": "When?", "options": OPTIONS}
    assert conversation_id not in [r["id"] for r in member_client.get("/api/conversations").json()]
    assert member_client.post(f"/api/questions/{qid}/answer", json={"answer": "Now"}).status_code == 404
    assert admin_client.post(f"/api/questions/{qid}/answer", json={"answer": "Now"}).status_code == 200
    row = _row(admin_client, conversation_id)
    assert row["state"] == "idle" and row["question"] is None


@pytest.mark.parametrize("title,questions", [
    ("multi", [("Which?", OPTIONS, True)]),
    ("free", [("Name it", None, False)]),
    ("previews", [("Layout?", [{"label": "A", "description": "", "preview": "[x]"}, {"label": "B", "description": ""}], False)]),
    ("several", [("When?", OPTIONS, False), ("Where?", OPTIONS, False)]),
])
def test_other_questions_wait_in_the_conversation(admin, admin_client, title, questions):
    conversation_id, _ = _asking(admin, *questions, title=title)
    row = _row(admin_client, conversation_id)
    assert row["state"] == "needs_you" and row["question"] is None


def test_the_last_of_several_questions_is_offered_and_a_search_row_has_it_too(admin, admin_client):
    conversation_id, [first, second] = _asking(admin, ("When?", OPTIONS, False), ("Where?", OPTIONS, False), title="quince")
    db.answer_pending_question(first, "Now")
    assert _row(admin_client, conversation_id)["question"]["id"] == second
    assert _row(admin_client, conversation_id, q="quince")["question"]["id"] == second
