"""Stop hook: runs the commands in .claude/checks.json before Claude may stop.

Exit 0 = all checks passed (or nothing to check) -> Claude stops normally.
Exit 2 = a check failed -> the failure output goes back to Claude, which keeps working.
After max_retries failed attempts in a row it lets Claude stop, so it can never loop forever.
"""
import json
import os
import subprocess
import sys

root = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
cfg_path = os.path.join(root, ".claude", "checks.json")
counter_path = os.path.join(root, ".claude", ".check_attempts")

try:
    sys.stdin.read()  # hook input (unused; the counter below prevents endless loops)
except Exception:
    pass

try:
    with open(cfg_path, encoding="utf-8") as f:
        cfg = json.load(f)
except (OSError, ValueError) as e:
    print(f"checks.json unreadable ({e}); skipping checks.", file=sys.stderr)
    sys.exit(0)

max_retries = int(cfg.get("max_retries", 3))
failures = []
ran = 0
for chk in cfg.get("checks", []):
    need = chk.get("if_exists")
    if need and not os.path.exists(os.path.join(root, need)):
        continue
    ran += 1
    try:
        p = subprocess.run(chk["run"], shell=True, cwd=root, capture_output=True,
                           text=True, timeout=int(chk.get("timeout", 600)))
        if p.returncode != 0:
            out = (p.stdout + "\n" + p.stderr).strip()[-3000:]
            failures.append(f"### {chk['name']} FAILED (`{chk['run']}`)\n{out}")
    except subprocess.TimeoutExpired:
        failures.append(f"### {chk['name']} TIMED OUT (`{chk['run']}`)")

if not failures:
    if os.path.exists(counter_path):
        os.remove(counter_path)
    sys.exit(0)

try:
    attempts = int(open(counter_path).read().strip()) + 1
except (OSError, ValueError):
    attempts = 1

if attempts > max_retries:
    os.remove(counter_path)
    print(f"Checks still failing after {max_retries} attempts; stopping so John can look.", file=sys.stderr)
    sys.exit(0)

with open(counter_path, "w") as f:
    f.write(str(attempts))

print(f"Not done yet: {len(failures)} of {ran} checks failed (attempt {attempts}/{max_retries}). "
      "Fix the code (do not weaken tests), then finish.\n\n" + "\n\n".join(failures), file=sys.stderr)
sys.exit(2)
