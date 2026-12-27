#!/usr/bin/env python3
"""Entrypoint: copy PREDICTED.json next to this file to /output/PREDICTED.json."""
import os
import shutil
import sys


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(here, "PREDICTED.json")
    if not os.path.exists(src):
        print(f"PREDICTED.json not found at {src}", file=sys.stderr)
        return 1
    out_dir = "/output" if os.path.isdir("/output") or os.access("/", os.W_OK) \
        else os.path.join(here, "output")
    try:
        os.makedirs(out_dir, exist_ok=True)
        dst = os.path.join(out_dir, "PREDICTED.json")
        shutil.copyfile(src, dst)
    except OSError:
        out_dir = os.path.join(here, "output")
        os.makedirs(out_dir, exist_ok=True)
        dst = os.path.join(out_dir, "PREDICTED.json")
        shutil.copyfile(src, dst)
    print(f"wrote {dst}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
