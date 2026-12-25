"""Every test runs against one throwaway root made by `pris init`: real git, real SQLite, no agent turns.
PRIS_ROOT has to be set before anything of pris is imported, because pris.core.config reads it at import."""
import math
import os
import shutil
import tempfile
import types
import uuid
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="pris-tests-"))
os.environ["PRIS_ROOT"] = str(ROOT)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from pris.init import init_root  # noqa: E402

init_root(ROOT)

from pris.channels.web.app import web_app  # noqa: E402
from pris.core import brain, db, runtime, skills, users, websessions  # noqa: E402
from pris.core.config import BRAIN_DIR  # noqa: E402

ADMIN = users.create_user("Ana", is_admin=True, telegram_id="111")
MEMBER = users.create_user("Bia", is_admin=False, telegram_id="222")
BASE_HEAD = brain.head(BRAIN_DIR)


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(ROOT)


@pytest.fixture(autouse=True)
def pristine_brain():
    """Each test starts and ends on the brain as it was after setup, with nothing uncommitted."""
    yield
    brain.git(BRAIN_DIR, "reset", "-q", "--hard", BASE_HEAD)
    brain.git(BRAIN_DIR, "clean", "-qfd")
    # Git keeps no empty directory, so the clean removed the ones `pris init` made.
    for name in ("prompts", "scripts", "skills"):
        (BRAIN_DIR / name).mkdir(exist_ok=True)
    runtime.RUNS.clear()
    skills.sync_workspace_skills()


@pytest.fixture(autouse=True)
def no_published_efforts(monkeypatch):
    """No test reads the gateway's /v1/models: every model takes every effort unless a test says otherwise."""
    from pris.core import config

    cfg = config.load_config()
    monkeypatch.setattr(config, "_published_efforts", {cfg.llm.base_url: (math.inf, {})})


@pytest.fixture
def admin():
    return users.get_user(ADMIN.id)


@pytest.fixture
def member():
    return users.get_user(MEMBER.id)


def _client(user) -> TestClient:
    client = TestClient(web_app, follow_redirects=False)
    assert client.post("/api/session", json={"name": "Probe"}).status_code == 201
    if user is not None:
        code = client.post("/api/link-code").json()["code"]
        assert websessions.redeem_link_code(code, user).status == "linked"
    return client


@pytest.fixture
def admin_client(admin):
    return _client(admin)


@pytest.fixture
def member_client(member):
    return _client(member)


@pytest.fixture
def unlinked_client():
    return _client(None)


@pytest.fixture
def fake_run():
    """Registers a running turn of the given channel, without an agent, and returns (conversation_id, run)."""
    def make(channel: str):
        conversation_id = str(uuid.uuid4())
        db.create_conversation(conversation_id, channel, "x", "probe", "m")
        run = types.SimpleNamespace(turn=types.SimpleNamespace(channel=channel, finished=False), brain_seen=len(brain.accepted))
        runtime.RUNS[conversation_id] = run
        return conversation_id, run
    return make


def write(rel_path: str, text: str) -> Path:
    path = BRAIN_DIR / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def append(rel_path: str, text: str) -> None:
    path = BRAIN_DIR / rel_path
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")
