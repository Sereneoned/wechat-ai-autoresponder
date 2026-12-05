#!/usr/bin/env python3
"""Privacy-safe macOS Accessibility (AX) structure diagnostic for WeChat 4.x.

Prints ONLY window dimensions, AXRole counts, region breakdown, and text-length buckets.
NEVER prints contact names, remarks, chat previews, or message content.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.listeners.macos_ax_listener import diagnose_macos_ax_structure  # noqa: E402


def main() -> int:
    report = diagnose_macos_ax_structure()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
