#!/usr/bin/env python3
"""Docker image verification for the standalone MCP service (P0).

If a docker CLI is available this really builds the image and smoke-runs
it.  If not, it performs the closest equivalent verification and says so
loudly (the image is NOT built in that case):

1. Parse the Dockerfile: every COPY source exists, the entrypoint module
   exists, and no upstream plugin tree (core/, storage/, main.py,
   pages/) is copied into the image.
2. Assemble exactly the file set the Dockerfile COPYs into a temp dir
   (the image's /app), then run the image entrypoint from there with
   the current interpreter: admin CLI creates an agent/grant/token,
   the HTTP transport starts, and GET /health answers with the token.

Dependency installation inside the image (pip install -r
requirements.txt -r requirements-mcp.txt on python:3.12-slim) is the one
step the equivalent path cannot reproduce; it is covered by CI's
Standalone workflow installing the same requirements on 3.12/3.14.

Usage: python scripts/verify_standalone_docker.py [--require-docker]

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UPSTREAM_TREES = ("core", "storage", "pages", "tests", "main.py", "logo.png")


def parse_dockerfile(text: str) -> dict:
    copies: list[tuple[list[str], str]] = []
    entrypoint: list[str] = []
    cmd: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("COPY "):
            parts = line[5:].split()
            copies.append((parts[:-1], parts[-1]))
        elif line.startswith("ENTRYPOINT "):
            entrypoint = json.loads(line[len("ENTRYPOINT ") :])
        elif line.startswith("CMD "):
            cmd = json.loads(line[len("CMD ") :])
    return {"copies": copies, "entrypoint": entrypoint, "cmd": cmd}


def check_dockerfile(root: Path = ROOT) -> dict:
    spec = parse_dockerfile((root / "Dockerfile").read_text(encoding="utf-8"))
    problems: list[str] = []
    for sources, _dest in spec["copies"]:
        for source in sources:
            if not (root / source).exists():
                problems.append(f"COPY source missing: {source}")
            top = source.rstrip("/").split("/")[0]
            if top in UPSTREAM_TREES:
                problems.append(f"upstream tree copied into image: {source}")
    if spec["entrypoint"][:2] != ["python", "-m"]:
        problems.append(f"unexpected entrypoint: {spec['entrypoint']}")
    else:
        module = spec["entrypoint"][2]
        module_path = root / (module.replace(".", "/") + ".py")
        if not module_path.exists():
            problems.append(f"entrypoint module missing: {module}")
    spec["problems"] = problems
    return spec


def assemble_image_tree(spec: dict, dest: Path, root: Path = ROOT) -> None:
    """Copy exactly what the Dockerfile COPYs into dest (the image /app)."""
    for sources, target in spec["copies"]:
        for source in sources:
            src = root / source
            if src.is_dir():
                # Docker COPY of a directory copies its *contents* into
                # the target directory.
                dst = dest / target
                shutil.copytree(
                    src,
                    dst,
                    dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                )
            else:
                dst = (
                    dest / target / Path(source).name
                    if target.endswith("/")
                    else dest / target
                )
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def smoke_assembled_tree(app_dir: Path, python: str = sys.executable) -> dict:
    """Run the image entrypoint from the assembled tree (HTTP + health)."""
    data_dir = app_dir.parent / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db = str(data_dir / "livingmemory.db")
    env = {
        **os.environ,
        "PYTHONPATH": str(app_dir),
        "PYTHONDONTWRITEBYTECODE": "1",
        "LM_DB_PATH": db,
    }
    # Keep the smoke hermetic: no embedding/summary provider, no wizard.
    for key in list(env):
        if key.startswith(("LM_EMBEDDING", "LM_SUMMARY")):
            del env[key]

    def run_admin(*args: str) -> str:
        proc = subprocess.run(
            [python, "-m", "livingmemory.mcp_server", "--db", db, "admin", *args],
            cwd=app_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"admin {args} failed: {proc.stdout} {proc.stderr}")
        return proc.stdout

    run_admin("create-agent", "--agent-id", "smoke-agent")
    run_admin(
        "grant",
        "--agent-id",
        "smoke-agent",
        "--space",
        "default",
        "--read",
        "--write",
    )
    token_out = run_admin("create-token", "--agent-id", "smoke-agent")
    match = re.search(r"lm_[A-Za-z0-9_\-]+", token_out)
    if not match:
        raise RuntimeError(f"no token in admin output: {token_out!r}")
    token = match.group(0)

    port = _free_port()
    server = subprocess.Popen(
        [
            python,
            "-m",
            "livingmemory.mcp_server",
            "--db",
            db,
            "--transport",
            "http",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=app_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.time() + 30
        last_error: Exception | None = None
        while time.time() < deadline:
            if server.poll() is not None:
                out = server.stdout.read() if server.stdout else ""
                raise RuntimeError(f"server exited early: {out}")
            try:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{port}/health",
                    headers={"Authorization": f"Bearer {token}"},
                )
                with urllib.request.urlopen(request, timeout=2) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if payload.get("ok") is True:
                    return {"health": payload, "port": port}
                last_error = RuntimeError(f"unexpected health payload {payload}")
            except Exception as exc:  # noqa: BLE001 - retry until deadline
                last_error = exc
            time.sleep(0.25)
        raise RuntimeError(f"health check timed out: {last_error}")
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=10)


def docker_build_and_smoke() -> dict:
    tag = "livingmemory-mcp:verify"
    subprocess.run(["docker", "build", "-t", tag, str(ROOT)], check=True, timeout=900)
    proc = subprocess.run(
        ["docker", "run", "--rm", tag, "--help"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0 or "LivingMemory MCP" not in proc.stdout:
        raise RuntimeError(
            f"image entrypoint smoke failed: {proc.stdout} {proc.stderr}"
        )
    return {"image": tag, "entrypoint_help_ok": True}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--require-docker",
        action="store_true",
        help="fail instead of equivalent verification when docker is absent",
    )
    args = parser.parse_args()

    spec = check_dockerfile()
    if spec["problems"]:
        print("Dockerfile problems:")
        for problem in spec["problems"]:
            print(f"  - {problem}")
        return 1
    print(f"Dockerfile OK: copies={spec['copies']} entrypoint={spec['entrypoint']}")

    if shutil.which("docker"):
        result = docker_build_and_smoke()
        print(f"DOCKER BUILD VERIFIED: {result}")
        return 0

    print(
        "docker CLI not available on this host: image NOT built. "
        "Running equivalent verification (assembled COPY tree + entrypoint smoke)."
    )
    if args.require_docker:
        return 2
    with tempfile.TemporaryDirectory(prefix="lm-docker-equiv-") as tmp:
        app_dir = Path(tmp) / "app"
        app_dir.mkdir()
        assemble_image_tree(spec, app_dir)
        result = smoke_assembled_tree(app_dir)
    print(f"EQUIVALENT VERIFICATION PASSED (image not built): {result}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
