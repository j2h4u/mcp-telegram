"""Exercise the installed HTTP worker without credentials or network access."""

from __future__ import annotations

import argparse
import subprocess
import tempfile
import time
from pathlib import Path
from typing import cast


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    image = cast(str, parser.parse_args().image)
    repo = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="mcp-telegram-image-smoke-") as tmp:
        config = Path(tmp) / "config.toml"
        config.write_text(
            '[state]\ndir = "/tmp/mcp-telegram-state"\n[telegram_rpc]\ntransport_contract_version = 1\n',
            encoding="utf-8",
        )
        config.chmod(0o644)
        container = subprocess.check_output(
            [
                "docker",
                "run",
                "--detach",
                "--network",
                "none",
                "--mount",
                f"type=bind,src={config},dst=/home/mcp-telegram/.config/mcp-telegram/config.toml,readonly",
                "--mount",
                f"type=bind,src={repo / 'devtools'},dst=/fixture/devtools,readonly",
                image,
                "mcp-telegram",
                "http",
            ],
            text=True,
        ).strip()
        try:
            deadline = time.monotonic() + 900
            while subprocess.run(
                ["docker", "exec", container, "/usr/local/bin/healthcheck_http.py"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            ).returncode:
                running = subprocess.check_output(
                    ["docker", "inspect", "--format", "{{.State.Running}}", container], text=True
                ).strip()
                if running != "true" or time.monotonic() >= deadline:
                    subprocess.run(["docker", "logs", "--tail", "50", container], check=False)
                    raise RuntimeError("isolated HTTP worker did not become healthy")
                time.sleep(1)
            subprocess.run(
                [
                    "docker",
                    "exec",
                    "--workdir",
                    "/fixture",
                    container,
                    "/opt/venv/bin/python",
                    "-m",
                    "devtools.mcp_client.cli",
                    "script",
                    "--file",
                    "/fixture/devtools/mcp_client/smoke-no-daemon.json",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
        finally:
            subprocess.run(["docker", "rm", "--force", container], check=True, stdout=subprocess.DEVNULL)
    print("image smoke passed: isolated HTTP health, MCP tools and daemon-unavailable responses")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
