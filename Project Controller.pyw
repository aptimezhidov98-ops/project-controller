"""Open the beginner screen without a console on Windows."""

import sys

sys.dont_write_bytecode = True  # A double-click does not pass Python's -B flag.

from project_controller.beginner_screen import main

if __name__ == "__main__":
    raise SystemExit(main())
