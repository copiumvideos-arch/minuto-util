# /// script
# requires-python = ">=3.11"
# dependencies = ["yt-dlp[default]", "deno", "pillow", "numpy", "rapidocr-onnxruntime"]
# ///
"""Harvest quiz frames from official game trailers on YouTube.

For each catalog game: search YouTube for its trailers, keep only uploads from official channels
(platform holders, publishers, studios, IGN/GameSpot rehosts), download the video (up to 1440p,
video only, deleted afterwards), sample one frame per second away from the opening and the end
cards, drop dark, blurry, duplicate and text-heavy frames (OCR), and propose up to three crops per
frame that contain no text. Results go to frames/<id>.json plus a review sheet frames/<id>.jpg;
images land in images/<appid>/tr-*.jpg. build_quiz.py draws crops and reveal images from there.

    uv run --script ../tools/harvest.py --catalog catalog.json ghost-of-tsushima sekiro
    uv run --script ../tools/harvest.py --catalog catalog.json --all --trailers 2

Videos already harvested for a game (listed under "sources") are skipped, so re-running adds new
trailers only. Pass --url to harvest a specific video for one game.
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

OFFICIAL = [
    "playstation", "xbox", "nintendo", "ign", "gamespot", "rockstar games", "bethesda", "ubisoft",
    "cd projekt red", "cyberpunk 2077", "valve", "capcom", "bandai namco", "electronic arts", "ea sports",
    "warner bros. games", "wb games", "square enix", "sega", "fromsoftware", "larian studios",
    "krafton", "pubg", "supergiant games", "team cherry", "concernedape", "innersloth", "mediatonic",
    "fall guys", "pocketpair", "re-logic", "studio mdhr", "devolver digital", "game science",
    "the game awards", "gamespot trailers", "insomniac games", "sucker punch", "naughty dog",
    "santa monica studio", "avalanche software", "the sims", "resident evil", "counter-strike",
    "steam", "maddy makes games", "toby fox", "geoff keighley",
]
BAD_TITLE = ["rtx", "on guard", "animated", "show", "series", "movie", "film", "anime", "reaction", "review", "analysis", "comparison", "vs", "mod", "fan made", "fanmade", "concept",
             "explained", "breakdown", "graphics", "remake comparison", "speedrun", "walkthrough"]
WIN_ASPECT = 760 / 1000  # crop height / width, matches make_quiz's window
OUT_W = 2560


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)


def ytdlp(*args: str) -> list[str]:
    cmd = [sys.executable, "-m", "yt_dlp", *args]
    return run(cmd).stdout.splitlines()


def find_trailers(name: str, want: int, skip: set[str]) -> list[dict]:
    found, seen = [], set(skip)
    for query in (f"{name} official gameplay trailer", f"{name} official trailer", f"{name} launch trailer"):
        lines = ytdlp("--flat-playlist", "--print", "%(id)s\t%(channel)s\t%(duration)s\t%(title)s", f"ytsearch10:{query}")
        for line in lines:
            parts = line.split("\t")
            if len(parts) < 4 or parts[0] in seen:
                continue
            vid, channel, duration, title = parts[0], parts[1].lower(), parts[2], parts[3]
            try:
                dur = float(duration)
            except ValueError:
                continue
            if not (45 <= dur <= 600):
                continue
            if not any(o in channel for o in OFFICIAL):
                continue
            if any(b in f" {title.lower()} " for b in (f" {w} " for w in BAD_TITLE)):
                continue
            if not title_is_game(name, title):
                continue
            seen.add(vid)
            found.append({"id": vid, "channel": parts[1], "title": title, "duration": dur})
            if len(found) >= want * 2:
                break
    # Rehosts (IGN, GameSpot) stamp a watermark on the picture: use them only when the publisher has too few.
    rehost = ("ign", "gamespot")
    found.sort(key=lambda v: any(r in v["channel"].lower().split() or v["channel"].lower().startswith(r) for r in rehost))
    return found[:want]


NUMERALS = {"2", "3", "4", "5", "6", "ii", "iii", "iv", "vi"}
TRAILER_WORDS = {"official", "launch", "trailer", "gameplay", "reveal", "announce", "release", "the", "story", "e3"}


def norm(text: str) -> str:
    text = text.lower().replace("\u2019", "'").replace("\u2013", "-").replace("\u2014", "-")
    text = re.sub(r"[^a-z0-9':\- ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def title_is_game(name: str, title: str) -> bool:
    """The trailer is for this exact game, not a sequel, spin-off or another entry of the series.

    The full name must appear, and what follows it must not be a numeral ("Hades 2", "Spider-Man 2"),
    "Part II", or a colon subtitle ("Hollow Knight: Silksong")."""
    n, t = norm(name), norm(title)
    m = re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", t)
    if not m:
        return False
    rest = t[m.end():].split()
    if not rest:
        return True
    if rest[0] in NUMERALS or (rest[0] == "part" and len(rest) > 1 and rest[1] != "i"):
        return False
    if rest[0] == ":" or rest[0].startswith(":"):
        follow = rest[0].lstrip(":") or (rest[1] if len(rest) > 1 else "")
        return follow in TRAILER_WORDS
    return True


def download(vid: str, dest: Path) -> Path:
    out = dest / f"{vid}.%(ext)s"
    ytdlp("-q", "--no-playlist", "-f", "bv*[height<=1440][ext=mp4]/bv*[height<=1440]/b[height<=1440]",
          "-o", str(out), f"https://www.youtube.com/watch?v={vid}")
    files = list(dest.glob(f"{vid}.*"))
    if not files:
        raise RuntimeError(f"download failed: {vid}")
    return files[0]


def sample_frames(video: Path, duration: float, tmp: Path) -> list[tuple[float, Path]]:
    start, end = duration * 0.06, duration * 0.85  # skip the opening logos and the end cards
    outdir = tmp / "frames"
    outdir.mkdir(exist_ok=True)
    run(["ffmpeg", "-loglevel", "error", "-ss", f"{start:.2f}", "-to", f"{end:.2f}", "-i", str(video),
         "-vf", f"fps=1,scale={OUT_W}:-2", "-q:v", "2", str(outdir / "f%04d.jpg")])
    return [(start + i, p) for i, p in enumerate(sorted(outdir.glob("f*.jpg")))]


def gray(img: Image.Image, width: int = 640) -> np.ndarray:
    small = img.convert("L").resize((width, int(img.height * width / img.width)))
    return np.asarray(small, dtype=np.float32)


def content_box(g: np.ndarray) -> tuple[int, int]:
    """Top and bottom rows (in g's scale) of the picture inside letterbox bars."""
    rows = g.mean(axis=1)
    lit = np.where(rows > 18)[0]
    return (int(lit[0]), int(lit[-1])) if len(lit) else (0, len(rows) - 1)


def sharpness(g: np.ndarray) -> float:
    gx, gy = np.diff(g, axis=1)[:-1, :], np.diff(g, axis=0)[:, :-1]
    return float(np.var(gx) + np.var(gy))


def dhash(g: np.ndarray) -> int:
    small = np.asarray(Image.fromarray(g.astype(np.uint8)).resize((17, 16)), dtype=np.float32)
    bits = (small[:, 1:] > small[:, :-1]).flatten()
    return int("".join("1" if b else "0" for b in bits), 2)


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def detail_map(g: np.ndarray) -> np.ndarray:
    gx = np.abs(np.diff(g, axis=1, prepend=g[:, :1]))
    gy = np.abs(np.diff(g, axis=0, prepend=g[:1, :]))
    return gx + gy


def propose_crops(img: Image.Image, text_boxes: list[tuple[float, float, float, float]]) -> list[dict]:
    """Up to three non-overlapping, text-free, detailed crops at three sizes (easy, medium, hard)."""
    g = gray(img, 640)
    scale = img.width / 640
    top, bottom = content_box(g)
    dm = detail_map(g)
    integral = dm.cumsum(0).cumsum(1)

    def box_sum(x0, y0, x1, y1):
        s = integral[y1 - 1, x1 - 1]
        if x0 > 0:
            s -= integral[y1 - 1, x0 - 1]
        if y0 > 0:
            s -= integral[y0 - 1, x1 - 1]
        if x0 > 0 and y0 > 0:
            s += integral[y0 - 1, x0 - 1]
        return s

    crops, taken = [], []
    for frac, difficulty in ((0.40, 1), (0.28, 2), (0.20, 3)):
        w = int(640 * frac)
        h = int(w * WIN_ASPECT)
        if h > bottom - top:
            continue
        best = None
        for y in range(top, bottom - h + 1, max(4, h // 6)):
            for x in range(0, 640 - w + 1, max(4, w // 6)):
                box = (x, y, x + w, y + h)
                full = (x * scale, y * scale, (x + w) * scale, (y + h) * scale)
                if any(not (full[2] < t[0] or full[0] > t[2] or full[3] < t[1] or full[1] > t[3]) for t in text_boxes):
                    continue
                if any(not (box[2] <= o[0] or box[0] >= o[2] or box[3] <= o[1] or box[1] >= o[3]) for o in taken):
                    continue
                score = box_sum(*box) / (w * h)
                if best is None or score > best[0]:
                    best = (score, box)
        if best and best[0] > 6:  # flat areas (sky, walls) are not worth a round
            x0, y0, x1, y1 = best[1]
            taken.append(best[1])
            crops.append({"center": [round((x0 + x1) / 2 * scale), round((y0 + y1) / 2 * scale)],
                          "width": round(w * scale), "difficulty": difficulty})
    return crops


def harvest_video(game: dict, vid: dict, ocr, tmp: Path, quiz_dir: Path, limit: int) -> list[dict]:
    video = download(vid["id"], tmp)
    try:
        frames = sample_frames(video, vid["duration"], tmp)
        scored = []
        for t, path in frames:
            img = Image.open(path).convert("RGB")
            g = gray(img)
            top, bottom = content_box(g)
            if (bottom - top + 1) < 0.35 * len(g):
                continue  # mostly black
            inner = g[top:bottom + 1]
            if inner.mean() < 50 or inner.std() < 25:
                continue  # dark, faded or flat
            k = img.width / 640
            box = (0, int(top * k) + 2, img.width, int((bottom + 1) * k) - 2)
            scored.append((sharpness(inner), t, path, dhash(inner), box))
        if not scored:
            return []
        med = float(np.median([s[0] for s in scored]))
        kept, hashes = [], []
        times: list[float] = []
        for s, t, path, h, box in sorted(scored, key=lambda x: x[0], reverse=True):
            # Sharp enough, a different picture, and not from the same moment as a kept frame.
            if s < med * 0.8 or any(hamming(h, o) <= 60 for o in hashes) or any(abs(t - o) < 4 for o in times):
                continue
            img = Image.open(path).convert("RGB").crop(box)
            small = img.resize((1280, int(img.height * 1280 / img.width)))
            result, _ = ocr(np.asarray(small))
            boxes = []
            area = 0.0
            for pts, _text, conf in result or []:
                if float(conf) < 0.5:
                    continue
                xs, ys = [p[0] * img.width / 1280 for p in pts], [p[1] * img.width / 1280 for p in pts]
                pad = 40
                b = (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)
                boxes.append(b)
                area += (b[2] - b[0]) * (b[3] - b[1])
                cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
                if cy > 0.72 * img.height and abs(cx - img.width / 2) < 0.2 * img.width:
                    area = float("inf")  # a subtitle line: the reveal would show it
            if area > 0.015 * img.width * img.height:
                continue  # title cards, ratings, subtitles-heavy frames
            crops = propose_crops(img, boxes)
            if not crops:
                continue
            hashes.append(h)
            times.append(t)
            name = f"tr-{vid['id']}-{int(t):04d}.jpg"
            dest = quiz_dir / "images" / str(game["appid"]) / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            img.save(dest, quality=92)
            kept.append({"image": f"images/{game['appid']}/{name}", "source": vid["id"], "t": int(t),
                         "text": len(boxes) > 0, "crops": crops})
            if len(kept) >= limit:
                break
        return kept
    finally:
        video.unlink(missing_ok=True)


def review_sheet(entries: list[dict], quiz_dir: Path, dest: Path) -> None:
    if not entries:
        return
    tw, th = 480, 270
    cols = 4
    rows = (len(entries) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * tw, rows * th), "black")
    for i, e in enumerate(entries):
        img = Image.open(quiz_dir / e["image"]).convert("RGB")
        s = tw / img.width
        thumb = img.resize((tw, int(img.height * s)))
        d = ImageDraw.Draw(thumb)
        for c, color in zip(e["crops"], ("lime", "yellow", "red")):
            w, h = c["width"] * s, c["width"] * WIN_ASPECT * s
            cx, cy = c["center"][0] * s, c["center"][1] * s
            d.rectangle((cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2), outline=color, width=3)
        d.text((6, 4), str(i), fill="white")
        sheet.paste(thumb, ((i % cols) * tw, (i // cols) * th))
    sheet.save(dest, quality=80)


def drop_frames(game_id: str, numbers: set[int], quiz_dir: Path, frames_dir: Path) -> None:
    index_path = frames_dir / f"{game_id}.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    keep = []
    for i, e in enumerate(index["frames"]):
        if i in numbers:
            (quiz_dir / e["image"]).unlink(missing_ok=True)
        else:
            keep.append(e)
    index["frames"] = keep
    index_path.write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    review_sheet(keep, quiz_dir, frames_dir / f"{game_id}.jpg")
    print(f"{game_id}: dropped {len(numbers)}, {len(keep)} frames left")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--catalog", type=Path, default=Path("catalog.json"))
    ap.add_argument("ids", nargs="*")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--trailers", type=int, default=2, help="new trailers per game")
    ap.add_argument("--frames", type=int, default=15, help="frames kept per trailer")
    ap.add_argument("--url", help="harvest this YouTube video (one game only)")
    ap.add_argument("--drop", type=int, nargs="+", metavar="N",
                    help="remove these frames (numbers on the review sheet) from one game and redraw the sheet")
    ap.add_argument("--drop-source", nargs="+", metavar="VIDEO_ID",
                    help="remove every frame of these videos (wrong game, bad trailer); they stay listed so they are not harvested again")
    args = ap.parse_args()

    from rapidocr_onnxruntime import RapidOCR
    ocr = RapidOCR()
    quiz_dir = args.catalog.parent
    games = json.loads(args.catalog.read_text(encoding="utf-8"))["games"]
    chosen = games if args.all else [g for g in games if g["id"] in set(args.ids)]
    if not chosen:
        raise SystemExit("no games selected (give ids or --all)")
    if args.url and len(chosen) != 1:
        raise SystemExit("--url works with exactly one game")
    frames_dir = quiz_dir / "frames"
    frames_dir.mkdir(exist_ok=True)
    if args.drop or args.drop_source:
        if len(chosen) != 1:
            raise SystemExit("--drop and --drop-source work with exactly one game")
        index = json.loads((frames_dir / f"{chosen[0]['id']}.json").read_text(encoding="utf-8"))
        numbers = set(args.drop or [])
        bad = set(args.drop_source or [])
        numbers |= {i for i, e in enumerate(index["frames"]) if e["source"] in bad}
        if bad:
            for src in index["sources"]:
                if src["id"] in bad:
                    src["rejected"] = True
            (frames_dir / f"{chosen[0]['id']}.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
        drop_frames(chosen[0]["id"], numbers, quiz_dir, frames_dir)
        return

    for game in chosen:
        if "appid" not in game:
            print(f"{game['id']}: no appid, skipped")
            continue
        index_path = frames_dir / f"{game['id']}.json"
        index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {"sources": [], "frames": []}
        done = {s["id"] for s in index["sources"]}
        if args.url:
            vid_id = args.url.split("v=")[-1].split("&")[0].split("/")[-1]
            meta = ytdlp("--print", "%(channel)s\t%(duration)s\t%(title)s", args.url)[0].split("\t")
            vids = [{"id": vid_id, "channel": meta[0], "duration": float(meta[1]), "title": meta[2]}]
        else:
            # Extra candidates: age-restricted uploads (M-rated games) need a login and are skipped.
            name = game.get("trailer_name") or game.get("full_name", game["name"])
            vids = find_trailers(name, args.trailers * 4, done)
        if not vids:
            print(f"{game['id']}: no official trailer found")
            continue
        added = 0
        with tempfile.TemporaryDirectory() as td:
            for vid in vids:
                if added >= args.trailers and not args.url:
                    break
                try:
                    kept = harvest_video(game, vid, ocr, Path(td), quiz_dir, args.frames)
                except subprocess.CalledProcessError as exc:  # age gate, removed video: try the next one
                    reason = (exc.stderr or "").strip().splitlines()[-1:] or ["?"]
                    print(f"{game['id']}: {vid['id']} skipped: {reason[0][:120]}")
                    continue
                except Exception as exc:  # one bad video should not stop the batch
                    print(f"{game['id']}: {vid['id']} failed: {exc}")
                    continue
                added += 1
                index["sources"].append(vid)
                index["frames"].extend(kept)
                print(f"{game['id']}: {len(kept)} frames from {vid['channel']} - {vid['title']}")
                shutil.rmtree(Path(td) / "frames", ignore_errors=True)
        index_path.write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
        review_sheet(index["frames"], quiz_dir, frames_dir / f"{game['id']}.jpg")


if __name__ == "__main__":
    main()
