"""The web chat's open conversation: reading it again, and what forks and edits keep. No turn reaches a model."""
import time
import uuid

from pris.core import db


def conversation(user) -> str:
    cid = str(uuid.uuid4())
    db.create_conversation(cid, "web", user.id, "Garden plan", "m")
    db.append_event(cid, {"type": "user", "text": "plan", "images": [], "files": [], "at": time.time()})
    return cid


def test_an_open_conversation_is_sent_again_only_after_something_happened(admin, admin_client, member_client):
    cid = conversation(admin)
    drawn = admin_client.get(f"/api/conversations/{cid}").json()["activity"]
    assert admin_client.get(f"/api/conversations/{cid}", params={"activity": drawn}).status_code == 204
    assert member_client.get(f"/api/conversations/{cid}", params={"activity": drawn}).status_code == 404
    db.append_event(cid, {"type": "notice", "text": "from another surface"})
    again = admin_client.get(f"/api/conversations/{cid}", params={"activity": drawn})
    assert again.status_code == 200 and again.json()["events"][-1]["text"] == "from another surface"
    assert again.json()["activity"] != drawn
