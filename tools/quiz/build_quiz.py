"""Assemble a quiz.json for make_quiz.py from the game catalog.

Picks games that have the requested format, prefers ones not used yet for that format (tracked in
used.json next to the catalog), orders rounds from easy to hard and writes the quiz file.

Images never repeat: every picture a video shows (crop source or reveal) is logged under "images" in
used.json, and later videos only draw pictures that are not there. Crops come from the catalog and
from trailer frames harvested by harvest.py (frames/<id>.json); reveals rotate through the same
pictures, falling back to the catalog reveal once a game has none left.

    python ../tools/build_quiz.py --type crop --count 10 --out quiz-crop.json
    python ../tools/build_quiz.py --type versus --count 6 --out quiz-versus.json

Types: crop, novowels, emoji, clues, complete, silhouette, versus. One type per video (owner's rule).
Pass --no-record to try a selection without marking the games as used.
"""

import argparse
import json
import random
from pathlib import Path

TITLES = {
    "crop": ["Você reconhece o JOGO", "por um PEDAÇO da imagem?"],
    "novowels": ["Você reconhece o JOGO", "SEM as VOGAIS e espaços?"],
    "emoji": ["Você reconhece o JOGO", "pelos EMOJIS?"],
    "clues": ["Você reconhece o JOGO", "com só 3 PISTAS?"],
    "complete": ["Você consegue COMPLETAR", "o nome do JOGO?"],
    "silhouette": ["Você reconhece o PERSONAGEM", "pela SILHUETA?"],
    "versus": ["Qual desses jogos", "saiu PRIMEIRO?"],
}
FORMATS = ["crop", "novowels", "emoji", "clues", "complete", "silhouette"]


def crop_pool(game: dict, base: Path) -> list[dict]:
    """Every crop for a game: hand-picked catalog crops plus harvested trailer frames."""
    pool = list(game.get("crops", []))
    index = base / "frames" / f"{game['id']}.json"
    if index.exists():
        for frame in json.loads(index.read_text(encoding="utf-8"))["frames"]:
            pool += [{**c, "image": frame["image"]} for c in frame["crops"]]
    return pool


def picture_pool(game: dict, base: Path) -> list[str]:
    """Pictures that can serve as a reveal: the catalog reveal, crop sources, every downloaded screenshot."""
    seen = [game["reveal"]]
    shots = sorted((base / "images" / str(game.get("appid", "-"))).glob("*.jpg"))
    for img in [c["image"] for c in crop_pool(game, base)] + [f"images/{game.get('appid')}/{p.name}" for p in shots]:
        if img not in seen and not img.endswith("/sheet.jpg"):
            seen.append(img)
    return seen


def has(game: dict, kind: str, base: Path | None = None, used_images: set[str] = frozenset()) -> bool:
    if kind == "crop":
        return any(c["image"] not in used_images for c in crop_pool(game, base))
    if kind == "novowels":
        return "novowels" in game
    return kind in game


def fresh_reveal(game: dict, base: Path, used_images: set[str], rng: random.Random) -> str:
    fresh = [p for p in picture_pool(game, base) if p not in used_images]
    return rng.choice(fresh) if fresh else game["reveal"]


def round_for(game: dict, kind: str, rng: random.Random, base_dir: Path, used_images: set[str]) -> tuple[dict, int]:
    """(round spec, difficulty 1-3) for one game in one format, using only pictures not shown before."""
    name = game.get("full_name", game["name"])
    base = {"type": kind, "answer": game["name"], "image": fresh_reveal(game, base_dir, used_images, rng)}
    if kind == "crop":
        c = rng.choice([c for c in crop_pool(game, base_dir) if c["image"] not in used_images])
        return {"type": "crop", "answer": game["name"], "image": c["image"], "center": c["center"], "width": c["width"]}, c["difficulty"]
    if kind == "novowels":
        return {**base, "name": name}, game["novowels"]
    if kind == "emoji":
        return {**base, "clue": game["emoji"]["clue"]}, game["emoji"]["difficulty"]
    if kind == "clues":
        return {**base, "clues": game["clues"]["lines"]}, game["clues"]["difficulty"]
    if kind == "complete":
        c = game["complete"]
        return {**base, "answer": c.get("answer", game["name"]), "clue": c["clue"]}, c["difficulty"]
    if kind == "silhouette":
        s = game["silhouette"]
        return {"type": "silhouette", "answer": game["name"], "cutout": s["cutout"]}, s["difficulty"]
    raise SystemExit(f"unknown type {kind}")


def credit_for(image: str, games: list[dict], base: Path) -> dict | None:
    """Where a picture came from: an official trailer (video id in the file name) or the game's Steam page."""
    if image.startswith("cutouts/"):  # silhouettes are cut from the game's Steam screenshots
        game = next((g for g in games if g.get("silhouette", {}).get("cutout") == image), None)
        appid = str(game.get("appid")) if game else None
    else:
        appid = image.split("/")[1] if image.startswith("images/") else None
        game = next((g for g in games if str(g.get("appid")) == appid), None)
    if game is None:
        return None
    name = Path(image).name
    if name.startswith("tr-"):
        vid = name[3:-9]  # tr-<video id>-<seconds>.jpg; ids may contain "-"
        index = base / "frames" / f"{game['id']}.json"
        sources = json.loads(index.read_text(encoding="utf-8"))["sources"] if index.exists() else []
        src = next((s for s in sources if s["id"] == vid), {})
        return {"game": game["name"], "kind": "trailer", "author": src.get("channel", "YouTube"),
                "title": src.get("title", "Trailer oficial"), "url": f"https://www.youtube.com/watch?v={vid}"}
    return {"game": game["name"], "kind": "screenshot", "author": "Steam", "title": f"{game['name']} (Steam)",
            "url": f"https://store.steampowered.com/app/{appid}/"}


def pick(pool: list[dict], count: int, used: set[str], rng: random.Random) -> list[dict]:
    fresh = [g for g in pool if g["id"] not in used]
    stale = [g for g in pool if g["id"] in used]
    rng.shuffle(fresh)
    rng.shuffle(stale)
    return (fresh + stale)[:count]


def versus_rounds(games: list[dict], count: int, rng: random.Random, base_dir: Path,
                  used_images: set[str]) -> list[tuple[dict, int, list[str]]]:
    dated = [g for g in games if g.get("date")]
    pairs = [(a, b) for i, a in enumerate(dated) for b in dated[i + 1:] if a["date"] != b["date"]]
    rng.shuffle(pairs)
    chosen, seen = [], {}
    for a, b in pairs:  # spread games out: at most two appearances each
        if seen.get(a["id"], 0) >= 2 or seen.get(b["id"], 0) >= 2:
            continue
        seen[a["id"]] = seen.get(a["id"], 0) + 1
        seen[b["id"]] = seen.get(b["id"], 0) + 1
        gap = abs(int(a["date"][:4]) - int(b["date"][:4]))
        difficulty = 1 if gap >= 5 else 2 if gap >= 2 else 3
        if rng.random() < 0.5:
            a, b = b, a
        ia = fresh_reveal(a, base_dir, used_images, rng)
        ib = fresh_reveal(b, base_dir, used_images | {ia}, rng)
        used_images = used_images | {ia, ib}
        spec = {"type": "versus",
                "a": {"name": a["name"], "image": ia, "date": a["date"]},
                "b": {"name": b["name"], "image": ib, "date": b["date"]}}
        chosen.append((spec, difficulty, [a["id"], b["id"]]))
        if len(chosen) == count:
            break
    return chosen


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--catalog", type=Path, default=Path("catalog.json"))
    ap.add_argument("--type", required=True, choices=FORMATS + ["versus"])
    ap.add_argument("--count", type=int, default=10)
    ap.add_argument("--seed", type=int)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--no-record", action="store_true")
    ap.add_argument("--used", type=Path, help="usage log (default: used.json next to the catalog)")
    args = ap.parse_args()

    rng = random.Random(args.seed)
    games = json.loads(args.catalog.read_text(encoding="utf-8"))["games"]
    used_path = args.used or args.catalog.with_name("used.json")
    used = json.loads(used_path.read_text(encoding="utf-8")) if used_path.exists() else {}

    base_dir = args.catalog.parent
    used_images = set(used.get("images", []))
    items: list[tuple[dict, int, list[str]]] = []
    if args.type == "versus":
        items = versus_rounds(games, args.count, rng, base_dir, used_images)
    else:
        pool = [g for g in games if has(g, args.type, base_dir, used_images)]
        for g in pick(pool, args.count, set(used.get(args.type, [])), rng):
            spec, d = round_for(g, args.type, rng, base_dir, used_images)
            items.append((spec, d, [g["id"]]))

    if len(items) < args.count:
        print(f"note: only {len(items)} rounds available for {args.type}")
    # Easy to hard; ties shuffled. The last round becomes the final boss in make_quiz.py.
    items.sort(key=lambda it: (it[1], rng.random()))
    rounds = []
    for k, (spec, d, _) in enumerate(items):
        spec = dict(spec)
        if k < len(items) - 1:
            spec["difficulty"] = d
        rounds.append(spec)

    title = TITLES[args.type][:]
    quiz = {"title": title, "note": "Pause se precisar de mais tempo",
            "outro": ["Quantos você acertou?", "Comenta o jogo da parte 2!"], "rounds": rounds}
    if args.type == "emoji":
        quiz["guess_seconds"] = 5
    images = [x[k] for spec, _, _ in items for x in (spec, spec.get("a", {}), spec.get("b", {})) for k in ("image", "cutout") if x.get(k)]
    credits = [c for c in (credit_for(i, games, base_dir) for i in dict.fromkeys(images)) if c]
    quiz["credits"] = credits
    quiz["format"] = args.type
    args.out.write_text(json.dumps(quiz, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote {args.out}: " + ", ".join(it[0].get("answer") or f"{it[0]['a']['name']} x {it[0]['b']['name']}" for it in items))

    if not args.no_record:
        bucket = set(used.get(args.type, []))
        for _, _, ids in items:
            bucket.update(ids)
        used[args.type] = sorted(bucket)
        shown = set(used.get("images", []))
        for spec, _, _ in items:
            shown.update(x["image"] for x in (spec, spec.get("a", {}), spec.get("b", {})) if x.get("image"))
        used["images"] = sorted(shown)
        used_path.write_text(json.dumps(used, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
