from pathlib import Path
import subprocess, sys
ROOT = Path(__file__).resolve().parent
if sys.platform == "win32":
    py = ROOT / ".venv" / "Scripts" / "python.exe"
else:
    py = ROOT / ".venv" / "bin" / "python"
if not py.exists():
    raise SystemExit("Environment not found. Run the setup launcher first.")
subprocess.call([str(py), "main.py"], cwd=ROOT)
