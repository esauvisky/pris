import asyncio
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import db
from pris.core.config import Config, load_prompt

POLL_INTERVAL_SECONDS = 0.15
QUESTION_TIMEOUT_SECONDS = 600.0
MAX_OPTIONS = 6
MAX_OPTION_LEN = 60
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


def register(mcp: MCPServer, cfg: Config, *, conversation_id: str) -> None:
    @mcp.tool(description=load_prompt("tool-show_image"))
    async def show_image(path: str, caption: str = "") -> str:
        source = Path(path)
        if source.suffix.lower() not in IMAGE_SUFFIXES:
            raise ToolError(f"not an image: {path} (accepted: {', '.join(sorted(IMAGE_SUFFIXES))})")
        if not source.is_file():
            raise ToolError(f"no such file: {path}")
        out_dir = Path(os.environ["PRIS_OUT_DIR"])
        if source.resolve().parent == out_dir.resolve():
            name = source.name
        else:
            # The chat serves plain file names only; an image of the same name already in out/ is kept.
            name = re.sub(r"[^A-Za-z0-9._-]", "_", source.name).lstrip("._")
            if (out_dir / name).exists():
                name = f"{Path(name).stem}-{uuid.uuid4().hex[:8]}{source.suffix}"
            shutil.copyfile(source, out_dir / name)
        return json.dumps({"filename": name, "caption": caption.strip()})

    @mcp.tool(description=load_prompt("tool-ask_user"))
    async def ask_user(question: str, options: list[str] | None = None) -> str:
        q = question.strip()
        if not q:
            raise ToolError("question must not be empty")

        clean_options: list[str] | None
        if options is None or len(options) == 0:
            clean_options = None
        else:
            if len(options) > MAX_OPTIONS:
                raise ToolError(f"at most {MAX_OPTIONS} options are allowed, got {len(options)}")
            clean_options = []
            for idx, opt in enumerate(options):
                label = opt.strip()
                if not label:
                    raise ToolError(f"option {idx + 1} must not be empty")
                if len(label) > MAX_OPTION_LEN:
                    raise ToolError(f"option {idx + 1} exceeds {MAX_OPTION_LEN} characters")
                clean_options.append(label)

        row = db.create_pending_question(conversation_id, q, clean_options)
        qid = row["id"]
        deadline = time.monotonic() + QUESTION_TIMEOUT_SECONDS

        while True:
            cur = db.get_pending_question(qid)
            if cur is None:
                raise ToolError("question disappeared")
            status = cur["status"]
            if status == "answered":
                return json.dumps({"answer": cur["answer"]}, ensure_ascii=False)
            if status == "cancelled":
                raise ToolError("question was cancelled")
            if status != "pending":
                raise ToolError(f"question ended with status: {status}")
            if not db.is_turn_active(conversation_id):
                db.cancel_pending_questions_for_conversation(conversation_id)
                raise ToolError("turn ended before question was answered")
            if time.monotonic() >= deadline:
                if db.timeout_pending_question(qid):
                    raise ToolError("question timed out without an answer")
                continue
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
