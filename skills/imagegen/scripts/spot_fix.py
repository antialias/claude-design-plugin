#!/usr/bin/env python3
"""`imagegen fix`: redraw only a marked part of a picture and keep every other pixel.

    imagegen fix --image in.png --box LEFT,TOP,RIGHT,BOTTOM [--box ...] --prompt "..." --out out.png
    imagegen fix --image in.png --mask mask.png --prompt-file fix.txt --out out.png

The wrapper runs this as `spot_fix.py <wrapper> <arguments>`. It marks the region (boxes in the
picture's own pixels, right and bottom exclusive, or a mask PNG whose transparent pixels mark it),
asks for one edit with that mask through the same wrapper (`imagegen edit`, so the backend and the
login are the wrapper's; on a switch proxy the class is IMAGEGEN_FIX_CLASS, `spot-fix` unless one
was named), then pastes the answer back inside the marked region alone, with an edge of
--feather pixels. No model promises to leave the rest alone, so this step is what does: every pixel
further than twice the feather from the marked region is the original's, checked before the result
is written. It also writes a close-up of the region, before beside after, for checking the fix by
eye.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter

# How far (in pixels, each way) an edit that came back moved is looked for when lining it up
# with the original.
ALIGN_SEARCH = 8


def die(message: str) -> None:
    print(f"imagegen: fix: {message}", file=sys.stderr)
    raise SystemExit(1)


def parse_box(text: str, size: tuple[int, int]) -> tuple[int, int, int, int]:
    try:
        left, top, right, bottom = (int(v) for v in text.split(","))
    except ValueError:
        die(f"--box {text!r} is not LEFT,TOP,RIGHT,BOTTOM in whole pixels")
    w, h = size
    left, top, right, bottom = max(left, 0), max(top, 0), min(right, w), min(bottom, h)
    if right <= left or bottom <= top:
        die(f"--box {text} marks nothing inside the {w}x{h} picture (right and bottom are exclusive)")
    return left, top, right, bottom


def region_from(args: argparse.Namespace, size: tuple[int, int]) -> Image.Image:
    """The marked region as an L image: 255 where the picture is redrawn, 0 elsewhere."""
    if bool(args.box) == bool(args.mask):
        die("mark the region with --box (one or more) or with --mask, not both and not neither")
    if args.box:
        region = Image.new("L", size, 0)
        draw = ImageDraw.Draw(region)
        for text in args.box:
            left, top, right, bottom = parse_box(text, size)
            draw.rectangle((left, top, right - 1, bottom - 1), fill=255)
        return region
    mask = Image.open(args.mask)
    if mask.size != size:
        die(f"--mask is {mask.size[0]}x{mask.size[1]}; the picture is {size[0]}x{size[1]}")
    if "A" not in mask.getbands():
        die("--mask needs an alpha channel: transparent pixels mark the region to redraw")
    region = mask.getchannel("A").point(lambda a: 255 if a < 128 else 0)
    if region.getbbox() is None:
        die("--mask has no transparent pixels, so it marks nothing")
    return region


def images_api_mask(region: Image.Image) -> Image.Image:
    """The Images API's mask: transparent where the picture is redrawn, opaque elsewhere."""
    alpha = ImageChops.invert(region)
    mask = Image.new("RGBA", region.size, (0, 0, 0, 255))
    mask.putalpha(alpha)
    return mask


def grow(region: Image.Image, pixels: int) -> Image.Image:
    return region.filter(ImageFilter.MaxFilter(2 * pixels + 1)) if pixels > 0 else region


def align(original: Image.Image, edit: Image.Image, region: Image.Image, feather: int) -> tuple[Image.Image, int, int]:
    """The edit moved by the whole-pixel shift that best matches the original near the region,
    outside it: models that redraw the whole picture can move it by a few pixels."""
    left, top, right, bottom = region.getbbox()
    pad = 64 + ALIGN_SEARCH
    w, h = original.size
    window = (max(left - pad, 0), max(top - pad, 0), min(right + pad, w), min(bottom + pad, h))
    a = np.asarray(original.convert("L").crop(window), dtype=np.float32)
    b = np.asarray(edit.convert("L").crop(window), dtype=np.float32)
    keep = np.asarray(grow(region, 2 * feather + 4).crop(window)) == 0
    keep[:ALIGN_SEARCH, :] = keep[-ALIGN_SEARCH:, :] = False
    keep[:, :ALIGN_SEARCH] = keep[:, -ALIGN_SEARCH:] = False
    if keep.sum() < 100:
        return edit, 0, 0
    best = (float(np.mean(np.abs(b - a)[keep])), 0, 0)
    for dy in range(-ALIGN_SEARCH, ALIGN_SEARCH + 1):
        for dx in range(-ALIGN_SEARCH, ALIGN_SEARCH + 1):
            shifted = np.roll(np.roll(b, dy, axis=0), dx, axis=1)
            err = float(np.mean(np.abs(shifted - a)[keep]))
            if err < best[0] - 0.01:
                best = (err, dx, dy)
    _, dx, dy = best
    return (ImageChops.offset(edit, dx, dy) if (dx or dy) else edit), dx, dy


def paste_back(original: Image.Image, edit: Image.Image, region: Image.Image, feather: int) -> Image.Image:
    soft = grow(region, feather)
    if feather > 0:
        soft = soft.filter(ImageFilter.GaussianBlur(feather / 2))
    # All of the marked region, and nothing past twice the feather, however far the blur reached.
    soft = ImageChops.multiply(ImageChops.lighter(soft, region), grow(region, 2 * feather))
    mode = original.mode if original.mode in ("RGB", "RGBA") else "RGB"
    return Image.composite(edit.convert(mode), original.convert(mode), soft)


def closeup(original: Image.Image, fixed: Image.Image, region: Image.Image, path: Path) -> None:
    left, top, right, bottom = region.getbbox()
    margin = max(32, (right - left) // 4, (bottom - top) // 4)
    w, h = original.size
    box = (max(left - margin, 0), max(top - margin, 0), min(right + margin, w), min(bottom + margin, h))
    before, after = original.convert("RGB").crop(box), fixed.convert("RGB").crop(box)
    cw, ch = before.size
    scale = max(1, min(4, 800 // max(cw, ch)))
    before, after = (im.resize((cw * scale, ch * scale), Image.LANCZOS) for im in (before, after))
    sheet = Image.new("RGB", (2 * cw * scale + 12, ch * scale), "white")
    sheet.paste(before, (0, 0))
    sheet.paste(after, (cw * scale + 12, 0))
    sheet.save(path)


def main() -> int:
    wrapper, argv = sys.argv[1], sys.argv[2:]
    p = argparse.ArgumentParser(prog="imagegen fix", description=__doc__.split("\n\n")[1])
    p.add_argument("--image", required=True, help="the picture to correct")
    p.add_argument("--box", action="append", help="LEFT,TOP,RIGHT,BOTTOM in the picture's pixels; repeatable")
    p.add_argument("--mask", help="a PNG the picture's size whose transparent pixels mark the region")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--prompt", help="what the marked region should become")
    g.add_argument("--prompt-file")
    p.add_argument("--out", required=True, help="where the corrected picture goes (.png)")
    p.add_argument("--feather", type=int, default=4, help="soft edge, in pixels (default 4)")
    p.add_argument("--quality", choices=("low", "medium", "high", "auto"))
    p.add_argument("--force", action="store_true", help="overwrite --out")
    p.add_argument("--dry-run", action="store_true", help="show the edit request, call nothing")
    args = p.parse_args(argv)

    out = Path(args.out)
    if out.suffix.lower() != ".png":
        die("--out must be a .png: a lossy format would change every pixel, not only the marked ones")
    if out.exists() and not args.force and not args.dry_run:
        die(f"{out} exists; pass --force to overwrite it")
    if args.feather < 0:
        die("--feather is a number of pixels, 0 or more")
    original = Image.open(args.image)
    original.load()
    region = region_from(args, original.size)

    work = Path(tempfile.mkdtemp(prefix="imagegen-fix-"))
    try:
        mask_path, edit_path = work / "mask.png", work / "edit.png"
        images_api_mask(region).save(mask_path)
        cmd = [wrapper, "edit", "--image", args.image, "--mask", str(mask_path), "--size", "auto"]
        cmd += ["--out", str(edit_path), "--no-augment"]
        cmd += ["--prompt", args.prompt] if args.prompt is not None else ["--prompt-file", args.prompt_file]
        if args.quality:
            cmd += ["--quality", args.quality]
        if os.environ.get("IMAGEGEN_FIX_CLASS"):
            cmd += ["--class", os.environ["IMAGEGEN_FIX_CLASS"]]
        if args.dry_run:
            cmd.append("--dry-run")
        left, top, right, bottom = region.getbbox()
        print(
            f"imagegen: fix: marked region {left},{top},{right},{bottom} of {original.size[0]}x{original.size[1]}",
            file=sys.stderr,
        )
        rc = subprocess.run(cmd).returncode
        if rc != 0 or args.dry_run:
            return rc
        edit = Image.open(edit_path)
        edit.load()
        if edit.size != original.size:
            print(
                f"imagegen: fix: the edit came back {edit.size[0]}x{edit.size[1]}; scaled to the picture's size", file=sys.stderr
            )
            edit = edit.resize(original.size, Image.LANCZOS)
        edit, dx, dy = align(original, edit, region, args.feather)
        if dx or dy:
            print(f"imagegen: fix: the edit had moved; lined up by {dx},{dy} px", file=sys.stderr)
        fixed = paste_back(original, edit, region, args.feather)

        diff = np.asarray(ImageChops.difference(original.convert(fixed.mode), fixed).convert("L")) > 0
        band = np.asarray(grow(region, 2 * args.feather)) > 0
        if diff[~band].any():
            die(f"{int(diff[~band].sum())} pixels outside the marked region changed; nothing was written")
        out.parent.mkdir(parents=True, exist_ok=True)
        fixed.save(out)
        view = out.with_name(out.stem + "-closeup.png")
        closeup(original, fixed, region, view)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(
        f"imagegen: fix: wrote {out}: {int(diff.sum())} pixels changed, all within {2 * args.feather} px "
        f"of the marked region; every other pixel is the original's",
        file=sys.stderr,
    )
    print(f"imagegen: fix: close-up, before | after: {view}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
