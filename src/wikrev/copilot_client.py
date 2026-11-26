"""One shared Copilot runtime for summaries and topic grouping.

Starting the runtime takes seconds, so it is started once on first use and
reused. Every request runs in its own short-lived session that is deleted
afterwards, with no tools and no permissions.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any, Optional

from .config import WIKREV_DIR

logger = logging.getLogger(__name__)

# A private runtime home keeps the user's own Copilot MCP servers, skills and
# instructions out of WikRev prompts, and WikRev's sessions out of ~/.copilot.
COPILOT_HOME = WIKREV_DIR / "copilot"
LOG_RETENTION_SECONDS = 7 * 24 * 3600

_client: Any = None
_client_loop: Optional[asyncio.AbstractEventLoop] = None
_start_lock: Optional[asyncio.Lock] = None
_start_lock_loop: Optional[asyncio.AbstractEventLoop] = None


def _reject_all_permissions(request: Any, invocation: Any) -> Any:
    from copilot.rpc import PermissionDecisionReject

    del request, invocation
    return PermissionDecisionReject(feedback="WikRev requests have no tool access.")


def _prune_old_logs() -> None:
    cutoff = time.time() - LOG_RETENTION_SECONDS
    for log_file in (COPILOT_HOME / "logs").glob("*.log"):
        with contextlib.suppress(OSError):
            if log_file.stat().st_mtime < cutoff:
                log_file.unlink()


def _get_start_lock(loop: asyncio.AbstractEventLoop) -> asyncio.Lock:
    global _start_lock, _start_lock_loop
    if _start_lock is None or _start_lock_loop is not loop:
        _start_lock = asyncio.Lock()
        _start_lock_loop = loop
    return _start_lock


async def _get_client() -> Any:
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    async with _get_start_lock(loop):
        # A client is bound to the event loop that started it.
        if _client is not None and _client_loop is loop:
            return _client
        try:
            from copilot import CopilotClient, RuntimeConnection
        except ImportError as exc:
            raise RuntimeError(
                "The Copilot SDK (microsoft-copilot-sdk) is not installed. "
                "Install it or set enable_copilot to false."
            ) from exc

        COPILOT_HOME.mkdir(parents=True, exist_ok=True)
        _prune_old_logs()
        client = CopilotClient(
            mode="empty",
            runtime=RuntimeConnection.for_spawned_stdio(base_directory=str(COPILOT_HOME)),
        )
        try:
            await client.start()
        except Exception:
            with contextlib.suppress(Exception):
                await client.force_stop()
            raise
        _client, _client_loop = client, loop
        return client


async def _discard_client_if_dead(client: Any) -> None:
    global _client, _client_loop
    try:
        await asyncio.wait_for(client.ping(), timeout=10)
        return
    except Exception:
        logger.warning("Copilot runtime is not responding; it will be restarted on next use.")
    if _client is client:
        _client, _client_loop = None, None
    with contextlib.suppress(Exception):
        await client.force_stop()


async def _close_session(client: Any, session: Any) -> None:
    try:
        await session.disconnect()
        await client.delete_session(session.session_id)
    except Exception as exc:
        logger.debug("Could not clean up Copilot session: %s", exc)


async def ask_copilot(prompt: str, *, model: str, instructions: str, timeout: float = 120) -> str:
    """Send one prompt in a fresh tool-less session and return the reply text."""
    client = await _get_client()
    session = None
    try:
        session = await client.create_session(
            model=model,
            permissions={"on_request": _reject_all_permissions},
            tools={"available_tools": []},
            system_message={"mode": "replace", "content": instructions},
        )
        event = await session.send_and_wait(prompt, timeout=timeout)
    except Exception:
        await _discard_client_if_dead(client)
        raise
    finally:
        if session is not None:
            await _close_session(client, session)
    return (getattr(getattr(event, "data", None), "content", None) or "").strip()


async def shutdown() -> None:
    global _client, _client_loop
    client, _client, _client_loop = _client, None, None
    if client is None:
        return
    try:
        await asyncio.wait_for(client.stop(), timeout=10)
    except Exception:
        with contextlib.suppress(Exception):
            await client.force_stop()
