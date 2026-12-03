"""One command to run the desk on Windows, macOS or Linux (standard library only).

    python start.py                 start the web app on http://127.0.0.1:8000 (creates .venv on first run)
    python start.py --seed          ... after filling the log with demo deliveries and incidents
    python start.py pytest [args]   run the tests inside .venv
    python start.py evals [args]    run evals/run.py inside .venv
    python start.py mcp             run the MCP server (stdio)

Set DESK_NO_VENV=1 to use the current Python instead of .venv (the Docker image does this).
"""
import hashlib
import os
import subprocess
import sys
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
REQS = [ROOT / "requirements.txt", ROOT / "requirements-dev.txt"]


def venv_python() -> Path:
    return VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def ensure_env() -> str:
    """Create .venv and install requirements when missing or changed. Returns the python to use."""
    if os.environ.get("DESK_NO_VENV") == "1":
        return sys.executable
    if sys.version_info < (3, 11):
        sys.exit("Python 3.11 or newer is needed.")
    if not venv_python().exists():
        print("Creating .venv ...")
        venv.EnvBuilder(with_pip=True).create(VENV)
    digest = hashlib.sha256(b"".join(p.read_bytes() for p in REQS)).hexdigest()
    stamp = VENV / ".requirements.sha256"
    if not stamp.exists() or stamp.read_text().strip() != digest:
        print("Installing requirements ...")
        subprocess.run([str(venv_python()), "-m", "pip", "install", "-q", "-r", str(REQS[1])], check=True)
        stamp.write_text(digest)
    return str(venv_python())


def default_demo_faults(host: str) -> None:
    """Handler faults (slow/crash) are on by default only for a local run. A DEMO_FAULTS value in the real
    environment or in .env always wins, so this runs before the app loads .env and must check it too."""
    if host not in {"127.0.0.1", "localhost"} or os.environ.get("DEMO_FAULTS", "").strip():
        return
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "DEMO_FAULTS" and value.strip().strip('"').strip("'"):
                return  # an empty DEMO_FAULTS= (as in .env.example) counts as not set
    os.environ["DEMO_FAULTS"] = "1"


def main(argv: list[str]) -> int:
    python = ensure_env()
    command = argv[0] if argv and not argv[0].startswith("-") else "serve"
    rest = argv[1:] if argv and command == argv[0] else argv
    if command == "pytest":
        return subprocess.call([python, "-m", "pytest", *rest], cwd=ROOT)
    if command == "evals":
        return subprocess.call([python, str(ROOT / "evals" / "run.py"), *rest], cwd=ROOT)
    if command == "mcp":
        default_demo_faults("127.0.0.1")  # the MCP server is always local
        return subprocess.call([python, "-m", "desk.mcp_server"], cwd=ROOT)
    if command != "serve":
        print(__doc__)
        return 2
    host = os.environ.get("DESK_HOST", "127.0.0.1")
    port = os.environ.get("PORT", "8000")
    default_demo_faults(host)
    if "--seed" in rest:
        subprocess.run([python, "-m", "desk.seed"], cwd=ROOT, check=True)
    print(f"Integration desk on http://{host}:{port}  (Ctrl+C to stop)")
    return subprocess.call([python, "-m", "uvicorn", "desk.app:create_app", "--factory", "--host", host,
                            "--port", port], cwd=ROOT)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(0)
