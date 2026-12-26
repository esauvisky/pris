"""LastPass through its command line client, `lpass`. Each account has an LPASS_HOME of its own, so several
accounts can be signed in at once, each unlocked separately."""
import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any

from pris_bridge.parts import Locked, Secret


class LastPass:
    def __init__(self, home: Path) -> None:
        self.home = home

    def check_ref(self, ref: str) -> None:
        # A number cannot be taken for an option, and a name could match several entries.
        if re.fullmatch(r"[0-9]+", ref) is None:
            raise ValueError(f"a LastPass ref is the numeric id of an entry, found {ref!r}")

    async def _lpass(self, *args: str) -> tuple[int, bytes, bytes]:
        # No terminal and no pinentry: a locked vault must fail here, never ask for the master password.
        env = os.environ | {"LPASS_HOME": str(self.home), "LPASS_DISABLE_PINENTRY": "1"}
        env.pop("LPASS_ASKPASS", None)
        process = await asyncio.create_subprocess_exec(
            "lpass", *args, env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True,
        )
        try:
            out, err = await asyncio.wait_for(process.communicate(), 30)
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        return process.returncode, out, err

    async def read(self, ref: str) -> Secret:
        code, _, _ = await self._lpass("status", "--quiet")
        if code != 0:
            raise Locked
        code, out, err = await self._lpass("show", "--json", ref)
        if code != 0:
            raise RuntimeError(f"lpass show failed: {err.decode(errors='replace').strip()}")
        [entry] = json.loads(out)
        return Secret({"username": entry["username"], "password": entry["password"]}, frozenset({"password"}))


def from_config(spec: dict[str, Any]) -> LastPass:
    return LastPass(Path(spec["home"]).expanduser())
