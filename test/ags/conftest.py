"""Run offline AGS tests against the packaged runner, even in an unrelated checkout."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills" / "ags-codex-jsonl" / "scripts"))
