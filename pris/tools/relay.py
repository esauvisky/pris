"""A stdio MCP server that passes every message to another one and back, and marks in its tool list which tools the
CLI puts in the prompt from the start; the CLI loads the others when the model asks for them. Started by the CLI as a
script (pris.core.agent), so it imports nothing of pris.

argv: {"server": an MCP server spec (stdio or http), "pinned": [tool names], "catalog": where to write the tool list}"""
import asyncio
import json
import os
import sys
from pathlib import Path

import httpx

MAX_LINE = 64 * 1024 * 1024  # a tool result may hold images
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


def send(message: dict, job: dict) -> None:
    if "id" in message and message["id"] in _list_requests and "method" not in message:
        _list_requests.discard(message["id"])
        if "result" in message:
            write_catalog(Path(job["catalog"]), message["result"]["tools"])
            mark(message["result"]["tools"], set(job["pinned"]))
    sys.stdout.buffer.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
    sys.stdout.buffer.flush()


async def requests():
    reader = asyncio.StreamReader(limit=MAX_LINE)
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    while line := await reader.readline():
        message = json.loads(line)
        if "method" in message and message["method"] == "tools/list":
            _list_requests.add(message["id"])
        yield line, message


async def relay_stdio(job: dict) -> None:
    spec = job["server"]
    proc = await asyncio.create_subprocess_exec(
        spec["command"],
        *(spec["args"] if "args" in spec else []),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        env=os.environ | (spec["env"] if "env" in spec else {}),
        limit=MAX_LINE,
    )

    async def up() -> None:
        async for line, _ in requests():
            proc.stdin.write(line)
            await proc.stdin.drain()
        proc.stdin.close()

    async def down() -> None:
        while line := await proc.stdout.readline():
            send(json.loads(line), job)

    up_task, down_task = asyncio.create_task(up()), asyncio.create_task(down())
    # The server ends when its stdin closes; when it ends by itself, so does the relay.
    await down_task
    up_task.cancel()
    sys.exit(await proc.wait())


async def relay_http(job: dict) -> None:
    spec = job["server"]
    headers = (spec["headers"] if "headers" in spec else {}) | {
        "accept": "application/json, text/event-stream", "content-type": "application/json",
    }

    async def post(client: httpx.AsyncClient, line: bytes, message: dict) -> None:
        def receive(reply: dict) -> None:
            if "method" in message and message["method"] == "initialize" and "result" in reply:
                headers["mcp-protocol-version"] = reply["result"]["protocolVersion"]
            send(reply, job)

        try:
            async with client.stream("POST", spec["url"], content=line, headers=headers) as r:
                if r.is_error:
                    raise httpx.HTTPError(f"HTTP {r.status_code}: {(await r.aread()).decode(errors='replace')[:300]}")
                if "mcp-session-id" in r.headers:
                    headers["mcp-session-id"] = r.headers["mcp-session-id"]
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
            print(f"relay: {spec['url']}: {type(e).__name__}: {e}", file=sys.stderr)
            if "id" in message and "method" in message:
                send({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32000, "message": f"{type(e).__name__}: {e}"}}, job)

    running: set[asyncio.Task] = set()
    async with httpx.AsyncClient(timeout=httpx.Timeout(10, read=None)) as client:
        async for line, message in requests():
            if "method" in message and message["method"] in ("initialize", "notifications/initialized"):
                await post(client, line, message)
                continue
            task = asyncio.create_task(post(client, line, message))
            running.add(task)
            task.add_done_callback(running.discard)
        for task in running:
            task.cancel()


if __name__ == "__main__":
    JOB = json.loads(sys.argv[1])
    asyncio.run(relay_stdio(JOB) if "command" in JOB["server"] else relay_http(JOB))
