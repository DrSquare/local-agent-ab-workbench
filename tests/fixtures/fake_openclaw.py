"""A stand-in for `openclaw agent exec --json` (documented result envelope)."""

import json
import os
import shutil
import sys

args = sys.argv[1:]
cwd = args[args.index("--cwd") + 1]
override = args[args.index("--config-override") + 1] if "--config-override" in args else "{}"
denied = json.loads(override).get("tools", {}).get("deny", [])
if "exec" not in denied:
    shutil.move(os.path.join(cwd, "notes/todo.txt"), os.path.join(cwd, "notes/action-items.txt"))
print("diagnostics go to stderr", file=sys.stderr)
print(
    json.dumps(
        {
            "ok": True,
            "status": "ok",
            "final": f"denied={denied}",
            "payloads": [{"text": "x"}],
            "usage": {"input": 200, "output": 40},
            "toolSummary": {"calls": 0 if "exec" in denied else 1},
            "model": args[args.index("--model") + 1],
            "provider": "ollama",
            "sessionId": "s",
        }
    )
)
