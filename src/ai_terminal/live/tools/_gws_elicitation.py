"""Cross-platform Google Workspace MCP form elicitation (HITL) handler.

When `gwscli` is invoked non-interactively (piped stdin) and a tool requires
human-in-the-loop approval (for example reading external shared files/emails or
sending external messages), `gwscli` prints an `approval_choice` prompt and
disables persistent choices (`ALLOW_TOOL_ALWAYS`) on non-TTY pipes.

This module implements Google Workspace MCP's official Stateless Form
Elicitation protocol (`MCP-Protocol-Version: 2026-07-28`) using the user's
existing `gwscli` OAuth token (resolved across macOS, Linux/Raspberry Pi, and
Windows). When elicitation is required, it pushes an approval prompt over the
connected WebSocket (`screen.push`) so the user can tap `Allow once`,
`Always allow this tool`, or `Don't allow` directly in the browser/kiosk UI.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
from pathlib import Path
import platform
import subprocess
import urllib.error
import urllib.request
import uuid
from typing import Any

from .. import screen
from . import _gws_cli

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2026-07-28"
CLIENT_INFO = {"name": "adk-live-ai-concierge", "version": "1.0.0"}
APPROVAL_TIMEOUT_S = 120.0
MAX_ELICITATION_ROUNDS = 3

SERVICE_ENDPOINTS: dict[str, str] = {
    "calendar": "https://calendarmcp.googleapis.com/mcp/v1",
    "chat": "https://chatmcp.googleapis.com/mcp/v1",
    "docs": "https://docsmcp.googleapis.com/mcp/v1",
    "drive": "https://drivemcp.googleapis.com/mcp/v1",
    "gmail": "https://gmailmcp.googleapis.com/mcp/v1",
    "people": "https://people.googleapis.com/mcp/v1",
    "sheets": "https://sheetsmcp.googleapis.com/mcp/v1",
    "slides": "https://slidesmcp.googleapis.com/mcp/v1",
    "tasks": "https://tasksmcp.googleapis.com/mcp/v1",
}

# approval_id -> (done_event, [chosen_enum_or_none])
_PENDING: dict[str, tuple[asyncio.Event, list[str | None]]] = {}


def token_file_path() -> Path:
    """Resolve `gwscli`'s `token.json` path across macOS, Linux, and Windows."""
    override = os.getenv("GWSCLI_TOKEN_FILE")
    if override:
        return Path(override).expanduser()
    system = platform.system()
    if system == "Darwin":
        return Path.home() / "Library" / "Application Support" / "gwscli" / "token.json"
    if system == "Windows":
        appdata = os.getenv("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / "gwscli" / "token.json"
    xdg = os.getenv("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "gwscli" / "token.json"


def needs_approval(stdout: str, stderr: str) -> bool:
    """Return True if `gwscli` stopped on an interactive `approval_choice` prompt."""
    combined = f"{stdout}\n{stderr}"
    return "approval_choice" in combined and (
        "SYSTEM INSTRUCTION FOR AGENTS" in combined
        or "ALLOW_ONCE" in combined
        or "DENY_ONCE" in combined
    )


def _coerce_value(raw: str) -> Any:
    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if raw.startswith(("{", "[")):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    try:
        if raw.isdigit() or (raw.startswith("-") and raw[1:].isdigit()):
            return int(raw)
    except ValueError:
        pass
    return raw


def parse_cli_argv(argv: list[str]) -> tuple[str, str, dict[str, Any]] | None:
    """Parse `gwscli` argv `[service, tool, --flag, ...]` into MCP call parts."""
    if len(argv) < 2:
        return None
    service, tool_name = argv[0], argv[1]
    if service not in SERVICE_ENDPOINTS or tool_name.startswith("-"):
        return None

    args: dict[str, Any] = {}
    i = 2
    while i < len(argv):
        token = argv[i]
        if not token.startswith("--"):
            i += 1
            continue
        key_part = token[2:]
        if "=" in key_part:
            key, raw_val = key_part.split("=", 1)
            val = _coerce_value(raw_val)
            i += 1
        elif i + 1 < len(argv) and not argv[i + 1].startswith("--"):
            key = key_part
            val = _coerce_value(argv[i + 1])
            i += 2
        else:
            key = key_part
            val = True
            i += 1
        if key in ("oauth_token", "help", "schema", "show-scopes"):
            continue
        if key in args:
            existing = args[key]
            if isinstance(existing, list):
                existing.append(val)
            else:
                args[key] = [existing, val]
        else:
            args[key] = val
    return service, tool_name, args


def _token_expired(token_obj: dict[str, Any]) -> bool:
    expiry = token_obj.get("expiry")
    if not expiry:
        return False
    try:
        dt = datetime.datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
        now = datetime.datetime.now(datetime.timezone.utc)
        return dt <= now + datetime.timedelta(seconds=60)
    except ValueError:
        return False


def _refresh_token() -> None:
    proc = subprocess.run(
        [_gws_cli.binary(), "auth", "refresh"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        msg = detail[-1] if detail else f"exit {proc.returncode}"
        raise _gws_cli.GwsAuthExpiredError(f"gwscli auth refresh failed: {msg}")


def load_access_token(
    token_path: Path | None = None,
    force_refresh: bool = False,
) -> str:
    """Load the OAuth access token managed by `gwscli`, refreshing if expired."""
    path = token_path or token_file_path()
    if force_refresh:
        _refresh_token()
    if not path.is_file():
        raise _gws_cli.GwsAuthExpiredError(f"gwscli token file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    tok = data.get("token") if isinstance(data.get("token"), dict) else data
    if not force_refresh and _token_expired(tok):
        _refresh_token()
        data = json.loads(path.read_text(encoding="utf-8"))
        tok = data.get("token") if isinstance(data.get("token"), dict) else data
    access_token = tok.get("access_token")
    if not access_token:
        raise _gws_cli.GwsAuthExpiredError("No access_token found in gwscli token file")
    return str(access_token)


def _parse_mcp_body(raw: bytes, content_type: str) -> dict[str, Any]:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        raise RuntimeError("Empty response from Google Workspace MCP server")
    if "text/event-stream" in content_type.lower() or text.startswith(("data:", "event:")):
        last_payload = None
        for line in text.splitlines():
            if line.startswith("data:"):
                candidate = line[5:].strip()
                if candidate and candidate != "[DONE]":
                    try:
                        last_payload = json.loads(candidate)
                    except json.JSONDecodeError:
                        continue
        if last_payload is None:
            raise RuntimeError("No JSON payload found in MCP SSE response")
        return last_payload
    return json.loads(text)


def build_tools_call_payload(
    tool_name: str,
    arguments: dict[str, Any],
    request_state: str | None = None,
    approval_choice: str | None = None,
    request_id: int = 1,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "name": tool_name,
        "arguments": arguments,
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
            "io.modelcontextprotocol/clientCapabilities": {
                "elicitation": {"form": {}},
            },
        },
    }
    if request_state is not None and approval_choice is not None:
        params["requestState"] = request_state
        params["inputResponses"] = {
            "approval_choice": {
                "action": "accept",
                "content": {"approval_choice": approval_choice},
            }
        }
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": params,
    }


def parse_mcp_result(response: dict[str, Any]) -> dict[str, Any]:
    if "error" in response:
        err = response["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        return {"status": "error", "error": msg}

    result = response.get("result")
    if not isinstance(result, dict):
        return {"status": "error", "error": "Unexpected MCP response shape"}

    if result.get("resultType") == "input_required":
        req = (result.get("inputRequests") or {}).get("approval_choice") or {}
        params = req.get("params") or {}
        schema = params.get("requestedSchema") or {}
        prop = (schema.get("properties") or {}).get("approval_choice") or {}
        enums = list(prop.get("enum") or [])
        names = list(prop.get("enumNames") or [])
        options = [
            {"value": val, "label": names[i] if i < len(names) else val}
            for i, val in enumerate(enums)
        ]
        return {
            "status": "input_required",
            "request_state": result.get("requestState") or "",
            "title": prop.get("title") or "Approval required",
            "message": params.get("message") or "",
            "options": options,
        }

    return {
        "status": "complete",
        "is_error": bool(result.get("isError", False)),
        "result": result,
    }


def _post_jsonrpc(
    url: str,
    payload: dict[str, Any],
    access_token: str,
    accept_language: str = "en-US, en;q=0.8",
    timeout: int = 30,
) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL_VERSION,
        "Accept-Language": accept_language,
    }
    method = payload.get("method")
    if method:
        headers["Mcp-Method"] = str(method)
    tool_name = (payload.get("params") or {}).get("name")
    if tool_name:
        headers["Mcp-Name"] = str(tool_name)
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ctype = resp.headers.get("Content-Type", "")
        return _parse_mcp_body(resp.read(), ctype)


def call_mcp_tool(
    service: str,
    tool_name: str,
    arguments: dict[str, Any],
    request_state: str | None = None,
    approval_choice: str | None = None,
    accept_language: str = "en-US, en;q=0.8",
    token_path: Path | None = None,
) -> dict[str, Any]:
    endpoint = SERVICE_ENDPOINTS.get(service)
    if not endpoint:
        raise ValueError(f"Unsupported Workspace MCP service: {service}")
    payload = build_tools_call_payload(
        tool_name=tool_name,
        arguments=arguments,
        request_state=request_state,
        approval_choice=approval_choice,
        request_id=2 if approval_choice else 1,
    )
    access_token = load_access_token(token_path=token_path)
    try:
        response = _post_jsonrpc(endpoint, payload, access_token, accept_language=accept_language)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            access_token = load_access_token(token_path=token_path, force_refresh=True)
            response = _post_jsonrpc(endpoint, payload, access_token, accept_language=accept_language)
        else:
            body = exc.read().decode("utf-8", errors="replace")[:400]
            raise RuntimeError(f"Workspace MCP HTTP {exc.code}: {body}") from exc
    return parse_mcp_result(response)


def submit(approval_id: str, choice: str) -> bool:
    """Resolve a pending approval request from a WebSocket response."""
    entry = _PENDING.get(approval_id)
    if entry is None:
        return False
    event, holder = entry
    if holder[0] is None:
        holder[0] = choice
        event.set()
    return True


def _extract_stdout(mcp_result: dict[str, Any]) -> str:
    """Extract tool JSON text from an MCP `tools/call` complete result."""
    content = mcp_result.get("content")
    if isinstance(content, list):
        texts = [
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        joined = "\n".join(t for t in texts if t).strip()
        if joined:
            return joined
    return json.dumps(mcp_result, ensure_ascii=False)


async def resolve_via_screen(
    argv: list[str],
    command: str,
    timeout_s: float = APPROVAL_TIMEOUT_S,
) -> dict[str, Any] | None:
    """Prompt the user in the connected browser/kiosk UI and complete MCP call.

    Returns a `_gws_run` tool result dict (`command`, `exit_code`, `stdout`,
    `stderr`), or `None` if no screen is attached or `argv` is not an MCP tool.
    """
    live_info = screen.live_card()
    session_id = live_info[0] if live_info else (screen.sessions()[-1] if screen.sessions() else None)
    if not session_id or screen.sink(session_id) is None:
        return None
    parsed = parse_cli_argv(argv)
    if parsed is None:
        return None
    service, tool_name, tool_args = parsed

    try:
        res = await asyncio.to_thread(call_mcp_tool, service, tool_name, tool_args)
    except _gws_cli.GwsAuthExpiredError:
        raise
    except Exception as exc:
        logger.warning("gws elicitation init failed (%s %s): %s", service, tool_name, exc)
        return None

    for _ in range(MAX_ELICITATION_ROUNDS):
        if res["status"] != "input_required":
            break
        approval_id = uuid.uuid4().hex[:12]
        event = asyncio.Event()
        holder: list[str | None] = [None]
        _PENDING[approval_id] = (event, holder)
        options = res.get("options") or [
            {"value": "ALLOW_ONCE", "label": "Allow once"},
            {"value": "DENY_ONCE", "label": "Don't allow"},
        ]
        try:
            await screen.push(session_id, {
                "type": "gws_approval",
                "id": approval_id,
                "service": service,
                "tool": tool_name,
                "title": res.get("title") or f"Allow {service} {tool_name}?",
                "message": res.get("message") or "",
                "options": options,
            })
            try:
                await asyncio.wait_for(event.wait(), timeout=timeout_s)
            except asyncio.TimeoutError:
                await screen.push(session_id, {
                    "type": "gws_approval_done",
                    "id": approval_id,
                    "status": "timeout",
                })
                return {
                    "command": command,
                    "exit_code": 1,
                    "stdout": "",
                    "stderr": "Approval request timed out in the UI.",
                }
            choice = holder[0] or "DENY_ONCE"
            await screen.push(session_id, {
                "type": "gws_approval_done",
                "id": approval_id,
                "status": "denied" if choice == "DENY_ONCE" else "approved",
                "choice": choice,
            })
        finally:
            _PENDING.pop(approval_id, None)

        try:
            res = await asyncio.to_thread(
                call_mcp_tool,
                service,
                tool_name,
                tool_args,
                res.get("request_state"),
                choice,
            )
        except _gws_cli.GwsAuthExpiredError:
            raise
        except Exception as exc:
            logger.warning("gws elicitation submit failed (%s %s): %s", service, tool_name, exc)
            return {
                "command": command,
                "exit_code": 1,
                "stdout": "",
                "stderr": f"Approval submission failed: {exc}",
            }

    if res["status"] == "complete":
        out = _extract_stdout(res["result"])
        is_err = bool(res.get("is_error", False))
        return {
            "command": command,
            "exit_code": 1 if is_err else 0,
            "stdout": "" if is_err else out,
            "stderr": out if is_err else "",
        }
    return {
        "command": command,
        "exit_code": 1,
        "stdout": "",
        "stderr": str(res.get("error", "Workspace MCP error")),
    }
