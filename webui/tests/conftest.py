import sys
from pathlib import Path

# The web UI is a script directory, not a package: make ``import app`` work.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
