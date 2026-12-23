"""Unit tests for subtitle VTT parsing, language routing, and translation fallback."""

import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import subtitles  # noqa: E402


SHORT_VTT = """WEBVTT

00:00.000 --> 00:02.480
Welcome to the lecture.

00:02.480 --> 00:06.120
Today we will cover cell biology.
"""

HOUR_PLUS_VTT = """WEBVTT

00:12.340 --> 00:16.220
Opening remarks before the hour mark.

59:58.000 --> 01:00:02.500
This cue crosses the one hour boundary.

01:31:58.000 --> 01:32:04.000
Later material after ninety minutes.
"""

HH_VTT = """WEBVTT

00:00:00.000 --> 00:00:02.480
Welcome to the lecture.

00:00:02.480 --> 00:00:06.120
Today we will cover cell biology.
"""


class FakeQuery:
    def __init__(self, store):
        self.store = store
        self._filters = {}
        self._payload = None
        self._op = None

    def select(self, *_args, **_kwargs):
        self._op = "select"
        return self

    def eq(self, key, value):
        self._filters[key] = value
        return self

    def upsert(self, row, on_conflict=None):
        self._op = "upsert"
        self._payload = row
        return self

    def execute(self):
        if self._op == "upsert":
            key = (self._payload["recording_id"], self._payload["language"])
            current = dict(self.store.get(key) or {})
            current.update(self._payload)
            self.store[key] = current
            return SimpleNamespace(data=[current])
        rows = list(self.store.values())
        for key, value in self._filters.items():
            rows = [r for r in rows if r.get(key) == value]
        return SimpleNamespace(data=rows)


class FakeSupabase:
    def __init__(self):
        self.rows = {}

    def table(self, name):
        assert name == "recording_subtitles"
        return FakeQuery(self.rows)

    def by_language(self, recording_id="rec-1"):
        return {
            lang: self.rows.get((recording_id, lang))
            for lang in subtitles.LANGUAGES
        }


def _ready_vtt(fake, lang, recording_id="rec-1"):
    row = fake.rows[(recording_id, lang)]
    assert row["status"] == "ready", row
    return row["vtt_content"]


# ── VTT parsing / rebuilding ─────────────────────────────────

def test_parse_mm_ss_mmm_cues_under_one_hour():
    cues = subtitles._parse_vtt_cues(SHORT_VTT)
    assert len(cues) == 2
    assert cues[0] == ("00:00:00.000", "00:00:02.480", "Welcome to the lecture.")
    assert cues[1][0] == "00:00:02.480"
    assert cues[1][2] == "Today we will cover cell biology."


def test_parse_hh_mm_ss_mmm_cues():
    cues = subtitles._parse_vtt_cues(HH_VTT)
    assert len(cues) == 2
    assert cues[0][0] == "00:00:00.000"
    assert cues[1][1] == "00:00:06.120"


def test_parse_mixed_short_and_long_timestamps_keeps_first_hour():
    cues = subtitles._parse_vtt_cues(HOUR_PLUS_VTT)
    assert len(cues) == 3
    assert cues[0][0] == "00:00:12.340"
    assert cues[1] == (
        "00:59:58.000",
        "01:00:02.500",
        "This cue crosses the one hour boundary.",
    )
    assert cues[2][0] == "01:31:58.000"


def test_rebuild_vtt_normalizes_timestamps_to_hh_mm_ss():
    cues = subtitles._parse_vtt_cues(SHORT_VTT)
    rebuilt = subtitles._build_vtt(cues)
    assert rebuilt.startswith("WEBVTT\n")
    assert "00:00:00.000 --> 00:00:02.480" in rebuilt
    assert "00:00:02.480 --> 00:00:06.120" in rebuilt
    assert "\n00:00.000 -->" not in rebuilt
    assert "\n00:02.480 -->" not in rebuilt
    roundtrip = subtitles._parse_vtt_cues(rebuilt)
    assert roundtrip == cues


def test_parse_accepts_crlf_bom_and_cue_settings():
    vtt = "\ufeffWEBVTT\r\n\r\n00:01.000 --> 00:03.000 align:start\r\nHello there\r\n"
    cues = subtitles._parse_vtt_cues(vtt)
    assert cues == [("00:00:01.000", "00:00:03.000", "Hello there")]


def test_under_one_hour_vtt_is_not_treated_as_silence():
    """The old HH:MM:SS-only regex dropped every cue on videos shorter than 1 hour."""
    cues = subtitles._parse_vtt_cues(SHORT_VTT)
    assert cues, "MM:SS.mmm cues must parse so short videos are not marked silent"


# ── Language detection routing ───────────────────────────────

def test_normalize_language_code_aliases():
    assert subtitles._normalize_language_code("en_us") == "en"
    assert subtitles._normalize_language_code("he") == "he"
    assert subtitles._normalize_language_code("iw") == "he"
    assert subtitles._normalize_language_code("fr-FR") == "fr"
    assert subtitles._normalize_language_code("es") == "es"
    assert subtitles._normalize_language_code(None) == ""


def _run_generation(detected_language, vtt_text, translate_side_effect=None):
    fake = FakeSupabase()
    translated_targets = []

    def fake_translate(cues, target_language_name, source_language_name=""):
        translated_targets.append((target_language_name, source_language_name, len(cues)))
        prefix = {"English": "EN", "Hebrew": "HE", "French": "FR"}[target_language_name]
        return [f"{prefix}:{text}" for _, _, text in cues]

    with patch.object(subtitles, "ASSEMBLYAI_API_KEY", "test-key"), \
         patch.object(subtitles, "_transcribe_vtt", return_value=(vtt_text, detected_language)), \
         patch.object(subtitles, "_translate_cues", side_effect=translate_side_effect or fake_translate):
        subtitles.generate_subtitles_for_recording(
            fake, "rec-1", "https://cdn.example/video.mp4", force=True
        )
    return fake, translated_targets


def test_english_speech_saves_transcript_as_en_and_translates_he_fr():
    fake, translated = _run_generation("en", HH_VTT)
    en = _ready_vtt(fake, "en")
    he = _ready_vtt(fake, "he")
    fr = _ready_vtt(fake, "fr")
    assert "Welcome to the lecture." in en
    assert "EN:" not in en
    assert "HE:Welcome to the lecture." in he
    assert "FR:Welcome to the lecture." in fr
    assert [t[0] for t in translated] == ["Hebrew", "French"]
    assert all(t[1] == "English" for t in translated)


def test_hebrew_speech_saves_transcript_as_he_and_translates_en_fr():
    hebrew_vtt = """WEBVTT

00:00.500 --> 00:03.000
ברוכים הבאים להרצאה.
"""
    fake, translated = _run_generation("he", hebrew_vtt)
    en = _ready_vtt(fake, "en")
    he = _ready_vtt(fake, "he")
    fr = _ready_vtt(fake, "fr")
    assert "ברוכים הבאים להרצאה." in he
    assert "HE:" not in he
    assert "EN:ברוכים הבאים להרצאה." in en
    assert "FR:ברוכים הבאים להרצאה." in fr
    assert [t[0] for t in translated] == ["English", "French"]
    assert all(t[1] == "Hebrew" for t in translated)
    # First-hour MM:SS cues must survive into every language track.
    assert "00:00:00.500 --> 00:00:03.000" in he
    assert "00:00:00.500 --> 00:00:03.000" in en
    assert "00:00:00.500 --> 00:00:03.000" in fr


def test_french_speech_saves_transcript_as_fr_and_translates_en_he():
    french_vtt = """WEBVTT

00:00:01.000 --> 00:00:04.000
Bienvenue au cours.
"""
    fake, translated = _run_generation("fr", french_vtt)
    assert "Bienvenue au cours." in _ready_vtt(fake, "fr")
    assert "EN:Bienvenue au cours." in _ready_vtt(fake, "en")
    assert "HE:Bienvenue au cours." in _ready_vtt(fake, "he")
    assert [t[0] for t in translated] == ["English", "Hebrew"]
    assert all(t[1] == "French" for t in translated)


def test_other_spoken_language_translates_all_three_tracks():
    spanish_vtt = """WEBVTT

00:04.000 --> 00:07.250
Bienvenidos a la clase de genética.
"""
    fake, translated = _run_generation("es", spanish_vtt)
    assert "EN:Bienvenidos a la clase de genética." in _ready_vtt(fake, "en")
    assert "HE:Bienvenidos a la clase de genética." in _ready_vtt(fake, "he")
    assert "FR:Bienvenidos a la clase de genética." in _ready_vtt(fake, "fr")
    assert [t[0] for t in translated] == ["English", "Hebrew", "French"]
    assert all(t[1] == "es" for t in translated)


def test_short_video_mm_ss_cues_generate_all_languages():
    fake, translated = _run_generation("en", SHORT_VTT)
    for lang in subtitles.LANGUAGES:
        vtt = _ready_vtt(fake, lang)
        assert "00:00:00.000 --> 00:00:02.480" in vtt
        assert fake.rows[("rec-1", lang)]["status"] == "ready"
    assert len(translated) == 2


def test_transcribe_enables_language_detection_and_returns_code():
    completed = {
        "status": "completed",
        "language_code": "he",
    }
    vtt_body = SHORT_VTT

    class FakeResponse:
        def __init__(self, payload=None, text=""):
            self._payload = payload or {}
            self.text = text

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    posted = {}

    class FakeClient:
        def __init__(self, timeout=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            posted["url"] = url
            posted["json"] = json
            return FakeResponse({"id": "tr-1"})

        def get(self, url, headers=None):
            if url.endswith("/vtt"):
                return FakeResponse(text=vtt_body)
            return FakeResponse(completed)

    with patch.object(subtitles.httpx, "Client", FakeClient), \
         patch.object(subtitles.time, "sleep", return_value=None), \
         patch.object(subtitles, "ASSEMBLYAI_API_KEY", "test-key"):
        vtt, language = subtitles._transcribe_vtt("https://cdn.example/video.mp4")

    assert posted["json"]["language_detection"] is True
    assert posted["json"]["audio_url"] == "https://cdn.example/video.mp4"
    assert language == "he"
    assert vtt == vtt_body


# ── Translation mismatch retry / split fallback ──────────────

def test_align_numbered_and_indexed_lines():
    numbered = ["1. שלום", "2. עולם"]
    assert subtitles._align_translation_lines(numbered, 2) == ["שלום", "עולם"]

    indexed = [{"index": 2, "text": "monde"}, {"index": 1, "text": "bonjour"}]
    assert subtitles._align_translation_lines(indexed, 2) == ["bonjour", "monde"]

    extra = [
        {"index": 1, "text": "a"},
        {"index": 2, "text": "b"},
        {"index": 3, "text": "extra"},
    ]
    assert subtitles._align_translation_lines(extra, 2) == ["a", "b"]

    assert subtitles._align_translation_lines(["only one"], 2) is None


def test_translate_batch_retries_on_line_count_mismatch():
    texts = [f"line {i}" for i in range(1, 81)]
    calls = {"n": 0}

    def flaky(batch, target, source=""):
        calls["n"] += 1
        if calls["n"] == 1:
            return [f"t{i}" for i in range(78)]  # 78 instead of 80
        return [{"index": i + 1, "text": f"ok-{t}"} for i, t in enumerate(batch)]

    with patch.object(subtitles, "_call_claude_translate", side_effect=flaky):
        out = subtitles._translate_batch(texts, "Hebrew", "English")

    assert calls["n"] == 2
    assert out == [f"ok-{t}" for t in texts]


def test_translate_batch_splits_when_retries_keep_mismatching():
    texts = [f"line {i}" for i in range(1, 81)]
    seen_sizes = []

    def always_wrong_unless_small(batch, target, source=""):
        seen_sizes.append(len(batch))
        if len(batch) > 40:
            # Production symptom: 78 or 82 lines instead of 80.
            return [f"t{i}" for i in range(78 if len(seen_sizes) % 2 else 82)]
        return [f"ok-{t}" for t in batch]

    with patch.object(subtitles, "_call_claude_translate", side_effect=always_wrong_unless_small):
        out = subtitles._translate_batch(texts, "French", "English")

    assert out == [f"ok-{t}" for t in texts]
    assert 80 in seen_sizes
    assert any(size <= 40 for size in seen_sizes)


def test_translate_batch_splits_down_to_single_lines():
    texts = ["alpha", "beta", "gamma"]

    def only_singletons_work(batch, target, source=""):
        if len(batch) > 1:
            return ["merged"]  # classic merge drift
        return [f"ok-{batch[0]}"]

    with patch.object(subtitles, "_call_claude_translate", side_effect=only_singletons_work):
        out = subtitles._translate_batch(texts, "Hebrew", "English")

    assert out == ["ok-alpha", "ok-beta", "ok-gamma"]


def test_one_language_translation_failure_does_not_block_others():
    fake = FakeSupabase()

    def translate(cues, target_language_name, source_language_name=""):
        if target_language_name == "French":
            raise ValueError("Translation returned 82 lines, expected 80")
        return [f"{target_language_name}:{text}" for _, _, text in cues]

    with patch.object(subtitles, "ASSEMBLYAI_API_KEY", "test-key"), \
         patch.object(subtitles, "_transcribe_vtt", return_value=(HH_VTT, "en")), \
         patch.object(subtitles, "_translate_cues", side_effect=translate):
        subtitles.generate_subtitles_for_recording(
            fake, "rec-1", "https://cdn.example/video.mp4", force=True
        )

    assert fake.rows[("rec-1", "en")]["status"] == "ready"
    assert fake.rows[("rec-1", "he")]["status"] == "ready"
    assert fake.rows[("rec-1", "fr")]["status"] == "error"
    assert "82 lines" in fake.rows[("rec-1", "fr")]["error_message"]
