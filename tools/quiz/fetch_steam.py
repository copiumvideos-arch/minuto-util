# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow"]
# ///
"""Download the official store screenshots of Steam games, to pick quiz crops from.

For each app id, saves every full-size screenshot as <out>/<appid>/NN.jpg and a contact sheet
<out>/<appid>/sheet.jpg (numbered thumbnails) so the screenshots can be compared at a glance.
Files already on disk are not downloaded again.

    uv run --script ../tools/fetch_steam.py --out images 292030 1174180
"""

import argparse
import json
import time
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT = Path(__file__).resolve().parent.parent / "assets" / "fonts" / "Montserrat-ExtraBold.ttf"
HEADERS = {"User-Agent": "quiz-tools/1.0"}


def get(url: str) -> bytes:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def fetch_app(appid: str, out: Path) -> None:
    folder = out / appid
    folder.mkdir(parents=True, exist_ok=True)
    meta_path = folder / "app.json"
    if meta_path.exists():
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    else:
        raw = json.loads(get(f"https://store.steampowered.com/api/appdetails?appids={appid}&l=brazilian"))
        if not raw.get(appid, {}).get("success"):
            print(f"{appid}: not found on the store")
            return
        data = raw[appid]["data"]
        meta_path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        time.sleep(1.5)  # the store API rate limits bursts
    shots = data.get("screenshots", [])
    paths = []
    for i, shot in enumerate(shots, 1):
        path = folder / f"{i:02d}.jpg"
        if not path.exists():
            path.write_bytes(get(shot["path_full"].split("?")[0]))
        paths.append(path)
    print(f"{appid} {data.get('name')}: {len(paths)} screenshots")
    if paths:
        make_sheet(paths, folder / "sheet.jpg")


def make_sheet(paths: list[Path], dest: Path, cols: int = 4, width: int = 480) -> None:
    height = width * 9 // 16
    rows = (len(paths) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * width, rows * height), "black")
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.truetype(str(FONT), 36)
    for i, path in enumerate(paths):
        with Image.open(path) as img:
            thumb = img.convert("RGB").resize((width, height))
        x, y = (i % cols) * width, (i // cols) * height
        sheet.paste(thumb, (x, y))
        draw.text((x + 10, y + 6), path.stem, font=font, fill="yellow", stroke_width=3, stroke_fill="black")
    sheet.save(dest, quality=80)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("appids", nargs="+")
    args = ap.parse_args()
    for appid in args.appids:
        fetch_app(appid, args.out)


if __name__ == "__main__":
    main()
