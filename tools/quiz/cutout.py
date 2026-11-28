# /// script
# requires-python = ">=3.11"
# dependencies = ["rembg[cpu]", "pillow"]
# ///
"""Cut a character out of a screenshot for silhouette rounds (background removed, trimmed to the figure).

The first run downloads the rembg model (about 170 MB) into ~/.u2net.

    uv run --script ../tools/cutout.py images/1593500/01.jpg cutouts/godofwar.png --box 700 0 1500 1080

--box limits the cut to a region (x0 y0 x1 y1, source pixels) so other figures are left out.
"""

import argparse
from pathlib import Path

from PIL import Image
from rembg import new_session, remove


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src", type=Path)
    ap.add_argument("dest", type=Path)
    ap.add_argument("--box", type=int, nargs=4)
    ap.add_argument("--model", default="isnet-general-use")
    args = ap.parse_args()

    img = Image.open(args.src).convert("RGB")
    if args.box:
        img = img.crop(tuple(args.box))
    out = remove(img, session=new_session(args.model))
    # Drop faint alpha so the silhouette edge stays crisp, then trim to the figure.
    alpha = out.getchannel("A").point(lambda a: 255 if a > 128 else 0)
    out.putalpha(alpha)
    out = out.crop(alpha.getbbox())
    args.dest.parent.mkdir(parents=True, exist_ok=True)
    out.save(args.dest)
    print(f"wrote {args.dest} {out.size}")


if __name__ == "__main__":
    main()
