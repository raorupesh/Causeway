"""Assemble numbered PNG frames into the README demo GIF.

Run by scripts/capture_dashboard.mjs:
    uv run python scripts/make_gif.py <frames-dir> <out.gif> [--width 1100]

Frames named NNN-<hold-ms>.png are shown for <hold-ms> milliseconds.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("frames", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--width", type=int, default=1100)
    args = parser.parse_args()

    paths = sorted(args.frames.glob("*.png"))
    if not paths:
        raise SystemExit(f"no frames in {args.frames}")

    frames: list[Image.Image] = []
    durations: list[int] = []
    for path in paths:
        image = Image.open(path).convert("RGB")
        height = round(image.height * args.width / image.width)
        image = image.resize((args.width, height), Image.Resampling.LANCZOS)
        # A shared adaptive palette per frame keeps the dashboard's few
        # flat colors crisp; no dithering avoids shimmering between frames.
        frames.append(image.quantize(colors=128, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE))
        durations.append(int(path.stem.split("-")[1]))

    frames[0].save(
        args.out,
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=0,
        optimize=True,
        disposal=1,
    )
    print(f"{args.out} ({len(frames)} frames, {args.out.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
