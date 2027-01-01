#!/usr/bin/env python3
"""dtv9 entry point:  python3 dtv9.py [project] [--ask @brief.md ...]   or   dtv9 metrics
Symlink-safe: works when linked as ~/.local/bin/dtv9."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from dtv9.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
