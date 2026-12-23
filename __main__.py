"""Entry point for a local AI session: python3 /path/to/gaac-agentX-plus [command]."""

import os
import sys
from pathlib import Path


def launch():
    root = Path(__file__).resolve().parent
    # The harness also runs Python grader subprocesses from the project directory.
    os.chdir(root)
    sys.path.insert(0, str(root))
    from taskforge.__main__ import main

    if len(sys.argv) == 1:
        sys.argv.append("start")
    main()


if __name__ == "__main__":
    launch()
