"""Read account metadata via the local Codex app-server."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

from src.agy_runner import build_safe_env

LOG = logging.getLogger("antigravity_telegram_bridge")


async def _request(proc: asyncio.subprocess.Process, number: int, method: str, params: dict) -> dict:
    assert proc.stdin and proc.stdout
    message = {"id": number, "method": method, "params": params}
    proc.stdin.write(json.dumps(message).encode() + b"\n")
    await proc.stdin.drain()
    while line := await proc.stdout.readline():
        reply = json.loads(line)
        if reply.get("id") != number or "method" in reply:
            continue
        if not isinstance(reply.get("result"), dict):
            raise ValueError("Codex RPC failed")
        return reply["result"]
    raise ValueError("Codex app-server closed the connection")


async def codex_info(method: str) -> dict[str, Any]:
    proc = None
    try:
        async with asyncio.timeout(12):
            proc = await asyncio.create_subprocess_exec(
                os.environ.get("CODEX_BIN") or "codex", "app-server",
                env=build_safe_env(), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                limit=4 * 1024 * 1024,
            )
            await _request(proc, 1, "initialize", {
                "clientInfo": {"name": "telegram_bridge", "version": "1"},
            })
            proc.stdin.write(b'{"method":"initialized"}\n')
            return await _request(proc, 2, method, {})
    except (OSError, ValueError, TimeoutError) as exc:
        LOG.warning("Codex %s unavailable: %s", method, type(exc).__name__)
        return {}
    finally:
        if proc is not None:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.communicate()
