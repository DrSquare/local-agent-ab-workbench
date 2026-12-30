"""A stand-in for kubectl: pods are directories under $FAKE_K8S_ROOT.

Supports exactly what the workbench's Kubernetes sandbox uses: apply -f -, wait, exec (tar in,
tar out, the agent command, kill), and delete. Logs each call to $FAKE_K8S_ROOT/calls.jsonl.
"""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

root = Path(os.environ["FAKE_K8S_ROOT"])
args = sys.argv[1:]
with open(root / "calls.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
while args and args[0] in {"--kubeconfig", "--context", "--namespace"}:
    args = args[2:]
verb = args[0]


def pod_dir(name: str) -> Path:
    return root / "pods" / name


if verb == "apply":
    manifest = json.loads(sys.stdin.read())
    pod = pod_dir(manifest["metadata"]["name"])
    for sub in ("workspace", "agentab"):
        (pod / sub).mkdir(parents=True, exist_ok=True)
    (pod / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    sys.exit(0)
if verb == "wait":
    sys.exit(0)
if args[:2] == ["config", "current-context"]:
    print("kind-kind")
    sys.exit(0)
if args[:2] == ["get", "namespace"]:
    print(f"namespace/{args[2]}")
    sys.exit(0)
if args[:2] == ["auth", "can-i"]:
    denied = os.environ.get("FAKE_K8S_DENY", "").split(",")
    sub = next((a.split("=", 1)[1] for a in args if a.startswith("--subresource=")), None)
    resource = f"{args[3]}/{sub}" if sub else args[3]
    if resource in denied or args[2] in denied:  # a resource (pods/exec), or a verb
        print("no")
        sys.exit(1)
    print("yes")
    sys.exit(0)
if verb == "get":  # the agent container's image id
    print("registry.example/agent@sha256:" + "ef" * 32, end="")
    sys.exit(0)
if verb == "delete":
    shutil.rmtree(pod_dir(args[2]), ignore_errors=True)
    (root / "deleted.txt").open("a").write(args[2] + "\n")
    sys.exit(0)
assert verb == "exec", args
rest = args[1:]
if rest[0] == "-i":
    rest = rest[1:]
pod = pod_dir(rest[0])
cmd = rest[rest.index("--") + 1 :]
MAPS = {"/workspace": (pod / "workspace").as_posix(), "/agentab": (pod / "agentab").as_posix()}


def host_path(arg: str) -> str:
    return re.sub(r"(/workspace|/agentab)(?=/|$|\s)", lambda m: MAPS[m.group(1)], arg)


if cmd[0] == "tar" and cmd[1] == "-xof":
    data = sys.stdin.buffer.read()
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(host_path(cmd[4]))
    sys.exit(0)
if cmd[0] == "tar" and cmd[1] == "-cf":
    buffer = io.BytesIO()
    src = Path(host_path(cmd[4]))
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        tar.add(src, arcname=".")
    sys.stdout.buffer.write(buffer.getvalue())
    sys.exit(0)
if cmd[:2] == ["sh", "-c"] and "kill" in cmd[2]:
    sys.exit(0)
assert cmd[:2] == ["sh", "-c"] and cmd[3] == "agent", cmd
manifest = json.loads((pod / "manifest.json").read_text(encoding="utf-8"))
env = dict(os.environ)
for item in manifest["spec"]["containers"][0]["env"]:
    if "value" in item:
        env[item["name"]] = host_path(item["value"])
    else:
        ref = item["valueFrom"]["secretKeyRef"]
        env[item["name"]] = f"secret:{ref['name']}/{ref['key']}"
proc = subprocess.run(
    [host_path(a) for a in cmd[4:]], cwd=pod / "workspace", env=env, stdin=sys.stdin
)
sys.exit(proc.returncode)
