"""
SRT Subtitle Extractor & Generator Engine for AudioMorph Studio.

Supports BOTH remote video URLs (YouTube, Twitch, Kick, TikTok, Instagram, X,
etc.) and local video/audio files via two extraction modes:

1. ``Smart (Fast Captions + AI Fallback)``:
   Probes URL captions via yt-dlp without downloading video/audio first,
   cleans/deduplicates YouTube rolling captions into strict non-overlapping SRT,
   and seamlessly falls back to audio-only AI Whisper transcription if unavailable.

2. ``Precision AI Whisper (100% Audio Sync)``:
   Downloads strictly the audio stream (``bestaudio``) for URLs, normalizes audio
   to 16kHz mono PCM WAV via bundled FFmpeg, and transcribes using hardware-aware
   ``faster-whisper`` (CUDA float16 -> CPU int8 + VAD), ``openai-whisper``, or an
   optional Cloud Whisper API (OpenAI / Groq / compatible).
"""

from __future__ import annotations

import ctypes
import gc
import html
import importlib.util
import json
import math
import mimetypes
import os
import re
import shutil
import site
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import uuid
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from core.ai_worker import check_ai_backend_available
from utils.config import DEFAULT_TERM_CORRECTIONS, get_ffmpeg_path, get_ffprobe_path
from utils.logger import get_logger
from utils.validators import detect_platform, is_valid_url, platform_display_name

log = get_logger(__name__)

_CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

MODE_SMART = "Smart (Fast Captions + AI Fallback)"
MODE_PRECISION = "Precision AI Whisper (100% Audio Sync)"

LANGUAGE_OPTIONS: dict[str, Optional[str]] = {
    "Auto-Detect": None,
    "English (en)": "en",
    "Arabic (ar)": "ar",
    "French (fr)": "fr",
    "Spanish (es)": "es",
    "German (de)": "de",
}

MODEL_OPTIONS: dict[str, str] = {
    "base (Fast)": "base",
    "small (Balanced)": "small",
    "medium": "medium",
    "large-v3 (Maximum Accuracy)": "large-v3",
}

WORDS_PER_BLOCK_OPTIONS: dict[str, int] = {
    "2 Words": 2,
    "3 Words": 3,
    "4 Words (Default)": 4,
    "5 Words": 5,
    "6 Words": 6,
    "Full Sentences": 0,
}

DEFAULT_WORDS_PER_BLOCK = 4
DEFAULT_CHUNK_SECONDS = 1800


class ExtractionCancelledError(Exception):
    """Raised when the user cancels an active subtitle extraction job."""


class NoTranscriptionBackendError(Exception):
    """Raised when audio transcription is needed but no local or cloud Whisper backend is ready."""


class SRTExtractionError(Exception):
    """Raised when subtitle extraction fails for an unrecoverable reason."""


@dataclass
class SRTExtractionResult:
    """Structured result returned after extracting or generating subtitles."""

    srt_text: str
    cues_count: int
    duration_sec: float
    source_label: str
    title: str = ""
    language: str = ""
    source_input: str = ""
    is_url: bool = False


class _ManagedTempDir:
    """Temporary directory wrapper resilient to delayed Windows handle release."""

    def __init__(self, prefix: str = "audiomorph_srt_") -> None:
        self.prefix = prefix
        self.path: str = ""

    def __enter__(self) -> str:
        self.path = tempfile.mkdtemp(prefix=self.prefix)
        return self.path

    def __exit__(self, _exc_type, _exc_val, _exc_tb) -> None:
        if self.path and os.path.isdir(self.path):
            shutil.rmtree(self.path, ignore_errors=True)


# ══════════════════════════════════════════════════════════════════════════════
#  Timestamp, URL & Subtitle Formatting Helpers
# ══════════════════════════════════════════════════════════════════════════════


def format_srt_timestamp(seconds: float) -> str:
    """Format float *seconds* as strict SRT ``HH:MM:SS,mmm``."""
    tot_ms = max(0, int(round(float(seconds) * 1000.0)))
    ms = tot_ms % 1000
    tot_s = tot_ms // 1000
    h = tot_s // 3600
    m = (tot_s % 3600) // 60
    s = tot_s % 60
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def format_duration_label(seconds: float) -> str:
    """Format *seconds* cleanly for metadata badges (``MM:SS`` or ``HH:MM:SS``)."""
    tot = max(0, int(round(float(seconds or 0.0))))
    h = tot // 3600
    m = (tot % 3600) // 60
    s = tot % 60
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def normalize_media_url(url: str) -> str:
    """
    Strip noisy playlist/timestamp query params from YouTube watch/short links
    when a single video ID is present so yt-dlp resolves a single video fast.
    """
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        host = parsed.netloc.lower()
        if "youtube.com" in host and parsed.path.rstrip("/") == "/watch":
            qs = parse_qs(parsed.query)
            vid = (qs.get("v") or [""])[0]
            if vid:
                clean_q = urlencode({"v": vid})
                return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", clean_q, ""))
        elif "youtu.be" in host:
            vid = parsed.path.strip("/").split("/")[0]
            if vid:
                return f"{parsed.scheme}://{parsed.netloc}/{vid}"
    except Exception:
        pass
    return raw


def resolve_language_code(language: Optional[str]) -> Optional[str]:
    """Normalize a UI language label or ISO code to ``en``/``ar``/... or ``None`` for auto."""
    val = (language or "").strip()
    if not val or val.lower() in ("auto", "auto-detect", "auto detect"):
        return None
    if val in LANGUAGE_OPTIONS:
        return LANGUAGE_OPTIONS[val]
    m = re.search(r"\(([a-z]{2,3})\)\s*$", val, re.IGNORECASE)
    if m:
        return m.group(1).lower()
    if re.fullmatch(r"[a-z]{2,3}", val.lower()):
        return val.lower()
    return None


def resolve_model_name(model_choice: Optional[str]) -> str:
    """Extract canonical Whisper model ID (e.g. ``small``, ``large-v3``) from UI label."""
    val = (model_choice or "").strip()
    if val in MODEL_OPTIONS:
        return MODEL_OPTIONS[val]
    first = val.split()[0].lower() if val else "small"
    if first in ("tiny", "base", "small", "medium", "large", "large-v2", "large-v3", "turbo"):
        return first
    return "small"


def resolve_words_per_block(choice: Any) -> int:
    """Resolve a UI label or integer into words-per-block (``0`` = Full Sentences)."""
    if choice is None:
        return DEFAULT_WORDS_PER_BLOCK
    if isinstance(choice, bool):
        return DEFAULT_WORDS_PER_BLOCK
    if isinstance(choice, int):
        return max(0, choice)
    s = str(choice).strip()
    if s in WORDS_PER_BLOCK_OPTIONS:
        return WORDS_PER_BLOCK_OPTIONS[s]
    if "full" in s.lower() or "sentence" in s.lower():
        return 0
    m = re.match(r"^(\d+)", s)
    if m:
        return max(0, int(m.group(1)))
    return DEFAULT_WORDS_PER_BLOCK


def clean_text(text: str, term_corrections: Optional[dict[str, str]] = None) -> str:
    """Clean extra whitespace and apply custom term corrections."""
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    if not cleaned:
        return ""
    corrections = term_corrections if term_corrections is not None else DEFAULT_TERM_CORRECTIONS
    for wrong, right in corrections.items():
        w = str(wrong or "").strip()
        if not w:
            continue
        cleaned = re.sub(rf"(?i)\b{re.escape(w)}\b", str(right), cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def group_words(words: list[Any], max_words: int = DEFAULT_WORDS_PER_BLOCK) -> list[list[Any]]:
    """
    Group word objects into ``max_words`` chunks, merging a lonely trailing
    single-word orphan into the previous block. When ``max_words <= 0``,
    returns all words in a single group.
    """
    if not words:
        return []
    if max_words <= 0:
        return [list(words)]
    groups = [list(words[i : i + max_words]) for i in range(0, len(words), max_words)]
    if len(groups) > 1 and len(groups[-1]) == 1:
        groups[-2].extend(groups.pop())
    return groups


def sanitize_srt_filename(name: str, max_len: int = 120) -> str:
    """Sanitize a media title or stem into a safe `.srt` filename stem."""
    raw = (name or "").strip()
    safe = re.sub(r'[\\/*?:"<>|]', "", raw)
    safe = re.sub(r"\s+", " ", safe).strip().rstrip(".")
    if not safe:
        safe = "subtitles"
    return safe[:max_len].strip() or "subtitles"


def resolve_srt_output_path(
    source: str,
    is_url: bool = False,
    title: str = "",
    default_output_folder: str = "",
) -> str:
    """
    Compute the target `<source_dir>/srt/<video_name>.srt` path.

    - Local file: ``<dirname(source)>/srt/<stem>.srt``
    - URL: ``<default_output_folder>/srt/<sanitized_title>.srt``
    """
    if not is_url and source:
        src_path = Path(source)
        srt_dir = src_path.parent / "srt"
        stem = sanitize_srt_filename(src_path.stem)
        return str(srt_dir / f"{stem}.srt")

    base_out = (default_output_folder or "").strip() or str(Path.home() / "Downloads")
    srt_dir = Path(base_out) / "srt"
    stem = sanitize_srt_filename(title or "subtitles")
    return str(srt_dir / f"{stem}.srt")


def save_srt_to_target(
    srt_text: str,
    source: str,
    is_url: bool = False,
    title: str = "",
    default_output_folder: str = "",
) -> str:
    """
    Ensure `<target_dir>/srt/` exists and write *srt_text* as UTF-8.
    Returns the full path of the saved `.srt` file.
    """
    target_path = resolve_srt_output_path(
        source=source,
        is_url=is_url,
        title=title,
        default_output_folder=default_output_folder,
    )
    os.makedirs(os.path.dirname(target_path), exist_ok=True)
    content = (srt_text or "").strip()
    if content:
        content += "\n"
    with open(target_path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return target_path


def _ts_groups_to_sec(h_str: Optional[str], m_str: str, s_str: str, ms_str: str) -> float:
    h = float(h_str.rstrip(":")) if h_str else 0.0
    m = float(m_str)
    s = float(s_str)
    ms = float(ms_str.ljust(3, "0")[:3]) / 1000.0
    return max(0.0, h * 3600.0 + m * 60.0 + s + ms)


_TIMECODE_LINE_RE = re.compile(
    r"(?:(\d{1,3}):)?(\d{1,2}):(\d{2})[,.](\d{1,3})\s*-->\s*(?:(\d{1,3}):)?(\d{1,2}):(\d{2})[,.](\d{1,3})"
)
_INLINE_TAG_RE = re.compile(r"<[^>]+>")
_ASS_OVERRIDE_RE = re.compile(r"\{[^}]+\}")
_SKIP_BLOCK_PREFIXES = ("WEBVTT", "NOTE", "STYLE", "REGION", "KIND:", "LANGUAGE:")


def _clean_caption_line(line: str) -> str:
    """Strip VTT inline timing tags, HTML formatting tags, ASS tags, and normalize spaces."""
    s = _INLINE_TAG_RE.sub("", line)
    s = _ASS_OVERRIDE_RE.sub("", s)
    s = html.unescape(s)
    s = s.replace("\u200b", "").replace("\ufeff", "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def parse_vtt_or_srt_cues(raw_text: str) -> list[dict]:
    """
    Parse raw SRT or WebVTT text into normalized cue dicts:
    ``{"start": float, "end": float, "lines": list[str]}``.
    """
    if not raw_text or not raw_text.strip():
        return []

    text = raw_text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n\s*\n", text.strip())
    parsed: list[dict] = []

    for blk in blocks:
        raw_lines = [ln.strip() for ln in blk.split("\n") if ln.strip()]
        if not raw_lines:
            continue

        # Skip VTT metadata/header blocks unless a timecode is present inside
        first_upper = raw_lines[0].upper()
        if any(first_upper.startswith(p) for p in _SKIP_BLOCK_PREFIXES) and not any(
            _TIMECODE_LINE_RE.search(ln) for ln in raw_lines
        ):
            continue

        tc_match = None
        tc_idx = -1
        for i, ln in enumerate(raw_lines):
            m = _TIMECODE_LINE_RE.search(ln)
            if m:
                tc_match = m
                tc_idx = i
                break

        if not tc_match:
            continue

        g = tc_match.groups()
        start_sec = _ts_groups_to_sec(g[0], g[1], g[2], g[3])
        end_sec = max(start_sec + 0.01, _ts_groups_to_sec(g[4], g[5], g[6], g[7]))

        cleaned_lines: list[str] = []
        for ln in raw_lines[tc_idx + 1 :]:
            cleaned = _clean_caption_line(ln)
            if not cleaned:
                continue
            if cleaned_lines and cleaned == cleaned_lines[-1]:
                continue
            cleaned_lines.append(cleaned)

        if cleaned_lines:
            parsed.append({"start": start_sec, "end": end_sec, "lines": cleaned_lines})

    return parsed


def _norm_cmp(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def deduplicate_and_build_srt(raw_cues: list[dict]) -> tuple[str, int, float]:
    """
    Deduplicate YouTube rolling-caption overlaps/duplicate blocks and render
    strict, monotonically non-overlapping SRT text.

    Accepts cues shaped as ``{"start": float, "end": float, "lines": list[str]}``
    or ``{"start": float, "end": float, "text": str}``.

    Returns ``(srt_text, cue_count, max_end_sec)``.
    """
    if not raw_cues:
        return "", 0, 0.0

    normalized_input: list[dict] = []
    for c in raw_cues:
        start = max(0.0, float(c.get("start", 0.0)))
        end = max(start + 0.01, float(c.get("end", start + 0.5)))
        lines = c.get("lines")
        if lines is None:
            raw_txt = str(c.get("text") or "")
            lines = [_clean_caption_line(ln) for ln in raw_txt.split("\n")]
        else:
            lines = [_clean_caption_line(str(ln)) for ln in lines]
        lines = [ln for ln in lines if ln]
        if lines:
            normalized_input.append({"start": start, "end": end, "lines": lines})

    if not normalized_input:
        return "", 0, 0.0

    normalized_input.sort(key=lambda x: (x["start"], x["end"]))

    deduped: list[dict] = []
    for cue in normalized_input:
        lines = list(cue["lines"])
        if not deduped:
            deduped.append({"start": cue["start"], "end": cue["end"], "lines": lines})
            continue

        prev = deduped[-1]
        prev_lines = prev["lines"]
        prev_full_cmp = _norm_cmp(" ".join(prev_lines))
        curr_full_cmp = _norm_cmp(" ".join(lines))

        # 1. Exact duplicate consecutive text (e.g. YouTube 10ms frozen bridge cue)
        if curr_full_cmp == prev_full_cmp:
            if cue["start"] <= prev["end"] + 0.35 or (cue["end"] - cue["start"]) <= 0.25:
                prev["end"] = max(prev["end"], cue["end"])
                continue

        # 2. Strip leading lines carried over verbatim from the previous rolling cue
        stripped_lines = list(lines)
        while stripped_lines and prev_lines:
            head_cmp = _norm_cmp(stripped_lines[0])
            if head_cmp == _norm_cmp(prev_lines[-1]) or head_cmp == prev_full_cmp:
                stripped_lines.pop(0)
            else:
                break

        # Also check if multiple leading lines match a suffix slice of prev_lines
        if len(stripped_lines) > 1 and len(prev_lines) > 1:
            max_overlap = min(len(prev_lines), len(stripped_lines))
            for k in range(max_overlap, 0, -1):
                if [_norm_cmp(x) for x in prev_lines[-k:]] == [_norm_cmp(x) for x in stripped_lines[:k]]:
                    stripped_lines = stripped_lines[k:]
                    break

        if not stripped_lines:
            # All lines were already emitted in prev (transition bridge cue)
            if cue["start"] <= prev["end"] + 0.35:
                prev["end"] = max(prev["end"], cue["end"])
            continue

        new_cmp = _norm_cmp(" ".join(stripped_lines))

        # 3. Progressive word-by-word expansion within the same rolling window
        if (
            cue["start"] <= prev["end"] + 0.08
            and len(new_cmp) > len(prev_full_cmp)
            and new_cmp.startswith(prev_full_cmp + " ")
            and (cue["end"] - prev["start"]) <= 7.0
        ):
            prev["lines"] = stripped_lines
            prev["end"] = max(prev["end"], cue["end"])
            continue

        # 4. Suffix containment: if prev already ends with the exact new line within tiny gap
        if (
            cue["start"] <= prev["end"] + 0.25
            and (cue["end"] - cue["start"]) <= 0.25
            and (prev_full_cmp.endswith(new_cmp) or new_cmp == _norm_cmp(prev_lines[-1]))
        ):
            prev["end"] = max(prev["end"], cue["end"])
            continue

        deduped.append({"start": cue["start"], "end": cue["end"], "lines": stripped_lines})

    # 5. Strict non-overlapping monotonic timestamp enforcement
    final_cues: list[dict] = []
    for item in deduped:
        text_body = "\n".join(item["lines"]).strip()
        if not text_body:
            continue

        start = round(max(0.0, item["start"]), 3)
        end = round(max(start + 0.10, item["end"]), 3)

        if final_cues:
            prev = final_cues[-1]
            if prev["end"] > start:
                # Clamp previous cue end to current start cleanly if prev retains >= 0.08s
                if start - prev["start"] >= 0.08:
                    prev["end"] = start
                else:
                    start = prev["end"]
                    end = max(round(start + 0.10, 3), end)

        final_cues.append({"start": start, "end": end, "text": text_body})

    if not final_cues:
        return "", 0, 0.0

    srt_blocks: list[str] = []
    for idx, c in enumerate(final_cues, start=1):
        ts_line = f"{format_srt_timestamp(c['start'])} --> {format_srt_timestamp(c['end'])}"
        srt_blocks.append(f"{idx}\n{ts_line}\n{c['text']}")

    srt_text = "\n\n".join(srt_blocks) + "\n"
    total_dur = max(c["end"] for c in final_cues)
    return srt_text, len(final_cues), total_dur


def sanitize_srt_text(raw_text: str) -> tuple[str, int, float]:
    """
    Parse any SRT or VTT text, clean tags & rolling caption duplicates, and
    return ``(clean_srt_text, cues_count, end_duration_sec)``.
    """
    cues = parse_vtt_or_srt_cues(raw_text)
    return deduplicate_and_build_srt(cues)


def apply_term_corrections_to_srt(
    srt_text: str,
    term_corrections: Optional[dict[str, str]] = None,
) -> str:
    """Apply `clean_text` term replacements to every cue line in an SRT string."""
    if not srt_text or not srt_text.strip() or not term_corrections:
        return srt_text
    cues = parse_vtt_or_srt_cues(srt_text)
    if not cues:
        return srt_text
    blocks: list[str] = []
    idx = 1
    for cue in cues:
        lines = [clean_text(ln, term_corrections) for ln in cue["lines"]]
        lines = [ln for ln in lines if ln]
        if not lines:
            continue
        ts_line = f"{format_srt_timestamp(cue['start'])} --> {format_srt_timestamp(cue['end'])}"
        blocks.append(f"{idx}\n{ts_line}\n" + "\n".join(lines))
        idx += 1
    return ("\n\n".join(blocks) + "\n") if blocks else ""


def count_srt_cues_and_duration(srt_text: str) -> tuple[int, float]:
    """Lightweight helper returning ``(cue_count, max_end_sec)`` from edited SRT text."""
    cues = parse_vtt_or_srt_cues(srt_text)
    if not cues:
        return 0, 0.0
    return len(cues), max(c["end"] for c in cues)


# ══════════════════════════════════════════════════════════════════════════════
#  Hardware, CUDA DLL Bootstrap & Model Cache Helpers
# ══════════════════════════════════════════════════════════════════════════════

_CUDA_BOOTSTRAP_LOCK = threading.Lock()
_CUDA_BOOTSTRAPPED = False
_DLL_DIR_HANDLES: list[Any] = []

_MODEL_CACHE_LOCK = threading.Lock()
_WHISPER_MODEL_CACHE: dict[tuple[str, str, str], Any] = {}

try:
    import onnxruntime  # type: ignore  # noqa: F401
    _HAS_ONNXRUNTIME = True
except Exception:
    _HAS_ONNXRUNTIME = False


def _candidate_cuda_bin_dirs() -> list[str]:
    """Return candidate directories containing NVIDIA CUDA runtime DLLs."""
    bin_dirs: list[str] = []
    seen_bins: set[str] = set()

    def _add_bin(path: Optional[str]) -> None:
        if not path or not os.path.isdir(path):
            return
        norm = os.path.normcase(os.path.abspath(path))
        if norm not in seen_bins:
            seen_bins.add(norm)
            bin_dirs.append(path)

    def _walk_nvidia(nv_dir: Optional[str]) -> None:
        if not nv_dir or not os.path.isdir(nv_dir):
            return
        for root, dirs, _files in os.walk(nv_dir):
            if "bin" in dirs:
                _add_bin(os.path.join(root, "bin"))

    # 1. PyInstaller frozen bundle directories (sys._MEIPASS and exe dir)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        _add_bin(os.path.join(meipass, "nvidia_bins"))
        _walk_nvidia(os.path.join(meipass, "nvidia"))
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        _add_bin(os.path.join(exe_dir, "nvidia_bins"))
        _add_bin(os.path.join(exe_dir, "_internal", "nvidia_bins"))

    # 2. Active Python environment site-packages/nvidia/**/bin
    nv_roots: list[str] = []
    seen_roots: set[str] = set()

    def _add_site_root(root_path: Optional[str]) -> None:
        if not root_path:
            return
        nv_dir = os.path.join(root_path, "nvidia")
        norm = os.path.normcase(os.path.abspath(nv_dir))
        if norm not in seen_roots and os.path.isdir(nv_dir):
            seen_roots.add(norm)
            nv_roots.append(nv_dir)

    try:
        for sp in site.getsitepackages():
            _add_site_root(sp)
    except Exception:
        pass

    _add_site_root(os.path.join(sys.prefix, "Lib", "site-packages"))

    if not nv_roots and not bin_dirs:
        try:
            _add_site_root(site.getusersitepackages())
        except Exception:
            pass

        for entry in sys.path:
            if entry and os.path.basename(entry.rstrip("\\/")).lower() == "site-packages":
                _add_site_root(entry)

    if not nv_roots and not bin_dirs:
        fallback_pkg = os.path.expandvars(
            r"%localappdata%\Packages\PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0\LocalCache\local-packages\Python313\site-packages"
        )
        _add_site_root(fallback_pkg)

    for nv_root in nv_roots:
        _walk_nvidia(nv_root)

    return bin_dirs


def bootstrap_cuda_dlls(force: bool = False) -> list[str]:
    """
    Scan frozen bundle (`sys._MEIPASS/nvidia_bins`) and `site-packages/nvidia/**/bin`
    for CUDA runtime DLLs (cuBLAS, cuDNN, NVRTC), add them to PATH +
    `os.add_dll_directory`, and preload them via `ctypes.CDLL` before importing
    `faster_whisper` / `ctranslate2`.
    """
    global _CUDA_BOOTSTRAPPED
    with _CUDA_BOOTSTRAP_LOCK:
        if _CUDA_BOOTSTRAPPED and not force:
            return []

        loaded_dirs: list[str] = []
        current_path = os.environ.get("PATH", "")

        for bin_dir in _candidate_cuda_bin_dirs():
            loaded_dirs.append(bin_dir)

            if bin_dir not in current_path.split(os.pathsep):
                current_path = bin_dir + os.pathsep + current_path
                os.environ["PATH"] = current_path

            if hasattr(os, "add_dll_directory"):
                try:
                    _DLL_DIR_HANDLES.append(os.add_dll_directory(bin_dir))
                except Exception:
                    pass

            for fname in os.listdir(bin_dir):
                if fname.lower().endswith(".dll"):
                    try:
                        ctypes.CDLL(os.path.join(bin_dir, fname))
                    except Exception:
                        pass

        _CUDA_BOOTSTRAPPED = True
        if loaded_dirs:
            log.info("Bootstrapped CUDA DLL directories: %s", loaded_dirs)
        return loaded_dirs


def get_cached_whisper_model(model_size: str, device: str, compute_type: str) -> tuple[Any, bool]:
    """
    Return ``(WhisperModel, from_cache)`` for ``(model_size, device, compute_type)``.
    Reuses the loaded model across batch items with zero reload overhead; evicts
    any prior different model key to protect 6 GB GPU VRAM.
    """
    bootstrap_cuda_dlls()
    from faster_whisper import WhisperModel  # type: ignore

    key = (model_size, device, compute_type)
    with _MODEL_CACHE_LOCK:
        cached = _WHISPER_MODEL_CACHE.get(key)
        if cached is not None:
            return cached, True

        # Evict any other cached model before loading a new configuration
        if _WHISPER_MODEL_CACHE:
            _WHISPER_MODEL_CACHE.clear()
            gc.collect()

        model = WhisperModel(model_size, device=device, compute_type=compute_type)
        _WHISPER_MODEL_CACHE[key] = model
        return model, False


def clear_whisper_model_cache() -> None:
    """Release any cached faster-whisper model from memory/VRAM."""
    with _MODEL_CACHE_LOCK:
        if _WHISPER_MODEL_CACHE:
            _WHISPER_MODEL_CACHE.clear()
            gc.collect()


def _is_cuda_available() -> bool:
    """Safely check whether CUDA GPU inference is available without crashing."""
    bootstrap_cuda_dlls()
    try:
        if importlib.util.find_spec("ctranslate2") is not None:
            import ctranslate2  # type: ignore

            if getattr(ctranslate2, "get_cuda_device_count", lambda: 0)() > 0:
                return True
    except Exception:
        pass

    try:
        if importlib.util.find_spec("torch") is not None:
            import torch  # type: ignore

            return bool(torch.cuda.is_available())
    except Exception:
        pass
    return False


def detect_whisper_backend(settings: Optional[dict] = None) -> tuple[str, str]:
    """
    Inspect which Whisper transcription backend will be used for audio-to-SRT.

    Returns ``(backend_id, human_label)``, where ``backend_id`` is one of:
    ``"faster-whisper"``, ``"openai-whisper"``, ``"cloud-api"``, or ``"none"``.
    """
    bootstrap_cuda_dlls()
    cfg = settings or {}
    api_key = (cfg.get("whisper_api_key") or "").strip()
    prefer_cloud = bool(cfg.get("whisper_prefer_cloud", False))

    if prefer_cloud and api_key:
        return "cloud-api", "Cloud Whisper API"

    if importlib.util.find_spec("faster_whisper") is not None:
        dev = "CUDA GPU" if _is_cuda_available() else "CPU"
        return "faster-whisper", f"faster-whisper ({dev})"

    ok_cli, _, _ = check_ai_backend_available("whisper", cli_name="whisper")
    if ok_cli:
        dev = "CUDA GPU" if _is_cuda_available() else "CPU"
        return "openai-whisper", f"OpenAI Whisper ({dev})"

    if api_key:
        return "cloud-api", "Cloud Whisper API"

    return "none", "Not Configured"


# ══════════════════════════════════════════════════════════════════════════════
#  Core Subtitle Extractor Class
# ══════════════════════════════════════════════════════════════════════════════


class SRTExtractor:
    """
    Thread-safe URL & local media SRT extractor with active subprocess tracking
    for responsive cancellation and strict temporary-file cleanup.
    """

    def __init__(self, settings: Optional[dict] = None) -> None:
        self.settings = dict(settings or {})
        self.ffmpeg_exe = get_ffmpeg_path()
        self.ffprobe_exe = get_ffprobe_path()
        self._cancel_event = threading.Event()
        self._proc_lock = threading.Lock()
        self._active_procs: list[subprocess.Popen] = []

    def cancel(self) -> None:
        """Signal cancellation and terminate any active subprocess immediately."""
        self._cancel_event.set()
        with self._proc_lock:
            for proc in list(self._active_procs):
                try:
                    proc.terminate()
                except Exception:
                    pass

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def _check_cancelled(self) -> None:
        if self._cancel_event.is_set():
            raise ExtractionCancelledError("Extraction cancelled by user.")

    def _track_proc(self, proc: subprocess.Popen) -> None:
        with self._proc_lock:
            self._active_procs.append(proc)

    def _untrack_proc(self, proc: subprocess.Popen) -> None:
        with self._proc_lock:
            if proc in self._active_procs:
                self._active_procs.remove(proc)

    @staticmethod
    def _emit(cb: Optional[Callable[[str, Optional[float]], None]], msg: str, pct: Optional[float] = None) -> None:
        if cb:
            try:
                cb(msg, pct)
            except Exception:
                pass

    # ── Public Entry Point ───────────────────────────────────────────────────

    def extract(
        self,
        source: str,
        is_url: Optional[bool] = None,
        mode: str = MODE_SMART,
        language: Optional[str] = "auto",
        model_size: str = "small",
        words_per_block: Optional[int] = None,
        chunk_seconds: Optional[int] = None,
        term_corrections: Optional[dict[str, str]] = None,
        progress_callback: Optional[Callable[[str, Optional[float]], None]] = None,
    ) -> SRTExtractionResult:
        """
        Extract clean SRT subtitles from *source* (URL or local media file).

        Raises ``ExtractionCancelledError``, ``NoTranscriptionBackendError``, or
        ``SRTExtractionError`` on failure.
        """
        self._cancel_event.clear()
        src = (source or "").strip()
        if not src:
            raise SRTExtractionError("No URL or media file provided.")

        url_mode = is_valid_url(src) if is_url is None else bool(is_url)
        lang_code = resolve_language_code(language)
        canonical_model = resolve_model_name(model_size)
        use_smart = (mode == MODE_SMART) or ("smart" in (mode or "").lower())

        wpb_raw = words_per_block if words_per_block is not None else self.settings.get("subtitle_words_per_block", DEFAULT_WORDS_PER_BLOCK)
        effective_wpb = resolve_words_per_block(wpb_raw)
        effective_chunk_sec = max(
            60,
            int(chunk_seconds if chunk_seconds is not None else (self.settings.get("subtitle_chunk_seconds") or DEFAULT_CHUNK_SECONDS)),
        )
        raw_corr = term_corrections if term_corrections is not None else self.settings.get("term_corrections", DEFAULT_TERM_CORRECTIONS)
        effective_corrections = dict(raw_corr) if isinstance(raw_corr, dict) else dict(DEFAULT_TERM_CORRECTIONS)

        with _ManagedTempDir(prefix="audiomorph_srt_work_") as work_dir:
            title = ""
            duration_hint = 0.0

            # ── URL Input Flow ─────────────────────────────────────────────
            if url_mode:
                clean_url = normalize_media_url(src)
                platform = platform_display_name(clean_url)
                self._emit(progress_callback, "Resolving stream...", 0.08)

                info = self._probe_url_info(clean_url)
                self._check_cancelled()

                title = (info.get("title") or Path(clean_url).name or "Stream_Subtitles").strip()
                duration_hint = float(info.get("duration") or 0.0)

                # Mode A: Try instant caption extraction first
                if use_smart:
                    cap_res = self._try_fetch_url_captions(
                        clean_url=clean_url,
                        info=info,
                        platform=platform,
                        lang_code=lang_code,
                        work_dir=work_dir,
                        progress_callback=progress_callback,
                    )
                    if cap_res is not None:
                        if effective_corrections:
                            cap_res.srt_text = apply_term_corrections_to_srt(cap_res.srt_text, effective_corrections)
                            cap_res.cues_count, cap_dur = count_srt_cues_and_duration(cap_res.srt_text)
                            if cap_dur > 0:
                                cap_res.duration_sec = cap_dur
                        cap_res.source_input = src
                        cap_res.is_url = True
                        if duration_hint > 0 and cap_res.duration_sec <= 0:
                            cap_res.duration_sec = duration_hint
                        return cap_res

                # Mode B (or Mode A fallback when no captions exist): audio-only download
                audio_path = self._download_url_audio_only(
                    clean_url=clean_url,
                    work_dir=work_dir,
                    progress_callback=progress_callback,
                )
                self._check_cancelled()
            else:
                if not os.path.isfile(src):
                    raise SRTExtractionError(f"File not found: {src}")
                title = Path(src).stem
                duration_hint = self._probe_local_duration(src)
                audio_path = src

            # ── Preferred Local GPU Pipeline: faster-whisper + 30m chunks ──
            api_key = (self.settings.get("whisper_api_key") or "").strip()
            prefer_cloud = bool(self.settings.get("whisper_prefer_cloud", False))
            if not (prefer_cloud and api_key) and importlib.util.find_spec("faster_whisper") is not None:
                self._emit(progress_callback, "Splitting audio into 16kHz mono chunks...", 0.45)
                chunks = self._split_to_16khz_wav_chunks(
                    input_path=audio_path,
                    work_dir=work_dir,
                    chunk_seconds=effective_chunk_sec,
                )
                self._check_cancelled()
                total_dur = sum(dur for _, dur in chunks) or duration_hint
                clean_srt, cues_count, srt_dur, backend_label, detected_lang = self._transcribe_faster_whisper_chunks(
                    chunks=chunks,
                    total_duration=total_dur,
                    lang_code=lang_code,
                    model_size=canonical_model,
                    words_per_block=effective_wpb,
                    term_corrections=effective_corrections,
                    progress_callback=progress_callback,
                )
                self._check_cancelled()
                return SRTExtractionResult(
                    srt_text=clean_srt,
                    cues_count=cues_count,
                    duration_sec=max(total_dur, srt_dur),
                    source_label=backend_label,
                    title=title,
                    language=detected_lang or (lang_code or "auto"),
                    source_input=src,
                    is_url=url_mode,
                )

            # ── Fallback Backends: Cloud API or OpenAI Whisper CLI ─────────
            self._emit(progress_callback, "Normalizing audio (16kHz mono WAV)...", 0.48)
            wav_path, wav_duration = self._normalize_to_16khz_wav(
                input_path=audio_path,
                work_dir=work_dir,
            )
            self._check_cancelled()
            total_dur = wav_duration or duration_hint

            raw_srt, backend_label, detected_lang = self._transcribe_wav(
                wav_path=wav_path,
                audio_duration=total_dur,
                lang_code=lang_code,
                model_size=canonical_model,
                work_dir=work_dir,
                progress_callback=progress_callback,
            )
            self._check_cancelled()

            self._emit(progress_callback, "Formatting clean SRT...", 0.96)
            clean_srt, cues_count, srt_dur = sanitize_srt_text(raw_srt)
            if effective_corrections and clean_srt:
                clean_srt = apply_term_corrections_to_srt(clean_srt, effective_corrections)
                cues_count, srt_dur = count_srt_cues_and_duration(clean_srt)

            return SRTExtractionResult(
                srt_text=clean_srt,
                cues_count=cues_count,
                duration_sec=max(total_dur, srt_dur),
                source_label=backend_label,
                title=title,
                language=detected_lang or (lang_code or "auto"),
                source_input=src,
                is_url=url_mode,
            )

    # ── URL Probing & Instant Caption Extraction ─────────────────────────────

    def _base_ydl_opts(self, url: str) -> dict:
        opts: dict = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "playlist_items": "1",
            "ffmpeg_location": os.path.dirname(self.ffmpeg_exe),
            "socket_timeout": 25,
            "js_runtimes": {"node": {}},
            "remote_components": ["ejs:github"],
        }
        platform = detect_platform(url)
        if platform == "kick":
            opts["http_headers"] = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                "Referer": "https://kick.com/",
            }
        elif platform == "twitter":
            opts["extractor_args"] = {"twitter": {"legacy_api": ["true"]}}
        return opts

    def _probe_url_info(self, clean_url: str) -> dict:
        import yt_dlp

        opts = {
            **self._base_ydl_opts(clean_url),
            "skip_download": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(clean_url, download=False)
                return info or {}
        except ExtractionCancelledError:
            raise
        except Exception as exc:
            log.warning("yt-dlp metadata probe warning for %s: %s", clean_url, exc)
            return {}

    @staticmethod
    def _is_translated_track(track_list: list) -> bool:
        for item in track_list or []:
            u = str((item or {}).get("url") or "")
            if "tlang=" in u:
                return True
        return False

    @classmethod
    def _pick_caption_key(
        cls,
        tracks_dict: dict,
        requested_lang: Optional[str],
        info_lang: Optional[str],
        allow_auto_translate: bool = True,
    ) -> Optional[str]:
        if not isinstance(tracks_dict, dict) or not tracks_dict:
            return None

        keys = [k for k in tracks_dict.keys() if k and k.lower() not in ("live_chat", "rechat")]
        if not keys:
            return None

        if requested_lang:
            req = requested_lang.lower()
            exact_candidates = [f"{req}-orig", req]
            for c in exact_candidates:
                for k in keys:
                    if k.lower() == c and (allow_auto_translate or not cls._is_translated_track(tracks_dict[k])):
                        return k
            for k in keys:
                if k.lower().startswith(f"{req}-") and (
                    allow_auto_translate or not cls._is_translated_track(tracks_dict[k])
                ):
                    return k
            return None

        # Auto-Detect requested: prefer native/original language track over translated spam
        for k in keys:
            if k.lower().endswith("-orig"):
                return k
        non_translated = [k for k in keys if not cls._is_translated_track(tracks_dict[k])]
        if info_lang:
            il = info_lang.lower()
            for k in non_translated:
                if k.lower() == il or k.lower().startswith(f"{il}-"):
                    return k
        if non_translated:
            for pref in ("en", "en-us", "en-gb"):
                for k in non_translated:
                    if k.lower() == pref:
                        return k
            return non_translated[0]

        if info_lang:
            il = info_lang.lower()
            for k in keys:
                if k.lower() == il or k.lower().startswith(f"{il}-"):
                    return k
        return "en" if "en" in keys else keys[0]

    def _try_fetch_url_captions(
        self,
        clean_url: str,
        info: dict,
        platform: str,
        lang_code: Optional[str],
        work_dir: str,
        progress_callback: Optional[Callable[[str, Optional[float]], None]],
    ) -> Optional[SRTExtractionResult]:
        manual_subs = info.get("subtitles") or {}
        auto_caps = info.get("automatic_captions") or {}
        info_lang = str(info.get("language") or "").strip() or None

        chosen_key: Optional[str] = None
        is_auto = False

        chosen_key = self._pick_caption_key(manual_subs, lang_code, info_lang, allow_auto_translate=True)
        if not chosen_key:
            # Prefer native ASR captions first; fall back to auto-translated track only if user explicitly asked
            chosen_key = self._pick_caption_key(auto_caps, lang_code, info_lang, allow_auto_translate=False)
            if not chosen_key and lang_code:
                chosen_key = self._pick_caption_key(auto_caps, lang_code, info_lang, allow_auto_translate=True)
            if chosen_key:
                is_auto = True

        if not chosen_key:
            return None

        self._emit(progress_callback, f"Downloading {chosen_key} captions (no video download)...", 0.45)
        self._check_cancelled()

        sub_dir = os.path.join(work_dir, "subs")
        os.makedirs(sub_dir, exist_ok=True)
        raw_sub_text: Optional[str] = None

        import yt_dlp

        ydl_opts = {
            **self._base_ydl_opts(clean_url),
            "skip_download": True,
            "writesubtitles": not is_auto,
            "writeautomaticsub": is_auto,
            "subtitleslangs": [chosen_key],
            "subtitlesformat": "srt/vtt/best",
            "outtmpl": os.path.join(sub_dir, "caption.%(ext)s"),
        }
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                self._check_cancelled()
                ydl.download([clean_url])

            sub_files = [
                os.path.join(sub_dir, fn)
                for fn in os.listdir(sub_dir)
                if fn.lower().endswith((".srt", ".vtt"))
            ]
            sub_files.sort(key=lambda p: (0 if p.lower().endswith(".srt") else 1, -os.path.getsize(p)))
            if sub_files:
                with open(sub_files[0], "r", encoding="utf-8", errors="replace") as fh:
                    raw_sub_text = fh.read()
        except ExtractionCancelledError:
            raise
        except Exception as exc:
            log.warning("yt-dlp subtitle fetch fallback to audio AI: %s", exc)
            return None

        if not raw_sub_text or not raw_sub_text.strip():
            return None

        self._check_cancelled()
        self._emit(progress_callback, "Formatting clean SRT...", 0.90)
        clean_srt, cues_count, srt_dur = sanitize_srt_text(raw_sub_text)
        if cues_count == 0:
            return None

        cap_type = "Auto-Captions" if is_auto else "Captions"
        source_label = f"{platform} {cap_type}"
        return SRTExtractionResult(
            srt_text=clean_srt,
            cues_count=cues_count,
            duration_sec=srt_dur,
            source_label=source_label,
            title=(info.get("title") or "Stream_Subtitles").strip(),
            language=chosen_key.replace("-orig", ""),
        )

    # ── Audio-Only URL Download ──────────────────────────────────────────────

    def _download_url_audio_only(
        self,
        clean_url: str,
        work_dir: str,
        progress_callback: Optional[Callable[[str, Optional[float]], None]],
    ) -> str:
        import yt_dlp

        audio_dir = os.path.join(work_dir, "audio_dl")
        os.makedirs(audio_dir, exist_ok=True)
        out_tpl = os.path.join(audio_dir, "audio_stream.%(ext)s")

        def _hook(d: dict) -> None:
            self._check_cancelled()
            status = d.get("status", "")
            if status == "downloading":
                dl_bytes = float(d.get("downloaded_bytes") or 0.0)
                tot_bytes = float(d.get("total_bytes") or d.get("total_bytes_estimate") or 0.0)
                dl_mb = dl_bytes / (1024.0 * 1024.0)
                if tot_bytes > 0:
                    ratio = min(1.0, max(0.0, dl_bytes / tot_bytes))
                    tot_mb = tot_bytes / (1024.0 * 1024.0)
                    msg = f"Downloading audio track ({dl_mb:.1f} / {tot_mb:.1f} MB)..."
                    pct = 0.14 + ratio * 0.30
                else:
                    msg = f"Downloading audio track ({dl_mb:.1f} MB)..."
                    pct = 0.25
                self._emit(progress_callback, msg, pct)
            elif status == "finished":
                self._emit(progress_callback, "Audio track ready for normalization...", 0.46)

        ydl_opts = {
            **self._base_ydl_opts(clean_url),
            "format": "bestaudio/best",
            "outtmpl": out_tpl,
            "noprogress": True,
            "progress_hooks": [_hook],
        }

        self._emit(progress_callback, "Downloading audio track...", 0.14)
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([clean_url])
        except ExtractionCancelledError:
            raise
        except Exception as exc:
            if self.is_cancelled():
                raise ExtractionCancelledError("Extraction cancelled by user.") from exc
            raise SRTExtractionError(f"Failed downloading audio stream: {exc}") from exc

        candidates = [
            os.path.join(audio_dir, fn)
            for fn in os.listdir(audio_dir)
            if os.path.isfile(os.path.join(audio_dir, fn)) and not fn.endswith(".part")
        ]
        if not candidates:
            raise SRTExtractionError("Audio stream download produced no media file.")
        candidates.sort(key=lambda p: os.path.getsize(p), reverse=True)
        return candidates[0]

    # ── FFmpeg Audio Normalization & Probing ─────────────────────────────────

    def _probe_local_duration(self, filepath: str) -> float:
        if not self.ffprobe_exe or not os.path.exists(self.ffprobe_exe):
            return 0.0
        cmd = [
            self.ffprobe_exe,
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            filepath,
        ]
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                creationflags=_CREATE_NO_WINDOW,
            )
            if res.returncode == 0 and res.stdout.strip():
                return max(0.0, float(res.stdout.strip().splitlines()[0]))
        except Exception:
            pass
        return 0.0

    def _run_popen_tracked(self, cmd: list[str], env: Optional[dict] = None) -> tuple[int, str]:
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_CREATE_NO_WINDOW,
        )
        self._track_proc(proc)
        tail: list[str] = []
        try:
            if proc.stdout:
                for line in proc.stdout:
                    if self.is_cancelled():
                        proc.terminate()
                        break
                    s = line.strip()
                    if s:
                        tail.append(s)
                        if len(tail) > 10:
                            tail.pop(0)
            proc.wait(timeout=3 if self.is_cancelled() else None)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        finally:
            self._untrack_proc(proc)
        return proc.returncode or 0, tail[-1] if tail else ""

    def _normalize_to_16khz_wav(self, input_path: str, work_dir: str) -> tuple[str, float]:
        if not os.path.exists(self.ffmpeg_exe):
            raise SRTExtractionError(f"Bundled FFmpeg binary not found: {self.ffmpeg_exe}")

        wav_path = os.path.join(work_dir, "normalized_16k_mono.wav")
        cmd = [
            self.ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-loglevel", "error",
            "-i", input_path,
            "-vn",
            "-ac", "1",
            "-ar", "16000",
            "-c:a", "pcm_s16le",
            wav_path,
        ]
        rc, err = self._run_popen_tracked(cmd)
        self._check_cancelled()
        if rc != 0 or not os.path.isfile(wav_path) or os.path.getsize(wav_path) < 64:
            raise SRTExtractionError(f"FFmpeg audio normalization failed: {err or f'exit {rc}'}")

        dur = 0.0
        try:
            with wave.open(wav_path, "rb") as wf:
                frames = wf.getnframes()
                rate = wf.getframerate() or 16000
                dur = frames / float(rate)
        except Exception:
            dur = self._probe_local_duration(wav_path)
        return wav_path, dur

    def _split_to_16khz_wav_chunks(
        self,
        input_path: str,
        work_dir: str,
        chunk_seconds: int = DEFAULT_CHUNK_SECONDS,
    ) -> list[tuple[str, float]]:
        """
        Split *input_path* via bundled FFmpeg into 16kHz mono `pcm_s16le` WAV
        chunks (default 30 min = 1800s per chunk). Returns ``[(chunk_path, duration_sec), ...]``.
        """
        if not os.path.exists(self.ffmpeg_exe):
            raise SRTExtractionError(f"Bundled FFmpeg binary not found: {self.ffmpeg_exe}")

        chunk_dir = os.path.join(work_dir, "whisper_chunks")
        os.makedirs(chunk_dir, exist_ok=True)
        pattern = os.path.join(chunk_dir, "chunk_%03d.wav")

        cmd = [
            self.ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-loglevel", "error",
            "-i", input_path,
            "-vn",
            "-f", "segment",
            "-segment_time", str(max(60, int(chunk_seconds))),
            "-ar", "16000",
            "-ac", "1",
            "-c:a", "pcm_s16le",
            pattern,
        ]
        rc, err = self._run_popen_tracked(cmd)
        self._check_cancelled()
        if rc != 0:
            raise SRTExtractionError(f"FFmpeg audio chunking failed: {err or f'exit {rc}'}")

        chunk_files = sorted(
            os.path.join(chunk_dir, fn)
            for fn in os.listdir(chunk_dir)
            if fn.lower().endswith(".wav")
        )
        if not chunk_files:
            raise SRTExtractionError("FFmpeg chunking produced no WAV audio chunks.")

        result: list[tuple[str, float]] = []
        for cp in chunk_files:
            if os.path.getsize(cp) < 44:
                continue
            dur = 0.0
            try:
                with wave.open(cp, "rb") as wf:
                    rate = wf.getframerate() or 16000
                    dur = wf.getnframes() / float(rate)
            except Exception:
                dur = self._probe_local_duration(cp)
            result.append((cp, max(0.0, dur)))

        if not result:
            raise SRTExtractionError("Audio stream contains no playable samples.")
        return result

    # ── Multi-Backend Speech-to-Text Dispatch ────────────────────────────────

    def _transcribe_wav(
        self,
        wav_path: str,
        audio_duration: float,
        lang_code: Optional[str],
        model_size: str,
        work_dir: str,
        progress_callback: Optional[Callable[[str, Optional[float]], None]],
    ) -> tuple[str, str, str]:
        """
        Transcribe 16kHz mono *wav_path* using the best available backend:
        1. faster-whisper (CUDA -> CPU int8 + VAD)
        2. openai-whisper (Python module / CLI)
        3. Optional Cloud Whisper API (OpenAI / Groq / custom)
        """
        api_key = (self.settings.get("whisper_api_key") or "").strip()
        prefer_cloud = bool(self.settings.get("whisper_prefer_cloud", False))

        if prefer_cloud and api_key:
            return self._transcribe_cloud_api(wav_path, audio_duration, lang_code, work_dir, progress_callback)

        if importlib.util.find_spec("faster_whisper") is not None:
            return self._transcribe_faster_whisper(
                wav_path, audio_duration, lang_code, model_size, progress_callback
            )

        ok_cli, cmd_prefix, _ = check_ai_backend_available("whisper", cli_name="whisper")
        if ok_cli and cmd_prefix:
            return self._transcribe_openai_whisper(
                wav_path, audio_duration, lang_code, model_size, cmd_prefix, work_dir, progress_callback
            )

        if api_key:
            return self._transcribe_cloud_api(wav_path, audio_duration, lang_code, work_dir, progress_callback)

        is_frozen = getattr(sys, "frozen", False)
        if is_frozen:
            notice = (
                "Offline Whisper AI libraries are not bundled in the standalone .exe.\n\n"
                "You have two fast ways to get 100% accurate SRT subtitles:\n"
                "1. For YouTube / captioned links: keep 'Smart Mode' selected for instant extraction.\n"
                "2. For any video or audio file: click 'Whisper API' (top right) and add an "
                "OpenAI (whisper-1) or Groq (whisper-large-v3-turbo) API key."
            )
        else:
            notice = (
                "No local Whisper engine or Cloud Whisper API key was found.\n\n"
                "Choose one of these options to transcribe audio:\n"
                "1. Install faster-whisper (recommended): pip install faster-whisper\n"
                "   or openai-whisper: pip install openai-whisper\n"
                "2. Or click 'Whisper API' (top right) to configure Groq / OpenAI Whisper."
            )
        raise NoTranscriptionBackendError(notice)

    def _load_faster_whisper_model(
        self,
        model_size: str,
        progress_callback: Optional[Callable[[str, Optional[float]], None]],
    ) -> tuple[Any, str]:
        """Load or retrieve cached WhisperModel (CUDA `int8_float16` -> CPU `int8` fallback)."""
        use_cuda = _is_cuda_available()
        if use_cuda:
            try:
                self._emit(progress_callback, f"Preparing faster-whisper ({model_size} • CUDA GPU)...", 0.49)
                model, from_cache = get_cached_whisper_model(model_size, "cuda", "int8_float16")
                if from_cache:
                    self._emit(progress_callback, f"Reusing cached GPU model ({model_size})...", 0.52)
                return model, "CUDA GPU"
            except Exception as gpu_exc:
                log.warning("faster-whisper CUDA init failed (%s); falling back to CPU int8.", gpu_exc)

        self._emit(progress_callback, f"Preparing faster-whisper ({model_size} • CPU)...", 0.49)
        model, from_cache = get_cached_whisper_model(model_size, "cpu", "int8")
        if from_cache:
            self._emit(progress_callback, f"Reusing cached CPU model ({model_size})...", 0.52)
        return model, "CPU"

    def _transcribe_faster_whisper_chunks(
        self,
        chunks: list[tuple[str, float]],
        total_duration: float,
        lang_code: Optional[str],
        model_size: str,
        words_per_block: int,
        term_corrections: Optional[dict[str, str]],
        progress_callback: Optional[Callable[[str, Optional[float]], None]],
    ) -> tuple[str, int, float, str, str]:
        """
        Transcribe chunked 16kHz mono WAV files using cached faster-whisper
        (`beam_size=5`, `vad_filter=True`, word-level grouping + orphan merge,
        monotonic timestamps, and `clean_text` term corrections).
        """
        model, device_label = self._load_faster_whisper_model(model_size, progress_callback)
        self._check_cancelled()

        num_chunks = len(chunks)
        srt_blocks: list[str] = []
        subtitle_index = 1
        prev_end = 0.0
        time_offset = 0.0
        detected_lang = ""
        use_word_ts = words_per_block > 0
        use_vad = bool(_HAS_ONNXRUNTIME)
        if not use_vad:
            log.warning("onnxruntime unavailable — running faster-whisper without Silero VAD filter.")

        for chunk_idx, (chunk_path, chunk_dur) in enumerate(chunks):
            self._check_cancelled()
            self._emit(
                progress_callback,
                f"Chunk {chunk_idx + 1}/{num_chunks} • Transcribing ({device_label})...",
                0.54 + (chunk_idx / max(1, num_chunks)) * 0.40,
            )

            kwargs: dict[str, Any] = {
                "beam_size": 5,
                "vad_filter": use_vad,
                "word_timestamps": use_word_ts,
            }
            if lang_code:
                kwargs["language"] = lang_code

            try:
                segments_iter, info = model.transcribe(chunk_path, **kwargs)
            except Exception as vad_exc:
                err_low = str(vad_exc).lower()
                if use_vad and ("onnxruntime" in err_low or "vad" in err_low or "silero" in err_low):
                    log.warning("VAD filter failed (%s); retrying with vad_filter=False.", vad_exc)
                    use_vad = False
                    kwargs["vad_filter"] = False
                    segments_iter, info = model.transcribe(chunk_path, **kwargs)
                else:
                    raise

            if not detected_lang:
                detected_lang = getattr(info, "language", "") or ""

            for segment in segments_iter:
                self._check_cancelled()
                words = list(segment.words) if (use_word_ts and getattr(segment, "words", None)) else []

                if words and use_word_ts:
                    for group in group_words(words, words_per_block):
                        raw_phrase = " ".join((w.word or "").strip() for w in group)
                        text = clean_text(raw_phrase, term_corrections)
                        if not text:
                            continue
                        start = max(prev_end, float(group[0].start) + time_offset)
                        end = max(start + 0.05, float(group[-1].end) + time_offset)
                        prev_end = end

                        ts_line = f"{format_srt_timestamp(start)} --> {format_srt_timestamp(end)}"
                        srt_blocks.append(f"{subtitle_index}\n{ts_line}\n{text}")
                        subtitle_index += 1
                else:
                    text = clean_text(segment.text or "", term_corrections)
                    if not text:
                        continue
                    start = max(prev_end, float(segment.start) + time_offset)
                    end = max(start + 0.05, float(segment.end) + time_offset)
                    prev_end = end

                    ts_line = f"{format_srt_timestamp(start)} --> {format_srt_timestamp(end)}"
                    srt_blocks.append(f"{subtitle_index}\n{ts_line}\n{text}")
                    subtitle_index += 1

                if total_duration > 0:
                    abs_pos = min(total_duration, time_offset + float(segment.end))
                    ratio = min(1.0, max(0.0, abs_pos / total_duration))
                    self._emit(
                        progress_callback,
                        f"Chunk {chunk_idx + 1}/{num_chunks} • Transcribing {int(ratio * 100)}%...",
                        0.54 + ratio * 0.42,
                    )

            time_offset += chunk_dur

        srt_text = ("\n\n".join(srt_blocks) + "\n") if srt_blocks else ""
        cues_count = subtitle_index - 1
        final_dur = max(prev_end, total_duration)
        return srt_text, cues_count, final_dur, f"faster-whisper ({device_label})", detected_lang or (lang_code or "auto")

    def _transcribe_faster_whisper(
        self,
        wav_path: str,
        audio_duration: float,
        lang_code: Optional[str],
        model_size: str,
        progress_callback: Optional[Callable[[str, Optional[float]], None]],
    ) -> tuple[str, str, str]:
        wpb = resolve_words_per_block(self.settings.get("subtitle_words_per_block", DEFAULT_WORDS_PER_BLOCK))
        corr = self.settings.get("term_corrections", DEFAULT_TERM_CORRECTIONS)
        srt_text, _, _, backend_label, det_lang = self._transcribe_faster_whisper_chunks(
            chunks=[(wav_path, audio_duration)],
            total_duration=audio_duration,
            lang_code=lang_code,
            model_size=model_size,
            words_per_block=wpb,
            term_corrections=corr if isinstance(corr, dict) else DEFAULT_TERM_CORRECTIONS,
            progress_callback=progress_callback,
        )
        return srt_text, backend_label, det_lang

    def _transcribe_openai_whisper(
        self,
        wav_path: str,
        audio_duration: float,
        lang_code: Optional[str],
        model_size: str,
        cmd_prefix: list[str],
        work_dir: str,
        progress_callback: Optional[Callable[[str, Optional[float]], None]],
    ) -> tuple[str, str, str]:
        use_cuda = _is_cuda_available()
        device = "cuda" if use_cuda else "cpu"
        device_label = "GPU" if use_cuda else "CPU"

        whisper_out = os.path.join(work_dir, "whisper_out")
        os.makedirs(whisper_out, exist_ok=True)

        env = os.environ.copy()
        env["PATH"] = f"{os.path.dirname(self.ffmpeg_exe)}{os.pathsep}{env.get('PATH', '')}"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"

        args = [
            wav_path,
            "--model", model_size,
            "--device", device,
            "--output_dir", whisper_out,
            "--output_format", "srt",
            "--verbose", "True",
        ]
        if not use_cuda:
            args.extend(["--fp16", "False"])
        if lang_code:
            args.extend(["--language", lang_code])

        cmd = [*cmd_prefix, *args]
        self._emit(progress_callback, f"Transcribing with {device_label} Whisper ({model_size})...", 0.54)

        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_CREATE_NO_WINDOW,
        )
        self._track_proc(proc)
        tail_lines: list[str] = []
        detected_lang = lang_code or ""
        ts_line_re = re.compile(r"-->\s*(?:(\d+):)?(\d{1,2}):(\d{2})[,.](\d{3})")

        try:
            if proc.stdout:
                for line in proc.stdout:
                    if self.is_cancelled():
                        proc.terminate()
                        break
                    s = line.strip()
                    if s:
                        tail_lines.append(s)
                        if len(tail_lines) > 12:
                            tail_lines.pop(0)
                    if s.lower().startswith("detected language:"):
                        detected_lang = s.split(":", 1)[1].strip()
                    m = ts_line_re.search(s)
                    if m and audio_duration > 0:
                        g = m.groups()
                        cur_sec = _ts_groups_to_sec(g[0], g[1], g[2], g[3])
                        ratio = min(1.0, max(0.0, cur_sec / audio_duration))
                        self._emit(
                            progress_callback,
                            f"Transcribing with {device_label} Whisper... {int(ratio * 100)}%",
                            0.55 + ratio * 0.39,
                        )
            proc.wait(timeout=3 if self.is_cancelled() else None)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        finally:
            self._untrack_proc(proc)

        self._check_cancelled()
        if proc.returncode != 0:
            err_tail = tail_lines[-1] if tail_lines else f"exit code {proc.returncode}"
            raise SRTExtractionError(f"OpenAI Whisper failed: {err_tail}")

        srt_files = [
            os.path.join(whisper_out, fn)
            for fn in os.listdir(whisper_out)
            if fn.lower().endswith(".srt")
        ]
        if not srt_files:
            raise SRTExtractionError("Whisper finished but generated no .srt file.")

        with open(srt_files[0], "r", encoding="utf-8", errors="replace") as fh:
            raw_srt = fh.read()
        return raw_srt, f"AI Whisper ({device_label})", detected_lang or "auto"

    def _transcribe_cloud_api(
        self,
        wav_path: str,
        audio_duration: float,
        lang_code: Optional[str],
        work_dir: str,
        progress_callback: Optional[Callable[[str, Optional[float]], None]],
    ) -> tuple[str, str, str]:
        api_key = (self.settings.get("whisper_api_key") or "").strip()
        endpoint = (self.settings.get("whisper_api_endpoint") or "https://api.openai.com/v1/audio/transcriptions").strip()
        api_model = (self.settings.get("whisper_api_model") or "whisper-1").strip()
        if not api_key:
            raise NoTranscriptionBackendError("Whisper API key is empty.")

        # Split WAV into <= 20-minute 64kbps mono MP3 chunks (~9.6 MB each, under 25 MB limit)
        chunk_sec = 1200.0
        total_dur = max(0.1, audio_duration or 1.0)
        num_chunks = max(1, int(math.ceil(total_dur / chunk_sec)))
        chunk_dir = os.path.join(work_dir, "cloud_chunks")
        os.makedirs(chunk_dir, exist_ok=True)

        all_cues: list[dict] = []
        detected_lang = lang_code or ""
        provider_tag = "Groq Whisper" if "groq.com" in endpoint.lower() else "Cloud Whisper API"

        for idx in range(num_chunks):
            self._check_cancelled()
            offset_sec = idx * chunk_sec
            chunk_mp3 = os.path.join(chunk_dir, f"chunk_{idx:03d}.mp3")

            self._emit(
                progress_callback,
                f"Preparing audio for {provider_tag} ({idx + 1}/{num_chunks})...",
                0.52 + (idx / num_chunks) * 0.10,
            )
            cmd = [
                self.ffmpeg_exe,
                "-y",
                "-hide_banner",
                "-loglevel", "error",
                "-ss", f"{offset_sec:.3f}",
                "-t", f"{chunk_sec:.3f}",
                "-i", wav_path,
                "-ac", "1",
                "-ar", "16000",
                "-b:a", "64k",
                "-c:a", "libmp3lame",
                chunk_mp3,
            ]
            rc, err = self._run_popen_tracked(cmd)
            self._check_cancelled()
            if rc != 0 or not os.path.isfile(chunk_mp3):
                raise SRTExtractionError(f"Failed encoding cloud upload chunk: {err}")

            self._emit(
                progress_callback,
                f"Transcribing via {provider_tag} ({idx + 1}/{num_chunks})...",
                0.62 + ((idx + 0.5) / num_chunks) * 0.30,
            )

            cues_chunk, chunk_lang = self._post_audio_chunk_whisper(
                endpoint=endpoint,
                api_key=api_key,
                api_model=api_model,
                chunk_path=chunk_mp3,
                lang_code=lang_code,
            )
            if chunk_lang and not detected_lang:
                detected_lang = chunk_lang
            for c in cues_chunk:
                c["start"] += offset_sec
                c["end"] += offset_sec
                all_cues.append(c)

        srt_text, _, _ = deduplicate_and_build_srt(all_cues)
        return srt_text, provider_tag, detected_lang or "auto"

    @staticmethod
    def _post_audio_chunk_whisper(
        endpoint: str,
        api_key: str,
        api_model: str,
        chunk_path: str,
        lang_code: Optional[str],
    ) -> tuple[list[dict], str]:
        with open(chunk_path, "rb") as fh:
            file_bytes = fh.read()

        def _send(resp_fmt: str) -> tuple[str, str]:
            boundary = f"----AudioMorphBoundary{uuid.uuid4().hex}"
            parts: list[bytes] = []

            def _add_field(name: str, value: str) -> None:
                parts.append(
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{value}\r\n".encode("utf-8")
                )

            _add_field("model", api_model)
            _add_field("response_format", resp_fmt)
            if lang_code:
                _add_field("language", lang_code)

            fname = os.path.basename(chunk_path)
            ctype = mimetypes.guess_type(fname)[0] or "audio/mpeg"
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{fname}"\r\n'
                f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
                + file_bytes
                + b"\r\n"
            )
            parts.append(f"--{boundary}--\r\n".encode("utf-8"))
            body = b"".join(parts)

            req = urllib.request.Request(
                endpoint,
                data=body,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=180) as resp:
                return resp.read().decode("utf-8", errors="replace"), resp.headers.get("Content-Type", "")

        try:
            raw_body, _ = _send("verbose_json")
        except urllib.error.HTTPError as http_err:
            err_txt = http_err.read().decode("utf-8", errors="replace")
            if http_err.code == 400 and "verbose_json" in err_txt.lower():
                try:
                    raw_body, _ = _send("srt")
                except urllib.error.HTTPError as retry_err:
                    r_txt = retry_err.read().decode("utf-8", errors="replace")
                    raise SRTExtractionError(f"Cloud Whisper API HTTP {retry_err.code}: {r_txt}") from retry_err
            else:
                raise SRTExtractionError(f"Cloud Whisper API HTTP {http_err.code}: {err_txt}") from http_err
        except Exception as exc:
            raise SRTExtractionError(f"Cloud Whisper API request failed: {exc}") from exc

        stripped = raw_body.strip()
        if stripped.startswith("{"):
            data = json.loads(stripped)
            segs = data.get("segments") or []
            det_lang = str(data.get("language") or "")
            cues: list[dict] = []
            for seg in segs:
                txt = str(seg.get("text") or "").strip()
                if txt:
                    cues.append({
                        "start": float(seg.get("start", 0.0)),
                        "end": float(seg.get("end", 0.0)),
                        "lines": [txt],
                    })
            if not cues and data.get("text"):
                cues.append({"start": 0.0, "end": 5.0, "lines": [str(data["text"]).strip()]})
            return cues, det_lang

        return parse_vtt_or_srt_cues(raw_body), ""
