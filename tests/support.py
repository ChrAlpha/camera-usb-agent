"""Make the skill's scripts importable the way `python3 scripts/camusb.py` sees them, and keep
every test, and every process a test starts, away from the user's real lock and journal."""

import atexit
import os
from pathlib import Path
import shutil
import sys
import tempfile

scripts = Path(__file__).resolve().parents[1] / "skills" / "camera-usb" / "scripts"
sys.path.insert(0, str(scripts))
sys.dont_write_bytecode = True
os.environ["CAMUSB_RUNTIME_DIR"] = tempfile.mkdtemp(prefix="camusb-runtime-")
atexit.register(shutil.rmtree, os.environ["CAMUSB_RUNTIME_DIR"], ignore_errors=True)
