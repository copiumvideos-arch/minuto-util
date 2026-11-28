"""Smoke tests for the quiz tools: every round type loads and renders, the timeline holds together,
and the builder orders rounds from easy to hard.

    cd tools && uv run pytest test_quiz.py -q

Uses the real catalog and pictures in channels/profissao-spoiler/quiz; the pictures come from the release
quiz-assets-<n>, so without them the tests that render are skipped.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
QUIZ_DIR = ROOT / "channels" / "profissao-spoiler" / "quiz"
TOOLS = ROOT / "tools" / "quiz"
sys.path.insert(0, str(TOOLS))

import make_quiz as mq  # noqa: E402

pytestmark = pytest.mark.skipif(not (QUIZ_DIR / "images").exists(), reason="quiz pictures not present (release quiz-assets)")


def build(kind: str, count: int, tmp_path: Path) -> dict:
    out = tmp_path / f"quiz-{kind}.json"
    subprocess.run([sys.executable, str(TOOLS / "build_quiz.py"), "--catalog", str(QUIZ_DIR / "catalog.json"),
                    "--type", kind, "--count", str(count), "--seed", "5", "--out", str(out), "--no-record"],
                   check=True, capture_output=True)
    return json.loads(out.read_text(encoding="utf-8"))


@pytest.mark.parametrize("kind", ["crop", "novowels", "emoji", "clues", "complete", "silhouette", "versus"])
def test_every_type_renders(kind, tmp_path):
    quiz = build(kind, 3, tmp_path)
    rounds = mq.load_rounds(quiz, QUIZ_DIR)
    assert len(rounds) == 3
    tl = mq.Timeline(rounds)
    bg = mq.make_background(quiz)
    mask = mq.rounded_mask((mq.WIN_W, mq.WIN_H), 22)
    splash = mq.boss_splash()
    # Sample the intro, each round's countdown, reveal and hold, the boss splash and the outro.
    times = [0.1] + [s + d for s in tl.starts for d in (0.2, 1.0, rounds[0].guess + 0.5, rounds[0].guess + 2.0)]
    times.append(tl.duration - 0.5)
    for t in times:
        frame = mq.frame_at(min(t, tl.duration - 0.01), bg, rounds, quiz, mask, tl, splash, True)
        assert frame.size == (mq.W, mq.H)


def test_last_round_is_final_boss(tmp_path):
    quiz = build("crop", 4, tmp_path)
    rounds = mq.load_rounds(quiz, QUIZ_DIR)
    assert rounds[-1].boss and rounds[-1].difficulty == 4
    assert rounds[-1].guess == rounds[0].guess + mq.BOSS_EXTRA
    assert not any(r.boss for r in rounds[:-1])


def test_builder_orders_easy_to_hard(tmp_path):
    quiz = build("emoji", 10, tmp_path)
    levels = [r["difficulty"] for r in quiz["rounds"][:-1]]
    assert levels == sorted(levels)


def test_versus_answer_is_the_earlier_game(tmp_path):
    quiz = build("versus", 5, tmp_path)
    rounds = mq.load_rounds(quiz, QUIZ_DIR)
    for spec, r in zip(quiz["rounds"], rounds):
        earlier = spec["a"] if spec["a"]["date"] < spec["b"]["date"] else spec["b"]
        assert r.answer == earlier["name"]


def test_audio_matches_timeline(tmp_path):
    quiz = build("clues", 3, tmp_path)
    rounds = mq.load_rounds(quiz, QUIZ_DIR)
    tl = mq.Timeline(rounds)
    audio = mq.build_audio(rounds, tl, mq.music_bed(tl.duration))
    assert len(audio) == int(tl.duration * mq.SR)
    assert abs(abs(audio).max() - 0.89) < 1e-6


def test_strip_vowels():
    assert mq.strip_vowels("God of War") == "GDFWR"
    assert mq.strip_vowels("Pokémon Épico") == "PKMNPC"


def test_pictures_never_repeat_across_videos(tmp_path):
    """Two recorded builds in a row share no picture, crops and reveals alike."""
    shown = []
    for kind, k in (("crop", 1), ("crop", 2), ("emoji", 3)):
        out = tmp_path / f"q{k}.json"
        subprocess.run([sys.executable, str(TOOLS / "build_quiz.py"), "--catalog", str(QUIZ_DIR / "catalog.json"),
                        "--type", kind, "--count", "10", "--seed", str(k), "--out", str(out),
                        "--used", str(tmp_path / "used.json")], check=True, capture_output=True)
        images = [r["image"] for r in json.loads(out.read_text(encoding="utf-8"))["rounds"]]
        assert len(images) == len(set(images))
        shown.append(set(images))
    assert not (shown[0] & shown[1]) and not (shown[0] & shown[2]) and not (shown[1] & shown[2])
    used = json.loads((tmp_path / "used.json").read_text(encoding="utf-8"))
    assert set(used["images"]) == shown[0] | shown[1] | shown[2]


def test_harvested_frames_join_the_crop_pool():
    import build_quiz as bq
    games = {g["id"]: g for g in json.loads((QUIZ_DIR / "catalog.json").read_text(encoding="utf-8"))["games"]}
    harvested = [p.stem for p in (QUIZ_DIR / "frames").glob("*.json")
                 if json.loads(p.read_text(encoding="utf-8"))["frames"]] if (QUIZ_DIR / "frames").exists() else []
    if not harvested:
        pytest.skip("no harvested frames")
    game = games[harvested[0]]
    pool = bq.crop_pool(game, QUIZ_DIR)
    trailer = [c for c in pool if "/tr-" in c["image"]]
    assert trailer and len(pool) == len(game.get("crops", [])) + len(trailer)
    for c in trailer:
        assert (QUIZ_DIR / c["image"]).exists() and c["width"] > 0 and c["difficulty"] in (1, 2, 3)


def test_wide_frames_fit_the_window():
    # Trailer frames are wider than 16:9, so the window hits the image height exactly.
    for iw, ih in ((2560, 1070), (2560, 1440), (1920, 1080), (1000, 1)):
        for w in (300, 1400, 5000):
            x0, y0, x1, y1 = mq.fit_rect(iw / 2, ih / 2, w, iw, ih)
            assert 0 <= x0 <= x1 <= iw and 0 <= y0 <= y1 <= ih


@pytest.mark.parametrize("name,title,expected", [
    ("Hades", "Hades 2 Official Reveal Trailer | The Game Awards 2022", False),
    ("Hollow Knight", "Hollow Knight: Silksong - Release Trailer", False),
    ("Hollow Knight", "Hollow Knight - Release Trailer", True),
    ("Marvel's Spider-Man", "Marvel’s Spider-Man 2 - Be Greater. Together. Trailer", False),
    ("Marvel's Spider-Man", "Marvel's Spider-Man Remastered - PC Features Trailer", True),
    ("The Last of Us", "The Last of Us Part II Remastered - Launch Trailer", False),
    ("The Last of Us", "The Last of Us Part I - Announce Trailer", True),
    ("Half-Life 2", "Half-Life: Alyx Announcement Trailer", False),
    ("Counter-Strike 2", "Counter-Strike: Global Offensive Trailer", False),
    ("Elden Ring", "ELDEN RING – Overview Trailer", True),
    ("PUBG: Battlegrounds", "PUBG: BATTLEGROUNDS Cinematic trailer", True),
])
def test_trailer_title_matches_only_this_game(name, title, expected):
    import harvest
    assert harvest.title_is_game(name, title) is expected
