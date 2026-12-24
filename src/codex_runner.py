"""Persistent Codex app-server worker pool with live streaming and AGENTS.md sync.

Runs one warmed-up `codex app-server` JSON-RPC process per chat workspace:
  - Eliminates cold-start overhead on follow-up turns (reuses loaded threads).
  - Streams live tool progress (`item/started`) and assistant text deltas
    (`item/agentMessage/delta`) as `StreamEvent`s for Telegram.
  - Accumulates all `agentMessage` items in a turn (never overwrites earlier ones).
  - Syncs sanitized system instructions to `{chat_dir}/AGENTS.md` and passes them
    via `developerInstructions` instead of prepending to every user prompt.
  - Extracts local image attachments from `[Photo: ...]` / `[Replied Photo: ...]`
    markers and attaches them natively via `localImage` inputs.
  - Propagates real error messages from Codex instead of hiding stderr.
"""
from __future__ import annotations

import asyncio
import gc
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any

from src.agy_runner import AgyResult, StreamCallback, StreamEvent, build_safe_env
from src.state import CODEX_MODEL, ChatState, safe_codex_effort, valid_thread

LOG = logging.getLogger("antigravity_telegram_bridge")

_STDOUT_CAP_BYTES = 524_288  # 512 KiB
_STDERR_CAP_BYTES = 16_384   # 16 KiB
_STREAM_READER_LIMIT = 4 * 1024 * 1024  # 4 MiB per JSONL line
_INIT_TIMEOUT_S = 20.0
_DEFAULT_WORKER_IDLE_TTL_S = 1800.0  # 30 minutes
_DEFAULT_MAX_WORKERS = 16

_AGENTS_FILENAME = "AGENTS.md"
_SYSTEM_PROMPT_START = "<!-- agy-to-im:system_prompt:start -->"
_SYSTEM_PROMPT_END = "<!-- agy-to-im:system_prompt:end -->"

_CODEX_OUTBOX_IMAGE_RULE = (
    "【圖片傳送規則】\n"
    "若你生成或編輯了圖片檔案要傳送給使用者，請將圖片複製到目前工作目錄下的 "
    "`./.bridge-outbox/`（例如 `mkdir -p .bridge-outbox && cp <圖片路徑> .bridge-outbox/`），"
    "Bridge 會在你完成回覆後自動將該目錄中的圖片傳送回 Telegram 聊天室（不需貼出本地檔案路徑）。"
)

_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic"})
_MEDIA_MARKER_RE = re.compile(
    r"\[(?:Replied\s+)?(?:Photo|File|Image):\s*([^\]\n]+?)(?:\s+[—-]\s+[^\]\n]*)?\]",
    re.IGNORECASE,
)

_CODEX_TOOL_MAP: dict[str, str] = {
    "commandExecution": "run_command",
    "fileChange": "edit_file",
    "webSearch": "search_web",
    "imageView": "read_file",
    "imageGeneration": "image_generation",
    "collabAgentToolCall": "invoke_subagent",
    "subAgentActivity": "invoke_subagent",
}


class _WorkerStaleEOFError(BrokenPipeError):
    """Raised when a persistent Codex worker hits EOF before producing any turn output."""


def _cap_text(text: str) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= _STDOUT_CAP_BYTES:
        return text
    return raw[:_STDOUT_CAP_BYTES].decode("utf-8", errors="ignore") + "\n\n[output truncated at 512KiB]"


def sanitize_codex_system_prompt(system_prompt: str) -> str:
    """Adapt a shared system prompt for Codex by replacing AGY-only subagent rules."""
    prompt = (system_prompt or "").strip()
    if not prompt or "image-generator" not in prompt:
        return prompt

    # Split into double-newline paragraphs/blocks and replace blocks referencing
    # AGY's built-in `image-generator` subagent with a Codex-compatible outbox rule.
    blocks = re.split(r"\n{2,}", prompt)
    out: list[str] = []
    replaced = False
    for block in blocks:
        if "image-generator" in block:
            if not replaced:
                out.append(_CODEX_OUTBOX_IMAGE_RULE)
                replaced = True
            continue
        out.append(block)
    return "\n\n".join(b for b in out if b.strip()).strip()


def sync_codex_instructions(chat_dir: str, system_prompt: str) -> Path | None:
    """Sync `system_prompt` into `{chat_dir}/AGENTS.md` inside a managed marker block.

    Preserves any user-authored text outside the markers, avoids rewriting when
    unchanged, and removes the managed block (deleting the file if empty) when
    `system_prompt` is blank.
    """
    prompt = system_prompt.strip()
    rule_path = Path(chat_dir) / _AGENTS_FILENAME

    if not prompt:
        if not rule_path.exists():
            return None
        existing = rule_path.read_text(encoding="utf-8")
        start_idx = existing.find(_SYSTEM_PROMPT_START)
        end_idx = existing.find(_SYSTEM_PROMPT_END, start_idx) if start_idx != -1 else -1
        if start_idx == -1 or end_idx == -1:
            return None
        before = existing[:start_idx].rstrip()
        after = existing[end_idx + len(_SYSTEM_PROMPT_END):].lstrip()
        remaining = "\n\n".join(part for part in (before, after) if part)
        if remaining:
            new_content = remaining + "\n"
            if new_content != existing:
                rule_path.write_text(new_content, encoding="utf-8")
            return rule_path
        rule_path.unlink(missing_ok=True)
        return None

    Path(chat_dir).mkdir(parents=True, exist_ok=True)
    block = f"{_SYSTEM_PROMPT_START}\n{prompt}\n{_SYSTEM_PROMPT_END}"

    if rule_path.exists():
        existing = rule_path.read_text(encoding="utf-8")
        start_idx = existing.find(_SYSTEM_PROMPT_START)
        end_idx = existing.find(_SYSTEM_PROMPT_END, start_idx) if start_idx != -1 else -1
        if start_idx != -1 and end_idx != -1:
            before = existing[:start_idx].rstrip()
            after = existing[end_idx + len(_SYSTEM_PROMPT_END):].lstrip()
            parts = [p for p in (before, block, after) if p]
            new_content = "\n\n".join(parts) + "\n"
        else:
            existing_stripped = existing.strip()
            new_content = f"{block}\n\n{existing_stripped}\n" if existing_stripped else f"{block}\n"
        if new_content != existing:
            rule_path.write_text(new_content, encoding="utf-8")
    else:
        rule_path.write_text(f"{block}\n", encoding="utf-8")
    return rule_path


def extract_local_images(prompt: str, chat_dir: str) -> list[str]:
    """Extract existing local image file paths referenced by media markers in `prompt`."""
    if not prompt:
        return []
    try:
        root_resolved = Path(chat_dir).resolve()
    except OSError:
        return []
    seen: set[str] = set()
    images: list[str] = []
    for match in _MEDIA_MARKER_RE.finditer(prompt):
        raw_path = match.group(1).strip()
        if not raw_path:
            continue
        p = Path(raw_path)
        if not p.is_absolute():
            p = Path(chat_dir) / p
        if p.suffix.lower() not in _IMAGE_EXTENSIONS:
            continue
        try:
            resolved = p.resolve()
            resolved.relative_to(root_resolved)
        except (OSError, ValueError):
            continue
        if not resolved.is_file():
            continue
        norm = str(resolved)
        if norm not in seen:
            seen.add(norm)
            images.append(norm)
    return images


def _sandbox_mode(mode: str, sandbox_enabled: bool) -> str:
    if mode == "code":
        return "workspace-write" if sandbox_enabled else "danger-full-access"
    return "read-only"


def _sandbox_policy(sandbox_mode: str) -> dict[str, Any]:
    if sandbox_mode == "danger-full-access":
        return {"type": "dangerFullAccess"}
    if sandbox_mode == "workspace-write":
        return {"type": "workspaceWrite"}
    return {"type": "readOnly"}


def _format_rpc_error(err: Any) -> str:
    if isinstance(err, dict):
        msg = str(err.get("message") or "").strip()
        data = err.get("data")
        if data and str(data) not in msg:
            return f"{msg}: {data}" if msg else str(data)
        return msg or json.dumps(err, ensure_ascii=False)
    return str(err or "Codex RPC error")


def _tool_name_for_item(item: dict[str, Any]) -> str:
    itype = str(item.get("type") or "")
    mapped = _CODEX_TOOL_MAP.get(itype)
    if mapped:
        return mapped
    if itype in ("mcpToolCall", "dynamicToolCall"):
        return str(item.get("tool") or itype)
    return ""


class CodexAppServerWorker:
    """A persistent `codex app-server` JSON-RPC process bound to a chat workspace."""

    def __init__(
        self,
        proc: asyncio.subprocess.Process,
        *,
        chat_dir: str,
        codex_bin: str,
    ) -> None:
        self.proc = proc
        self.chat_dir = chat_dir
        self.codex_bin = codex_bin
        self.last_used: float = time.monotonic()
        self._busy: bool = False
        self._next_id: int = 1
        self._loaded_thread_id: str = ""
        self._loaded_key: tuple[str, ...] = ()
        self._stderr_chunks: list[bytes] = []
        self._stderr_len: int = 0
        self._stderr_task: asyncio.Task[None] = asyncio.create_task(self._drain_stderr())

    @classmethod
    async def start(cls, *, chat_dir: str, codex_bin: str) -> "CodexAppServerWorker":
        resolved = shutil.which(codex_bin) or codex_bin
        env = build_safe_env()
        proc = await asyncio.create_subprocess_exec(
            resolved, "app-server",
            cwd=chat_dir,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=_STREAM_READER_LIMIT,
        )
        worker = cls(proc, chat_dir=chat_dir, codex_bin=codex_bin)
        try:
            await asyncio.wait_for(worker._initialize(), timeout=_INIT_TIMEOUT_S)
        except Exception:
            await worker.close()
            raise
        return worker

    async def _drain_stderr(self) -> None:
        if self.proc.stderr is None:
            return
        try:
            while True:
                chunk = await self.proc.stderr.read(4096)
                if not chunk:
                    break
                self._stderr_chunks.append(chunk)
                self._stderr_len += len(chunk)
                while self._stderr_len > _STDERR_CAP_BYTES and len(self._stderr_chunks) > 1:
                    dropped = self._stderr_chunks.pop(0)
                    self._stderr_len -= len(dropped)
        except (asyncio.CancelledError, Exception):
            pass

    def _consume_stderr(self) -> str:
        data = b"".join(self._stderr_chunks)
        self._stderr_chunks.clear()
        self._stderr_len = 0
        return data.decode("utf-8", errors="replace").strip()

    @property
    def is_alive(self) -> bool:
        return (
            self.proc.returncode is None
            and self.proc.stdin is not None
            and not self.proc.stdin.is_closing()
            and self.proc.stdout is not None
        )

    def _alloc_id(self) -> int:
        req_id = self._next_id
        self._next_id += 1
        return req_id

    async def _write_json(self, obj: dict[str, Any]) -> None:
        if not self.is_alive or self.proc.stdin is None:
            raise BrokenPipeError("codex app-server is not running")
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        self.proc.stdin.write(line.encode("utf-8"))
        await self.proc.stdin.drain()

    async def _reply_unsupported_server_request(self, req_id: Any, method: str) -> None:
        try:
            await self._write_json({
                "id": req_id,
                "error": {
                    "code": -32601,
                    "message": f"Non-interactive bridge does not handle server request: {method}",
                },
            })
        except Exception:
            pass

    async def _readline_json(self) -> dict[str, Any] | None:
        assert self.proc.stdout is not None
        while True:
            raw_line = await self.proc.stdout.readline()
            if not raw_line:
                return None
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                return payload

    async def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        req_id = self._alloc_id()
        await self._write_json({"id": req_id, "method": method, "params": params})
        while True:
            msg = await self._readline_json()
            if msg is None:
                await self.proc.wait()
                stderr_text = self._consume_stderr()
                raise _WorkerStaleEOFError(stderr_text or "codex app-server closed unexpectedly")
            if "id" in msg and "method" in msg:
                await self._reply_unsupported_server_request(msg["id"], str(msg.get("method") or ""))
                continue
            if msg.get("id") != req_id:
                continue
            if "error" in msg:
                raise RuntimeError(_format_rpc_error(msg["error"]))
            res = msg.get("result")
            if not isinstance(res, dict):
                raise RuntimeError(f"Codex {method} returned invalid result")
            return res

    async def _initialize(self) -> None:
        await self._rpc(
            "initialize",
            {"clientInfo": {"name": "antigravity_telegram_bridge", "version": "1"}},
        )
        await self._write_json({"method": "initialized"})

    async def _ensure_thread(
        self,
        *,
        thread_id: str,
        model: str,
        sandbox: str,
        developer_instructions: str,
    ) -> str:
        sp_digest = (
            hashlib.sha256(developer_instructions.encode("utf-8")).hexdigest()[:16]
            if developer_instructions
            else ""
        )
        thread_key = (model, sandbox, sp_digest)

        if (
            thread_id
            and self._loaded_thread_id == thread_id
            and self._loaded_key == thread_key
        ):
            return thread_id

        params: dict[str, Any] = {
            "cwd": self.chat_dir,
            "model": model,
            "sandbox": sandbox,
            "approvalPolicy": "never",
        }
        if developer_instructions:
            params["developerInstructions"] = developer_instructions

        if thread_id:
            params["threadId"] = thread_id
            res = await self._rpc("thread/resume", params)
        else:
            res = await self._rpc("thread/start", params)

        thread_obj = res.get("thread")
        resolved_id = (
            str(thread_obj.get("id") or "")
            if isinstance(thread_obj, dict)
            else ""
        )
        if not resolved_id:
            resolved_id = thread_id
        if valid_thread(resolved_id):
            self._loaded_thread_id = resolved_id
            self._loaded_key = thread_key
        return resolved_id

    async def _run_turn_inner(
        self,
        *,
        prompt: str,
        images: list[str],
        thread_id: str,
        model: str,
        effort: str,
        sandbox: str,
        developer_instructions: str,
        on_event: StreamCallback | None,
        allow_stale_eof: bool,
    ) -> tuple[AgyResult, str]:
        try:
            active_thread_id = await self._ensure_thread(
                thread_id=thread_id,
                model=model,
                sandbox=sandbox,
                developer_instructions=developer_instructions,
            )
        except _WorkerStaleEOFError:
            if allow_stale_eof:
                raise
            stderr_text = self._consume_stderr()
            return (
                AgyResult(
                    text="",
                    exit_code=1,
                    stderr=stderr_text or "codex app-server closed unexpectedly",
                ),
                thread_id,
            )
        except RuntimeError as exc:
            return AgyResult(text="", exit_code=1, stderr=str(exc)), thread_id

        if on_event is not None and active_thread_id:
            await on_event(StreamEvent(kind="init", conversation_id=active_thread_id))

        user_input: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for img_path in images:
            user_input.append({"type": "localImage", "path": img_path})

        turn_params: dict[str, Any] = {
            "threadId": active_thread_id,
            "input": user_input,
            "model": model,
            "effort": effort,
            "cwd": self.chat_dir,
            "approvalPolicy": "never",
            "sandboxPolicy": _sandbox_policy(sandbox),
        }

        turn_req_id = self._alloc_id()
        await self._write_json({"id": turn_req_id, "method": "turn/start", "params": turn_params})

        turn_id = ""
        got_turn_event = False
        # Track agent messages in order by item id so multiple messages in one turn
        # are preserved and never overwrite each other. Intermediate `commentary`
        # items (preambles before tool calls) are kept separately so they don't
        # pollute live streaming or the final reply unless no final answer arrives.
        item_order: list[str] = []
        item_texts: dict[str, str] = {}
        item_phases: dict[str, str] = {}
        commentary_order: list[str] = []
        commentary_texts: dict[str, str] = {}
        item_bytes = 0
        commentary_bytes = 0
        last_error = ""

        def _render_accumulated(*, fallback_commentary: bool = False) -> str:
            parts = [item_texts[iid] for iid in item_order if item_texts.get(iid)]
            if parts or not fallback_commentary:
                return "\n\n".join(parts)
            c_parts = [commentary_texts[iid] for iid in commentary_order if commentary_texts.get(iid)]
            return "\n\n".join(c_parts)

        while True:
            try:
                msg = await self._readline_json()
            except (ValueError, asyncio.LimitOverrunError) as exc:
                stderr_text = self._consume_stderr()
                await self.close()
                err = f"codex stream line exceeded {_STREAM_READER_LIMIT} bytes: {exc}"
                return (
                    AgyResult(
                        text=_cap_text(_render_accumulated()),
                        exit_code=1,
                        stderr=f"{stderr_text}\n{err}".strip() if stderr_text else err,
                    ),
                    active_thread_id,
                )

            if msg is None:
                await self.proc.wait()
                rc = self.proc.returncode if self.proc.returncode is not None else 1
                stderr_text = self._consume_stderr()
                if allow_stale_eof and not got_turn_event:
                    raise _WorkerStaleEOFError(stderr_text or "codex stream ended unexpectedly")
                partial = _render_accumulated()
                return (
                    AgyResult(
                        text=_cap_text(partial) if partial else "",
                        exit_code=rc if rc != 0 else 1,
                        stderr=last_error or stderr_text or "codex stream ended unexpectedly",
                    ),
                    active_thread_id,
                )

            # Handle unexpected server-to-client requests so we never deadlock.
            if "id" in msg and "method" in msg:
                await self._reply_unsupported_server_request(msg["id"], str(msg.get("method") or ""))
                continue

            # Handle response to turn/start
            if msg.get("id") == turn_req_id:
                got_turn_event = True
                if "error" in msg:
                    err_msg = _format_rpc_error(msg["error"])
                    return AgyResult(text="", exit_code=1, stderr=err_msg), active_thread_id
                res = msg.get("result")
                if isinstance(res, dict) and isinstance(res.get("turn"), dict):
                    turn_id = str(res["turn"].get("id") or "")
                continue

            method = str(msg.get("method") or "")
            params = msg.get("params")
            if not method or not isinstance(params, dict):
                continue

            # Ignore notifications belonging to other threads if any.
            ev_tid = params.get("threadId")
            if ev_tid and active_thread_id and ev_tid != active_thread_id:
                continue

            if method == "turn/started":
                got_turn_event = True
                t = params.get("turn")
                if isinstance(t, dict) and t.get("id") and not turn_id:
                    turn_id = str(t["id"])
                continue

            if method == "item/started":
                got_turn_event = True
                item = params.get("item")
                if isinstance(item, dict):
                    if item.get("type") == "agentMessage":
                        iid = str(item.get("id") or "")
                        phase = item.get("phase")
                        if iid and isinstance(phase, str):
                            item_phases[iid] = phase
                    else:
                        tool_name = _tool_name_for_item(item)
                        if tool_name and on_event is not None:
                            await on_event(StreamEvent(kind="tool", tool_name=tool_name, state="running"))
                continue

            if method == "item/agentMessage/delta":
                got_turn_event = True
                delta = params.get("delta")
                iid = str(params.get("itemId") or "_default")
                if isinstance(delta, str) and delta:
                    delta_len = len(delta.encode("utf-8", errors="replace"))
                    if item_phases.get(iid) == "commentary":
                        if iid not in commentary_texts:
                            commentary_order.append(iid)
                            commentary_texts[iid] = ""
                        if commentary_bytes < _STDOUT_CAP_BYTES:
                            commentary_texts[iid] += delta
                            commentary_bytes += delta_len
                    else:
                        if iid not in item_texts:
                            item_order.append(iid)
                            item_texts[iid] = ""
                        if item_bytes < _STDOUT_CAP_BYTES:
                            item_texts[iid] += delta
                            item_bytes += delta_len
                        if on_event is not None:
                            await on_event(
                                StreamEvent(
                                    kind="text",
                                    text=_render_accumulated(),
                                    delta=delta,
                                    state="running",
                                )
                            )
                continue

            if method == "item/completed":
                got_turn_event = True
                item = params.get("item")
                if isinstance(item, dict) and item.get("type") == "agentMessage":
                    iid = str(item.get("id") or f"msg_{len(item_order)}")
                    phase = item.get("phase")
                    if isinstance(phase, str):
                        item_phases[iid] = phase
                    text = item.get("text")
                    if isinstance(text, str) and text:
                        if item_phases.get(iid) == "commentary":
                            if iid not in commentary_texts:
                                commentary_order.append(iid)
                            commentary_texts[iid] = text
                            if iid in item_texts:
                                item_texts.pop(iid, None)
                        else:
                            if iid not in item_texts:
                                item_order.append(iid)
                            item_texts[iid] = text
                continue

            if method == "error":
                got_turn_event = True
                err_obj = params.get("error")
                will_retry = bool(params.get("willRetry", False))
                if not will_retry and err_obj:
                    last_error = _format_rpc_error(err_obj)
                continue

            if method == "turn/completed":
                got_turn_event = True
                turn_obj = params.get("turn") or {}
                if not isinstance(turn_obj, dict):
                    turn_obj = {}
                ev_turn_id = str(turn_obj.get("id") or "")
                if turn_id and ev_turn_id and ev_turn_id != turn_id:
                    continue
                status = str(turn_obj.get("status") or "").lower()
                turn_err = turn_obj.get("error")
                err_text = _format_rpc_error(turn_err) if turn_err else last_error
                stderr_text = self._consume_stderr()
                final_text = _cap_text(_render_accumulated(fallback_commentary=True))

                ok = status == "completed" and not turn_err and bool(final_text.strip())
                if not ok and not err_text:
                    err_text = stderr_text or f"codex turn status={status or 'unknown'}"
                if on_event is not None:
                    await on_event(
                        StreamEvent(
                            kind="result",
                            text=final_text,
                            conversation_id=active_thread_id,
                        )
                    )
                gc.collect()
                return (
                    AgyResult(
                        text=final_text,
                        exit_code=0 if ok else 1,
                        stderr="" if ok else err_text,
                    ),
                    active_thread_id,
                )

    async def send_turn(
        self,
        *,
        prompt: str,
        images: list[str],
        thread_id: str,
        model: str,
        effort: str,
        sandbox: str,
        developer_instructions: str,
        timeout: float | None,
        on_event: StreamCallback | None,
        allow_stale_eof: bool = False,
    ) -> tuple[AgyResult, str]:
        if not self.is_alive:
            raise BrokenPipeError("codex app-server worker is not running")
        self._busy = True
        self.last_used = time.monotonic()
        try:
            self._consume_stderr()
            coro = self._run_turn_inner(
                prompt=prompt,
                images=images,
                thread_id=thread_id,
                model=model,
                effort=effort,
                sandbox=sandbox,
                developer_instructions=developer_instructions,
                on_event=on_event,
                allow_stale_eof=allow_stale_eof,
            )
            try:
                if timeout is not None:
                    return await asyncio.wait_for(coro, timeout=timeout)
                return await coro
            except (TimeoutError, asyncio.TimeoutError):
                stderr_partial = self._consume_stderr()
                await self.close()
                message = f"codex timed out after {timeout}s"
                stderr = f"{stderr_partial}\n{message}".strip() if stderr_partial else message
                return AgyResult(text="", exit_code=124, stderr=stderr), thread_id
        finally:
            self._busy = False
            self.last_used = time.monotonic()

    async def close(self) -> None:
        try:
            if self.proc.stdin is not None and not self.proc.stdin.is_closing():
                self.proc.stdin.close()
        except Exception:
            pass
        if self.proc.returncode is None:
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=2.0)
            except (TimeoutError, asyncio.TimeoutError):
                try:
                    self.proc.terminate()
                    await asyncio.wait_for(self.proc.wait(), timeout=2.0)
                except (TimeoutError, asyncio.TimeoutError, ProcessLookupError):
                    try:
                        self.proc.kill()
                        await self.proc.wait()
                    except ProcessLookupError:
                        pass
        self._stderr_task.cancel()
        try:
            await self._stderr_task
        except (asyncio.CancelledError, Exception):
            pass


class CodexWorkerPool:
    """Manages one persistent `CodexAppServerWorker` per chat directory."""

    def __init__(
        self,
        *,
        idle_ttl_seconds: float = _DEFAULT_WORKER_IDLE_TTL_S,
        max_workers: int = _DEFAULT_MAX_WORKERS,
    ) -> None:
        self._workers: dict[str, CodexAppServerWorker] = {}
        self.idle_ttl_seconds = idle_ttl_seconds
        self.max_workers = max(1, max_workers)

    def child_pids(self) -> list[int]:
        return [
            w.proc.pid
            for w in self._workers.values()
            if w.is_alive and w.proc.pid is not None
        ]

    async def reap_idle(self, *, now: float | None = None) -> int:
        if self.idle_ttl_seconds <= 0:
            return 0
        ref = time.monotonic() if now is None else now
        stale = [
            chat_dir
            for chat_dir, w in list(self._workers.items())
            if not w._busy and (not w.is_alive or (ref - w.last_used) >= self.idle_ttl_seconds)
        ]
        for chat_dir in stale:
            await self.invalidate(chat_dir)
        return len(stale)

    async def evict_one_idle(self) -> bool:
        idle_candidates = [
            (w.last_used, cdir)
            for cdir, w in list(self._workers.items())
            if not w._busy
        ]
        if not idle_candidates:
            return False
        idle_candidates.sort()
        await self.invalidate(idle_candidates[0][1])
        return True

    async def _evict_if_full(self) -> None:
        while len(self._workers) >= self.max_workers:
            if not await self.evict_one_idle():
                break

    async def invalidate(self, chat_dir: str) -> None:
        worker = self._workers.pop(chat_dir, None)
        if worker is not None:
            await worker.close()

    async def close_all(self) -> None:
        workers = list(self._workers.values())
        self._workers.clear()
        for worker in workers:
            await worker.close()

    async def run_turn(
        self,
        cs: ChatState,
        prompt: str,
        *,
        system_prompt: str,
        mode: str,
        timeout: float,
        sandbox_enabled: bool = True,
        on_event: StreamCallback | None = None,
    ) -> AgyResult:
        codex_bin = os.environ.get("CODEX_BIN") or "codex"
        sandbox = _sandbox_mode(mode, sandbox_enabled)
        effort = safe_codex_effort(cs.codex_effort)
        clean_sp = sanitize_codex_system_prompt(system_prompt)
        sync_codex_instructions(cs.chat_dir, clean_sp)
        images = extract_local_images(prompt, cs.chat_dir)
        thread = cs.codex_thread

        worker = self._workers.get(cs.chat_dir)
        reused = False
        if worker is not None and (worker.codex_bin != codex_bin or not worker.is_alive):
            await self.invalidate(cs.chat_dir)
            worker = None

        if worker is None:
            await self._evict_if_full()
            try:
                worker = await CodexAppServerWorker.start(chat_dir=cs.chat_dir, codex_bin=codex_bin)
            except OSError as exc:
                return AgyResult("Could not start Codex. Check CODEX_BIN and PATH.", 127, str(exc))
            except Exception as exc:
                return AgyResult(f"Codex startup failed: {exc}", 1, str(exc))
            self._workers[cs.chat_dir] = worker
        else:
            reused = True

        try:
            result, new_thread = await worker.send_turn(
                prompt=prompt,
                images=images,
                thread_id=thread,
                model=CODEX_MODEL,
                effort=effort,
                sandbox=sandbox,
                developer_instructions=clean_sp,
                timeout=timeout,
                on_event=on_event,
                allow_stale_eof=reused,
            )
        except (BrokenPipeError, ConnectionResetError, OSError):
            await self.invalidate(cs.chat_dir)
            if not reused:
                return AgyResult("Codex app-server connection lost.", 1, "BrokenPipeError")
            try:
                worker = await CodexAppServerWorker.start(chat_dir=cs.chat_dir, codex_bin=codex_bin)
            except Exception as exc:
                return AgyResult(f"Codex restart failed: {exc}", 1, str(exc))
            self._workers[cs.chat_dir] = worker
            result, new_thread = await worker.send_turn(
                prompt=prompt,
                images=images,
                thread_id=thread,
                model=CODEX_MODEL,
                effort=effort,
                sandbox=sandbox,
                developer_instructions=clean_sp,
                timeout=timeout,
                on_event=on_event,
                allow_stale_eof=False,
            )

        if not worker.is_alive:
            await self.invalidate(cs.chat_dir)

        if result.exit_code == 0 and cs.codex_thread == thread and valid_thread(new_thread):
            cs.codex_thread = new_thread

        if result.exit_code != 0 and not result.text.strip():
            # Surface the actual Codex error (capped) so the user isn't left guessing.
            err_preview = (result.stderr or "").strip()
            if len(err_preview) > 600:
                err_preview = err_preview[:600] + "…"
            hint = err_preview or "Check Codex login or try /reset."
            return AgyResult(hint, result.exit_code, result.stderr)

        return result


CODEX_WORKER_POOL = CodexWorkerPool()


async def run_codex(
    cs: ChatState,
    prompt: str,
    *,
    system_prompt: str,
    mode: str,
    timeout: float,
    sandbox_enabled: bool = True,
    on_event: StreamCallback | None = None,
) -> AgyResult:
    """Execute one Codex turn via the persistent app-server worker pool."""
    return await CODEX_WORKER_POOL.run_turn(
        cs,
        prompt,
        system_prompt=system_prompt,
        mode=mode,
        timeout=timeout,
        sandbox_enabled=sandbox_enabled,
        on_event=on_event,
    )
