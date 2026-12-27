"""Sandbox entrypoint for predicted-predictions-week-01 (Python 3.13, stdlib only).

The grading sandbox runs this file offline with no secrets: it copies
PREDICTED.json (the bind receipt for agent northstar-convergence-4wcz) from
the repository root to /output/PREDICTED.json, readable by every user.

The live trader is bot.py — it runs on the entrant's own machine during the
race window, never in this sandbox.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys


def load_receipt(src: Path) -> dict:
    """Read PREDICTED.json and check it is a bind receipt with a handle.

    A corrupt or handle-less receipt would fail intake, so refuse to copy a
    bad one instead of shipping it silently.
    """
    try:
        doc = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"PREDICTED.json unreadable: {exc}", file=sys.stderr)
        raise SystemExit(1)
    if not isinstance(doc, dict) or not doc.get("handle") or "receipt" not in doc:
        print("PREDICTED.json is not a bind receipt (no handle/receipt)", file=sys.stderr)
        raise SystemExit(1)
    return doc


def main() -> int:
    repo_root = Path(__file__).resolve().parent
    src = repo_root / "PREDICTED.json"
    doc = load_receipt(src)
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        # The sandbox output dir may be read-only for us; fall back to a
        # local ./output directory so the run still produces its artifact.
        out_dir = repo_root / "output"
        out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / "PREDICTED.json"
    shutil.copyfile(src, dst)
    # The grader collects outputs as another user: leave the file world-readable.
    os.chmod(dst, 0o644)
    try:
        os.chmod(out_dir, 0o755)
    except OSError:
        pass
    print(f"Copied bind receipt for @{doc['handle']} -> {dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
