import os
import subprocess
import tempfile
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from venv import EnvBuilder

BUILD_BACKEND_PACKAGE = "setuptools"


def _run(command: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    subprocess.run(command, cwd=cwd, env=env, check=True)


def _assert_locked_build_backend_available() -> None:
    try:
        version(BUILD_BACKEND_PACKAGE)
    except PackageNotFoundError as exc:
        raise RuntimeError(f"{BUILD_BACKEND_PACKAGE} must be installed in the locked smoke environment") from exc


def _build_wheel_command(repo_root: Path, dist_dir: Path) -> list[str]:
    return [
        "uv",
        "build",
        "--wheel",
        "--out-dir",
        str(dist_dir),
        "--no-build-logs",
        "--no-build-isolation",
        str(repo_root),
    ]


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    _assert_locked_build_backend_available()

    with tempfile.TemporaryDirectory(prefix="mcp-telegram-packaging-") as tmp:
        workdir = Path(tmp)
        dist_dir = workdir / "dist"
        venv_dir = workdir / "venv"
        constraints_file = workdir / "runtime-constraints.txt"

        _run(_build_wheel_command(repo_root, dist_dir))

        wheel_files = sorted(dist_dir.glob("*.whl"))
        if len(wheel_files) != 1:
            raise RuntimeError(f"expected exactly one wheel, found {len(wheel_files)} in {dist_dir}")

        EnvBuilder(with_pip=False, clear=True).create(venv_dir)
        venv_python = venv_dir / "bin" / "python"
        executable = venv_dir / "bin" / "mcp-telegram"
        if not venv_python.is_file():
            raise RuntimeError(f"venv python not found: {venv_python}")

        _run(
            [
                "uv",
                "export",
                "--locked",
                "--no-dev",
                "--no-emit-project",
                "--no-emit-workspace",
                "--no-emit-local",
                "--no-header",
                "--no-annotate",
                "--no-hashes",
                "--no-editable",
                "--output-file",
                str(constraints_file),
            ],
            cwd=repo_root,
        )
        install_env = {**os.environ, "UV_LINK_MODE": "copy"}
        _run(
            [
                "uv",
                "pip",
                "install",
                "--python",
                str(venv_python),
                "--constraint",
                str(constraints_file),
                str(wheel_files[0]),
            ],
            cwd=workdir,
            env=install_env,
        )
        smoke_env = {**os.environ, "PYTHONSAFEPATH": "1", "HOME": str(workdir), "XDG_CONFIG_HOME": str(workdir)}
        for variable in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
            smoke_env.pop(variable, None)
        _run([str(executable), "--help"], cwd=workdir, env=smoke_env)
        _run([str(executable), "feedback", "--help"], cwd=workdir, env=smoke_env)

    print("packaging smoke passed: wheel built, installed, CLI help paths ran")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
