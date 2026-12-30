#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-predictions-week-01.

Copies PREDICTED.json from beside this file to $MAKEFUN_OUTPUT_DIR/PREDICTED.json
(defaulting to /output/PREDICTED.json), byte-identical with mode 0644.
Performs no network calls and no other side effects.

Why atomic replace matters for the sandbox receipt:
Writing directly to the final destination path exposes a window where a crash,
timeout, or container kill can leave a truncated or partially flushed JSON
file that fails receipt verification. Writing to a temporary file inside the
same output directory, flushing and fsyncing its contents, setting mode 0644
on the temp file, and then swapping it into place with os.replace guarantees a
same-filesystem atomic rename: consumers either see the previous complete file
or the new byte-identical receipt with final permissions, never an incomplete
or temporarily unreadable (e.g. 0600) artifact. Any error prior to os.replace
cleans up the temp file.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile


def copy_predicted_receipt() -> Path:
    """Atomically copy PREDICTED.json beside main.py into the output directory."""
    src = Path(__file__).resolve().parent / "PREDICTED.json"
    if not src.is_file():
        raise FileNotFoundError(f"Missing receipt file beside main.py: {src}")

    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")
    output_dir.mkdir(parents=True, exist_ok=True)
    dst = output_dir / "PREDICTED.json"

    data = src.read_bytes()
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=output_dir,
            prefix=".PREDICTED.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, dst)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return dst


def main() -> int:
    """Run the sandbox copy entrypoint."""
    try:
        copy_predicted_receipt()
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
