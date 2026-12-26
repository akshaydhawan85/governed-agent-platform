"""The eval gate for releases. See docs/evals.md.

    python evals/gate.py --dry-run          # what CI runs: replays evals/recordings, no secrets
    python evals/gate.py --live --trials 3  # needs ANTHROPIC_API_KEY
    python evals/gate.py --help

Same as ``python -m gap.evalgate``.
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("SECRETS_DIR", str(ROOT / ".local" / "secrets"))

from gap.evalgate.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
