"""Air-gapped Docker runner for Slither and Foundry, local or over SSH.

The project travels as a tar stream on stdin, so the container needs no mount, no network and
no environment variable. The isolation flags are constants that no caller can change.
"""
from __future__ import annotations

import io
import os
import re
import shlex
import subprocess
import tarfile

import qa_gate

IMAGE = "lx-audit-sandbox:v1"
ISOLATION_FLAGS = (
    "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=512m",
    "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--memory", "2g", "--cpus", "2",
    "--pids-limit", "256",
)
TOOLS = {
    "slither": ("slither", ".", "--json", "-"),
    "forge": ("forge", "test", "--offline", "--json", "--match-path"),
}
POC_PATH = re.compile(r"test/PoC_[A-Za-z0-9_]{1,60}\.t\.sol")
HOST_RX = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9.-]*")
IMAGE_RX = re.compile(r"[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+")
# A Docker client config can inject proxy variables, with credentials, into every container.
NO_CLIENT_CONFIG = "DOCKER_CONFIG=/nonexistent"
TOOL_TIMEOUT = 600
MAX_TREE_BYTES = 200 * 1024 * 1024
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
SKIP_PARTS = frozenset({".git", ".github", "node_modules", "out", "cache", "artifacts", "broadcast"})
UNTRUSTED_ROOTS = frozenset({"test", "tests", "script", "scripts"})


class SandboxError(RuntimeError):
    """The sandbox could not run. Never carries a secret."""

    def __init__(self, message):
        super().__init__(qa_gate.redact_secrets(message)[:600])


def tool_command(tool, poc_path=None):
    if tool not in TOOLS:
        raise SandboxError(f"unknown sandbox tool: {tool}")
    if tool == "forge":
        if not POC_PATH.fullmatch(str(poc_path or "")):
            raise SandboxError("invalid PoC path")
        return [*TOOLS[tool], poc_path]
    return list(TOOLS[tool])


def _wrap(argv, remote_host):
    """``argv`` as is, or run by a non-interactive SSH session that forwards nothing."""
    if not remote_host:
        return argv
    if not HOST_RX.fullmatch(remote_host):
        raise SandboxError("invalid remote host")
    return ["ssh", "-o", "BatchMode=yes", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
            "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=15", "--", remote_host, shlex.join(argv)]


def build_docker_cmd(tool, poc_path=None, remote_host=None, image=IMAGE, timeout=TOOL_TIMEOUT):
    """Full argv of one sandbox run. Every isolation flag is always present."""
    if not IMAGE_RX.fullmatch(image):
        raise SandboxError("invalid image name")
    # Output goes through size-capped files, so a hostile project cannot exhaust this process.
    script = (
        "mkdir /tmp/work && cd /tmp/work && tar -xf - || exit 125; "
        f"timeout -k 5 {int(timeout)} env FOUNDRY_FFI=false {shlex.join(tool_command(tool, poc_path))} "
        ">/tmp/stdout 2>/tmp/stderr </dev/null; code=$?; "
        f"head -c {MAX_OUTPUT_BYTES} /tmp/stdout; head -c 65536 /tmp/stderr >&2; exit $code"
    )
    return _wrap(["env", NO_CLIENT_CONFIG, "docker", "run", "-i", "--pull", "never", *ISOLATION_FLAGS,
                  "--entrypoint", "/bin/sh", image, "-c", script], remote_host)


def pack_tree(root, extra=None):
    """Tar of the project's regular files plus ``extra``, without its own tests and scripts."""
    buffer, total = io.BytesIO(), 0
    extra = dict(extra or {})
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        def put(name, blob):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(blob), 0o644
            tar.addfile(info, io.BytesIO(blob))

        for base, dirs, files in os.walk(root):
            rel_base = os.path.relpath(base, root).replace(os.sep, "/")
            dirs[:] = sorted(d for d in dirs if d not in SKIP_PARTS
                             and not os.path.islink(os.path.join(base, d))
                             and not (rel_base == "." and d.lower() in UNTRUSTED_ROOTS))
            for name in sorted(files):
                path = os.path.join(base, name)
                rel = name if rel_base == "." else f"{rel_base}/{name}"
                if rel in extra or os.path.islink(path) or not os.path.isfile(path) \
                        or qa_gate.is_forbidden_artifact(rel):
                    continue
                total += os.path.getsize(path)
                if total > MAX_TREE_BYTES:
                    raise SandboxError("project is too large for the sandbox")
                with open(path, "rb") as fh:
                    put(rel, fh.read())
        for rel, text in extra.items():
            put(rel, text.encode("utf-8"))
    return buffer.getvalue()


def _client_env():
    """Only what the docker and ssh clients need; credentials stay in this process."""
    return {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "DOCKER_HOST", "SSH_AUTH_SOCK") if os.environ.get(k)}


def _run_client(cmd, stdin, timeout, env):
    try:
        proc = subprocess.run(cmd, input=stdin, capture_output=True, timeout=timeout, env=env)
    except FileNotFoundError as exc:
        raise SandboxError(f"{cmd[0]} is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise SandboxError(f"sandbox did not answer within {timeout}s") from exc
    return proc.returncode, proc.stdout, proc.stderr


def run_airgapped_sandbox(root, tool, extra=None, poc_path=None, remote_host=None, runner=None,
                          timeout=TOOL_TIMEOUT, image=IMAGE):
    """One tool run in a fresh container; returns ``{code, stdout, stderr, timed_out, cmd}``."""
    cmd = build_docker_cmd(tool, poc_path, remote_host, image, timeout)
    # The inner timeout ends the container; the outer one only covers a dead client.
    code, out, err = (runner or _run_client)(cmd, pack_tree(root, extra), timeout + 120, _client_env())
    stderr = qa_gate.redact_secrets(err.decode("utf-8", "replace"))
    # 125-127 come from Docker, the image or the unpack step, and 255 with no output from ssh.
    if code in (125, 126, 127) or (code == 255 and not out):
        raise SandboxError(f"sandbox failed (exit {code}): {stderr.strip()[-400:]}")
    return {"code": code, "stdout": out.decode("utf-8", "replace"), "stderr": stderr,
            "timed_out": code in (124, 137), "cmd": cmd}


def sandbox_problem(remote_host=None, runner=None, image=IMAGE):
    """Why the sandbox image cannot be used; empty when it is ready."""
    cmd = _wrap(["env", NO_CLIENT_CONFIG, "docker", "image", "inspect", "--format", "{{.Id}}", image], remote_host)
    try:
        code, _, err = (runner or _run_client)(cmd, b"", 60, _client_env())
    except SandboxError as exc:
        return str(exc)
    detail = qa_gate.redact_secrets(err.decode("utf-8", "replace")).strip()[-300:]
    return "" if code == 0 else f"sandbox image {image} is not available: {detail}"
