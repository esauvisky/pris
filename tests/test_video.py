"""watch_video on clips made with ffmpeg, and videos sent to the Telegram bot. Groq and Telegram are faked."""
import asyncio
import dataclasses
import subprocess
import sys
import types
import uuid

import httpx
import pytest
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pris.channels.telegram import bot as tg_bot
from pris.core import agent, db, runtime, users, video
from pris.core.config import SpeechConfig, SubagentProfile, TurnProfile, load_config
from pris.tools import video as video_tool

SPEECH = SpeechConfig("groq-test-key", "whisper-test", "pt", None, None, None)


def _clip(path, *args: str):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args, str(path)], check=True)
    return path


@pytest.fixture
def clip(tmp_path):
    return _clip(
        tmp_path / "clip.mp4", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=10:duration=8",
        "-f", "lavfi", "-i", "sine=duration=8", "-pix_fmt", "yuv420p", "-shortest",
    )


@pytest.fixture
def watch(tmp_path, monkeypatch):
    """The tool's function, with speech to text answered by `watch.segments`; the requests are in `watch.asked`."""
    monkeypatch.setenv("PRIS_WORK_DIR", str(tmp_path))
    cfg = dataclasses.replace(load_config(), speech=SPEECH)
    monkeypatch.setattr(video_tool, "load_config", lambda: cfg)
    asked: list[bytes] = []
    real = httpx.AsyncClient

    async def handler(request: httpx.Request) -> httpx.Response:
        asked.append(await request.aread())
        return httpx.Response(200, json={"segments": call.segments})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    registered = {}

    class Server(MCPServer):
        def tool(self, **kw):
            return lambda fn: registered.setdefault(fn.__name__, fn)

    video_tool.register(Server("t"), cfg)

    def call(*args, **kw):
        return asyncio.run(registered["watch_video"](*args, **kw))

    call.segments = []
    call.asked = asked
    return call


def test_frames_and_transcript_carry_the_times_of_the_video(clip, watch):
    watch.segments = [{"start": 0.5, "text": " hello"}]
    parts = watch(str(clip), start=4, end=6)
    frames = [p for p in parts if isinstance(p, Image)]
    assert len(frames) == 8 and all(f.data.startswith(b"\xff\xd8") for f in frames)
    assert parts[1] == "Frame at 0:04.1:"
    assert parts[-1] == "Transcript:\n[0:04.5] hello"
    assert b"verbose_json" in watch.asked[0] and b'name="language"' not in watch.asked[0]
    assert len([p for p in watch(str(clip)) if isinstance(p, Image)]) == video.MAX_FRAMES


def test_a_long_transcript_is_cut_and_kept_whole_in_a_file(clip, watch, tmp_path):
    watch.segments = [{"start": 0, "text": "word " * 5000}]
    cut = watch(str(clip))[-1]
    assert len(cut) < video_tool.MAX_TRANSCRIPT_CHARS + 300
    (full,) = tmp_path.glob("*.transcript.txt")
    assert str(full) in cut and len(full.read_text()) > 20000


def test_a_silent_video_is_not_sent_to_be_transcribed(tmp_path, watch):
    silent = _clip(tmp_path / "s.webm", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=1")
    assert watch(str(silent))[-1] == "Transcript: the video has no sound." and not watch.asked


def test_what_cannot_be_watched_says_why(tmp_path, clip, watch):
    with pytest.raises(ToolError, match="no such file"):
        watch(str(tmp_path / "none.mp4"))
    with pytest.raises(ToolError, match="has no video"):
        watch(str(_clip(tmp_path / "a.mp3", "-f", "lavfi", "-i", "sine=duration=1")))
    with pytest.raises(ToolError, match="lasts 8.0 seconds"):
        watch(str(clip), start=9)


def test_the_tool_runs_in_the_environment_a_turn_gives_its_server(clip, admin):
    cfg = load_config()
    cid = str(uuid.uuid4())
    db.create_conversation(cid, "telegram", admin.id, "x", "m")
    profile = TurnProfile(model="m", effort="high", subagent=SubagentProfile(model="m", effort="high"), sampling=None)

    async def no_switch(_model):
        return None

    opts = agent._options(cfg, cid, cid, None, users.actor_for_user(admin), "telegram", profile,
                          runtime.ensure_conv_dirs(cid), no_switch)
    args = opts.mcp_servers["pris"]["args"]
    env = args[:args.index(sys.executable)]
    # The server's own process, with Groq replaced: the clip has sound, so the whole tool runs.
    code = f"""
import asyncio, dataclasses
from pris.core.config import SpeechConfig, SubagentProfile, TurnProfile, load_config
from pris.tools import server, video
cfg = dataclasses.replace(load_config(), speech=SpeechConfig("k", "m", None, None, None, None))
video.load_config = lambda: cfg
async def said(cfg, audio):
    assert audio.stat().st_size > 0
    return [(1.0, "hello")]
video.transcribe_segments = said
result = asyncio.run(server.build_server().call_tool("watch_video", {{"path": {str(clip)!r}}}))
print(result)
"""
    run = subprocess.run(["/usr/bin/env", *env, sys.executable, "-c", code], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr[-1500:]
    assert "[0:01.0] hello" in run.stdout


def _bot(monkeypatch, api_url=None):
    cfg = load_config()
    cfg = dataclasses.replace(
        cfg, decision=None, channels={n: dataclasses.replace(c, efforts=None) for n, c in cfg.channels.items()},
        telegram=types.SimpleNamespace(bot_token="123456:TESTTOKEN", home_channel=111, topics=False),
        **({} if api_url is None else {"telegram_api_url": api_url}),
    )
    monkeypatch.setattr(tg_bot, "load_config", lambda: cfg)
    bot, dp = tg_bot.build_telegram_bot(cfg)
    rec = types.SimpleNamespace(replies=[], prompts=[], events=[])

    async def fake_reply(_bot, msg, text, reply_markup=None):
        rec.replies.append(text)

    async def fake_start(cur_cfg, cid, *, source, actor, prompt, user_event, **kw):
        if db.get_conversation(cid) is None:
            db.create_conversation(cid, source, actor.user_id, "x", "m")
        rec.prompts.append(prompt)
        rec.events.append((cid, user_event))
        return runtime.Started(cid, 0, False, {}, "m", "high")

    async def fake_deliver(*args, **kw):
        pass

    monkeypatch.setattr(tg_bot, "reply_plain", fake_reply)
    monkeypatch.setattr(tg_bot, "start_or_steer", fake_start)
    monkeypatch.setattr(tg_bot, "deliver_turn_to_chat", fake_deliver)
    return bot, {h.callback.__name__: h.callback for h in dp.message.handlers}["handle_message"], rec


def _message(user, **kw):
    uid = int(user.telegram_id)
    return types.SimpleNamespace(**dict(
        message_id=987001, text=None, caption=None, photo=None, voice=None, audio=None, document=None, video=None,
        video_note=None, quote=None, reply_to_message=None, from_user=types.SimpleNamespace(id=uid),
        chat=types.SimpleNamespace(id=uid, type="private"), is_topic_message=False, message_thread_id=None, media_group_id=None,
    ) | kw)


def _stored(rec):
    cid, event = rec.events[0]
    (file,) = event["files"]
    return runtime.ensure_conv_dirs(cid) / "uploads" / file["stored"], file["name"]


def test_a_telegram_video_is_attached_as_a_file(admin, monkeypatch):
    bot, handle, rec = _bot(monkeypatch)

    async def download(media, destination):
        destination.write_bytes(b"clip")

    monkeypatch.setattr(bot, "download", download)
    note = types.SimpleNamespace(file_id="n", file_size=10)
    asyncio.run(handle(_message(admin, video_note=note)))
    path, name = _stored(rec)
    assert path.read_bytes() == b"clip" and path.suffix == ".mp4" and name == "video.mp4"
    assert str(path) in rec.prompts[0]


BIG = types.SimpleNamespace(file_id="b", file_size=21 * 1024 * 1024, file_name="trip.mov")


def test_a_video_over_the_public_limit_is_refused(admin, monkeypatch):
    _, handle, rec = _bot(monkeypatch)
    asyncio.run(handle(_message(admin, video=BIG, caption="look")))
    assert "20 MB" in rec.replies[0] and not rec.prompts


def test_a_local_server_hands_over_a_big_video(admin, monkeypatch, tmp_path):
    bot, handle, rec = _bot(monkeypatch, "http://127.0.0.1:8081")
    assert bot.session.api.is_local and bot.session.api.api_url("T", "getMe") == "http://127.0.0.1:8081/botT/getMe"
    served = tmp_path / "served.mov"
    served.write_bytes(b"big")

    async def get_file(file_id, request_timeout):
        return types.SimpleNamespace(file_path=str(served))

    monkeypatch.setattr(bot, "get_file", get_file)
    asyncio.run(handle(_message(admin, message_id=987002, video=BIG, caption="look")))
    path, name = _stored(rec)
    assert path.read_bytes() == b"big" and name == "trip.mov" and not served.exists()
