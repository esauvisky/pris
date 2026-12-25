"""What the web composer sends: attachments and their tokens. No agent turn: runtime.Turn is replaced."""
import base64
import time

import pytest

from conftest import _client
from pris.core import db, runtime, users

IMAGE = {"media_type": "image/png", "data": base64.b64encode(b"png").decode(), "number": 2}


@pytest.fixture
def client():
    """A browser of its own person, so what these tests write shows in no other test's lists."""
    user = users.create_user("Cai", is_admin=False, telegram_id="333")
    yield _client(user)
    users.delete_user(user.id, acting_user_id=None)


@pytest.fixture
def turns(monkeypatch):
    """The turns started, without an agent: each answers at once."""
    seen = []

    class FakeTurn:
        def __init__(self, **kwargs):
            vars(self).update(kwargs)
            self.finished, self.failed, self.interrupting = False, None, False
            self.started_at = time.time()
            self.pending = []
            seen.append(self)

        async def events(self):
            self.finished = True
            yield {
                "type": "result", "subtype": "success", "is_error": False, "errors": None, "result": "Done",
                "duration_ms": 1, "num_turns": 1, "usage": None, "total_cost_usd": None,
                "interrupted": False, "waiting": False,
            }

    monkeypatch.setattr(runtime, "Turn", FakeTurn)
    return seen


def send(client, **body) -> str:
    response = client.post("/api/chat", json={"message": "", **body})
    assert response.status_code == 200, response.text
    return db._conn.execute("SELECT id FROM conversations ORDER BY rowid DESC LIMIT 1").fetchone()["id"]


def asked(cid: str) -> dict:
    return [e for e in db.conversation_events(cid) if e["type"] == "user"][-1]


def test_an_image_without_words_gets_a_prompt_and_a_name(turns, client):
    cid = send(client, images=[IMAGE])
    assert turns[0].prompt.startswith("Analyze this image.") and "[Image #2]" in turns[0].prompt
    # The API takes no field of the composer's on an image.
    assert turns[0].images == [{"media_type": "image/png", "data": IMAGE["data"]}]
    assert asked(cid)["text"] == "" and asked(cid)["image_numbers"] == [2]
    assert db.get_conversation(cid)["title"] == "Image"


def test_files_without_words_name_the_conversation(turns, client):
    files = [{"name": "a.txt", "data": "aGk=", "number": 1}, {"name": "b.txt", "data": "aGk="}]
    cid = send(client, files=files)
    assert "uploaded as a.txt" in turns[0].prompt and "Analyze" not in turns[0].prompt
    first, second = asked(cid)["files"]
    assert first["number"] == 1 and "number" not in second
    assert db.get_conversation(cid)["title"] == "a.txt, b.txt"


def test_retry_with_new_words_still_names_the_images(turns, client):
    cid = send(client, message="look", images=[IMAGE])
    response = client.post("/api/chat", json={"conversation_id": cid, "message": "/retry look again"})
    assert response.status_code == 200, response.text
    assert turns[1].prompt.startswith("look again") and "[Image #2]" in turns[1].prompt
    assert asked(cid)["image_numbers"] == [2]


def test_an_edit_still_names_the_images(turns, client):
    cid = send(client, message="look", images=[IMAGE])
    seq = db.conversation_events_with_seq(cid)[0][0]
    response = client.post(f"/api/conversations/{cid}/edit", json={"seq": seq, "message": "look closer"})
    assert response.status_code == 200, response.text
    assert turns[1].prompt.startswith("look closer") and "[Image #2]" in turns[1].prompt
    assert asked(cid)["image_numbers"] == [2]
