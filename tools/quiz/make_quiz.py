# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow", "numpy"]
# ///
"""Render a "guess the game" quiz as a vertical 1080x1920 video.

Each round shows a clue in the image window with a countdown, then reveals the answer and writes it
into the numbered list under the window. No narration: the audio is synthesized sound effects plus
an original lo-fi music bed, so nothing in the file can be claimed.

Round types ("type", default "crop"):
    crop        a tight crop of "image" that zooms out to the whole picture.
                needs "center": [x, y] and "width" in source pixels; the height follows the window.
    novowels    the name without vowels, spaces or punctuation ("GDFWR"), built from "name"
                (defaults to "answer"), or given as "clue".
    emoji       "clue": a few emojis (Noto Color Emoji, OFL, in assets/fonts; avoid ZWJ sequences).
    clues       "clues": short lines shown one by one during the countdown.
    complete    "clue": the name with a word blanked out ("Red Dead ____ 2").
    silhouette  "cutout": an RGBA png of a character (tools/cutout.py), shown black, then in color.
    versus      "a" and "b": {"name", "image", "date": "YYYY-MM-DD"}; which came out first.
                The answer is the earlier one, filled in automatically.
crop, novowels, emoji, clues and complete need "image" (the screenshot shown on the reveal) and
"answer"; silhouette needs "answer".

Optional per round: "difficulty" 1-4 (FÁCIL, MÉDIO, DIFÍCIL, IMPOSSÍVEL; by default it rises with
the round number) and "prompt" (the label on the window's top edge, shown when a quiz mixes types).
The last round is a "final boss" (red frame, splash, longer countdown) unless "final_boss": false.

quiz.json:
    {
      "title": ["Você reconhece o JOGO", "por um PEDAÇO da imagem?"],   # fully uppercase words in yellow
      "note": "Pause se precisar de mais tempo",
      "outro": ["Quantos você acertou?", "Comenta o jogo da parte 2!"],
      "guess_seconds": 4, "music": "synth", "music_level": 0.12,        # all optional
      "caption": "...",                                                  # optional TikTok caption
      "rounds": [{"answer": "Among Us", "image": "images/945360/04.jpg", "center": [840, 500], "width": 600}]
    }
Music: "synth" (default, generated here), "none", or a local file path; --music overrides it.

    uv run --script ../tools/make_quiz.py --quiz quiz.json --out video.mp4   # also writes .cover.jpg and .caption.txt
    uv run --script ../tools/make_quiz.py --quiz quiz.json --preview crops.jpg   # clue + reveal per round
"""

import argparse
import bisect
import json
import math
import subprocess
import unicodedata
import wave
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

# The repository root: the first folder above this file with the fonts (tools/ or tools/quiz/ both work).
ROOT = next(p for p in Path(__file__).resolve().parents if (p / "assets" / "fonts" / "Montserrat-Black.ttf").exists())
FONT_BLACK = str(ROOT / "assets" / "fonts" / "Montserrat-Black.ttf")
FONT_BOLD = str(ROOT / "assets" / "fonts" / "Montserrat-ExtraBold.ttf")
FONT_EMOJI = str(ROOT / "assets" / "fonts" / "NotoColorEmoji.ttf")  # bitmap font: only renders at size 109

W, H, FPS, SR = 1080, 1920, 30, 44100

# Layout. TikTok covers roughly the bottom 300 px (caption) and a strip on the right from mid
# height down (buttons), so the image sits high and the list ends above the caption area.
WIN = (40, 430, 1040, 1190)  # image window: left, top, right, bottom
WIN_W, WIN_H = WIN[2] - WIN[0], WIN[3] - WIN[1]
BAR_Y = WIN[3] + 16
LIST_Y, ROW_H = 1250, 70
LIST_COLS = (40, 560)

BG_TOP, BG_BOTTOM = (16, 19, 27), (30, 36, 52)
PANEL = (26, 31, 45)
BLUE, YELLOW, RED, WHITE, GREEN = (29, 140, 248), (255, 210, 63), (255, 77, 77), (255, 255, 255), (46, 204, 113)
BLACK = (0, 0, 0)
DIM = (70, 78, 98)

DIFFICULTY = {  # label, pill color, text color
    1: ("FÁCIL", GREEN, BLACK),
    2: ("MÉDIO", YELLOW, BLACK),
    3: ("DIFÍCIL", (255, 140, 40), BLACK),
    4: ("IMPOSSÍVEL", RED, WHITE),
}
PROMPTS = {
    "crop": "Pelo PEDAÇO da imagem",
    "novowels": "SEM as vogais",
    "emoji": "Pelos EMOJIS",
    "clues": "Com 3 PISTAS",
    "complete": "COMPLETE o nome",
    "silhouette": "Pela SILHUETA",
    "versus": "Qual saiu PRIMEIRO?",
}
MONTHS = ["jan.", "fev.", "mar.", "abr.", "maio", "jun.", "jul.", "ago.", "set.", "out.", "nov.", "dez."]

# Timeline in seconds.
INTRO, ZOOM, HOLD, OUTRO = 0.5, 1.0, 1.6, 3.0
BOSS_SPLASH, BOSS_EXTRA = 1.4, 2.0


@dataclass
class Round:
    kind: str
    answer: str
    image: Image.Image | None
    full: tuple[float, float, float, float] | None  # reveal view, source pixels
    start: tuple[float, float, float, float] | None  # view where the reveal zoom begins
    panels: list[Image.Image] = field(default_factory=list)  # clue panels; clues: one per visible count
    reveal: Image.Image | None = None  # a drawn reveal instead of the screenshot zoom
    difficulty: int = 1
    prompt: str = ""
    boss: bool = False
    guess: float = 4.0

    @property
    def pre(self) -> float:
        return BOSS_SPLASH if self.boss else 0.0

    @property
    def duration(self) -> float:
        return self.pre + self.guess + ZOOM + HOLD


def font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size)


def fit_rect(cx: float, cy: float, w: float, img_w: int, img_h: int) -> tuple[float, float, float, float]:
    """A window-aspect rectangle of width w centered near (cx, cy), shifted to stay inside the image."""
    h = w * WIN_H / WIN_W
    if h > img_h:  # taller than the image allows: shrink to the image height
        h = img_h
        w = h * WIN_W / WIN_H
    w = min(w, img_w)
    h = w * WIN_H / WIN_W
    w, h = min(w, img_w), min(h, img_h)  # float rounding can leave h a hair above img_h
    x0 = max(min(max(cx - w / 2, 0), img_w - w), 0)
    y0 = max(min(max(cy - h / 2, 0), img_h - h), 0)
    return (x0, y0, x0 + w, y0 + h)


def cover_fit(img: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Scale and center-crop img to fill size."""
    iw, ih = img.size
    scale = max(size[0] / iw, size[1] / ih)
    w, h = size[0] / scale, size[1] / scale
    box = ((iw - w) / 2, (ih - h) / 2, (iw + w) / 2, (ih + h) / 2)
    return img.resize(size, Image.LANCZOS, box=box)


def strip_vowels(name: str) -> str:
    """'God of War' -> 'GDFWR'. Accents are folded first so 'É' counts as a vowel."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().upper()
    return "".join(c for c in plain if c.isalnum() and c not in "AEIOU")


def short_date(iso: str, other: str) -> str:
    """'2018-04-20' -> '2018', or 'abr. 2018' when the other game came out the same year."""
    y, m, _ = iso.split("-")
    return f"{MONTHS[int(m) - 1]} {y}" if other[:4] == y else y


# Clue panels, drawn once per round at window size.

def blank_panel(tint: tuple[int, int, int] = PANEL) -> Image.Image:
    grad = np.linspace(0, 1, WIN_H)[:, None, None]
    top, bottom = np.array(tint), np.array(tint) * 0.7
    arr = top[None, None, :] * (1 - grad) + bottom[None, None, :] * grad
    return Image.fromarray(np.repeat(arr, WIN_W, axis=1).astype(np.uint8))


def fit_font(draw: ImageDraw.ImageDraw, text: str, path: str, start: int, max_w: int, spacing: float = 0,
             min_size: int = 40) -> ImageFont.FreeTypeFont:
    size = start
    while size > min_size:
        f = font(path, size)
        if draw.textlength(text, font=f) + spacing * size * (len(text) - 1) <= max_w:
            return f
        size -= 4
    return font(path, size)


def spaced_text(draw: ImageDraw.ImageDraw, center: tuple[float, float], text: str, f: ImageFont.FreeTypeFont, gap: float, **kw) -> None:
    widths = [draw.textlength(c, font=f) for c in text]
    total = sum(widths) + gap * (len(text) - 1)
    x = center[0] - total / 2
    for c, w in zip(text, widths):
        draw.text((x + w / 2, center[1]), c, font=f, anchor="mm", **kw)
        x += w + gap


def text_panel(text: str) -> Image.Image:
    """Big spaced letters; long clues break into two lines."""
    panel = blank_panel()
    draw = ImageDraw.Draw(panel)
    lines = [text]
    if len(text) > 10:
        mid = (len(text) + 1) // 2
        lines = [text[:mid], text[mid:]]
    longest = max(lines, key=len)
    f = fit_font(draw, longest, FONT_BLACK, 170, WIN_W - 120, spacing=0.12)
    gap = f.size * 0.12
    line_h = f.size * 1.25
    y0 = WIN_H / 2 - line_h * (len(lines) - 1) / 2
    for i, line in enumerate(lines):
        spaced_text(draw, (WIN_W / 2, y0 + i * line_h), line, f, gap, fill=WHITE, stroke_width=6, stroke_fill=BLACK)
    return panel


def wrap_words(draw: ImageDraw.ImageDraw, words: list[str], f: ImageFont.FreeTypeFont, max_w: int) -> list[list[str]]:
    lines, line = [], []
    for word in words:
        if line and draw.textlength(" ".join(line + [word]), font=f) > max_w:
            lines.append(line)
            line = []
        line.append(word)
    return lines + [line]


def complete_panel(text: str) -> Image.Image:
    """The name with a blank: words wrap, the blank (underscores) is drawn as a yellow box."""
    panel = blank_panel()
    draw = ImageDraw.Draw(panel)
    words = text.upper().split()
    size = 130
    while True:
        f = font(FONT_BLACK, size)
        lines = wrap_words(draw, words, f, WIN_W - 140)
        if len(lines) <= 3 or size <= 60:
            break
        size -= 10
    line_h = size * 1.35
    y0 = WIN_H / 2 - line_h * (len(lines) - 1) / 2
    space = draw.textlength(" ", font=f)
    for i, line in enumerate(lines):
        widths = [draw.textlength(w, font=f) for w in line]
        x = WIN_W / 2 - (sum(widths) + space * (len(line) - 1)) / 2
        y = y0 + i * line_h
        for word, w in zip(line, widths):
            if set(word) == {"_"}:
                draw.rounded_rectangle((x, y - size * 0.5, x + w, y + size * 0.5), 16, fill=YELLOW)
                draw.text((x + w / 2, y), "?", font=f, fill=BLACK, anchor="mm")
            else:
                draw.text((x, y), word, font=f, fill=WHITE, anchor="lm", stroke_width=5, stroke_fill=BLACK)
            x += w + space
    return panel


def emoji_panel(text: str) -> Image.Image:
    panel = blank_panel()
    # The variation selector and joiners leave gaps without a text shaper, so draw single code points.
    chars = [c for c in text if c not in "\ufe0f\u200d "]
    size = min(200, int((WIN_W - 100) / (len(chars) * 1.25)))
    gap = size * 0.25
    glyphs = [emoji_glyph(c, size) for c in chars]
    x = WIN_W / 2 - (sum(g.width for g in glyphs) + gap * (len(glyphs) - 1)) / 2
    for g in glyphs:
        panel.paste(g, (int(x), int(WIN_H / 2 - g.height / 2)), g)
        x += g.width + gap
    return panel


def emoji_glyph(char: str, size: int) -> Image.Image:
    """One emoji as an RGBA image size pixels tall. Noto Color Emoji is a bitmap font that only loads at 109,
    so the glyph is drawn there and scaled."""
    f = ImageFont.truetype(FONT_EMOJI, 109)
    canvas = Image.new("RGBA", (160, 160), (0, 0, 0, 0))
    ImageDraw.Draw(canvas).text((80, 80), char, font=f, anchor="mm", embedded_color=True)
    box = canvas.getbbox()
    if box is None:
        raise ValueError(f"the emoji font has no glyph for {char!r} (U+{ord(char):04X})")
    glyph = canvas.crop(box)
    k = size / max(glyph.width, glyph.height)  # wide glyphs (a hole, a car) fit the same square as tall ones
    return glyph.resize((max(1, round(glyph.width * k)), max(1, round(glyph.height * k))), Image.LANCZOS)


def clue_panels(clues: list[str]) -> list[Image.Image]:
    """panels[k] shows the first k + 1 clues as numbered rows."""
    f = font(FONT_BLACK, 58)
    row_h, pad = 150, 40
    top = WIN_H / 2 - row_h * len(clues) / 2
    panels = []
    for k in range(len(clues)):
        panel = blank_panel()
        draw = ImageDraw.Draw(panel)
        for i, clue in enumerate(clues):
            y = top + i * row_h
            box = (pad, y + 15, WIN_W - pad, y + row_h - 15)
            if i <= k:
                draw.rounded_rectangle(box, 22, fill=WHITE)
                draw.text((pad + 34, (box[1] + box[3]) / 2), f"{i + 1}.", font=f, fill=BLUE, anchor="lm")
                cf = fit_font(draw, clue, FONT_BLACK, 58, WIN_W - 2 * pad - 140)
                draw.text((pad + 110, (box[1] + box[3]) / 2), clue, font=cf, fill=BLACK, anchor="lm")
            else:
                draw.rounded_rectangle(box, 22, outline=DIM, width=4)
                draw.text((WIN_W / 2, (box[1] + box[3]) / 2), "?", font=f, fill=DIM, anchor="mm")
        panels.append(panel)
    return panels


def silhouette_panels(cutout: Image.Image) -> tuple[Image.Image, Image.Image]:
    """(black figure with a faint glow, the same figure in color), centered in the window."""
    scale = min(WIN_W * 0.8 / cutout.width, WIN_H * 0.85 / cutout.height)
    fig = cutout.resize((int(cutout.width * scale), int(cutout.height * scale)), Image.LANCZOS)
    pos = ((WIN_W - fig.width) // 2, (WIN_H - fig.height) // 2 + 10)
    alpha = fig.getchannel("A")
    glow = alpha.filter(ImageFilter.MaxFilter(15)).filter(ImageFilter.GaussianBlur(8))
    shadow = blank_panel()
    shadow.paste(Image.new("RGB", fig.size, (120, 170, 255)), pos, glow.point(lambda a: a * 0.6))
    shadow.paste(Image.new("RGB", fig.size, (5, 6, 10)), pos, alpha)
    color = blank_panel()
    color.paste(Image.new("RGB", fig.size, (120, 170, 255)), pos, glow.point(lambda a: a * 0.4))
    color.paste(fig, pos, alpha)
    return shadow, color


def versus_panels(a: dict, b: dict, base: Path) -> tuple[Image.Image, Image.Image, str]:
    """(two screenshots side by side with names, the same with dates and the earlier one marked, answer)."""
    half_w, gap = (WIN_W - 12) // 2, 12
    first = 0 if a["date"] <= b["date"] else 1
    if a["date"] == b["date"]:
        raise SystemExit(f"versus round with equal dates: {a['name']} / {b['name']}")
    games = [a, b]
    halves = [cover_fit(Image.open(base / g["image"]).convert("RGB"), (half_w, WIN_H)) for g in games]
    name_f = font(FONT_BLACK, 48)
    date_f = font(FONT_BLACK, 84)

    def draw_half(img: Image.Image, game: dict) -> Image.Image:
        img = img.copy()
        shade = Image.new("RGBA", img.size, (0, 0, 0, 0))
        sd = ImageDraw.Draw(shade)
        for y in range(WIN_H - 220, WIN_H):  # dark strip under the name
            sd.line((0, y, half_w, y), fill=(0, 0, 0, int(200 * (y - WIN_H + 220) / 220)))
        img.paste(shade, (0, 0), shade)
        d = ImageDraw.Draw(img)
        nf = fit_font(d, game["name"], FONT_BLACK, 48, half_w - 40, min_size=26)
        lines = wrap_words(d, game["name"].split(), nf, half_w - 40)
        for i, line in enumerate(reversed(lines)):
            d.text((half_w / 2, WIN_H - 50 - i * nf.size * 1.15), " ".join(line), font=nf, fill=WHITE, anchor="mm",
                   stroke_width=3, stroke_fill=BLACK)
        return img

    clue = blank_panel((10, 12, 18))
    reveal = blank_panel((10, 12, 18))
    for i, (img, game) in enumerate(zip(halves, games)):
        x = i * (half_w + gap)
        named = draw_half(img, game)
        clue.paste(named, (x, 0))
        shown = named.copy()
        if i != first:
            shown = Image.blend(shown, Image.new("RGB", shown.size, BLACK), 0.55)
        d = ImageDraw.Draw(shown)
        label = short_date(game["date"], games[1 - i]["date"])
        lf = date_f if len(label) <= 4 else font(FONT_BLACK, 64)
        tw = d.textlength(label, font=lf)
        box = (half_w / 2 - tw / 2 - 26, 120, half_w / 2 + tw / 2 + 26, 120 + lf.size + 34)
        d.rounded_rectangle(box, 18, fill=GREEN if i == first else (60, 64, 76))
        d.text((half_w / 2, (box[1] + box[3]) / 2), label, font=lf, fill=BLACK if i == first else WHITE, anchor="mm")
        if i == first:
            d.rounded_rectangle((6, 6, half_w - 6, WIN_H - 6), 18, outline=GREEN, width=12)
            d.text((half_w / 2, box[3] + 60), "PRIMEIRO!", font=name_f, fill=GREEN, anchor="mm", stroke_width=4, stroke_fill=BLACK)
        reveal.paste(shown, (x, 0))
    for p in (clue, reveal):
        d = ImageDraw.Draw(p)
        cx, cy, rad = WIN_W / 2, WIN_H / 2 - 60, 66
        d.ellipse((cx - rad - 5, cy - rad - 5, cx + rad + 5, cy + rad + 5), fill=BLACK)
        d.ellipse((cx - rad, cy - rad, cx + rad, cy + rad), fill=YELLOW)
        d.text((cx, cy + 2), "OU", font=font(FONT_BLACK, 56), fill=BLACK, anchor="mm")
    return clue, reveal, games[first]["name"]


def boss_splash() -> Image.Image:
    panel = blank_panel((60, 14, 20))
    d = ImageDraw.Draw(panel)
    d.text((WIN_W / 2, WIN_H / 2 - 70), "RODADA FINAL", font=font(FONT_BLACK, 104), fill=WHITE, anchor="mm",
           stroke_width=6, stroke_fill=BLACK)
    d.text((WIN_W / 2, WIN_H / 2 + 70), "IMPOSSÍVEL", font=font(FONT_BLACK, 88), fill=RED, anchor="mm",
           stroke_width=6, stroke_fill=BLACK)
    return panel


def auto_difficulty(i: int, n: int) -> int:
    frac = i / max(n - 1, 1)
    return 1 if frac < 0.3 else 2 if frac < 0.7 else 3


def load_rounds(quiz: dict, base: Path) -> list[Round]:
    rounds = []
    specs = quiz["rounds"]
    guess = float(quiz.get("guess_seconds", 4))
    boss_on = quiz.get("final_boss", True)
    for i, r in enumerate(specs):
        kind = r.get("type", "crop")
        img = full = start = reveal = None
        panels: list[Image.Image] = []
        answer = r.get("answer", "")
        if "image" in r:
            img = Image.open(base / r["image"]).convert("RGB")
            iw, ih = img.size
            full = fit_rect(iw / 2, ih / 2, iw, iw, ih)
            start = fit_rect(iw / 2, ih / 2, iw / 1.3, iw, ih)  # a gentle zoom out on the reveal
        if kind == "crop":
            start = fit_rect(*r["center"], r["width"], iw, ih)
            # The reveal fills the window (cover), centered on the crop so the crop stays in view.
            full = fit_rect((start[0] + start[2]) / 2, ih / 2, iw, iw, ih)
        elif kind == "novowels":
            panels = [text_panel(r.get("clue") or strip_vowels(r.get("name", answer)))]
        elif kind == "emoji":
            panels = [emoji_panel(r["clue"])]
        elif kind == "clues":
            panels = clue_panels(r["clues"])
        elif kind == "complete":
            panels = [complete_panel(r["clue"])]
        elif kind == "silhouette":
            shadow, reveal = silhouette_panels(Image.open(base / r["cutout"]).convert("RGBA"))
            panels = [shadow]
        elif kind == "versus":
            clue, reveal, answer = versus_panels(r["a"], r["b"], base)
            panels = [clue]
        else:
            raise SystemExit(f"unknown round type: {kind}")
        boss = boss_on and i == len(specs) - 1
        difficulty = r.get("difficulty") or (4 if boss else auto_difficulty(i, len(specs)))
        prompt = r.get("prompt") or PROMPTS[kind]
        extra = BOSS_EXTRA if boss else 0.0
        if kind == "clues":
            extra += 2.0  # three lines need more reading time than one picture
        rounds.append(Round(kind, answer, img, full, start, panels, reveal, difficulty, prompt, boss, guess + extra))
    return rounds


def ease(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return 4 * x**3 if x < 0.5 else 1 - (-2 * x + 2) ** 3 / 2


def lerp_rect(a, b, s: float):
    """Interpolate the view so the zoom speed feels constant (log of the width), centers linearly."""
    wa, wb = a[2] - a[0], b[2] - b[0]
    w = math.exp(math.log(wa) + (math.log(wb) - math.log(wa)) * s)
    h = w * WIN_H / WIN_W
    cxa, cya = (a[0] + a[2]) / 2, (a[1] + a[3]) / 2
    cxb, cyb = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    cx, cy = cxa + (cxb - cxa) * s, cya + (cyb - cya) * s
    return (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)


def rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius, fill=255)
    return mask


def draw_title_line(draw: ImageDraw.ImageDraw, text: str, y: float, f: ImageFont.FreeTypeFont,
                    fill=BLUE, cx: float = W / 2) -> float:
    """A rounded box with white text; fully uppercase words in yellow. Returns the box bottom."""
    words = text.split()
    space = draw.textlength(" ", font=f)
    widths = [draw.textlength(w, font=f) for w in words]
    total = sum(widths) + space * (len(words) - 1)
    asc, desc = f.getmetrics()
    pad_x, pad_y = 28, 14
    x = cx - total / 2
    draw.rounded_rectangle((x - pad_x, y, x + total + pad_x, y + asc + desc + 2 * pad_y), 18, fill=fill)
    for word, width in zip(words, widths):
        letters = [c for c in word if c.isalpha()]
        color = YELLOW if len(letters) > 1 and all(c.isupper() for c in letters) else WHITE
        draw.text((x, y + pad_y), word, font=f, fill=color)
        x += width + space
    return y + asc + desc + 2 * pad_y


def make_background(quiz: dict) -> Image.Image:
    grad = np.linspace(0, 1, H)[:, None, None]
    arr = np.array(BG_TOP)[None, None, :] * (1 - grad) + np.array(BG_BOTTOM)[None, None, :] * grad
    bg = Image.fromarray(np.repeat(arr, W, axis=1).astype(np.uint8))
    draw = ImageDraw.Draw(bg)
    y = 120
    f = font(FONT_BLACK, 54)
    for line in quiz["title"]:
        y = draw_title_line(draw, line, y, f) + 12
    if quiz.get("note"):
        nf = font(FONT_BOLD, 34)
        draw.text((W / 2, y + 22), f"({quiz['note']})", font=nf, fill=(255, 120, 170), anchor="mt")
    # Window frame and countdown bar track.
    draw.rounded_rectangle((WIN[0] - 4, WIN[1] - 4, WIN[2] + 4, WIN[3] + 4), 26, fill=BLACK)
    draw.rounded_rectangle((WIN[0], BAR_Y, WIN[2], BAR_Y + 14), 7, fill=DIM)
    return bg


def draw_list(draw: ImageDraw.ImageDraw, answers: list[str], revealed: int, current: int) -> None:
    tag_f, text_f = font(FONT_BLACK, 32), font(FONT_BOLD, 40)
    per_col = math.ceil(len(answers) / 2)
    for i, answer in enumerate(answers):
        x = LIST_COLS[i // per_col]
        y = LIST_Y + (i % per_col) * ROW_H
        active = i == current
        done = i < revealed
        fill = YELLOW if (done or active) else DIM
        draw.rounded_rectangle((x, y, x + 52, y + 52), 10, fill=fill)
        draw.text((x + 26, y + 27), str(i + 1), font=tag_f, fill=BLACK, anchor="mm")
        if done:
            f = text_f if draw.textlength(answer, font=text_f) <= 400 else fit_font(draw, answer, FONT_BOLD, 40, 400, min_size=22)
            draw.text((x + 70, y + 27), answer, font=f, fill=WHITE, anchor="lm")
        elif active:
            draw.text((x + 70, y + 27), "?", font=text_f, fill=YELLOW, anchor="lm")


def render_view(r: Round, rect) -> Image.Image:
    # The eased zoom can overshoot a little; keep the box inside the image (wide trailer frames sit at the edge).
    iw, ih = r.image.size
    x0, y0, x1, y1 = rect
    rect = (max(x0, 0), max(y0, 0), min(x1, iw), min(y1, ih))
    return r.image.resize((WIN_W, WIN_H), Image.LANCZOS, box=rect)


def clue_view(r: Round, gt: float) -> Image.Image:
    if r.kind == "crop":
        return render_view(r, r.start)
    if r.kind == "clues":
        k = min(len(r.panels) - 1, int(max(gt, 0) / (r.guess / len(r.panels))))
        return r.panels[k]
    return r.panels[0]


def window_view(r: Round, gt: float, splash: Image.Image) -> Image.Image:
    """The window content at gt seconds after the countdown starts (negative during the boss splash)."""
    if gt < 0:
        return splash
    if gt < r.guess:
        return clue_view(r, gt)
    s = ease((gt - r.guess) / ZOOM)
    fade = min(1.0, (gt - r.guess) / (ZOOM * 0.5))
    if r.reveal is not None:
        return Image.blend(r.panels[-1], r.reveal, fade) if fade < 1 else r.reveal
    view = render_view(r, lerp_rect(r.start, r.full, s))
    if r.kind == "crop" or fade >= 1:
        return view
    return Image.blend(r.panels[-1], view, fade)  # the clue fades out over the first half


def draw_banner(frame: Image.Image, text: str, pop: float) -> None:
    """The answer on a yellow box over the bottom of the image, scaling in as pop goes 0 to 1."""
    if pop <= 0:
        return
    scale = 0.6 + 0.4 * ease(pop) + 0.08 * math.sin(math.pi * min(pop, 1))
    draw = ImageDraw.Draw(frame)
    f = fit_font(draw, text, FONT_BLACK, max(10, int(70 * scale)), WIN_W - 120, min_size=30)
    cx, cy = W / 2, WIN[3] - 80
    tw = draw.textlength(text, font=f)
    asc, desc = f.getmetrics()
    box = (cx - tw / 2 - 30, cy - (asc + desc) / 2 - 14, cx + tw / 2 + 30, cy + (asc + desc) / 2 + 14)
    draw.rounded_rectangle((box[0] + 6, box[1] + 8, box[2] + 6, box[3] + 8), 20, fill=BLACK)
    draw.rounded_rectangle(box, 20, fill=YELLOW)
    draw.text((cx, cy), text, font=f, fill=BLACK, anchor="mm")


def draw_countdown(frame: Image.Image, gt: float, total: float) -> None:
    draw = ImageDraw.Draw(frame)
    left = max(total - gt, 0)
    frac = left / total
    color = RED if left <= 1 else YELLOW
    if frac > 0:
        draw.rounded_rectangle((WIN[0], BAR_Y, WIN[0] + max(14, WIN_W * frac), BAR_Y + 14), 7, fill=color)
    n = math.ceil(left)
    if n > 0:
        cx, cy, rad = WIN[2] - 76, WIN[1] + 76, 54
        # Each number pops slightly at the start of its second.
        beat = 1 - (left - (n - 1))  # 0 at the start of the second, 1 at its end
        rad += int(10 * max(0, 1 - beat * 4))
        draw.ellipse((cx - rad - 4, cy - rad - 4, cx + rad + 4, cy + rad + 4), fill=BLACK)
        draw.ellipse((cx - rad, cy - rad, cx + rad, cy + rad), fill=color)
        draw.text((cx, cy + 2), str(n), font=font(FONT_BLACK, 64), fill=BLACK, anchor="mm")


def draw_difficulty(frame: Image.Image, level: int) -> None:
    label, bg, fg = DIFFICULTY[level]
    draw = ImageDraw.Draw(frame)
    f = font(FONT_BLACK, 34)
    tw = draw.textlength(label, font=f)
    x, y = WIN[0] + 22, WIN[1] + 50
    draw.rounded_rectangle((x + 4, y + 5, x + tw + 44, y + 59), 14, fill=BLACK)
    draw.rounded_rectangle((x, y, x + tw + 40, y + 54), 14, fill=bg)
    draw.text((x + 20 + tw / 2, y + 28), label, font=f, fill=fg, anchor="mm")


def draw_prompt(frame: Image.Image, text: str) -> None:
    """A tab centered on the window's top edge naming the round type (mixed quizzes)."""
    draw = ImageDraw.Draw(frame)
    draw_title_line(draw, text, WIN[1] - 34, font(FONT_BLACK, 38), fill=(120, 60, 220))


def draw_boss_frame(frame: Image.Image, t: float) -> None:
    pulse = 0.5 + 0.5 * math.sin(t * 2 * math.pi * 1.5)
    color = (int(170 + 85 * pulse), int(25 + 40 * pulse), int(35 + 30 * pulse))
    draw = ImageDraw.Draw(frame)
    draw.rounded_rectangle((WIN[0] - 12, WIN[1] - 12, WIN[2] + 12, WIN[3] + 12), 32, outline=color, width=10)


def draw_outro(frame: Image.Image, lines: list[str], s: float) -> None:
    if s <= 0:
        return
    overlay = Image.new("RGBA", (WIN_W, WIN_H), (10, 12, 18, int(215 * ease(s * 2))))
    frame.paste(overlay, (WIN[0], WIN[1]), overlay)
    draw = ImageDraw.Draw(frame)
    y = (WIN[1] + WIN[3]) / 2 - 60 * (len(lines) - 1)
    for i, line in enumerate(lines):
        f = fit_font(draw, line, FONT_BLACK, 76, WIN_W - 80, min_size=40)
        draw.text((W / 2, y + i * 120), line, font=f, fill=YELLOW if i else WHITE, anchor="mm",
                  stroke_width=4, stroke_fill=BLACK)


class Timeline:
    def __init__(self, rounds: list[Round]):
        self.starts = []
        t = INTRO
        for r in rounds:
            self.starts.append(t)
            t += r.duration
        self.end_rounds = t
        self.duration = t + OUTRO

    def locate(self, t: float) -> tuple[int, float]:
        """(round index, seconds into that round); negative during the intro."""
        i = max(0, bisect.bisect_right(self.starts, t) - 1)
        return i, t - self.starts[i]


def frame_at(t: float, bg: Image.Image, rounds: list[Round], quiz: dict, mask: Image.Image,
             tl: Timeline, splash: Image.Image, show_prompts: bool) -> Image.Image:
    frame = bg.copy()
    answers = [r.answer for r in rounds]
    i, rt = tl.locate(t)
    r = rounds[i]
    gt = rt - r.pre  # time since the countdown started
    in_rounds = t < tl.end_rounds
    if r.boss and in_rounds and gt < r.guess:
        draw_boss_frame(frame, t)
    frame.paste(window_view(r, max(gt, -1e-3) if rt >= 0 else 0, splash), (WIN[0], WIN[1]), mask)
    revealed = i + 1 if gt >= r.guess + ZOOM else i
    draw_list(ImageDraw.Draw(frame), answers, revealed, i if in_rounds else -1)
    if in_rounds:
        if gt >= 0:
            draw_difficulty(frame, r.difficulty)
        if show_prompts:
            draw_prompt(frame, r.prompt)
    if 0 <= gt < r.guess or rt < 0:
        draw_countdown(frame, max(gt, 0), r.guess)
    elif in_rounds and gt >= r.guess:
        draw_banner(frame, r.answer, (gt - r.guess - ZOOM) / 0.35)
    if not in_rounds:
        draw_outro(frame, quiz.get("outro", ["Quantos você acertou?", "Comenta o jogo da parte 2!"]),
                   (t - tl.end_rounds) / 1.0)
    return frame


def make_cover(bg: Image.Image, rounds: list[Round], mask: Image.Image, dest: Path) -> None:
    """A profile-grid cover: the first clue under a big '?', the number of games on a pill."""
    frame = bg.copy()
    view = clue_view(rounds[0], 0).copy()
    view = Image.blend(view, Image.new("RGB", view.size, BLACK), 0.45)
    d = ImageDraw.Draw(view)
    d.text((WIN_W / 2, WIN_H / 2 - 40), "?", font=font(FONT_BLACK, 360), fill=YELLOW, anchor="mm",
           stroke_width=12, stroke_fill=BLACK)
    frame.paste(view, (WIN[0], WIN[1]), mask)
    draw = ImageDraw.Draw(frame)
    draw_title_line(draw, f"{len(rounds)} JOGOS", WIN[3] - 150, font(FONT_BLACK, 72), fill=RED)
    draw_list(draw, [r.answer for r in rounds], 0, -1)
    frame.save(dest, quality=92)


def default_caption(quiz: dict) -> str:
    title = " ".join(quiz["title"])
    title = title[0] + title[1:].lower() if title else title
    return f"{title} Quantos você acertou? Comenta aí! #quiz #games #jogos #gamer #videogames #fyp"


# Sound effects and music, synthesized so the file carries no third-party audio.

def sfx_tick() -> np.ndarray:
    t = np.arange(int(0.05 * SR)) / SR
    return 0.35 * np.sin(2 * np.pi * 1800 * t) * np.exp(-t * 90)


def sfx_pop() -> np.ndarray:
    """A short upward blip for each new clue line."""
    t = np.arange(int(0.12 * SR)) / SR
    freq = 500 + 2500 * t / t[-1]
    return 0.3 * np.sin(2 * np.pi * np.cumsum(freq) / SR) * np.exp(-t * 25)


def sfx_whoosh() -> np.ndarray:
    n = int(0.7 * SR)
    rng = np.random.default_rng(7)
    noise = rng.standard_normal(n)
    # A moving one-pole low-pass: the cutoff sweeps up then down, which reads as a whoosh.
    t = np.arange(n) / n
    cutoff = 0.02 + 0.25 * np.sin(np.pi * t) ** 2
    out = np.zeros(n)
    acc = 0.0
    for k in range(n):
        acc += cutoff[k] * (noise[k] - acc)
        out[k] = acc
    env = np.sin(np.pi * t) ** 1.5
    return 0.5 * out / np.abs(out).max() * env


def sfx_ding() -> np.ndarray:
    t = np.arange(int(1.0 * SR)) / SR
    tone = sum(a * np.sin(2 * np.pi * f * t) for f, a in ((1046.5, 1.0), (1568, 0.45), (2093, 0.25)))
    return 0.3 * tone * np.exp(-t * 4.5) * np.minimum(1, t * 400)


def sfx_boom() -> np.ndarray:
    """A low hit with a short noise burst, for the final-round splash."""
    t = np.arange(int(1.6 * SR)) / SR
    body = np.sin(2 * np.pi * np.cumsum(40 + 80 * np.exp(-t * 6)) / SR) * np.exp(-t * 2.2)
    noise = np.random.default_rng(3).standard_normal(len(t)) * np.exp(-t * 18)
    return 0.7 * body + 0.15 * lowpass(noise, 1500)


def sfx_outro() -> np.ndarray:
    out = []
    for f in (784, 988, 1175, 1568):
        t = np.arange(int(0.12 * SR)) / SR
        out.append(0.25 * np.sin(2 * np.pi * f * t) * np.exp(-t * 12))
    return np.concatenate(out)


def note_hz(name: str) -> float:
    """'A3' -> 220.0 (equal temperament, A4 = 440)."""
    steps = {"C": -9, "D": -7, "E": -5, "F": -4, "G": -2, "A": 0, "B": 2}
    semis = steps[name[0]] + (1 if "#" in name else 0) + 12 * (int(name[-1]) - 4)
    return 440.0 * 2 ** (semis / 12)


def lowpass(x: np.ndarray, cutoff: float) -> np.ndarray:
    """Gentle FFT low-pass (smooth roll-off above cutoff Hz)."""
    spec = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(len(x), 1 / SR)
    spec *= 1 / (1 + (freqs / cutoff) ** 4)
    return np.fft.irfft(spec, len(x))


def music_bed(duration: float) -> np.ndarray:
    """An original, soft lo-fi loop: warm pad chords, a Rhodes-like arpeggio and a quiet kick.

    80 bpm, four chords of two bars each (Am7, Fmaj7, Cmaj7, Em7). Synthesized here, so it is
    royalty free and cannot be claimed. Returned normalized to peak 1.0; the caller sets the level.
    """
    beat = 60 / 80
    chord_len = beat * 8
    chords = [["A2", "C3", "E3", "G3"], ["F2", "A2", "C3", "E3"], ["C3", "E3", "G3", "B3"], ["E2", "G2", "B2", "D3"]]
    n = int(duration * SR)
    out = np.zeros(n + SR * 8)
    t_chord = np.arange(int(chord_len * SR) + SR * 2) / SR  # each pad rings a bit into the next chord

    # Pads: two slightly detuned sines per note an octave up, slow attack and release.
    pad_env = np.minimum(1, t_chord / 1.2) * np.clip((chord_len + 1.5 - t_chord) / 1.5, 0, 1)
    pads = []
    for chord in chords:
        sig = np.zeros_like(t_chord)
        for name in chord:
            f = note_hz(name) * 2
            sig += np.sin(2 * np.pi * f * 0.998 * t_chord) + np.sin(2 * np.pi * f * 1.002 * t_chord)
            sig += 0.25 * np.sin(2 * np.pi * f * 2 * t_chord)
        pads.append(sig * pad_env / len(chord))

    # Arpeggio: chord tones two octaves up in eighth notes, each a soft decaying bell.
    t_note = np.arange(int(beat * 2 * SR)) / SR
    pattern = [0, 2, 1, 3, 2, 1, 3, 2]
    t_k = np.arange(int(0.35 * SR)) / SR
    kick = np.sin(2 * np.pi * np.cumsum(50 + 70 * np.exp(-t_k * 30)) / SR) * np.exp(-t_k * 9)
    k = 0
    while k * chord_len < duration:
        start = int(k * chord_len * SR)
        chord = chords[k % len(chords)]
        out[start:start + len(t_chord)] += 0.55 * pads[k % len(chords)]
        for e in range(16):
            f = note_hz(chord[pattern[e % 8]]) * 4
            tone = np.sin(2 * np.pi * f * t_note) + 0.3 * np.sin(2 * np.pi * f * 2 * t_note) * np.exp(-t_note * 8)
            s = start + int(e * beat / 2 * SR)
            vel = 0.22 if e % 2 == 0 else 0.15
            out[s:s + len(t_note)] += vel * tone * np.exp(-t_note * 3.5)
        for b in (0, 2, 4, 6):  # kick on beats 1 and 3 of each bar
            s = start + int(b * beat * SR)
            out[s:s + len(kick)] += 0.5 * kick
        k += 1

    out = lowpass(out[:n], 2500)
    fade_in, fade_out = int(0.5 * SR), int(2.0 * SR)
    out[:fade_in] *= np.linspace(0, 1, fade_in)
    out[-fade_out:] *= np.linspace(1, 0, fade_out)
    return out / np.abs(out).max()


def load_music(path: Path, duration: float) -> np.ndarray:
    """Decode a local track to mono at SR with ffmpeg, looped or cut to the video length."""
    raw = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(path), "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    track = np.frombuffer(raw, dtype=np.float32).astype(np.float64)
    n = int(duration * SR)
    track = np.tile(track, n // len(track) + 1)[:n]
    fade = int(2.0 * SR)
    track[-fade:] *= np.linspace(1, 0, fade)
    return track / max(np.abs(track).max(), 1e-9)


def build_audio(rounds: list[Round], tl: Timeline, music: np.ndarray | None = None,
                music_level: float = 0.12) -> np.ndarray:
    track = np.zeros(int(tl.duration * SR) + SR)
    if music is not None:
        track[: len(music)] += music_level * music

    def add(clip: np.ndarray, at: float) -> None:
        s = int(at * SR)
        track[s:s + len(clip)] += clip[: len(track) - s]

    tick, pop, whoosh, ding = sfx_tick(), sfx_pop(), sfx_whoosh(), sfx_ding()
    for r, start in zip(rounds, tl.starts):
        if r.boss:
            add(sfx_boom(), start)
        cd = start + r.pre  # countdown start
        n_ticks = int(math.ceil(r.guess - 1e-6))
        for k in range(n_ticks):
            add(tick * (1.4 if k == n_ticks - 1 else 1.0), cd + r.guess - n_ticks + k)
        if r.kind == "clues":
            for k in range(1, len(r.panels)):
                add(pop, cd + k * r.guess / len(r.panels))
        add(whoosh, cd + r.guess - 0.1)
        add(ding, cd + r.guess + ZOOM)
    add(sfx_outro(), tl.end_rounds)
    track = track[: int(tl.duration * SR)]
    return track * (0.89 / max(np.abs(track).max(), 1e-9))  # peak at -1 dBFS


def write_wav(path: Path, samples: np.ndarray) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes((samples * 32767).astype("<i2").tobytes())


def preview(rounds: list[Round], dest: Path) -> None:
    """A sheet with each round's clue next to its reveal, to review difficulty before rendering."""
    tw, th = 480, int(480 * WIN_H / WIN_W)
    sheet = Image.new("RGB", (tw * 2 + 30, (th + 50) * len(rounds)), (20, 20, 20))
    draw = ImageDraw.Draw(sheet)
    f = font(FONT_BOLD, 28)
    for i, r in enumerate(rounds):
        y = i * (th + 50)
        label = f"{i + 1}. {r.answer} [{DIFFICULTY[r.difficulty][0]}]"
        if r.kind == "crop":
            label += f" (crop {int(r.start[2] - r.start[0])} px)"
        clue = clue_view(r, r.guess)
        reveal = r.reveal if r.reveal is not None else render_view(r, r.full)
        draw.text((10, y + 8), label, font=f, fill=WHITE)
        sheet.paste(clue.resize((tw, th), Image.LANCZOS), (0, y + 45))
        sheet.paste(reveal.resize((tw, th), Image.LANCZOS), (tw + 30, y + 45))
    sheet.save(dest, quality=85)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--quiz", type=Path, required=True)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--preview", type=Path, help="write a clue/reveal sheet (and stop, unless --out is given too)")
    ap.add_argument("--base", type=Path, help="folder the quiz's image paths are relative to (default: the quiz file's)")
    ap.add_argument("--music", help='"synth" (default, generated lo-fi loop), "none", or a local audio file')
    args = ap.parse_args()

    quiz = json.loads(args.quiz.read_text(encoding="utf-8"))
    base = args.base or args.quiz.parent
    rounds = load_rounds(quiz, base)
    if args.preview:
        preview(rounds, args.preview)
        print(f"wrote {args.preview}")
        if not args.out:
            return
    if not args.out:
        ap.error("--out is required unless --preview is given")

    tl = Timeline(rounds)
    music_opt = str(args.music) if args.music else quiz.get("music", "synth")
    if music_opt == "none":
        music = None
    elif music_opt == "synth":
        music = music_bed(tl.duration)
    else:
        music = load_music(base / music_opt, tl.duration)
    audio_path = args.out.with_suffix(".sfx.wav")
    write_wav(audio_path, build_audio(rounds, tl, music, float(quiz.get("music_level", 0.12))))

    bg = make_background(quiz)
    mask = rounded_mask((WIN_W, WIN_H), 22)
    splash = boss_splash()
    show_prompts = len({r.kind for r in rounds}) > 1
    make_cover(bg, rounds, mask, args.out.with_suffix(".cover.jpg"))
    args.out.with_suffix(".caption.txt").write_text(quiz.get("caption") or default_caption(quiz), encoding="utf-8")

    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
        "-i", str(audio_path),
        "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-shortest", "-movflags", "+faststart", str(args.out),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    n_frames = int(tl.duration * FPS)
    for k in range(n_frames):
        proc.stdin.write(frame_at(k / FPS, bg, rounds, quiz, mask, tl, splash, show_prompts).tobytes())
        if k % (FPS * 10) == 0:
            print(f"{k / FPS:5.1f}s / {tl.duration:.1f}s", flush=True)
    proc.stdin.close()
    if proc.wait() != 0:
        raise SystemExit("ffmpeg failed")
    print(f"wrote {args.out} ({tl.duration:.1f}s), cover and caption next to it")


if __name__ == "__main__":
    main()
