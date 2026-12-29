"""A stand-in for the docker CLI: runs the container command locally with mounts mapped.

Logs each invocation as one JSON line to $FAKE_DOCKER_LOG.
"""

import json
import os
import re
import subprocess
import sys

VALUED = {
    "--name",
    "--network",
    "--pull",
    "--add-host",
    "-v",
    "-w",
    "--label",
    "-e",
    "--cpus",
    "--memory",
    "--pids-limit",
    "--user",
    "--tmpfs",
}
args = sys.argv[1:]
with open(os.environ["FAKE_DOCKER_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
if args[0] in {"kill", "rm"}:
    sys.exit(0)
assert args[0] == "run", args
mounts, env_keys, i = [], [], 1
while args[i].startswith("-"):
    flag = args[i]
    if flag in VALUED:
        value = args[i + 1]
        if flag == "-v":
            cut = value.rindex(":/")
            mounts.append((value[cut + 1 :].removesuffix(":ro"), value[:cut]))
        if flag == "-e":
            env_keys.append(value)
        i += 2
    else:
        i += 1
image, argv = args[i], args[i + 1 :]
TARGETS = dict(mounts)
PATTERN = re.compile(
    "(" + "|".join(re.escape(t) for t in sorted(TARGETS, key=len, reverse=True)) + r")(?=/|$|\s)"
)


def host_path(arg: str) -> str:
    return PATTERN.sub(lambda m: TARGETS[m.group(1)].replace("\\", "/"), arg)


env = {k: v for k, v in os.environ.items()}
env = {k: host_path(v) for k, v in env.items()}
workdir = dict(mounts)["/workspace"]
proc = subprocess.run([host_path(a) for a in argv], cwd=workdir, env=env, stdin=sys.stdin)
sys.exit(proc.returncode)
