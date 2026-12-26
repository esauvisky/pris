import argparse
import asyncio
import logging

import httpx

from pris_bridge import config
from pris_bridge.approval import Approvals
from pris_bridge.bridge import Bridge
from pris_bridge.desktop import notify
from pris_bridge.enroll import enroll


async def _run(cfg: config.Config) -> None:
    async with httpx.AsyncClient() as http:
        await Bridge(cfg, http, notify, Approvals(cfg.url, cfg.host)).run()


def main() -> None:
    parser = argparse.ArgumentParser(prog="pris-bridge")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="connect to Pris and wait for requests")
    commands.add_parser("check", help="check the configuration")
    commands.add_parser("enroll", help="create a passkey for a person").add_argument("person")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(name)s: %(message)s")
    # It logs a line per request, and the helper always has one open.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = config.load()
    if args.command == "check":
        for use in cfg.actions.values():
            print(f"{use.name}: approved by {use.owner.name}, {len(use.owner.passkeys)} passkeys")
    elif args.command == "enroll":
        key = asyncio.run(enroll(cfg, cfg.people[args.person]))
        config.add_passkey(args.person, key)
        print(f"Passkey added for {args.person}. Restart pris-bridge to use it.")
    else:
        asyncio.run(_run(cfg))


if __name__ == "__main__":
    main()
