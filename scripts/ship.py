"""Entry point of the short `ship` command. Runs from any folder, so the current one stays the project to ship."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sol_control_hud.git_ship import main

if __name__ == "__main__":
    raise SystemExit(main())
