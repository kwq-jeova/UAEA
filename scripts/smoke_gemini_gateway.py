"""Explicit operator entry for the single, budget-locked paid smoke batch."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(ROOT / "runtime/phase1-runtime")]

from research.gemini_gateway.session import main

if __name__ == "__main__":
    sys.exit(main())
