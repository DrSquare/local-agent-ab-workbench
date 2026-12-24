"""A stand-in CLI agent for runner tests.

Usage: fake_agent.py <mode> [--model NAME] [--prompt-file PATH]

Modes:
  rename   rename notes/todo.txt -> notes/action-items.txt and print the model name
  stdin    echo stdin to stdout
  sleep    sleep 30 seconds (for timeout tests)
  fail     print to stderr and exit 3
"""

import shutil
import sys
import time
from pathlib import Path

mode = sys.argv[1]
args = sys.argv[2:]
model = args[args.index("--model") + 1] if "--model" in args else "?"

if mode == "rename":
    shutil.move("notes/todo.txt", "notes/action-items.txt")
    prompt = ""
    if "--prompt-file" in args:
        prompt = Path(args[args.index("--prompt-file") + 1]).read_text(encoding="utf-8")
    print(f"renamed with {model}; prompt chars={len(prompt)}")
elif mode == "stdin":
    print("got: " + sys.stdin.read().strip())
elif mode == "sleep":
    time.sleep(30)
elif mode == "fail":
    print("something broke", file=sys.stderr)
    sys.exit(3)
