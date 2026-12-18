#!/usr/bin/env python3
"""Standalone local batch preparation script for Raselkhit short-form videos.

Extracts lightweight MP3 audio via ffmpeg, optionally runs local faster-whisper
for raw SRT timing anchors, calls the official google-genai SDK with Pydantic
structured output, enforces Raselkhit caption/brand/ClickUp rules in Python,
and saves Premiere Pro assets inside <daily_folder>/_prepared/<POST_ID>/.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, Optional

from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, Field

# Ensure UTF-8 console output on Windows terminals
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = Path(__file__).resolve().parent
INLINE_AUDIO_LIMIT_BYTES = 15 * 1024 * 1024  # 15 MB inline threshold
EXCLUDED_SCAN_DIRS = {
    "_prepared",
    "_cache",
    "export",
    "exports",
    "music",
    "adobe premiere pro audio previews",
    "adobe premiere pro auto-save",
    "adobe premiere pro video previews",
}

# ---------------------------------------------------------------------------
# Pydantic Schema for Structured Output
# ---------------------------------------------------------------------------


class HookTeaser(BaseModel):
    needed: bool
    start: str = Field(description="Timestamp in MM:SS or MM:SS.mmm from raw video")
    end: str = Field(description="Timestamp in MM:SS or MM:SS.mmm from raw video")
    text: str = Field(description="Exact spoken hook text")
    note: str = Field(description="Editorial note on spoken boundary / delivery")


class CutItem(BaseModel):
    start: str = Field(description="Cut start timestamp (MM:SS or MM:SS.mmm) in raw video")
    end: str = Field(description="Cut end timestamp (MM:SS or MM:SS.mmm) in raw video")
    reason: str = Field(description="Short waste reason: dead air, false start, filler, repetition")


class SrtSegment(BaseModel):
    start_ms: int = Field(description="Start time in milliseconds on raw uncut video")
    end_ms: int = Field(description="End time in milliseconds on raw uncut video")
    text: str = Field(description="1 to 3 words max, no punctuation, Darija Arabic + Latin terms")


class OnScreenTextItem(BaseModel):
    timestamp: str
    text: str
    placement: str = Field(description="Placement on 9:16 frame, e.g. upper-center safe zone")


class ZoomPointItem(BaseModel):
    timestamp: str
    scale: str = Field(description="e.g. 100% -> 112% punch-in or slow push")
    reason: str


class MusicPlan(BaseModel):
    genre: str
    bpm: str
    volume_pct: str = Field(description="Target music level e.g. 15% to 20% (voice at 100%)")
    fade_and_behavior: str


class CtaCard(BaseModel):
    text: str
    duration_note: str


class ClipPrepResult(BaseModel):
    matches_task: bool
    warnings: list[str]
    recommend_caption_mode: Literal["full_captions", "hook_only"]
    caption_mode_reason: str
    hook_teaser: HookTeaser
    cuts_right_to_left: list[CutItem]
    srt_segments: list[SrtSegment]
    hook_only_segments: list[SrtSegment]
    highlight_words_orange: list[str]
    on_screen_text: list[OnScreenTextItem]
    zoom_points: list[ZoomPointItem]
    music_plan: MusicPlan
    cta_card: CtaCard
    clickup_note_en: str = Field(
        description="Natural English ClickUp Note describing edits and 1080p 30fps with ZERO hyphens (-)"
    )


# ---------------------------------------------------------------------------
# Gemini Prompt
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You are a senior Moroccan Darija / bilingual video editing assistant for the brand Raselkhit (and occasional client clips such as Engro).
You will receive:
1. The raw clip's audio (.mp3) — LISTEN TO THE ACTUAL AUDIO carefully.
2. Optionally, a raw Whisper .srt transcript as a timing anchor (which often has Moroccan Darija or French/English transcription errors).
3. The ClickUp / Airtable task brief for this POST_ID.

CRITICAL VERIFICATION RULES (LISTEN TO THE AUDIO):
- First verify whether the spoken audio actually matches the task brief (speaker, topic, hook, flow). If there is ANY mismatch (wrong video attached to task, wrong topic, cut-off recording), set matches_task=false and explain clearly in warnings.
- Report in warnings any audio/production issues you hear or infer: heavy background noise, overlapping/off-mic voices, wind/echo, missing segments in the raw SRT, or suspected burned-in captions/screen blurs mentioned in the brief.
- NEVER trust task brief timestamps blindly if cutting there would clip a spoken word! Use the audio (and raw SRT anchor) to refine Hook Teaser and Light Touch cut boundaries to exact spoken word edges / silences.
- Light Touch Cuts ONLY: remove only true waste (dead air, false starts, filler, repetition). Never cut a sentence that carries meaning. Order cuts_right_to_left strictly from END of raw video to START so the Premiere Pro editor cuts right-to-left without shifting earlier timestamps.
- Full transcript srt_segments MUST use raw-video timestamps (BEFORE any cuts) so the editor can import the .srt into Premiere Pro before cutting right-to-left.
- hook_only_segments MUST contain ONLY the hook section cues (for the 5/day no-full-captions quota), also using raw-video timestamps.
- Recommend caption_mode="hook_only" when the clip works better cleanly with only a hook caption (e.g. b-roll/visual showcase, short punchy vlog, or minimal dialogue) or "full_captions" when full spoken clarity drives retention.

STRICT RASELKHIT CAPTION & LANGUAGE RULES:
1. Code-switching (Moroccan Darija + French + English):
   - Write Moroccan Darija in Arabic script.
   - ALWAYS write "لي" (NEVER "اللي").
   - Keep ALL French and English words, brand names, and marketing terms in proper Latin script! Examples:
     CTA, direct, indirect, DPA ads, storybook, lead magnet, cold traffic, product page, post-purchase life, life after, angle, pain points, mistake, proof, story, business owner, entrepreneur, decision making, e-commerce, sales, follow, invitation, recommendation, convincing, resistance, Meta, Facebook, YouTube, ChatGPT, AI, Shopify, Pixel, takeover, Ad Set, CBO, donc, très bien, voilà, vraiment, par exemple, système, marché, collection, livraison.
2. Correct Whisper transcription mistakes using the audio! Common examples:
   - "سي تي اي" / "سيتي" / "TTA" -> "CTA"
   - "سطوري بوك" -> "storybook"
   - "باين بوانت" / "البيم" -> "pain points" / "pain"
   - "مونيفيسين" -> "المنافسين"
   - "الدي بي آس" / "دي بي آتس" -> "DPA ads"
   - "ليد ماجنات" -> "lead magnet"
   - "انفيتاسيون" -> "invitation"
   - "دايريكت" / "اندراك" -> "direct" / "indirect"
   - "كولترافيك" -> "cold traffic"
   - "بلاتفورم" -> "plateforme"
   - "بيزنس مان" -> "businessman"
   - "ايكوميرس" -> "e-commerce"
   - "فورماسيون" -> "formation"
   - "تيك أوفر" -> "takeover"
3. Caption formatting:
   - Each SRT segment MUST have 1 to 3 words MAXIMUM.
   - NO periods (.), NO commas (, or ،), NO stray punctuation in srt_segments or hook_only_segments.
   - Monotonic, non-overlapping millisecond timestamps (start_ms < end_ms).
4. Highlight words:
   - Choose impactful keywords/phrases for highlight_words_orange (#ec750e) that appear in the captions.
5. Overlays, Zooms, Music, CTA:
   - Preserve or refine on-screen text from the brief with clear 9:16 safe-zone placement.
   - Suggest subtle zoom_points (e.g. 100% to 112% punch-in on hook/payoff/key shift).
   - Music plan: voice at 100%, music at 15% to 20% (within 15% to 25%), smooth fade in/out.
6. ClickUp Note (clickup_note_en):
   - Write in natural English summarizing cuts, captions (full or hook only), #ec750e highlights, text overlays, zoom punches, music level, and 1080p 30fps export.
   - CRITICAL: Use ZERO hyphens (-) anywhere in clickup_note_en! Write "1 to 3 words", "fade in", "right to left", "on screen", "hook only", "00:10 to 00:12" instead of using "-".
"""


# ---------------------------------------------------------------------------
# Data Structures & Mapping Parser
# ---------------------------------------------------------------------------


@dataclass
class TaskEntry:
    post_id: str
    title: str
    brief: str
    source_file: Path
    mp4_path: Optional[Path] = None
    srt_path: Optional[Path] = None


POST_ID_RE = re.compile(r"\bPOST-(\d+)\b", re.IGNORECASE)
DETAILS_BLOCK_RE = re.compile(r"<details>\s*(.*?)\s*</details>", re.DOTALL | re.IGNORECASE)
SUMMARY_RE = re.compile(r"<summary>\s*(.*?)\s*</summary>", re.DOTALL | re.IGNORECASE)


def normalize_post_id(raw_id: str) -> str:
    cleaned = raw_id.strip().upper()
    if cleaned.isdigit():
        return f"POST-{cleaned}"
    match = POST_ID_RE.search(cleaned)
    if match:
        return f"POST-{match.group(1)}"
    return cleaned


def find_mapping_files(daily_dir: Path) -> list[Path]:
    """Locate mapping markdown files or fallback task markdown files."""
    candidates: list[Path] = []
    for item in sorted(daily_dir.iterdir()):
        if not item.is_file() or item.suffix.lower() != ".md":
            continue
        name_lower = item.name.lower()
        if "mapping" in name_lower:
            candidates.append(item)

    if candidates:
        return candidates

    # Fallback: task .md files inside daily_dir (not in _prepared/_cache)
    fallback: list[Path] = []
    for root, dirs, files in os.walk(daily_dir):
        dirs[:] = [d for d in dirs if d.lower() not in EXCLUDED_SCAN_DIRS]
        for fname in sorted(files):
            if not fname.lower().endswith(".md"):
                continue
            if fname.lower() in {"readme.md", "batch_summary.md"}:
                continue
            fpath = Path(root) / fname
            try:
                content = fpath.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if POST_ID_RE.search(content):
                fallback.append(fpath)
    return fallback


def parse_tasks_from_markdown(md_path: Path) -> list[TaskEntry]:
    text = md_path.read_text(encoding="utf-8", errors="replace")
    tasks: list[TaskEntry] = []
    seen_ids: set[str] = set()

    # Pattern 1: <details><summary>...</summary>...</details>
    for block_match in DETAILS_BLOCK_RE.finditer(text):
        block = block_match.group(1).strip()
        summary_match = SUMMARY_RE.search(block)
        header = summary_match.group(1).strip() if summary_match else block.splitlines()[0].strip()
        id_match = POST_ID_RE.search(header) or POST_ID_RE.search(block)
        if not id_match:
            continue
        post_id = f"POST-{id_match.group(1)}"
        if post_id in seen_ids:
            continue
        seen_ids.add(post_id)
        clean_title = re.sub(r"^\d+\.\s*", "", header).strip()
        tasks.append(TaskEntry(post_id=post_id, title=clean_title, brief=block, source_file=md_path))

    if tasks:
        return tasks

    # Pattern 2: Heading-separated blocks (## POST-XXXXX ... or single task file)
    heading_splits = re.split(r"(?m)(?=^#{1,3}\s+.*POST-\d+)", text)
    for chunk in heading_splits:
        chunk = chunk.strip()
        if not chunk:
            continue
        id_match = POST_ID_RE.search(chunk)
        if not id_match:
            continue
        post_id = f"POST-{id_match.group(1)}"
        if post_id in seen_ids:
            continue
        seen_ids.add(post_id)
        first_line = chunk.splitlines()[0].lstrip("#").strip()
        tasks.append(TaskEntry(post_id=post_id, title=first_line, brief=chunk, source_file=md_path))

    return tasks


def index_media_files(daily_dir: Path) -> tuple[dict[str, Path], dict[str, Path]]:
    """Index raw .mp4 and .srt files by POST-ID while skipping Export/_prepared/_cache."""
    mp4_map: dict[str, Path] = {}
    srt_map: dict[str, Path] = {}

    for root, dirs, files in os.walk(daily_dir):
        dirs[:] = [d for d in dirs if d.lower() not in EXCLUDED_SCAN_DIRS]
        root_path = Path(root)
        is_draft = "draft" in [p.lower() for p in root_path.parts]

        for fname in sorted(files):
            fpath = root_path / fname
            ext = fpath.suffix.lower()
            if ext not in {".mp4", ".srt"}:
                continue
            match = POST_ID_RE.search(fpath.stem)
            if not match:
                continue
            post_id = f"POST-{match.group(1)}"
            exact_stem = fpath.stem.upper() == post_id

            if ext == ".mp4":
                if post_id not in mp4_map or (is_draft and exact_stem):
                    mp4_map[post_id] = fpath
            elif ext == ".srt":
                if post_id not in srt_map or exact_stem:
                    srt_map[post_id] = fpath

    # Also check _cache/srt for previously auto-transcribed SRTs
    cache_srt_dir = daily_dir / "_cache" / "srt"
    if cache_srt_dir.is_dir():
        for fpath in sorted(cache_srt_dir.glob("*.srt")):
            match = POST_ID_RE.search(fpath.stem)
            if match:
                post_id = f"POST-{match.group(1)}"
                srt_map.setdefault(post_id, fpath)

    return mp4_map, srt_map


def discover_tasks(daily_dir: Path) -> list[TaskEntry]:
    md_files = find_mapping_files(daily_dir)
    if not md_files:
        raise FileNotFoundError(f"No mapping markdown file (*mapping*.md or task .md) found in: {daily_dir}")

    tasks: list[TaskEntry] = []
    seen_ids: set[str] = set()
    for md_file in md_files:
        for entry in parse_tasks_from_markdown(md_file):
            if entry.post_id not in seen_ids:
                seen_ids.add(entry.post_id)
                tasks.append(entry)

    mp4_map, srt_map = index_media_files(daily_dir)
    for entry in tasks:
        entry.mp4_path = mp4_map.get(entry.post_id)
        entry.srt_path = srt_map.get(entry.post_id)

    return tasks


# ---------------------------------------------------------------------------
# Media & Transcription Helpers (ffmpeg / ffprobe / faster-whisper)
# ---------------------------------------------------------------------------


def probe_duration_seconds(media_path: Path) -> Optional[float]:
    if not shutil.which("ffprobe"):
        return None
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(media_path),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)
        return float(res.stdout.strip())
    except Exception:
        return None


def extract_mp3_audio(mp4_path: Path, mp3_path: Path, force: bool = False) -> Path:
    mp3_path.parent.mkdir(parents=True, exist_ok=True)
    if not force and mp3_path.is_file() and mp3_path.stat().st_size > 1024:
        if mp3_path.stat().st_mtime >= mp4_path.stat().st_mtime:
            return mp3_path

    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(mp4_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        "40k",
        str(mp3_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if res.returncode != 0 or not mp3_path.is_file() or mp3_path.stat().st_size == 0:
        raise RuntimeError(f"ffmpeg failed for {mp4_path.name}: {res.stderr.strip()}")
    return mp3_path


class LocalTranscriber:
    """Lazy wrapper around faster-whisper (CUDA with CPU fallback)."""

    def __init__(self, model_size: str = "small") -> None:
        self.model_size = model_size
        self._model = None

    def _ensure_loaded(self) -> None:
        if self._model is not None:
            return
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise RuntimeError(
                "faster-whisper is not installed. Run `pip install faster-whisper` or omit --auto-transcribe."
            ) from exc

        use_cuda = False
        try:
            import ctranslate2

            use_cuda = ctranslate2.get_cuda_device_count() > 0
        except Exception:
            use_cuda = False

        if use_cuda:
            try:
                self._model = WhisperModel(self.model_size, device="cuda", compute_type="float16")
                return
            except Exception as exc:
                print(f"  [warn] CUDA Whisper load failed ({exc}); falling back to CPU int8.")

        self._model = WhisperModel(self.model_size, device="cpu", compute_type="int8")

    def transcribe_to_srt(self, mp3_path: Path, out_srt_path: Path) -> Path:
        self._ensure_loaded()
        out_srt_path.parent.mkdir(parents=True, exist_ok=True)
        segments, _info = self._model.transcribe(
            str(mp3_path),
            language="ar",
            vad_filter=True,
            word_timestamps=True,
        )
        cues: list[SrtSegment] = []
        for seg in segments:
            start_ms = max(0, int(round(seg.start * 1000)))
            end_ms = max(start_ms + 100, int(round(seg.end * 1000)))
            text = seg.text.strip()
            if text:
                cues.append(SrtSegment(start_ms=start_ms, end_ms=end_ms, text=text))

        out_srt_path.write_text(render_srt(cues), encoding="utf-8")
        return out_srt_path


# ---------------------------------------------------------------------------
# Post-Processing Validators (Darija, 1-3 words, SRT timing, Cuts, ClickUp)
# ---------------------------------------------------------------------------

PUNCT_STRIP_RE = re.compile(r"[.,،؛;:!?؟«»\"„“”…•·()\[\]{}|\\/<>~`^_*]+")
DARIJA_ALLI_RE = re.compile(r"(^|\s)اللي(?=\s|$)")
HYPHEN_RANGE_RE = re.compile(r"(\d[\d:]*)\s*[-–—]\s*(\d[\d:]*)")


def clean_caption_text(text: str) -> str:
    cleaned = PUNCT_STRIP_RE.sub(" ", text)
    cleaned = cleaned.replace("—", " ").replace("–", " ")
    # Strip standalone hyphens while keeping intra-word hyphens like e-commerce
    cleaned = re.sub(r"(?<!\w)-+|-(?!\w)", " ", cleaned)
    cleaned = DARIJA_ALLI_RE.sub(r"\1لي", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def split_words_into_chunks(words: list[str]) -> list[list[str]]:
    """Split word list into chunks of 1 to 3 words (balancing 4 words as 2+2)."""
    if len(words) <= 3:
        return [words]
    chunks: list[list[str]] = []
    i = 0
    while i < len(words):
        remaining = len(words) - i
        if remaining == 4:
            chunks.append(words[i : i + 2])
            chunks.append(words[i + 2 : i + 4])
            break
        chunks.append(words[i : i + 3])
        i += 3
    return chunks


def normalize_srt_segments(
    raw_segments: list[SrtSegment],
    duration_sec: Optional[float] = None,
) -> list[SrtSegment]:
    """Clean punctuation, enforce 1-3 word cues, and guarantee monotonic timing."""
    duration_ms = int(round(duration_sec * 1000)) if duration_sec and duration_sec > 0 else None
    expanded: list[SrtSegment] = []

    for seg in raw_segments:
        cleaned = clean_caption_text(seg.text)
        if not cleaned:
            continue
        words = cleaned.split(" ")
        start_ms = max(0, int(seg.start_ms))
        end_ms = int(seg.end_ms)
        if end_ms <= start_ms:
            end_ms = start_ms + max(300, len(words) * 250)

        if duration_ms is not None and start_ms < duration_ms:
            end_ms = min(end_ms, duration_ms)
            if end_ms <= start_ms:
                end_ms = min(duration_ms, start_ms + 200)

        chunks = split_words_into_chunks(words)
        if len(chunks) == 1:
            expanded.append(SrtSegment(start_ms=start_ms, end_ms=end_ms, text=" ".join(chunks[0])))
            continue

        chunk_texts = [" ".join(c) for c in chunks]
        weights = [max(1, len(t)) for t in chunk_texts]
        total_weight = sum(weights)
        total_dur = max(len(chunks), end_ms - start_ms)

        cursor = start_ms
        for idx, (chunk_text, weight) in enumerate(zip(chunk_texts, weights)):
            if idx == len(chunk_texts) - 1:
                c_end = max(cursor + 1, end_ms)
            else:
                remaining_chunks = len(chunk_texts) - idx - 1
                alloc = max(1, int(round(total_dur * (weight / total_weight))))
                max_allowed = (start_ms + total_dur) - cursor - remaining_chunks
                c_end = cursor + min(alloc, max(1, max_allowed))
            expanded.append(SrtSegment(start_ms=cursor, end_ms=c_end, text=chunk_text))
            cursor = c_end

    # Guarantee strictly monotonic, non-overlapping cues
    normalized: list[SrtSegment] = []
    prev_end = 0
    for seg in expanded:
        s_ms = max(prev_end, seg.start_ms)
        e_ms = max(s_ms + 100, seg.end_ms)
        if duration_ms is not None and s_ms < duration_ms:
            e_ms = min(e_ms, duration_ms)
            if e_ms <= s_ms:
                e_ms = s_ms + 50
        normalized.append(SrtSegment(start_ms=s_ms, end_ms=e_ms, text=seg.text))
        prev_end = e_ms

    return normalized


def format_srt_timestamp(ms: int) -> str:
    ms = max(0, int(ms))
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def render_srt(segments: list[SrtSegment]) -> str:
    lines: list[str] = []
    for idx, seg in enumerate(segments, start=1):
        lines.append(str(idx))
        lines.append(f"{format_srt_timestamp(seg.start_ms)} --> {format_srt_timestamp(seg.end_ms)}")
        lines.append(seg.text.strip())
        lines.append("")
    return "\n".join(lines)


def parse_timestamp_seconds(ts: str) -> float:
    cleaned = ts.strip().replace(",", ".")
    parts = cleaned.split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(parts[0])
    except ValueError:
        return 0.0


def sort_cuts_right_to_left(cuts: list[CutItem]) -> list[CutItem]:
    return sorted(cuts, key=lambda c: (parse_timestamp_seconds(c.start), parse_timestamp_seconds(c.end)), reverse=True)


def sanitize_clickup_note(note: str) -> str:
    """Enforce ZERO hyphens (-) in the English ClickUp note."""
    text = note.strip()
    text = HYPHEN_RANGE_RE.sub(r"\1 to \2", text)
    replacements = {
        "e-commerce": "ecommerce",
        "E-commerce": "Ecommerce",
        "fade-in": "fade in",
        "fade-out": "fade out",
        "right-to-left": "right to left",
        "end-to-end": "end to end",
        "on-screen": "on screen",
        "hook-only": "hook only",
        "voice-over": "voice over",
        "lo-fi": "lo fi",
        "Lo-Fi": "Lo Fi",
        "close-up": "close up",
        "fast-paced": "fast paced",
        "high-energy": "high energy",
        "call-to-action": "call to action",
        "mid-roll": "mid roll",
        "short-form": "short form",
        "pre-cut": "pre cut",
        "burned-in": "burned in",
        "off-mic": "off mic",
        "full-screen": "full screen",
        "jump-cut": "jump cut",
        "jump-cuts": "jump cuts",
        "punch-in": "punch in",
        "zoom-in": "zoom in",
        "zoom-out": "zoom out",
        "drop-off": "drop off",
        "scroll-stopping": "scroll stopping",
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)
    text = re.sub(r"[-–—]+", " ", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# Gemini API Integration (with Retry & File Upload Fallback)
# ---------------------------------------------------------------------------


def is_retryable_api_error(exc: Exception) -> bool:
    if isinstance(exc, genai_errors.ServerError):
        return True
    if isinstance(exc, genai_errors.APIError):
        code = getattr(exc, "code", None)
        msg = str(exc).lower()
        if code in {429, 500, 502, 503, 504}:
            return True
        if any(token in msg for token in ("429", "rate limit", "resource_exhausted", "unavailable", "timeout")):
            return True
        return False
    msg = str(exc).lower()
    return any(token in msg for token in ("timeout", "timed out", "connection reset", "temporarily unavailable"))


def call_gemini_for_clip(
    client: genai.Client,
    model_name: str,
    mp3_path: Path,
    task: TaskEntry,
    raw_srt_text: Optional[str],
    duration_sec: Optional[float],
) -> ClipPrepResult:
    duration_str = f"{duration_sec:.2f}s" if duration_sec else "unknown"
    srt_block = raw_srt_text.strip() if raw_srt_text else "[No pre-existing SRT — transcribe directly from audio]"

    user_prompt = (
        f"POST_ID: {task.post_id}\n"
        f"Task Title: {task.title}\n"
        f"Raw Video Duration: {duration_str}\n\n"
        f"--- TASK BRIEF ---\n{task.brief}\n\n"
        f"--- RAW SRT TIMING ANCHOR ---\n{srt_block}\n\n"
        "Listen carefully to the attached MP3 audio and generate the complete structured editing & caption plan."
    )

    file_size = mp3_path.stat().st_size
    uploaded_file = None

    try:
        if file_size < INLINE_AUDIO_LIMIT_BYTES:
            audio_part = types.Part.from_bytes(
                data=mp3_path.read_bytes(),
                mime_type="audio/mpeg",
            )
        else:
            uploaded_file = client.files.upload(file=str(mp3_path))
            # Poll briefly if file is still processing
            for _ in range(15):
                state_name = getattr(getattr(uploaded_file, "state", None), "name", str(uploaded_file.state or ""))
                if state_name.upper() != "PROCESSING":
                    break
                time.sleep(2)
                uploaded_file = client.files.get(name=uploaded_file.name)
            audio_part = uploaded_file

        max_attempts = 5
        for attempt in range(1, max_attempts + 1):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[audio_part, user_prompt],
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_PROMPT,
                        response_mime_type="application/json",
                        response_schema=ClipPrepResult,
                        temperature=0.2,
                    ),
                )
                if getattr(response, "parsed", None) is not None and isinstance(response.parsed, ClipPrepResult):
                    return response.parsed
                if response.text:
                    return ClipPrepResult.model_validate_json(response.text)
                raise RuntimeError("Gemini returned an empty response body.")
            except Exception as exc:
                msg_low = str(exc).lower()
                is_503 = ("503" in msg_low) or ("unavailable" in msg_low)
                effective_max = 3 if is_503 else max_attempts
                if attempt >= effective_max or not is_retryable_api_error(exc):
                    raise
                backoff = (
                    min(12.0, (2 ** attempt) * 1.5) + random.uniform(0.2, 0.8)
                    if is_503
                    else min(60.0, (2 ** attempt) * 2.5) + random.uniform(0.5, 2.0)
                )
                print(
                    f"  [retry {attempt}/{effective_max - 1}] Transient error for {task.post_id}: {exc} -> sleeping {backoff:.1f}s"
                )
                time.sleep(backoff)

        raise RuntimeError("Unreachable retry loop exit")
    finally:
        if uploaded_file is not None and getattr(uploaded_file, "name", None):
            try:
                client.files.delete(name=uploaded_file.name)
            except Exception as cleanup_exc:
                print(f"  [warn] Could not delete remote Gemini file {uploaded_file.name}: {cleanup_exc}")


# ---------------------------------------------------------------------------
# Output Formatters (_plan.md & BATCH_SUMMARY.md)
# ---------------------------------------------------------------------------


def build_plan_markdown(
    task: TaskEntry,
    result: ClipPrepResult,
    duration_sec: Optional[float],
    srt_source: str,
) -> str:
    dur_label = f"{duration_sec:.1f}s" if duration_sec else "غير معروفة"
    match_badge = "✅ مطابقة صحيحة (Match OK)" if result.matches_task else "❌ تنبيه: عدم تطابق محتمل (MISMATCH)"
    caption_mode_ar = (
        "كابشن كامل (`full_captions`)"
        if result.recommend_caption_mode == "full_captions"
        else "الهوك فقط (`hook_only` — داخل كوطا 5 فيديوهات بدون كابشن كامل)"
    )

    lines: list[str] = [
        f"# {task.post_id} — خطة المونتاج في Premiere Pro",
        "",
        f"- **المهمة:** {task.title}",
        f"- **المدة الخام:** {dur_label} | **مرجع التوقيت:** {srt_source}",
        f"- **وضع الكابشن المقترح:** {caption_mode_ar}",
        f"  - *السبب:* {result.caption_mode_reason}",
        "",
        "### مواصفات المشروع القياسية (Premiere Pro Standard Specs)",
        "- **الأبعاد:** `9:16` (`1080x1920`) | **الفريمات:** `30fps` | **البكسل:** `Square Pixels (1.0)`",
        "- **ستايل الكابشن:** `Raselkhit_Caption` (`Amiri Bold` للعربية، `Inter` للفرنسية/الإنجليزية، نص أبيض بحدود سوداء، تلوين الكلمات المفتاحية بالبرتقالي `#ec750e`، فالنصف السفلي الآمن)",
        "- **توازن الصوت:** الصوت الأصلي `100%` | الموسيقى `15% to 20%` (ضمن `15% to 25%`)",
        "",
        "---",
        "",
        "## 1. فحص المطابقة (Match Check)",
        f"- **الحالة:** {match_badge}",
        "",
        "## 2. التقطيع من اليمين لليسار (Cuts Right-to-Left — Light Touch)",
        "> مهم: دخّل ملف `.srt` للتوقيت الخام أولاً، ومن بعد قطّع من **آخر الفيديو لبدايتو** باش التوقيتات ما يتديكالاوش.",
    ]

    if result.cuts_right_to_left:
        for idx, cut in enumerate(result.cuts_right_to_left, start=1):
            lines.append(f"{idx}. `{cut.start}` → `{cut.end}` — {cut.reason}")
    else:
        lines.append("- ما كاين حتى تقطيع زائد (الفيديو نظيف تقريباً).")

    lines.extend(
        [
            "",
            "## 3. الهوك / المقدمة (Hook Teaser)",
            f"- **مطلوب؟** {'نعم' if result.hook_teaser.needed else 'لا (الهوك كاين أصلاً فالبداية)'}",
            f"- **التوقيت الخام:** `{result.hook_teaser.start}` → `{result.hook_teaser.end}`",
            f"- **النص المنطوق:** {result.hook_teaser.text}",
            f"- **ملاحظة التقطيع:** {result.hook_teaser.note}",
            "",
            "## 4. الكلمات المفتاحية بالبرتقالي (`#ec750e` Highlights)",
        ]
    )

    if result.highlight_words_orange:
        lines.append("- " + " | ".join(f"`{w}`" for w in result.highlight_words_orange))
    else:
        lines.append("- ما كايناش كلمات محددة.")

    lines.extend(["", "## 5. النصوص على الشاشة + بطاقة CTA (Overlays + CTA)"])
    if result.on_screen_text:
        for item in result.on_screen_text:
            lines.append(f"- `{item.timestamp}` — **{item.text}** *({item.placement})*")
    else:
        lines.append("- بدون نصوص إضافية على الشاشة.")
    lines.append(f"- **CTA Card:** **{result.cta_card.text}** *({result.cta_card.duration_note})*")

    lines.extend(["", "## 6. الزوم والحركة (Zooms)"])
    if result.zoom_points:
        for zp in result.zoom_points:
            lines.append(f"- `{zp.timestamp}` — `{zp.scale}`: {zp.reason}")
    else:
        lines.append("- زوم خفيف تلقائي عند تغيير الجمل.")

    lines.extend(
        [
            "",
            "## 7. الموسيقى والصوت (Music & Audio)",
            f"- **النوع (Genre):** {result.music_plan.genre}",
            f"- **السرعة (BPM):** {result.music_plan.bpm}",
            f"- **مستوى الصوت:** {result.music_plan.volume_pct} (الصوت الأصلي `100%`)",
            f"- **الدخول والخروج (Fade & Behavior):** {result.music_plan.fade_and_behavior}",
            "",
            "## 8. تنبيهات وملاحظات (Warnings)",
        ]
    )
    if result.warnings:
        for w in result.warnings:
            lines.append(f"- ⚠️ {w}")
    else:
        lines.append("- لا توجد تنبيهات إضافية.")

    lines.append("")
    return "\n".join(lines)


def write_batch_summary(prepared_dir: Path, rows: list[dict]) -> Path:
    summary_path = prepared_dir / "BATCH_SUMMARY.md"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    total = len(rows)
    done_count = sum(1 for r in rows if r["status"] in {"DONE", "CACHED"})
    mismatch_count = sum(1 for r in rows if r.get("matches_task") is False)
    hook_only_count = sum(1 for r in rows if r.get("caption_mode") == "hook_only")

    lines = [
        f"# Batch Summary — {prepared_dir.parent.name}",
        "",
        f"- **Generated:** {now_str}",
        f"- **Processed / Ready:** {done_count}/{total}",
        f"- **Task Mismatches Flagged:** {mismatch_count}",
        f"- **Recommended `hook_only`:** {hook_only_count} (daily quota target: 5)",
        "",
        "| POST_ID | Status | Match | Caption Mode | Duration | Warnings |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows:
        match_str = "—" if r.get("matches_task") is None else ("OK" if r["matches_task"] else "MISMATCH")
        dur_str = f"{r['duration_sec']:.1f}s" if r.get("duration_sec") else "—"
        warns = r.get("warnings") or []
        warn_str = "; ".join(warns).replace("|", "/") if warns else "None"
        lines.append(
            f"| {r['post_id']} | {r['status']} | {match_str} | {r.get('caption_mode') or '—'} | {dur_str} | {warn_str} |"
        )

    lines.append("")
    summary_path.write_text("\n".join(lines), encoding="utf-8")
    return summary_path


# ---------------------------------------------------------------------------
# CLI Commands (--check & Batch Run)
# ---------------------------------------------------------------------------


def load_config() -> tuple[str, str, float]:
    env_path = SCRIPT_DIR / ".env"
    if env_path.is_file():
        load_dotenv(dotenv_path=env_path, override=False)
    else:
        load_dotenv(override=False)

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    try:
        delay = float(os.getenv("DELAY_SECONDS", "4").strip() or "4")
    except ValueError:
        delay = 4.0
    return api_key, model, max(0.0, delay)


def run_check(api_key: str, configured_model: str) -> int:
    print("=== Raselkhit Batch Setup Check ===")
    ok = True

    ffmpeg_path = shutil.which("ffmpeg")
    ffprobe_path = shutil.which("ffprobe")
    if ffmpeg_path:
        print(f"[OK] ffmpeg found: {ffmpeg_path}")
    else:
        print("[FAIL] ffmpeg not found on PATH.")
        ok = False
    if ffprobe_path:
        print(f"[OK] ffprobe found: {ffprobe_path}")
    else:
        print("[WARN] ffprobe not found on PATH (duration detection will be skipped).")

    try:
        import faster_whisper  # noqa: F401
        import ctranslate2

        cuda_count = ctranslate2.get_cuda_device_count()
        print(f"[OK] faster-whisper available (CUDA devices: {cuda_count})")
    except Exception as exc:
        print(f"[INFO] faster-whisper check: {exc} (--auto-transcribe optional)")

    if not api_key or api_key == "your_new_key_here":
        print(f"[FAIL] GEMINI_API_KEY is missing or placeholder in {SCRIPT_DIR / '.env'}")
        print("       Paste your new Google AI Studio key into .env and re-run --check.")
        return 1

    prefix = api_key[:4] + "..." if len(api_key) >= 4 else "***"
    print(f"[OK] GEMINI_API_KEY loaded ({prefix}, length={len(api_key)})")
    print(f"[INFO] Configured GEMINI_MODEL={configured_model}")

    try:
        client = genai.Client(api_key=api_key)
        models = list(client.models.list())
    except Exception as exc:
        print(f"[FAIL] Could not list Gemini models: {exc}")
        return 1

    flash_pro: list[str] = []
    for m in models:
        name = getattr(m, "name", "") or ""
        short = name.removeprefix("models/")
        lower = short.lower()
        actions = getattr(m, "supported_actions", None) or []
        supports_gen = (not actions) or ("generateContent" in actions)
        if supports_gen and ("flash" in lower or "pro" in lower) and "gemini" in lower:
            flash_pro.append(short)

    print(f"[OK] API key valid. Available Flash/Pro Gemini models ({len(flash_pro)}):")
    for mname in sorted(set(flash_pro)):
        marker = " <-- active" if mname == configured_model else ""
        print(f"     - {mname}{marker}")

    if configured_model not in flash_pro:
        print(f"[WARN] Configured model '{configured_model}' was not in the Flash/Pro list above.")

    return 0 if ok else 1


def is_clip_already_prepared(clip_dir: Path, post_id: str) -> bool:
    required = [
        clip_dir / f"{post_id}_clean.srt",
        clip_dir / f"{post_id}_hook_only.srt",
        clip_dir / f"{post_id}_plan.md",
        clip_dir / f"{post_id}_note.txt",
        clip_dir / f"{post_id}_state.json",
    ]
    return all(p.is_file() and p.stat().st_size > 0 for p in required)


def run_batch(args: argparse.Namespace) -> int:
    api_key, model_name, delay_seconds = load_config()

    if args.check:
        return run_check(api_key, model_name)

    if not args.dir:
        print("Error: --dir <path_to_daily_folder> is required unless using --check.", file=sys.stderr)
        return 2

    daily_dir = Path(args.dir).expanduser().resolve()
    if not daily_dir.is_dir():
        print(f"Error: Daily folder does not exist: {daily_dir}", file=sys.stderr)
        return 2

    if not shutil.which("ffmpeg"):
        print("Error: ffmpeg is required and was not found on PATH.", file=sys.stderr)
        return 1

    if not api_key or api_key == "your_new_key_here":
        print(f"Error: Set a valid GEMINI_API_KEY in {SCRIPT_DIR / '.env'} first.", file=sys.stderr)
        return 1

    tasks = discover_tasks(daily_dir)
    if args.only:
        target_id = normalize_post_id(args.only)
        tasks = [t for t in tasks if t.post_id.upper() == target_id]
        if not tasks:
            print(f"Error: POST_ID '{target_id}' not found in mapping files under {daily_dir}", file=sys.stderr)
            return 1

    if args.limit is not None and args.limit > 0:
        tasks = tasks[: args.limit]

    prepared_dir = daily_dir / "_prepared"
    cache_audio_dir = daily_dir / "_cache" / "audio"
    cache_srt_dir = daily_dir / "_cache" / "srt"
    prepared_dir.mkdir(parents=True, exist_ok=True)

    client = genai.Client(api_key=api_key)
    transcriber = LocalTranscriber(model_size="small") if args.auto_transcribe else None

    summary_rows: list[dict] = []
    total = len(tasks)
    api_calls_made = 0

    print(f"Processing {total} task(s) from {daily_dir} using model={model_name} (delay={delay_seconds}s)")

    for idx, task in enumerate(tasks, start=1):
        clip_dir = prepared_dir / task.post_id
        state_path = clip_dir / f"{task.post_id}_state.json"

        # 1. Check cached output
        if not args.force and is_clip_already_prepared(clip_dir, task.post_id):
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            print(f"[{idx}/{total}] {task.post_id} -> CACHED (skipped, use --force to rerun)")
            summary_rows.append(saved)
            continue

        # 2. Check raw MP4 availability
        if task.mp4_path is None or not task.mp4_path.is_file():
            print(f"[{idx}/{total}] {task.post_id} -> MISSING_VIDEO (no .mp4 found)")
            summary_rows.append(
                {
                    "post_id": task.post_id,
                    "status": "MISSING_VIDEO",
                    "matches_task": None,
                    "caption_mode": None,
                    "duration_sec": None,
                    "warnings": ["Raw .mp4 video file missing"],
                }
            )
            continue

        if task.mp4_path.stat().st_size == 0:
            print(f"[{idx}/{total}] {task.post_id} -> EMPTY_VIDEO (0-byte .mp4)")
            summary_rows.append(
                {
                    "post_id": task.post_id,
                    "status": "EMPTY_VIDEO",
                    "matches_task": None,
                    "caption_mode": None,
                    "duration_sec": None,
                    "warnings": [f"{task.mp4_path.name} is 0 bytes"],
                }
            )
            continue

        # Respect rate limit delay between consecutive API calls
        if api_calls_made > 0 and delay_seconds > 0:
            time.sleep(delay_seconds)

        t0 = time.monotonic()
        try:
            duration_sec = probe_duration_seconds(task.mp4_path)
            mp3_path = cache_audio_dir / f"{task.post_id}.mp3"
            extract_mp3_audio(task.mp4_path, mp3_path, force=args.force)

            raw_srt_text: Optional[str] = None
            srt_source = "Gemini audio-direct"
            if task.srt_path and task.srt_path.is_file():
                raw_srt_text = task.srt_path.read_text(encoding="utf-8", errors="replace")
                srt_source = f"Existing SRT ({task.srt_path.name})"
            elif transcriber is not None:
                auto_srt = cache_srt_dir / f"{task.post_id}.srt"
                transcriber.transcribe_to_srt(mp3_path, auto_srt)
                raw_srt_text = auto_srt.read_text(encoding="utf-8", errors="replace")
                srt_source = f"Auto-transcribed Whisper ({auto_srt.name})"

            result = call_gemini_for_clip(
                client=client,
                model_name=model_name,
                mp3_path=mp3_path,
                task=task,
                raw_srt_text=raw_srt_text,
                duration_sec=duration_sec,
            )
            api_calls_made += 1

            # Enforce strict Python post-processing rules
            clean_cues = normalize_srt_segments(result.srt_segments, duration_sec=duration_sec)
            hook_cues = normalize_srt_segments(result.hook_only_segments, duration_sec=duration_sec)
            result.cuts_right_to_left = sort_cuts_right_to_left(result.cuts_right_to_left)
            clean_note = sanitize_clickup_note(result.clickup_note_en)
            if "-" in clean_note:
                raise RuntimeError(f"Hyphen sanitization failed for {task.post_id}")

            clip_dir.mkdir(parents=True, exist_ok=True)
            (clip_dir / f"{task.post_id}_clean.srt").write_text(render_srt(clean_cues), encoding="utf-8")
            (clip_dir / f"{task.post_id}_hook_only.srt").write_text(render_srt(hook_cues), encoding="utf-8")
            (clip_dir / f"{task.post_id}_plan.md").write_text(
                build_plan_markdown(task, result, duration_sec, srt_source), encoding="utf-8"
            )
            (clip_dir / f"{task.post_id}_note.txt").write_text(clean_note + "\n", encoding="utf-8")

            elapsed = time.monotonic() - t0
            state_record = {
                "post_id": task.post_id,
                "status": "DONE",
                "matches_task": result.matches_task,
                "caption_mode": result.recommend_caption_mode,
                "duration_sec": duration_sec,
                "warnings": result.warnings,
                "elapsed_sec": round(elapsed, 1),
                "model": model_name,
                "processed_at": datetime.now().isoformat(timespec="seconds"),
            }
            state_path.write_text(json.dumps(state_record, ensure_ascii=False, indent=2), encoding="utf-8")
            summary_rows.append(state_record)

            warn_count = len(result.warnings)
            mismatch_tag = "" if result.matches_task else " [MISMATCH]"
            print(
                f"[{idx}/{total}] {task.post_id} -> DONE ({elapsed:.0f}s, {warn_count} warnings, {result.recommend_caption_mode}){mismatch_tag}"
            )
        except Exception as exc:
            elapsed = time.monotonic() - t0
            print(f"[{idx}/{total}] {task.post_id} -> ERROR ({elapsed:.0f}s): {exc}", file=sys.stderr)
            summary_rows.append(
                {
                    "post_id": task.post_id,
                    "status": "ERROR",
                    "matches_task": None,
                    "caption_mode": None,
                    "duration_sec": probe_duration_seconds(task.mp4_path),
                    "warnings": [str(exc)],
                }
            )

    summary_path = write_batch_summary(prepared_dir, summary_rows)
    print(f"Summary written to: {summary_path}")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Raselkhit standalone daily video batch prep automation (ffmpeg + google-genai)."
    )
    parser.add_argument("--dir", help="Path to the daily batch folder (containing mapping .md and Draft/*.mp4)")
    parser.add_argument("--only", help="Process only a single POST_ID (e.g., POST-12583)")
    parser.add_argument("--limit", type=int, help="Process only the first N matched clips")
    parser.add_argument("--force", action="store_true", help="Re-process clips even if outputs already exist")
    parser.add_argument("--auto-transcribe", action="store_true", help="Run local faster-whisper when .srt is missing")
    parser.add_argument("--check", action="store_true", help="Verify ffmpeg, .env API key, and list available models")
    return parser


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()
    return run_batch(args)


if __name__ == "__main__":
    raise SystemExit(main())
