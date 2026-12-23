"""
Auto-generated subtitles (English/Hebrew/French) for recorded videos.

Pipeline per recording:
  1. AssemblyAI transcribes the video straight from its aws_url (it accepts a
     plain audio/video URL — no download/extraction needed on our side) with
     language detection enabled, and hands back WebVTT in the spoken language
     with cue timing already built in.
  2. The raw transcript is saved under its detected language when that
     language is one of en/he/fr. Claude then translates the caption lines,
     in batches, into the remaining target languages — one output line per
     input line, same order — and those translations are stitched back onto
     the ORIGINAL timings. If the spoken language is none of en/he/fr, all
     three tracks are translated from the transcript.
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
LANGUAGE_NAMES = {"en": "English", "he": "Hebrew", "fr": "French"}
TRANSLATE_BATCH_SIZE = 80
TRANSLATE_MAX_RETRIES = 3

POLL_INTERVAL_SECONDS = 5
POLL_TIMEOUT_SECONDS = 30 * 60   # a long lecture can take a while to transcribe

# WebVTT allows MM:SS.mmm (hours omitted) as well as HH:MM:SS.mmm. AssemblyAI
# emits the short form for every cue that starts before the 1-hour mark.
_TIMESTAMP = r"(?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{1,3}"
_CUE_RE = re.compile(
    rf"({_TIMESTAMP}) --> ({_TIMESTAMP})[^\n]*\n(.+?)(?=\n\s*\n|\Z)",
    re.DOTALL,
)
_NUMBERED_LINE_RE = re.compile(r"^\s*(\d+)\s*[.\:\)\-]\s*(.*)$", re.DOTALL)

_LANGUAGE_ALIASES = {
    "en": "en",
    "eng": "en",
    "english": "en",
    "he": "he",
    "heb": "he",
    "iw": "he",
    "hebrew": "he",
    "fr": "fr",
    "fra": "fr",
    "fre": "fr",
    "french": "fr",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _assemblyai_headers() -> dict:
    return {"authorization": ASSEMBLYAI_API_KEY}


def _normalize_language_code(code) -> str:
    """Map AssemblyAI / ISO codes onto a short lowercase primary tag."""
    if not code:
        return ""
    raw = str(code).strip().lower().replace("-", "_")
    if not raw:
        return ""
    primary = raw.split("_")[0]
    return _LANGUAGE_ALIASES.get(raw) or _LANGUAGE_ALIASES.get(primary) or primary


def _language_name(code: str) -> str:
    normalized = _normalize_language_code(code)
    if normalized in LANGUAGE_NAMES:
        return LANGUAGE_NAMES[normalized]
    return normalized or "the source language"


def _normalize_timestamp(ts: str) -> str:
    """Return a WebVTT timestamp as HH:MM:SS.mmm."""
    cleaned = (ts or "").strip().replace(",", ".")
    parts = cleaned.split(":")
    if len(parts) == 2:
        hours = 0
        minutes = int(parts[0])
        sec_part = parts[1]
    elif len(parts) == 3:
        hours = int(parts[0])
        minutes = int(parts[1])
        sec_part = parts[2]
    else:
        raise ValueError(f"Unrecognized VTT timestamp: {ts!r}")

    if "." in sec_part:
        seconds_s, ms_s = sec_part.split(".", 1)
    else:
        seconds_s, ms_s = sec_part, "0"
    seconds = int(seconds_s)
    millis = int((ms_s + "000")[:3])

    total_seconds = hours * 3600 + minutes * 60 + seconds
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def _transcribe_vtt(aws_url: str):
    """Submit aws_url to AssemblyAI and return (vtt_text, language_code)."""
    with httpx.Client(timeout=30) as client:
        resp = client.post(
            "https://api.assemblyai.com/v2/transcript",
            headers=_assemblyai_headers(),
            json={"audio_url": aws_url, "language_detection": True},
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
                language_code = _normalize_language_code(data.get("language_code"))
                return vtt.text, language_code
            if status == "error":
                raise RuntimeError(data.get("error") or "AssemblyAI transcription failed")
        raise TimeoutError("AssemblyAI transcription timed out")


def _parse_vtt_cues(vtt_text: str):
    """[(start, end, text), ...] — timestamps normalized to HH:MM:SS.mmm."""
    cues = []
    text = (vtt_text or "").replace("\r\n", "\n").replace("\r", "\n")
    if text.startswith("\ufeff"):
        text = text[1:]
    for start, end, cue_text in _CUE_RE.findall(text):
        cue_text = " ".join(line.strip() for line in cue_text.strip().splitlines() if line.strip())
        if cue_text:
            cues.append((_normalize_timestamp(start), _normalize_timestamp(end), cue_text))
    return cues


def _build_vtt(cues) -> str:
    lines = ["WEBVTT", ""]
    for start, end, text in cues:
        lines.append(f"{_normalize_timestamp(start)} --> {_normalize_timestamp(end)}")
        lines.append(text)
        lines.append("")
    return "\n".join(lines)


def _coerce_index(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _align_translation_lines(raw_lines, expected_count: int):
    """Map Claude's output onto expected_count slots.

    Accepts a same-length list, numbered strings ("1. ..."), or objects with
    an index/n/id field. Returns a list of strings, or None if the mapping
    is incomplete.
    """
    if not isinstance(raw_lines, list) or expected_count <= 0:
        return None

    indexed = {}
    sequential = []
    saw_index = False

    for item in raw_lines:
        idx = None
        text = None
        if isinstance(item, dict):
            idx = _coerce_index(item.get("index", item.get("n", item.get("id"))))
            text = item.get("text", item.get("translation", item.get("line")))
            if text is None:
                continue
            text = str(text)
        else:
            text = str(item)
            match = _NUMBERED_LINE_RE.match(text)
            if match:
                idx = int(match.group(1))
                numbered_text = match.group(2)
                # Only treat the prefix as an index when it looks like our
                # 1-based numbering, so a caption that itself starts with a
                # year or quantity is left intact when counts already match.
                if 1 <= idx <= expected_count:
                    text = numbered_text
                else:
                    idx = None
        sequential.append(text)
        if idx is not None:
            saw_index = True
            # Accept both 1-based and 0-based indices.
            if 1 <= idx <= expected_count:
                indexed[idx] = text
            elif 0 <= idx < expected_count and (idx + 1) not in indexed:
                indexed[idx + 1] = text

    if saw_index and len(indexed) == expected_count:
        return [indexed[i] for i in range(1, expected_count + 1)]
    if len(sequential) == expected_count:
        return sequential
    return None


def _call_claude_translate(texts, target_language_name: str, source_language_name: str = "") -> list:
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
                    "items": {
                        "type": "object",
                        "properties": {
                            "index": {
                                "type": "integer",
                                "description": "1-based index of the input subtitle line.",
                            },
                            "text": {
                                "type": "string",
                                "description": f"The {target_language_name} translation of that input line.",
                            },
                        },
                        "required": ["index", "text"],
                    },
                    "description": (
                        f"The {target_language_name} translation of each input line, "
                        "one object per input line, with the original 1-based index."
                    ),
                }
            },
            "required": ["lines"],
        },
    }
    numbered = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(texts))
    source_clause = (
        f" from {source_language_name}" if source_language_name else ""
    )
    prompt = (
        f"These are spoken-lecture video subtitle lines, numbered in order{source_clause}. "
        f"Translate EACH line into natural, colloquial {target_language_name} suitable as video captions. "
        f"You MUST return exactly {len(texts)} translations, one per input line, in the same order — "
        f"never merge two lines into one or split one into two, even if that costs some fluency, "
        f"because each line is already synced to the video's timing. Include the original 1-based "
        f"index with every translation. Medical/academic terminology should be translated accurately. "
        f"Then call save_translation.\n\n{numbered}"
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
            return (block.input or {}).get("lines") or []
    raise RuntimeError("Claude did not return a translation")


def _translate_batch(texts, target_language_name: str, source_language_name: str = "") -> list:
    """Translate one batch, retrying and recursively splitting on mismatch."""
    if not texts:
        return []

    last_error = None
    last_count = None
    for attempt in range(1, TRANSLATE_MAX_RETRIES + 1):
        try:
            raw_lines = _call_claude_translate(texts, target_language_name, source_language_name)
            aligned = _align_translation_lines(raw_lines, len(texts))
            if aligned is not None:
                return aligned
            last_count = len(raw_lines) if isinstance(raw_lines, list) else 0
            last_error = ValueError(
                f"Translation returned {last_count} lines, expected {len(texts)}"
            )
            logger.warning(
                "Translation batch mismatch (attempt %s/%s): %s",
                attempt, TRANSLATE_MAX_RETRIES, last_error,
            )
        except Exception as e:
            last_error = e
            logger.warning(
                "Translation batch failed (attempt %s/%s): %s",
                attempt, TRANSLATE_MAX_RETRIES, e,
            )

    if len(texts) == 1:
        raise last_error or RuntimeError("Claude did not return a translation")

    mid = max(1, len(texts) // 2)
    logger.warning(
        "Splitting translation batch of %s into %s + %s after repeated mismatches",
        len(texts), mid, len(texts) - mid,
    )
    left = _translate_batch(texts[:mid], target_language_name, source_language_name)
    right = _translate_batch(texts[mid:], target_language_name, source_language_name)
    return left + right


def _translate_cues(cues, target_language_name: str, source_language_name: str = "") -> list:
    texts = [text for _, _, text in cues]
    out = []
    for i in range(0, len(texts), TRANSLATE_BATCH_SIZE):
        out.extend(
            _translate_batch(
                texts[i:i + TRANSLATE_BATCH_SIZE],
                target_language_name,
                source_language_name,
            )
        )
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
        raw_vtt, detected_language = _transcribe_vtt(aws_url)
        cues = _parse_vtt_cues(raw_vtt)
        if not cues:
            raise ValueError("No speech detected in this video.")
        source_language = _normalize_language_code(detected_language)
    except Exception as e:
        logger.error("Transcription failed for recording %s: %s", recording_id, e)
        for lang in LANGUAGES:
            _set_status(supabase, recording_id, lang, status="error", error_message=str(e))
        return

    source_name = _language_name(source_language)
    source_vtt = _build_vtt(cues)

    for lang in LANGUAGES:
        try:
            if source_language == lang:
                vtt = source_vtt
            else:
                translated = _translate_cues(cues, LANGUAGE_NAMES[lang], source_name)
                if len(translated) != len(cues):
                    raise ValueError(
                        f"Translation returned {len(translated)} lines, expected {len(cues)}"
                    )
                vtt = _build_vtt([(s, e, t) for (s, e, _), t in zip(cues, translated)])
            _set_status(
                supabase, recording_id, lang,
                status="ready", vtt_content=vtt, source_aws_url=aws_url, error_message=None,
            )
        except Exception as e:
            logger.error("Subtitle track %s failed for recording %s: %s", lang, recording_id, e)
            _set_status(supabase, recording_id, lang, status="error", error_message=str(e))
