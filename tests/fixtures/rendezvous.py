"""A stand-in agent that proves task runs overlap.

Usage: rendezvous.py <dir> <n> [seconds]. Writes a marker into <dir>, then waits (15 s) for
<n> markers. Exits 0 if they all appear (the runs were concurrent), else 4.
"""

import os
import sys
import time
import uuid
from pathlib import Path

directory, wanted = Path(sys.argv[1]), int(sys.argv[2])
directory.mkdir(parents=True, exist_ok=True)
(directory / f"{os.getpid()}-{uuid.uuid4().hex}").write_text("", encoding="utf-8")
deadline = time.monotonic() + (float(sys.argv[3]) if len(sys.argv) > 3 else 15)
while time.monotonic() < deadline:
    if len(list(directory.iterdir())) >= wanted:
        print("met")
        sys.exit(0)
    time.sleep(0.05)
print("alone")
sys.exit(4)
