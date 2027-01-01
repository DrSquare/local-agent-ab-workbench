"""A stand-in for `hermes chat --oneshot ... --format stream-json` (documented event shapes)."""

import json
import os
import shutil
import sys
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print(os.environ.get("FAKE_HERMES_VERSION", "Hermes Agent v0.9.1"))
    sys.exit(0)
prompt = Path(args[args.index("--query-file") + 1]).read_text(encoding="utf-8")
toolsets = args[args.index("--toolsets") + 1].split(",") if "--toolsets" in args else []
model = args[args.index("--model") + 1]


def emit(event: dict) -> None:
    event.setdefault("timestamp", 1767000000000)
    print(json.dumps(event), flush=True)


emit({"type": "system", "subtype": "init", "model": model, "session_id": "s-1"})
emit({"type": "text", "text": "I'll rename "})
emit({"type": "text", "text": "the file."})
if "terminal" in toolsets:
    emit(
        {
            "type": "tool_use",
            "name": "terminal",
            "tool_call_id": "c1",
            "input": {"command": "mv notes/todo.txt notes/action-items.txt"},
        }
    )
    shutil.move("notes/todo.txt", "notes/action-items.txt")
    emit(
        {
            "type": "tool_result",
            "name": "terminal",
            "tool_call_id": "c1",
            "output": "",
            "duration_ms": 12,
            "is_error": False,
        }
    )
home = os.environ.get("HERMES_HOME", "")
emit(
    {
        "type": "result",
        "session_id": "s-1",
        "exit_code": 0,
        "text": f"Done. toolsets={','.join(toolsets)} home_set={bool(home)} "
        f"prompt_has_system={'careful local desktop' in prompt}",
        "tokens": {"input": 120, "output": 30, "total": 150},
        "duration_ms": 900,
    }
)
