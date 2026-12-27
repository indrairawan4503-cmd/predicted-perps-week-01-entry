"""Sandbox entrypoint: copy PREDICTED.json to /output (stdlib only, no network).

The live bot is runner.py, run by the operator outside the sandbox. This file
only has to be deterministic: two runs produce byte-identical output.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys


def _source() -> Path | None:
    candidates = []
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR", "").strip()
    if bot_dir:
        candidates.append(Path(bot_dir) / "PREDICTED.json")
    candidates.append(Path("/bot/PREDICTED.json"))
    candidates.append(Path(__file__).resolve().parent / "PREDICTED.json")
    candidates.append(Path.cwd() / "PREDICTED.json")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def main() -> int:
    src = _source()
    if src is None:
        print("PREDICTED.json not found next to main.py or in /bot", file=sys.stderr)
        return 1
    out_env = os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip()
    destinations = [Path(out_env)] if out_env else [Path("/output")]
    # Fallback for local/read-only simulations where /output is not writable.
    destinations.append(Path(__file__).resolve().parent / "output")
    last_error: OSError | None = None
    for dest_dir in destinations:
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest_dir / "PREDICTED.json")
            return 0
        except OSError as exc:  # try the next destination
            last_error = exc
    print(f"could not copy PREDICTED.json: {last_error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
