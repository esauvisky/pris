"""A stdio MCP server that passes every message to another one and back, and marks in its tool list which tools the
CLI puts in the prompt from the start; the CLI loads the others when the model asks for them. Started by the CLI as a
script (pris.core.agent), so it imports nothing of pris.

With a "door", the server stays closed: the model is offered one tool, `open`, and the server is not even contacted
until it is called. Its tools are then listed for the rest of the conversation.

argv: {"server": an MCP server spec (stdio or http), "pinned": [tool names], "catalog": where to write the tool list,
"door": null or {"description": of the open tool, "opened": what it answers, "marker": a file that exists once open}}"""
import asyncio
import json
import os
import sys
from pathlib import Path

import httpx

MAX_LINE = 64 * 1024 * 1024  # a tool result may hold images
OPEN_SECONDS = 30
_list_requests: set = set()  # ids of the tools/list requests not answered yet


def mark(tools: list[dict], pinned: set[str]) -> None:
    for tool in tools:
        meta = tool["_meta"] if "_meta" in tool else {}
        tool["_meta"] = meta | {"anthropic/alwaysLoad": tool["name"] in pinned}


def write_catalog(path: Path, tools: list[dict]) -> None:
    """What each tool is and how many characters it takes in a prompt, for the nightly choice of pinned tools."""
    catalog = {
        t["name"]: {
            "description": t["description"] if "description" in t else "",
            "chars": len(json.dumps({k: v for k, v in t.items() if k != "_meta"}, ensure_ascii=False)),
        }
        for t in tools
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    # A server may list fewer tools to one channel than to another: what others were given stays.
    if path.exists():
        catalog = json.loads(path.read_text(encoding="utf-8")) | catalog
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def emit(message: dict) -> None:
    sys.stdout.buffer.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
    sys.stdout.buffer.flush()


async def requests():
    reader = asyncio.StreamReader(limit=MAX_LINE)
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    while line := await reader.readline():
        yield json.loads(line)


class Upstream:
    """The connection to the real server. Its messages go to the CLI, but for the answers to the relay's own calls."""

    def __init__(self, job: dict) -> None:
        self.job = job
        self.own: dict[str, asyncio.Future] = {}

    def receive(self, message: dict) -> None:
        if "id" in message and "method" not in message:
            if message["id"] in self.own:
                self.own.pop(message["id"]).set_result(message)
                return
            if message["id"] in _list_requests:
                _list_requests.discard(message["id"])
                if "result" in message:
                    write_catalog(Path(self.job["catalog"]), message["result"]["tools"])
                    mark(message["result"]["tools"], set(self.job["pinned"]))
        emit(message)

    async def forward(self, message: dict) -> None:
        if "method" in message and message["method"] == "tools/list":
            _list_requests.add(message["id"])
        await self.send(message)

    async def call(self, method: str, params: dict) -> dict:
        """A request of the relay itself. RuntimeError when the server refuses it."""
        request_id = f"relay-{method}"
        self.own[request_id] = asyncio.get_running_loop().create_future()
        answer = self.own[request_id]
        await self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        reply = await asyncio.wait_for(answer, OPEN_SECONDS)
        if "error" in reply:
            raise RuntimeError(reply["error"]["message"])
        return reply["result"]


class StdioUpstream(Upstream):
    async def start(self) -> None:
        spec = self.job["server"]
        self.proc = await asyncio.create_subprocess_exec(
            spec["command"],
            *(spec["args"] if "args" in spec else []),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            env=os.environ | (spec["env"] if "env" in spec else {}),
            limit=MAX_LINE,
        )
        self.reading = asyncio.create_task(self._read())

    async def _read(self) -> None:
        while line := await self.proc.stdout.readline():
            self.receive(json.loads(line))
        # A server that ends by itself ends the relay, so that the CLI sees it is gone.
        os._exit(await self.proc.wait())

    async def send(self, message: dict) -> None:
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        await self.proc.stdin.drain()

    async def close(self) -> None:
        # Answers still on their way are delivered: the server ends when its stdin closes, and the relay with it.
        self.proc.stdin.close()
        await self.reading


class HttpUpstream(Upstream):
    async def start(self) -> None:
        spec = self.job["server"]
        self.url = spec["url"]
        self.headers = (spec["headers"] if "headers" in spec else {}) | {
            "accept": "application/json, text/event-stream", "content-type": "application/json",
        }
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(10, read=None))
        self.running: set[asyncio.Task] = set()

    async def send(self, message: dict) -> None:
        if "method" in message and message["method"] in ("initialize", "notifications/initialized"):
            await self._post(message)
            return
        task = asyncio.create_task(self._post(message))
        self.running.add(task)
        task.add_done_callback(self.running.discard)

    async def _post(self, message: dict) -> None:
        def receive(reply: dict) -> None:
            if "method" in message and message["method"] == "initialize" and "result" in reply:
                self.headers["mcp-protocol-version"] = reply["result"]["protocolVersion"]
            self.receive(reply)

        try:
            async with self.client.stream("POST", self.url, json=message, headers=self.headers) as r:
                if r.is_error:
                    raise httpx.HTTPError(f"HTTP {r.status_code}: {(await r.aread()).decode(errors='replace')[:300]}")
                if "mcp-session-id" in r.headers:
                    self.headers["mcp-session-id"] = r.headers["mcp-session-id"]
                if "content-type" in r.headers and r.headers["content-type"].startswith("text/event-stream"):
                    data: list[str] = []
                    async for text in r.aiter_lines():
                        if text.startswith("data:"):
                            data.append(text[5:].removeprefix(" "))
                        elif text == "":
                            if any(data):
                                receive(json.loads("\n".join(data)))
                            data = []
                elif body := await r.aread():
                    receive(json.loads(body))
        except httpx.HTTPError as e:
            print(f"relay: {self.url}: {type(e).__name__}: {e}", file=sys.stderr)
            if "id" in message and "method" in message:
                self.receive({
                    "jsonrpc": "2.0", "id": message["id"], "error": {"code": -32000, "message": f"{type(e).__name__}: {e}"},
                })

    async def close(self) -> None:
        for task in self.running:
            task.cancel()
        await self.client.aclose()


def connect(job: dict) -> Upstream:
    return StdioUpstream(job) if "command" in job["server"] else HttpUpstream(job)


async def open_server(job: dict, client_params: dict) -> tuple[Upstream, str]:
    """Connects to a server behind a door. Returns it and what the model is told: how to go on, and the server's own
    instructions."""
    upstream = connect(job)
    await upstream.start()
    hello = await upstream.call("initialize", client_params)
    await upstream.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    Path(job["door"]["marker"]).touch()
    text = job["door"]["opened"]
    return upstream, f"{text}\n\n{hello['instructions']}" if "instructions" in hello else text


async def main(job: dict) -> None:
    door = job["door"]
    upstream = None
    client_params: dict = {}
    if door is None or Path(door["marker"]).exists():
        upstream = connect(job)
        await upstream.start()
    async for message in requests():
        if upstream is not None:
            await upstream.forward(message)
            continue
        if "id" not in message or "method" not in message:
            continue
        reply: dict
        opened = None
        if message["method"] == "initialize":
            client_params = message["params"]
            reply = {"result": {
                "protocolVersion": client_params["protocolVersion"],
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "relay", "version": "1"},
            }}
        elif message["method"] == "tools/list":
            tool = {"name": "open", "description": door["description"], "inputSchema": {"type": "object", "properties": {}}}
            mark([tool], {"open"})
            reply = {"result": {"tools": [tool]}}
        elif message["method"] == "tools/call":
            try:
                opened, text = await open_server(job, client_params)
                reply = {"result": {"content": [{"type": "text", "text": text}]}}
            except (OSError, RuntimeError, TimeoutError) as e:
                # It stays closed and can be tried again.
                text = f"The server does not answer: {type(e).__name__}: {e}"
                reply = {"result": {"content": [{"type": "text", "text": text}], "isError": True}}
        elif message["method"] == "ping":
            reply = {"result": {}}
        else:
            reply = {"error": {"code": -32601, "message": f"{message['method']} needs the server open"}}
        if opened is not None:
            upstream = opened
            emit({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        emit({"jsonrpc": "2.0", "id": message["id"]} | reply)
    if upstream is not None:
        await upstream.close()


if __name__ == "__main__":
    asyncio.run(main(json.loads(sys.argv[1])))
