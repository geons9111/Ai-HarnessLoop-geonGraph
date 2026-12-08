#!/usr/bin/env python3
"""gcu3.py — GCU3 Project Adapter Alias Wrapper for scripts/harness.py.

Preserves backward compatibility for GCU3 callers and tests while delegating all
core CLI & pre-launch enforcement logic to the generic scripts/harness.py core
without mutating process-wide environment variables on module import.
"""
from __future__ import annotations

import os
import pathlib
import sys
from typing import List, Optional

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from harness import (  # noqa: E402, F401
    HARNESS_PREFIX,
    load_catalog,
    main as _harness_main,
    pre_launch_check,
    resolve_harness_path,
    run_tool,
)


def main(argv: Optional[List[str]] = None) -> int:
    arg_list = sys.argv[1:] if argv is None else list(argv)
    if (
        "--adapter" not in arg_list
        and not os.environ.get("HARNESS_ADAPTER")
        and (SCRIPT_DIR.parent / "adapters" / "gcu3" / "adapter.yml").is_file()
    ):
        arg_list = ["--adapter", "gcu3", *arg_list]
    return _harness_main(arg_list)


if __name__ == "__main__":
    sys.exit(main())
