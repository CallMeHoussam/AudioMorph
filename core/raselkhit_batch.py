"""
Raselkhit AI Batch Correction engine wrapper for AudioMorph Studio.

Reuses the proven Raselkhit `batch_prepare.py` pipeline (Pydantic schema,
Darija/French/English SYSTEM_PROMPT, ffmpeg audio extraction, faster-whisper
fallback, and Python SRT/ClickUp validators) while adding:
- Explorer-style daily/Draft folder scanning (matching `.mp4`, `srt/`, `.md`)
- Multi-provider AI client & live `Check API` validation (Google Gemini native
  `google-genai` SDK for `AQ.` keys, plus OpenAI, Anthropic, Custom endpoints)
- Flexible SRT save modes (Replace, Alongside `_clean`/`_edited`, `_prepared/`)
- Granular per-output toggles and Pause/Resume/Stop batch runner
"""

from __future__ import annotations

import importlib.util
import json
import os
import random
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
from dotenv import dotenv_values

from core.srt_extractor import bootstrap_cuda_dlls
from utils.config import get_ffmpeg_path, get_ffprobe_path
from utils.logger import get_logger

log = get_logger(__name__)

RASELKHIT_SCRIPT_PATH = Path(
    r"c:\Users\Evoless\Documents\Ras lkhit\Full Project\December\raselkhit_automation\batch_prepare.py"
)
RASELKHIT_ENV_PATH = RASELKHIT_SCRIPT_PATH.parent / ".env"

PROVIDER_GEMINI = "Google Gemini"
PROVIDER_OPENAI = "OpenAI"
PROVIDER_ANTHROPIC = "Anthropic"
PROVIDER_CUSTOM = "Custom OpenAI-Compatible"

PROVIDER_OPTIONS: list[str] = [
    PROVIDER_GEMINI,
    PROVIDER_OPENAI,
    PROVIDER_ANTHROPIC,
    PROVIDER_CUSTOM,
]

DEFAULT_MODELS_BY_PROVIDER: dict[str, list[str]] = {
    PROVIDER_GEMINI: [
        "gemini-3.5-flash-lite",
        "gemini-2.5-flash",
        "gemini-2.5-pro",
        "gemini-2.0-flash",
    ],
    PROVIDER_OPENAI: [
        "gpt-4o-mini",
        "gpt-4o",
        "gpt-4.1-mini",
    ],
    PROVIDER_ANTHROPIC: [
        "claude-sonnet-4-20250514",
        "claude-3-5-haiku-latest",
    ],
    PROVIDER_CUSTOM: [
        "llama-3.3-70b-versatile",
        "deepseek-chat",
        "qwen2.5:14b",
    ],
}

_BP_MODULE_CACHE: Optional[Any] = None
_BP_LOAD_LOCK = threading.Lock()


def ensure_bundled_ffmpeg_on_path() -> None:
    """Ensure AudioMorph's bundled ffmpeg/ffprobe directory is on PATH."""
    dirs_to_add: list[str] = []
    for exe in (get_ffmpeg_path(), get_ffprobe_path()):
        if exe and os.path.exists(exe):
            parent = os.path.dirname(os.path.abspath(exe))
            if parent not in dirs_to_add:
                dirs_to_add.append(parent)
    if dirs_to_add:
        cur = os.environ.get("PATH", "")
        cur_parts = cur.split(os.pathsep) if cur else []
        for d in reversed(dirs_to_add):
            if d not in cur_parts:
                cur = d + os.pathsep + cur
        os.environ["PATH"] = cur


def get_batch_prepare_module() -> Any:
    """Load the user's `batch_prepare.py` directly when present, else bundled fallback."""
    global _BP_MODULE_CACHE
    with _BP_LOAD_LOCK:
        if _BP_MODULE_CACHE is not None:
            return _BP_MODULE_CACHE

        ensure_bundled_ffmpeg_on_path()
        if not getattr(sys, "frozen", False) and RASELKHIT_SCRIPT_PATH.is_file():
            spec = importlib.util.spec_from_file_location(
                "raselkhit_batch_prepare_live",
                str(RASELKHIT_SCRIPT_PATH),
            )
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = mod
                spec.loader.exec_module(mod)
                _BP_MODULE_CACHE = mod
                log.info("Loaded live Raselkhit batch_prepare.py from %s", RASELKHIT_SCRIPT_PATH)
                return mod

        import core._raselkhit_batch_prepare as bundled_mod

        _BP_MODULE_CACHE = bundled_mod
        log.info("Loaded bundled core._raselkhit_batch_prepare module")
        return bundled_mod


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------


@dataclass
class BatchVideoItem:
    item_id: str
    post_id: str
    title: str
    mp4_path: Path
    size_mb: float
    duration_sec: Optional[float] = None
    srt_path: Optional[Path] = None
    brief_text: str = ""
    brief_matched: bool = False
    brief_source: Optional[Path] = None
    selected: bool = True
    state: str = "Queued"  # Queued | Processing | Done | Error | Skipped
    status_detail: str = ""
    output_paths: list[str] = field(default_factory=list)


@dataclass
class RaselkhitOutputSelection:
    clean_srt: bool = True
    hook_srt: bool = False
    plan_md: bool = False
    clickup_note: bool = False
    batch_summary: bool = False


@dataclass
class RaselkhitBatchConfig:
    daily_dir: Path
    items: list[BatchVideoItem]
    provider: str = PROVIDER_GEMINI
    api_key: str = ""
    model_name: str = "gemini-3.5-flash-lite"
    custom_endpoint: str = "https://api.openai.com/v1/chat/completions"
    save_mode: str = "alongside"  # replace | alongside | prepared
    alongside_suffix: str = "clean"  # clean | edited
    delay_seconds: float = 4.0
    skip_completed: bool = True
    auto_transcribe: bool = True
    outputs: RaselkhitOutputSelection = field(default_factory=RaselkhitOutputSelection)


@dataclass
class ApiCheckResult:
    valid: bool
    message: str
    models: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Key Resolution & Live API Validation
# ---------------------------------------------------------------------------


def resolve_default_api_key(provider: str, settings: dict) -> str:
    """Return configured API key from settings, falling back to `.env` for Gemini."""
    stored = str(settings.get("raselkhit_api_key") or "").strip()
    if stored:
        return stored
    if provider == PROVIDER_GEMINI:
        if RASELKHIT_ENV_PATH.is_file():
            try:
                vals = dotenv_values(RASELKHIT_ENV_PATH)
                env_k = str(vals.get("GEMINI_API_KEY") or "").strip()
                if env_k and env_k != "your_new_key_here":
                    return env_k
            except Exception:
                pass
        env_k = os.getenv("GEMINI_API_KEY", "").strip()
        if env_k and env_k != "your_new_key_here":
            return env_k
    return ""


def check_api_key(
    provider: str,
    api_key: str,
    custom_endpoint: str = "",
) -> ApiCheckResult:
    """Validate API key live against the chosen provider and return available models."""
    key = (api_key or "").strip()
    if not key:
        return ApiCheckResult(valid=False, message="API key is empty.")

    if provider == PROVIDER_GEMINI:
        try:
            from google import genai  # type: ignore

            # Native google-genai SDK uses x-goog-api-key (supports AQ. Google AI Studio keys)
            client = genai.Client(api_key=key)
            models_iter = list(client.models.list())
            found: list[str] = []
            for m in models_iter:
                name = getattr(m, "name", "") or ""
                short = name.removeprefix("models/")
                lower = short.lower()
                actions = getattr(m, "supported_actions", None) or []
                supports_gen = (not actions) or ("generateContent" in actions)
                if supports_gen and "gemini" in lower and ("flash" in lower or "pro" in lower):
                    found.append(short)
            unique = sorted(set(found))
            # Keep gemini-3.5-flash-lite first if present or preserve defaults
            preferred = [m for m in DEFAULT_MODELS_BY_PROVIDER[PROVIDER_GEMINI] if m in unique]
            rest = [m for m in unique if m not in preferred]
            ordered = preferred + rest
            if not ordered:
                ordered = list(DEFAULT_MODELS_BY_PROVIDER[PROVIDER_GEMINI])
            return ApiCheckResult(
                valid=True,
                message=f"Valid • {len(unique)} Gemini models",
                models=ordered,
            )
        except Exception as exc:
            return ApiCheckResult(valid=False, message=f"Invalid or Expired: {exc}")

    if provider == PROVIDER_ANTHROPIC:
        try:
            with httpx.Client(timeout=15.0) as client:
                r = client.get(
                    "https://api.anthropic.com/v1/models",
                    headers={
                        "x-api-key": key,
                        "anthropic-version": "2023-06-01",
                    },
                )
            if r.status_code >= 400:
                return ApiCheckResult(valid=False, message=f"HTTP {r.status_code}: {r.text[:160]}")
            data = r.json()
            models = [m.get("id", "") for m in data.get("data", []) if m.get("id")]
            return ApiCheckResult(
                valid=True,
                message=f"Valid • {len(models)} Anthropic models",
                models=models or list(DEFAULT_MODELS_BY_PROVIDER[PROVIDER_ANTHROPIC]),
            )
        except Exception as exc:
            return ApiCheckResult(valid=False, message=f"Connection failed: {exc}")

    # OpenAI or Custom OpenAI-Compatible
    base_url = (
        "https://api.openai.com/v1/chat/completions"
        if provider == PROVIDER_OPENAI
        else (custom_endpoint or "https://api.openai.com/v1/chat/completions").strip()
    )
    models_url = re.sub(r"/chat/completions/?$", "/models", base_url.rstrip("/"))
    if models_url == base_url.rstrip("/"):
        models_url = base_url.rstrip("/") + "/models"

    try:
        with httpx.Client(timeout=15.0) as client:
            r = client.get(models_url, headers={"Authorization": f"Bearer {key}"})
        if r.status_code >= 400:
            return ApiCheckResult(valid=False, message=f"HTTP {r.status_code}: {r.text[:160]}")
        data = r.json()
        models = sorted({m.get("id", "") for m in data.get("data", []) if m.get("id")})
        fallback = DEFAULT_MODELS_BY_PROVIDER.get(provider, [])
        return ApiCheckResult(
            valid=True,
            message=f"Valid • {len(models)} models",
            models=models[:40] if models else list(fallback),
        )
    except Exception as exc:
        return ApiCheckResult(valid=False, message=f"Connection failed: {exc}")


# ---------------------------------------------------------------------------
# Folder Scanning (Explorer-Style Preview)
# ---------------------------------------------------------------------------

_GENERATED_SRT_SUFFIXES = ("_clean", "_edited", "_hook_only")


def scan_batch_folder(daily_dir: Path, probe_durations: bool = True) -> list[BatchVideoItem]:
    """
    Scan *daily_dir* (e.g. `16-12-26` or `Draft/`) for `.mp4` videos,
    matching raw `.srt` files (in `srt/`, root, Draft/, or `_cache/srt/`),
    and optional `Posts & Tasks Mapping*.md` briefs.
    """
    bp = get_batch_prepare_module()
    ensure_bundled_ffmpeg_on_path()

    daily_path = Path(daily_dir).expanduser().resolve()
    if not daily_path.is_dir():
        raise FileNotFoundError(f"Batch folder does not exist: {daily_path}")

    # 1. Optional Markdown task briefs
    tasks_by_id: dict[str, Any] = {}
    try:
        for md_file in bp.find_mapping_files(daily_path):
            for entry in bp.parse_tasks_from_markdown(md_file):
                tasks_by_id.setdefault(entry.post_id.upper(), entry)
    except Exception as exc:
        log.warning("Optional mapping parse warning in %s: %s", daily_path, exc)

    # 2. Index raw .srt and .mp4 files
    excluded = set(getattr(bp, "EXCLUDED_SCAN_DIRS", set()))
    post_re = bp.POST_ID_RE

    srt_by_post: dict[str, Path] = {}
    srt_by_stem: dict[str, Path] = {}
    mp4_files: list[Path] = []

    for root, dirs, files in os.walk(daily_path):
        dirs[:] = [d for d in dirs if d.lower() not in excluded]
        root_p = Path(root)
        for fname in sorted(files):
            fpath = root_p / fname
            ext = fpath.suffix.lower()
            if ext == ".mp4":
                mp4_files.append(fpath)
            elif ext == ".srt":
                stem_low = fpath.stem.casefold()
                if any(stem_low.endswith(suf) for suf in _GENERATED_SRT_SUFFIXES):
                    continue
                srt_by_stem.setdefault(stem_low, fpath)
                m = post_re.search(fpath.stem)
                if m:
                    pid = f"POST-{m.group(1)}".upper()
                    if pid not in srt_by_post or fpath.stem.upper() == pid:
                        srt_by_post[pid] = fpath

    # Also check _cache/srt for previously auto-transcribed raw SRTs
    cache_srt_dir = daily_path / "_cache" / "srt"
    if cache_srt_dir.is_dir():
        for fpath in sorted(cache_srt_dir.glob("*.srt")):
            stem_low = fpath.stem.casefold()
            srt_by_stem.setdefault(stem_low, fpath)
            m = post_re.search(fpath.stem)
            if m:
                pid = f"POST-{m.group(1)}".upper()
                srt_by_post.setdefault(pid, fpath)

    # Prefer Draft/ and exact POST-ID filenames when sorting
    mp4_files.sort(key=lambda p: (0 if "draft" in [x.lower() for x in p.parts] else 1, p.name.casefold()))

    items: list[BatchVideoItem] = []
    seen_paths: set[str] = set()
    for idx, mp4 in enumerate(mp4_files, start=1):
        norm = os.path.normcase(str(mp4))
        if norm in seen_paths:
            continue
        seen_paths.add(norm)

        m = post_re.search(mp4.stem)
        post_id = f"POST-{m.group(1)}".upper() if m else mp4.stem
        task_entry = tasks_by_id.get(post_id.upper())
        srt_match = srt_by_post.get(post_id.upper()) or srt_by_stem.get(mp4.stem.casefold())

        size_mb = round(mp4.stat().st_size / (1024 * 1024), 2) if mp4.is_file() else 0.0
        dur = bp.probe_duration_seconds(mp4) if probe_durations else None

        items.append(
            BatchVideoItem(
                item_id=f"{idx}_{post_id}_{mp4.stem[:16]}",
                post_id=post_id,
                title=task_entry.title if task_entry else mp4.stem,
                mp4_path=mp4,
                size_mb=size_mb,
                duration_sec=dur,
                srt_path=srt_match,
                brief_text=task_entry.brief if task_entry else "",
                brief_matched=task_entry is not None,
                brief_source=task_entry.source_file if task_entry else None,
                selected=True,
                state="Queued",
                status_detail="Ready",
            )
        )

    return items


# ---------------------------------------------------------------------------
# Output Path Resolution & Multi-Provider AI Dispatch
# ---------------------------------------------------------------------------


def _resolve_item_output_paths(
    item: BatchVideoItem,
    cfg: RaselkhitBatchConfig,
) -> dict[str, Path]:
    """Compute exact output file paths for a clip given `save_mode` and `alongside_suffix`."""
    daily_dir = cfg.daily_dir
    prepared_clip_dir = daily_dir / "_prepared" / item.post_id
    stem = item.mp4_path.stem

    if cfg.save_mode == "replace":
        clean_srt_path = item.srt_path if item.srt_path else (item.mp4_path.parent / "srt" / f"{stem}.srt")
        hook_srt_path = clean_srt_path.parent / f"{stem}_hook_only.srt"
    elif cfg.save_mode == "alongside":
        suffix = "edited" if cfg.alongside_suffix == "edited" else "clean"
        base_dir = item.srt_path.parent if item.srt_path else (item.mp4_path.parent / "srt")
        raw_stem = item.srt_path.stem if item.srt_path else stem
        clean_srt_path = base_dir / f"{raw_stem}_{suffix}.srt"
        hook_srt_path = base_dir / f"{raw_stem}_hook_only.srt"
    else:  # "prepared"
        clean_srt_path = prepared_clip_dir / f"{item.post_id}_clean.srt"
        hook_srt_path = prepared_clip_dir / f"{item.post_id}_hook_only.srt"

    return {
        "clean_srt": clean_srt_path,
        "hook_srt": hook_srt_path,
        "plan_md": prepared_clip_dir / f"{item.post_id}_plan.md",
        "clickup_note": prepared_clip_dir / f"{item.post_id}_note.txt",
        "state_json": prepared_clip_dir / f"{item.post_id}_state.json",
    }


def _are_selected_outputs_complete(
    paths: dict[str, Path],
    outputs: RaselkhitOutputSelection,
) -> bool:
    checks: list[Path] = []
    if outputs.clean_srt:
        checks.append(paths["clean_srt"])
    if outputs.hook_srt:
        checks.append(paths["hook_srt"])
    if outputs.plan_md:
        checks.append(paths["plan_md"])
    if outputs.clickup_note:
        checks.append(paths["clickup_note"])
    if outputs.batch_summary:
        checks.append(paths["state_json"])
    if not checks:
        return False
    return all(p.is_file() and p.stat().st_size > 0 for p in checks)


def _call_other_provider_for_clip(
    bp: Any,
    provider: str,
    api_key: str,
    model_name: str,
    custom_endpoint: str,
    task_entry: Any,
    raw_srt_text: Optional[str],
    duration_sec: Optional[float],
) -> Any:
    """Fallback AI call for OpenAI, Anthropic, or Custom OpenAI-Compatible endpoints."""
    dur_str = f"{duration_sec:.2f}s" if duration_sec else "unknown"
    srt_block = raw_srt_text.strip() if raw_srt_text else "[No SRT provided]"
    schema_hint = json.dumps(bp.ClipPrepResult.model_json_schema(), ensure_ascii=False)
    user_prompt = (
        f"POST_ID: {task_entry.post_id}\n"
        f"Task Title: {task_entry.title}\n"
        f"Raw Video Duration: {dur_str}\n\n"
        f"--- TASK BRIEF ---\n{task_entry.brief}\n\n"
        f"--- RAW SRT TIMING ANCHOR ---\n{srt_block}\n\n"
        "Return ONLY valid JSON matching this Pydantic schema (no markdown fences):\n"
        f"{schema_hint}"
    )

    max_attempts = 5
    for attempt in range(1, max_attempts + 1):
        try:
            if provider == PROVIDER_ANTHROPIC:
                with httpx.Client(timeout=180.0) as client:
                    r = client.post(
                        "https://api.anthropic.com/v1/messages",
                        headers={
                            "x-api-key": api_key,
                            "anthropic-version": "2023-06-01",
                            "content-type": "application/json",
                        },
                        json={
                            "model": model_name,
                            "max_tokens": 8192,
                            "temperature": 0.2,
                            "system": bp.SYSTEM_PROMPT,
                            "messages": [{"role": "user", "content": user_prompt}],
                        },
                    )
                if r.status_code in {429, 500, 502, 503, 529}:
                    raise httpx.HTTPStatusError(f"HTTP {r.status_code}: {r.text[:200]}", request=r.request, response=r)
                r.raise_for_status()
                text = r.json()["content"][0]["text"]
            else:
                endpoint = (
                    "https://api.openai.com/v1/chat/completions"
                    if provider == PROVIDER_OPENAI
                    else (custom_endpoint or "https://api.openai.com/v1/chat/completions").strip()
                )
                with httpx.Client(timeout=180.0) as client:
                    r = client.post(
                        endpoint,
                        headers={
                            "Authorization": f"Bearer {api_key}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "model": model_name,
                            "temperature": 0.2,
                            "response_format": {"type": "json_object"},
                            "messages": [
                                {"role": "system", "content": bp.SYSTEM_PROMPT},
                                {"role": "user", "content": user_prompt},
                            ],
                        },
                    )
                if r.status_code in {429, 500, 502, 503, 504}:
                    raise httpx.HTTPStatusError(f"HTTP {r.status_code}: {r.text[:200]}", request=r.request, response=r)
                r.raise_for_status()
                text = r.json()["choices"][0]["message"]["content"]

            cleaned = text.strip()
            if cleaned.startswith("```"):
                cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
            return bp.ClipPrepResult.model_validate_json(cleaned)
        except Exception as exc:
            msg = str(exc).lower()
            is_503 = ("503" in msg) or ("unavailable" in msg)
            effective_max = 3 if is_503 else max_attempts
            retryable = any(tok in msg for tok in ("429", "500", "502", "503", "504", "rate", "timeout", "unavailable"))
            if attempt >= effective_max or not retryable:
                raise
            backoff = (
                min(12.0, (2 ** attempt) * 1.5) + random.uniform(0.2, 0.8)
                if is_503
                else min(60.0, (2 ** attempt) * 2.5) + random.uniform(0.5, 2.0)
            )
            time.sleep(backoff)

    raise RuntimeError("Unreachable AI provider retry loop exit")


def _call_gemini_for_clip_capped(
    bp: Any,
    client: Any,
    model_name: str,
    mp3_path: Path,
    task_entry: Any,
    raw_srt_text: Optional[str],
    duration_sec: Optional[float],
) -> Any:
    """
    Call Gemini reusing `batch_prepare.py`'s prompt/schema/inline-upload rules,
    while strictly capping transient 503 UNAVAILABLE errors to max 3 attempts.
    """
    from google.genai import types  # type: ignore

    duration_str = f"{duration_sec:.2f}s" if duration_sec else "unknown"
    srt_block = raw_srt_text.strip() if raw_srt_text else "[No pre-existing SRT — transcribe directly from audio]"
    user_prompt = (
        f"POST_ID: {task_entry.post_id}\n"
        f"Task Title: {task_entry.title}\n"
        f"Raw Video Duration: {duration_str}\n\n"
        f"--- TASK BRIEF ---\n{task_entry.brief}\n\n"
        f"--- RAW SRT TIMING ANCHOR ---\n{srt_block}\n\n"
        "Listen carefully to the attached MP3 audio and generate the complete structured editing & caption plan."
    )

    inline_limit = int(getattr(bp, "INLINE_AUDIO_LIMIT_BYTES", 15 * 1024 * 1024))
    file_size = mp3_path.stat().st_size
    uploaded_file = None

    try:
        if file_size < inline_limit:
            audio_part = types.Part.from_bytes(
                data=mp3_path.read_bytes(),
                mime_type="audio/mpeg",
            )
        else:
            uploaded_file = client.files.upload(file=str(mp3_path))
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
                        system_instruction=bp.SYSTEM_PROMPT,
                        response_mime_type="application/json",
                        response_schema=bp.ClipPrepResult,
                        temperature=0.2,
                    ),
                )
                if getattr(response, "parsed", None) is not None and isinstance(response.parsed, bp.ClipPrepResult):
                    return response.parsed
                if response.text:
                    return bp.ClipPrepResult.model_validate_json(response.text)
                raise RuntimeError("Gemini returned an empty response body.")
            except Exception as exc:
                msg_low = str(exc).lower()
                is_503 = ("503" in msg_low) or ("unavailable" in msg_low)
                effective_max = 3 if is_503 else max_attempts
                retryable = is_503 or bp.is_retryable_api_error(exc)
                if attempt >= effective_max or not retryable:
                    raise
                backoff = (
                    min(12.0, (2 ** attempt) * 1.5) + random.uniform(0.2, 0.8)
                    if is_503
                    else min(60.0, (2 ** attempt) * 2.5) + random.uniform(0.5, 2.0)
                )
                log.warning(
                    "Transient Gemini error (%s/%s) for %s: %s — retrying in %.1fs",
                    attempt, effective_max - 1, task_entry.post_id, exc, backoff,
                )
                time.sleep(backoff)

        raise RuntimeError("Unreachable Gemini retry loop exit")
    finally:
        if uploaded_file is not None and getattr(uploaded_file, "name", None):
            try:
                client.files.delete(name=uploaded_file.name)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Background Batch Runner (with Pause / Stop & Callbacks)
# ---------------------------------------------------------------------------


class RaselkhitBatchRunner:
    """Thread-safe batch runner wrapping `batch_prepare.py` with Pause/Stop control."""

    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()  # set = not paused

    def pause(self) -> None:
        self._pause_event.clear()

    def resume(self) -> None:
        self._pause_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._pause_event.set()

    @property
    def is_paused(self) -> bool:
        return not self._pause_event.is_set()

    @property
    def is_stopped(self) -> bool:
        return self._stop_event.is_set()

    def _wait_if_paused(self) -> bool:
        """Block while paused; return True if stopped."""
        while not self._pause_event.is_set():
            if self._stop_event.is_set():
                return True
            time.sleep(0.2)
        return self._stop_event.is_set()

    def _sleep_interruptible(self, seconds: float) -> bool:
        """Sleep up to *seconds* in 0.2s slices; return True if stopped."""
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            if self._wait_if_paused():
                return True
            time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
        return self._stop_event.is_set()

    def run(
        self,
        cfg: RaselkhitBatchConfig,
        on_log: Callable[[str], None],
        on_item_update: Callable[[str, str, str], None],
        on_progress: Callable[[int, int, str], None],
    ) -> tuple[int, int, int, Optional[Path]]:
        """
        Execute the batch sequentially.
        Returns ``(done_count, skipped_count, error_count, summary_path_or_none)``.
        """
        bp = get_batch_prepare_module()
        ensure_bundled_ffmpeg_on_path()

        selected_items = [it for it in cfg.items if it.selected]
        total = len(selected_items)
        if total == 0:
            on_log("No videos selected in batch.")
            return 0, 0, 0, None

        prepared_dir = cfg.daily_dir / "_prepared"
        cache_audio_dir = cfg.daily_dir / "_cache" / "audio"
        cache_srt_dir = cfg.daily_dir / "_cache" / "srt"

        client = None
        if cfg.provider == PROVIDER_GEMINI:
            from google import genai  # type: ignore

            client = genai.Client(api_key=cfg.api_key)

        transcriber = None
        if cfg.auto_transcribe:
            bootstrap_cuda_dlls()
            transcriber = bp.LocalTranscriber(model_size="small")

        done_count = 0
        skipped_count = 0
        error_count = 0
        api_calls_made = 0
        summary_rows: list[dict] = []

        on_log(
            f"Starting Raselkhit batch: {total} clip(s) | provider={cfg.provider} | "
            f"model={cfg.model_name} | save_mode={cfg.save_mode} | delay={cfg.delay_seconds}s"
        )

        for idx, item in enumerate(selected_items, start=1):
            if self._wait_if_paused():
                on_log("Batch stopped by user.")
                break

            on_progress(idx, total, f"[{idx}/{total}] {item.post_id}")
            paths = _resolve_item_output_paths(item, cfg)

            # 1. Skip completed check
            if cfg.skip_completed and _are_selected_outputs_complete(paths, cfg.outputs):
                skipped_count += 1
                on_item_update(item.item_id, "Skipped", "Outputs already exist")
                on_log(f"[{idx}/{total}] {item.post_id} -> Skipped (already exists)")
                if paths["state_json"].is_file():
                    try:
                        summary_rows.append(json.loads(paths["state_json"].read_text(encoding="utf-8")))
                    except Exception:
                        pass
                continue

            # 2. Skip missing .srt when auto-transcribe is OFF
            has_raw_srt = bool(item.srt_path and item.srt_path.is_file())
            if not cfg.auto_transcribe and not has_raw_srt:
                skipped_count += 1
                on_item_update(item.item_id, "Skipped", "No .srt (auto-transcribe OFF)")
                on_log(f"[{idx}/{total}] {item.post_id} -> Skipped (missing .srt and auto-transcribe is OFF)")
                continue

            # 3. Validate video file
            if not item.mp4_path.is_file() or item.mp4_path.stat().st_size == 0:
                error_count += 1
                on_item_update(item.item_id, "Error", "Missing or empty MP4")
                on_log(f"[{idx}/{total}] {item.post_id} -> Error (missing or empty .mp4)")
                summary_rows.append(
                    {
                        "post_id": item.post_id,
                        "status": "ERROR",
                        "matches_task": None,
                        "caption_mode": None,
                        "duration_sec": item.duration_sec,
                        "warnings": ["Raw .mp4 missing or 0 bytes"],
                    }
                )
                continue

            # 3. Rate-limit delay between API calls
            if api_calls_made > 0 and cfg.delay_seconds > 0:
                on_item_update(item.item_id, "Processing", f"Rate-limit wait ({cfg.delay_seconds:.0f}s)…")
                if self._sleep_interruptible(cfg.delay_seconds):
                    on_log("Batch stopped during rate-limit delay.")
                    break

            on_item_update(item.item_id, "Processing", "Extracting audio & running AI…")
            t0 = time.monotonic()

            try:
                duration_sec = item.duration_sec or bp.probe_duration_seconds(item.mp4_path)
                mp3_path = cache_audio_dir / f"{item.post_id}.mp3"
                bp.extract_mp3_audio(item.mp4_path, mp3_path, force=not cfg.skip_completed)

                raw_srt_text: Optional[str] = None
                srt_source = "Gemini audio-direct"
                if item.srt_path and item.srt_path.is_file():
                    raw_srt_text = item.srt_path.read_text(encoding="utf-8", errors="replace")
                    srt_source = f"Existing SRT ({item.srt_path.name})"
                elif transcriber is not None:
                    on_item_update(item.item_id, "Processing", "Auto-transcribing raw SRT (Whisper)…")
                    auto_srt = cache_srt_dir / f"{item.post_id}.srt"
                    transcriber.transcribe_to_srt(mp3_path, auto_srt)
                    raw_srt_text = auto_srt.read_text(encoding="utf-8", errors="replace")
                    srt_source = f"Auto-transcribed Whisper ({auto_srt.name})"

                brief = item.brief_text or (
                    f"No external mapping brief matched for {item.post_id}. "
                    "Listen carefully to the audio, correct transcription errors, and follow all Raselkhit rules."
                )
                task_entry = bp.TaskEntry(
                    post_id=item.post_id,
                    title=item.title,
                    brief=brief,
                    source_file=item.brief_source or item.mp4_path,
                    mp4_path=item.mp4_path,
                    srt_path=item.srt_path,
                )

                on_item_update(item.item_id, "Processing", f"Calling {cfg.provider} ({cfg.model_name})…")
                if cfg.provider == PROVIDER_GEMINI:
                    result = _call_gemini_for_clip_capped(
                        bp=bp,
                        client=client,
                        model_name=cfg.model_name,
                        mp3_path=mp3_path,
                        task_entry=task_entry,
                        raw_srt_text=raw_srt_text,
                        duration_sec=duration_sec,
                    )
                else:
                    result = _call_other_provider_for_clip(
                        bp=bp,
                        provider=cfg.provider,
                        api_key=cfg.api_key,
                        model_name=cfg.model_name,
                        custom_endpoint=cfg.custom_endpoint,
                        task_entry=task_entry,
                        raw_srt_text=raw_srt_text,
                        duration_sec=duration_sec,
                    )
                api_calls_made += 1

                # Enforce Raselkhit Python post-processing validators
                clean_cues = bp.normalize_srt_segments(result.srt_segments, duration_sec=duration_sec)
                hook_cues = bp.normalize_srt_segments(result.hook_only_segments, duration_sec=duration_sec)
                result.cuts_right_to_left = bp.sort_cuts_right_to_left(result.cuts_right_to_left)
                clean_note = bp.sanitize_clickup_note(result.clickup_note_en)

                written_files: list[str] = []
                if cfg.outputs.clean_srt:
                    paths["clean_srt"].parent.mkdir(parents=True, exist_ok=True)
                    paths["clean_srt"].write_text(bp.render_srt(clean_cues), encoding="utf-8")
                    written_files.append(paths["clean_srt"].name)
                if cfg.outputs.hook_srt:
                    paths["hook_srt"].parent.mkdir(parents=True, exist_ok=True)
                    paths["hook_srt"].write_text(bp.render_srt(hook_cues), encoding="utf-8")
                    written_files.append(paths["hook_srt"].name)
                if cfg.outputs.plan_md:
                    paths["plan_md"].parent.mkdir(parents=True, exist_ok=True)
                    paths["plan_md"].write_text(
                        bp.build_plan_markdown(task_entry, result, duration_sec, srt_source),
                        encoding="utf-8",
                    )
                    written_files.append(paths["plan_md"].name)
                if cfg.outputs.clickup_note:
                    paths["clickup_note"].parent.mkdir(parents=True, exist_ok=True)
                    paths["clickup_note"].write_text(clean_note + "\n", encoding="utf-8")
                    written_files.append(paths["clickup_note"].name)

                elapsed = time.monotonic() - t0
                state_record = {
                    "post_id": item.post_id,
                    "status": "DONE",
                    "matches_task": result.matches_task,
                    "caption_mode": result.recommend_caption_mode,
                    "duration_sec": duration_sec,
                    "warnings": result.warnings,
                    "elapsed_sec": round(elapsed, 1),
                    "model": cfg.model_name,
                    "processed_at": datetime.now().isoformat(timespec="seconds"),
                }
                if cfg.outputs.batch_summary:
                    paths["state_json"].parent.mkdir(parents=True, exist_ok=True)
                    paths["state_json"].write_text(
                        json.dumps(state_record, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                summary_rows.append(state_record)

                done_count += 1
                item.output_paths = written_files
                warn_tag = f" ({len(result.warnings)} warn)" if result.warnings else ""
                on_item_update(item.item_id, "Done", f"{elapsed:.0f}s • {result.recommend_caption_mode}{warn_tag}")
                on_log(
                    f"[{idx}/{total}] {item.post_id} -> DONE in {elapsed:.1f}s | saved: {', '.join(written_files) or 'state only'}"
                )
            except Exception as exc:
                error_count += 1
                elapsed = time.monotonic() - t0
                on_item_update(item.item_id, "Error", str(exc)[:60])
                on_log(f"[{idx}/{total}] {item.post_id} -> ERROR ({elapsed:.1f}s): {exc}")
                summary_rows.append(
                    {
                        "post_id": item.post_id,
                        "status": "ERROR",
                        "matches_task": None,
                        "caption_mode": None,
                        "duration_sec": item.duration_sec,
                        "warnings": [str(exc)],
                    }
                )

        summary_path: Optional[Path] = None
        if cfg.outputs.batch_summary and summary_rows:
            prepared_dir.mkdir(parents=True, exist_ok=True)
            summary_path = bp.write_batch_summary(prepared_dir, summary_rows)
            on_log(f"Batch summary written: {summary_path}")

        return done_count, skipped_count, error_count, summary_path
