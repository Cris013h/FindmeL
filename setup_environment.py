from pathlib import Path
import subprocess, sys, venv, shutil

ROOT = Path(__file__).resolve().parent
if sys.version_info[:2] != (3, 11):
    raise SystemExit(f"Python 3.11 is required. Current version: {sys.version.split()[0]}")
venv_dir = ROOT / ".venv"
print(f"Creating virtual environment at {venv_dir}")
venv.EnvBuilder(with_pip=True).create(venv_dir)
if sys.platform == "win32":
    py = venv_dir / "Scripts" / "python.exe"
else:
    py = venv_dir / "bin" / "python"
subprocess.check_call([str(py), "-m", "pip", "install", "--upgrade", "pip"])
subprocess.check_call([str(py), "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")])
env = ROOT / ".env"
if not env.exists():
    shutil.copyfile(ROOT / ".env.example", env)
print("\nSetup completed successfully.")
print("Use the run launcher for this computer to start Attend Vision.")
