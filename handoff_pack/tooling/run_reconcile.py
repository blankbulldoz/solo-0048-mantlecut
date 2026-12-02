#!/usr/bin/env python3
"""交接包内独立复算入口：仅用标准库与 tooling/handoff 副本。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from handoff.reconcile import main

if __name__ == "__main__":
    raise SystemExit(main())
