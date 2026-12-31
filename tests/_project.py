"""Load the source checkout for both test discovery and direct test runs."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "lucid-workflow"
SCRIPTS = SKILL / "scripts"
if sys.path[0:1] != [str(SCRIPTS)]:
    sys.path.insert(0, str(SCRIPTS))
