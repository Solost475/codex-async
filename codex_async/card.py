"""Local stdio MCP app for a single, in-place conversation checklist."""

from __future__ import annotations

import hashlib
import json
import sys
import threading
from pathlib import Path

# Installed as python -I /absolute/path/to/card.py. Never import from the caller's project.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codex_async import __version__
from codex_async.paths import get_db_path
from codex_async.steps import inspect_plan, wait_for_change
from codex_async.store import TaskStore

URI = "ui://codex-async/checklist-v1.html"
RESOURCE = {"uri": URI, "name": "Task progress", "mimeType": "text/html;profile=mcp-app"}
PLAN = {"type": "string", "minLength": 1, "maxLength": 128}
TOOLS = [
    {
        "name": "show_progress",
        "description": (
            "Show one live checklist for an existing codex-async plan in this conversation. "
            "Call once per plan. It refreshes automatically."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"plan_id": PLAN},
            "required": ["plan_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "_meta": {
            "ui": {"resourceUri": URI, "preferredModelDisplayMode": "inline"},
            "openai/ui": {"preferredModelDisplayMode": "inline"},
        },
    },
    {
        "name": "await_progress",
        "description": "For the inline card only. Wait for one checklist change.",
        "inputSchema": {
            "type": "object",
            "properties": {"plan_id": PLAN, "version": {"type": "string"}},
            "required": ["plan_id", "version"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]


def frame(plan: dict) -> dict:
    """Allowlist public checklist fields. Keep logs, commands and local paths private."""
    data = {
        key: plan[key]
        for key in (
            "plan_id",
            "health",
            "steps",
            "completed",
            "total",
            "started_at",
            "updated_at",
            "failed_attempts",
            "last_error_exit",
            "delivery_issue",
            "delivery_pending",
            "superseded",
        )
    }
    data["active"] = len(plan["active_tasks"])
    data["version"] = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:20]
    return data


def tool_result(store: TaskStore, params: dict) -> dict:
    name = params.get("name")
    args = params.get("arguments") or {}
    key = args.get("plan_id")
    if name not in ("show_progress", "await_progress") or not isinstance(key, str) or not key:
        raise ValueError("Expected a progress tool and a plan ID")
    plan = inspect_plan(store, plan_id=key)
    if not plan:
        return {"isError": True, "content": [{"type": "text", "text": "Unknown plan."}]}
    data = frame(plan)
    if name == "await_progress" and args.get("version") == data["version"]:
        # The card renews one bounded OS subscription while visible. No turn or user input.
        data = frame(wait_for_change(store, plan, timeout=25))
    summary = f"{data['completed']}/{data['total']} · {data['health']}"
    return {"structuredContent": data, "content": [{"type": "text", "text": summary}]}


def request(store: TaskStore, method: str, params: dict) -> dict:
    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion", "2025-11-25"),
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": "codex_async", "version": __version__},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "resources/list":
        return {"resources": [RESOURCE]}
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read" and params.get("uri") == URI:
        html = Path(__file__).with_name("progress.html").read_text(encoding="utf-8")
        return {"contents": [{**RESOURCE, "text": html, "_meta": {"ui": {"prefersBorder": True}}}]}
    if method == "tools/call":
        return tool_result(store, params)
    raise LookupError(method)


def serve(store: TaskStore) -> None:
    lock = threading.Lock()
    slots = threading.BoundedSemaphore(16)

    def respond(message: dict) -> None:
        response = {"jsonrpc": "2.0", "id": message["id"]}
        try:
            response["result"] = request(store, message["method"], message.get("params") or {})
        except LookupError:
            response["error"] = {"code": -32601, "message": "Unknown method or resource"}
        except (ValueError, TypeError, AttributeError):
            response["error"] = {"code": -32602, "message": "Invalid arguments"}
        except Exception:
            response["error"] = {"code": -32603, "message": "Checklist unavailable"}
        with lock:
            print(json.dumps(response), flush=True)

    def background(message: dict) -> None:
        try:
            respond(message)
        finally:
            slots.release()

    for line in sys.stdin.buffer:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or "id" not in message or "method" not in message:
            continue
        params = message.get("params")
        if (
            message["method"] == "tools/call"
            and isinstance(params, dict)
            and params.get("name") == "await_progress"
        ):
            # Keep pings, other conversations and resource reads independent of long waits.
            if slots.acquire(blocking=False):
                threading.Thread(target=background, args=(message,), daemon=True).start()
            else:
                with lock:
                    print(
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": message["id"],
                                "error": {
                                    "code": -32000,
                                    "message": "Too many open checklists",
                                },
                            }
                        ),
                        flush=True,
                    )
        else:
            respond(message)


if __name__ == "__main__":
    serve(TaskStore(get_db_path(Path(sys.argv[1]))))
