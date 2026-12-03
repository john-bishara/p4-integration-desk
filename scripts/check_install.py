"""Test the README install commands on a clean copy of the repository (criterion F).

Copies only the files git tracks (or would track) into a temp folder, so nothing local (.venv, .env,
data) leaks in, then runs the commands between the `install:start` / `install:end` markers in the README
and checks that the server answers. Run: python scripts/check_install.py
"""
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = "8765"


def readme_commands() -> list[str]:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    block = re.search(r"<!-- install:start -->(.*?)<!-- install:end -->", text, re.S).group(1)
    lines = [ln.strip() for ln in re.findall(r"```\w*\n(.*?)```", block, re.S)[0].splitlines()]
    return [ln for ln in lines if ln and not ln.startswith("#")]


def clean_copy(dest: Path) -> None:
    files = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT, check=True,
                           capture_output=True, text=True).stdout.splitlines()
    for name in files:
        src = ROOT / name
        if src.is_file():
            (dest / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest / name)


def wait_for(url: str, seconds: int = 120) -> str:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                return r.read().decode()
        except OSError:
            time.sleep(1)
    raise SystemExit(f"FAIL: {url} did not answer within {seconds}s")


def stop(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        os.killpg(proc.pid, signal.SIGTERM)
    proc.wait(timeout=30)


def main() -> int:
    commands = readme_commands()
    print("README commands:", commands)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "p4-integration-desk"
        work.mkdir()
        clean_copy(work)
        env = {**os.environ, "PORT": PORT, "DESK_DB": str(Path(tmp) / "desk.db")}
        env.pop("DESK_NO_VENV", None)
        for cmd in commands:
            if cmd.startswith(("git clone", "cd ")):
                continue  # replaced by the clean copy above
            cmd = cmd.replace("python ", f'"{sys.executable}" ', 1) if cmd.startswith("python ") else cmd
            if cmd.rstrip().endswith("start.py") or " start.py --seed" in cmd:
                proc = subprocess.Popen(cmd, shell=True, cwd=work, env=env, start_new_session=os.name != "nt")
                try:
                    assert '"ok":true' in wait_for(f"http://127.0.0.1:{PORT}/health").replace(" ", "")
                    assert "Deliveries" in wait_for(f"http://127.0.0.1:{PORT}/deliveries")
                    print("OK server answered:", cmd)
                finally:
                    stop(proc)
            else:
                print("RUN", cmd)
                subprocess.run(cmd, shell=True, cwd=work, env=env, check=True)
    print("install check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
