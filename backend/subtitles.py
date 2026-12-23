"""
Auto-generated subtitles (English/Hebrew/French) for recorded videos.

Pipeline per recording:
  1. AssemblyAI transcribes the video straight from its aws_url (it accepts a
     plain audio/video URL — no download/extraction needed on our side) and
     hands back English WebVTT with correct cue timing already built in.
  2. Claude translates that VTT's caption lines, in batches, into Hebrew and
     French — one output line per input line, same order — then those
     translations are stitched back onto the ORIGINAL timings. This means one
     transcription + two translation passes per video, not three
     transcriptions, and Hebrew/French captions stay exactly in sync with
     English without AssemblyAI ever touching those languages.
  3. All three VTTs are written into recording_subtitles.

generate_subtitles_for_recording() never raises — every failure is recorded
per-language in the DB (status='error', error_message) so one bad
translation never blocks the others, and callers (the webhook, the admin
retry button, the stuck-job cron) don't need their own try/except.

Required env:
  ASSEMBLYAI_API_KEY
  ANTHROPIC_API_KEY (already used elsewhere in this backend)
"""

import os
import re
import time
import logging
from datetime import datetime, timezone

import httpx

logger = logging.getLogger("mda.subtitles")

ASSEMBLYAI_API_KEY = os.environ.get("ASSEMBLYAI_API_KEY")

LANGUAGES = ("en", "he", "fr")
TRANSLATE_TARGETS = {"he": "Hebrew", "fr": "French"}
TRANSLATE_BATCH_SIZE = 80

POLL_INTERVAL_SECONDS = 5
POLL_TIMEOUT_SECONDS = 30 * 60   # a long lecture can take a while to transcribe

_CUE_RE = re.compile(
    r"(\d{2}:\d{2}:\d{2}\.\d{3}) --> (\d{2}:\d{2}:\d{2}\.\d{3})[^\n]*\n(.+?)(?=\n\s*\n|\Z)",
    re.DOTALL,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _assemblyai_headers() -> dict:
    return {"authorization": ASSEMBLYAI_API_KEY}


def _transcribe_english_vtt(aws_url: str) -> str:
    """Submit aws_url to AssemblyAI and return its English WebVTT once ready."""
    with httpx.Client(timeout=30) as client:
        resp = client.post(
            "https://api.assemblyai.com/v2/transcript",
            headers=_assemblyai_headers(),
            json={"audio_url": aws_url},
        )
        resp.raise_for_status()
        transcript_id = resp.json()["id"]

        deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            time.sleep(POLL_INTERVAL_SECONDS)
            poll = client.get(
                f"https://api.assemblyai.com/v2/transcript/{transcript_id}",
                headers=_assemblyai_headers(),
            )
            poll.raise_for_status()
            data = poll.json()
            status = data.get("status")
            if status == "completed":
                vtt = client.get(
                    f"https://api.assemblyai.com/v2/transcript/{transcript_id}/vtt",
                    headers=_assemblyai_headers(),
                )
                vtt.raise_for_status()
                return vtt.text
            if status == "error":
                raise RuntimeError(data.get("error") or "AssemblyAI transcription failed")
        raise TimeoutError("AssemblyAI transcription timed out")


def _parse_vtt_cues(vtt_text: str):
    """[(start, end, text), ...] — text is each cue's caption line(s) joined with a space."""
    cues = []
    for start, end, text in _CUE_RE.findall(vtt_text):
        text = " ".join(line.strip() for line in text.strip().splitlines() if line.strip())
        if text:
            cues.append((start, end, text))
    return cues


def _build_vtt(cues) -> str:
    lines = ["WEBVTT", ""]
    for start, end, text in cues:
        lines.append(f"{start} --> {end}")
        lines.append(text)
        lines.append("")
    return "\n".join(lines)


def _translate_batch(texts, target_language_name: str) -> list:
    import anthropic
    client = anthropic.Anthropic()
    tool = {
        "name": "save_translation",
        "description": f"Save the {target_language_name} translation of each subtitle line.",
        "input_schema": {
            "type": "object",
            "properties": {
                "lines": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": f"The {target_language_name} translation of each input line, same order, one-to-one.",
                }
            },
            "required": ["lines"],
        },
    }
    numbered = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(texts))
    prompt = (
        f"These are spoken-lecture video subtitle lines, numbered in order. Translate EACH line into natural, "
        f"colloquial {target_language_name} suitable as video captions. You MUST return exactly {len(texts)} "
        f"output lines, one per input line, in the same order — never merge two lines into one or split one into "
        f"two, even if that costs some fluency, because each line is already synced to the video's timing. "
        f"Medical/academic terminology should be translated accurately. Then call save_translation.\n\n{numbered}"
    )
    msg = client.messages.create(
        model="claude-haiku-5-5",
        max_tokens=4000,
        tools=[tool],
        tool_choice={"type": "tool", "name": "save_translation"},
        messages=[{"role": "user", "content": prompt}],
    )
    for block in msg.content:
        if getattr(block, "type", None) == "tool_use" and getattr(block, "name", None) == "save_translation":
            lines = (block.input or {}).get("lines") or []
            if len(lines) != len(texts):
                raise ValueError(f"Translation returned {len(lines)} lines, expected {len(texts)}")
            return [str(l) for l in lines]
    raise RuntimeError("Claude did not return a translation")


def _translate_cues(cues, target_language_name: str) -> list:
    texts = [text for _, _, text in cues]
    out = []
    for i in range(0, len(texts), TRANSLATE_BATCH_SIZE):
        out.extend(_translate_batch(texts[i:i + TRANSLATE_BATCH_SIZE], target_language_name))
    return out


def _set_status(supabase, recording_id: str, language: str, **fields):
    row = {"recording_id": recording_id, "language": language, "updated_at": _now_iso(), **fields}
    supabase.table("recording_subtitles").upsert(row, on_conflict="recording_id,language").execute()


def generate_subtitles_for_recording(supabase, recording_id: str, aws_url: str, force: bool = False):
    """Transcribe + translate one recording into EN/HE/FR WebVTT and store the
    results. Safe to call repeatedly — skips work already done for this exact
    aws_url unless force=True."""
    if not ASSEMBLYAI_API_KEY:
        logger.error("Subtitle generation skipped for %s: ASSEMBLYAI_API_KEY not set.", recording_id)
        return

    if not force:
        existing = (supabase.table("recording_subtitles")
                    .select("language, status, source_aws_url")
                    .eq("recording_id", recording_id).execute().data or [])
        ready = {r["language"] for r in existing if r["status"] == "ready" and r["source_aws_url"] == aws_url}
        if ready == set(LANGUAGES):
            return

    for lang in LANGUAGES:
        _set_status(supabase, recording_id, lang, status="processing", source_aws_url=aws_url, error_message=None)

    try:
        en_vtt = _transcribe_english_vtt(aws_url)
        cues = _parse_vtt_cues(en_vtt)
        if not cues:
            raise ValueError("No speech detected in this video.")
    except Exception as e:
        logger.error("Transcription failed for recording %s: %s", recording_id, e)
        for lang in LANGUAGES:
            _set_status(supabase, recording_id, lang, status="error", error_message=str(e))
        return

    _set_status(supabase, recording_id, "en", status="ready", vtt_content=en_vtt, source_aws_url=aws_url, error_message=None)

    for lang, lang_name in TRANSLATE_TARGETS.items():
        try:
            translated = _translate_cues(cues, lang_name)
            vtt = _build_vtt([(s, e, t) for (s, e, _), t in zip(cues, translated)])
            _set_status(supabase, recording_id, lang, status="ready", vtt_content=vtt, source_aws_url=aws_url, error_message=None)
        except Exception as e:
            logger.error("Translation to %s failed for recording %s: %s", lang_name, recording_id, e)
            _set_status(supabase, recording_id, lang, status="error", error_message=str(e))
