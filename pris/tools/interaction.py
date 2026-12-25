import asyncio
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, Field
from mcp.server.mcpserver.exceptions import ToolError

from pris.core import db
from pris.core.config import Config, load_prompt

POLL_INTERVAL_SECONDS = 0.15
QUESTION_TIMEOUT_SECONDS = 600.0
MAX_OPTIONS = 6
MAX_OPTION_LEN = 60
MAX_DESCRIPTION_LEN = 200
# Six previews this long, with the question and its options, fit in one Telegram rich message.
MAX_PREVIEW_LEN = 1200
MAX_QUESTIONS = 4
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


class Option(BaseModel):
    label: str
    description: str = ""
    preview: str = ""


class Question(BaseModel):
    question: str
    options: list[Option] = Field(default_factory=list)
    multi: bool = False


def register(mcp: MCPServer, cfg: Config, *, conversation_id: str) -> None:
    @mcp.tool(description=load_prompt("tool-show_image"))
    # A dict is the tool's structured content, which the CLI passes on as the result text the chat parses.
    async def show_image(path: str, caption: str = "") -> dict[str, str]:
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
        return {"filename": name, "caption": caption.strip()}

    @mcp.tool(description=load_prompt("tool-ask_user"))
    async def ask_user(questions: list[Question]) -> str:
        if not 1 <= len(questions) <= MAX_QUESTIONS:
            raise ToolError(f"ask 1 to {MAX_QUESTIONS} questions, got {len(questions)}")
        clean: list[tuple[str, list[dict] | None, bool]] = []
        for n, item in enumerate(questions, 1):
            q = item.question.strip()
            if not q:
                raise ToolError(f"question {n} must not be empty")
            if len(item.options) > MAX_OPTIONS:
                raise ToolError(f"question {n}: at most {MAX_OPTIONS} options are allowed, got {len(item.options)}")
            options = []
            for idx, opt in enumerate(item.options, 1):
                label = opt.label.strip()
                if not label:
                    raise ToolError(f"question {n}, option {idx} must not be empty")
                if len(label) > MAX_OPTION_LEN:
                    raise ToolError(f"question {n}, option {idx} exceeds {MAX_OPTION_LEN} characters")
                if len(opt.description) > MAX_DESCRIPTION_LEN:
                    raise ToolError(f"question {n}, option {idx}: description exceeds {MAX_DESCRIPTION_LEN} characters")
                option = {"label": label, "description": opt.description.strip()}
                # Leading spaces belong to a sketch: only the blank lines around a preview go.
                preview = opt.preview.strip("\n").rstrip()
                if preview:
                    if item.multi:
                        raise ToolError(f"question {n}, option {idx}: previews are only for single-select questions")
                    if len(preview) > MAX_PREVIEW_LEN:
                        raise ToolError(f"question {n}, option {idx}: preview exceeds {MAX_PREVIEW_LEN} characters")
                    option["preview"] = preview
                options.append(option)
            if item.multi and not options:
                raise ToolError(f"question {n}: multi needs options")
            clean.append((q, options if options else None, item.multi))

        # Each question is a card (a Telegram message) of its own; the tool answers once all of them are.
        qids = [row["id"] for row in db.create_pending_questions(conversation_id, clean)]
        deadline = time.monotonic() + QUESTION_TIMEOUT_SECONDS

        while True:
            rows = [db.get_pending_question(qid) for qid in qids]
            statuses = {row["status"] for row in rows}
            if statuses == {"answered"}:
                return json.dumps(
                    {"answers": [{"question": row["question"], "answer": row["answer"]} for row in rows]},
                    ensure_ascii=False,
                )
            if "cancelled" in statuses:
                db.cancel_pending_questions_for_conversation(conversation_id)
                raise ToolError("question was cancelled")
            if not db.is_turn_active(conversation_id):
                db.cancel_pending_questions_for_conversation(conversation_id)
                raise ToolError("turn ended before the questions were answered")
            # A web turn keeps its question until it is answered or stopped; on other channels nobody may be there.
            # The channel is the turn's, not where the conversation was born (/resume, the web chat on a Telegram one).
            if time.monotonic() >= deadline and os.environ["PRIS_CHANNEL"] != "web":
                for qid in qids:
                    db.timeout_pending_question(qid)
                answered = [f"{row['question']}: {row['answer']}" for row in rows if row["status"] == "answered"]
                raise ToolError("questions timed out without an answer" + (f"; answered: {'; '.join(answered)}" if answered else ""))
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
