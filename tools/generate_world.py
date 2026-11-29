"""Build Voltaro's database from the seed:  python tools/generate_world.py  (see worldgen/generate.py)."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "world" / "enterprise_repo")]

from worldgen.generate import main  # noqa: E402  (the paths above must be set first)

if __name__ == "__main__":
    main()
