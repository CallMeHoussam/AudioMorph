# Changelog

All notable changes to **AudioMorph Studio** are documented in this file.

## [v2.4.0] - 2026-12-18

### Added
- **Mode-Based AI Subtitles Studio (Obsidian Edition):** Replaced the mixed subtitle screen with a clean 3-card Entry Hub:
  1. **From Video URL** — Dedicated URL caption extraction & audio transcription workflow.
  2. **Local GPU Transcribe** — Dedicated multi-file `faster-whisper` (CUDA) batch transcription workflow.
  3. **AI Batch Correction (Raselkhit)** — Dedicated Raselkhit daily-folder batch automation view with `← Back to Modes` navigation.
- **AI Batch Correction (Raselkhit) Integration (`core/raselkhit_batch.py`, `gui/raselkhit_batch_view.py`):**
  - Reuses `batch_prepare.py` (Pydantic structured output, Darija/French/English prompt, FFmpeg 16kHz/40kbps extraction, Python SRT/ClickUp validators).
  - **Explorer-Style Preview Table:** Displays `.mp4` files with size, duration, `Raw .SRT` status badge, `Brief` match badge, processing state, and per-row selection checkboxes.
  - **Multi-Provider AI & Live `Check API`:** Supports Google Gemini (`google-genai` SDK with `AQ.` key support, default `gemini-3.5-flash-lite`), OpenAI, Anthropic, and Custom OpenAI-Compatible endpoints with live key validation and dynamic model list updates.
  - **SRT Save Modes:** Replace existing `.srt`, save alongside (`_clean` / `_edited`), or save to `_prepared/<POST_ID>/`.
  - **Granular Output Selector:** Independent checkboxes for Clean SRT, Hook-Only SRT, Edit Plan MD, ClickUp Note, and Batch Summary MD, plus `SRT Only` and `Select All` presets.
  - **Rate-Limit & Batch Controls:** Configurable delay between videos (default `4s`), `Skip already completed`, `Auto-transcribe missing .srt`, `Pause`/`Resume`/`Stop` controls, live progress bar, and toggleable log drawer.

### Fixed
- **Strict Row Checkbox Enforcement:** Unchecked rows in the Explorer table are now completely excluded from the batch runner and never processed, sent to Gemini, or marked `Done`.
- **Auto-Skip Missing `.srt` When Auto-Transcribe Is OFF:** Missing-`.srt` rows are automatically unchecked/skipped when `Auto-transcribe missing .srt` is disabled.
- **Capped `503 UNAVAILABLE` Retries:** Transient `503` errors are now capped at **max 3 attempts** with short exponential backoff to avoid inflating API request counts.
- **Frozen Packaging:** Bundled `google-genai`, `python-dotenv`, `pydantic`, `httpx`, and `core/_raselkhit_batch_prepare.py` in `AudioMorph.spec`.

---

## [v2.3.0] - 2026-12-05

### Added
- **GPU-Accelerated AI Subtitles (`faster-whisper` CUDA `int8_float16`)** with automatic NVIDIA CUDA DLL bootstrap, zero-reload GPU model caching, 30-minute FFmpeg WAV chunking, `Words / Block` (`-w`) grouping with orphan-word merging, custom `term_corrections` dictionary modal, and automatic `<source_dir>/srt/<name>.srt` export.
- **Frozen VAD Fix:** Bundled `onnxruntime`, `silero_vad_v6.onnx`, `ctranslate2`, and core CUDA DLLs in `AudioMorph.spec` with graceful `vad_filter=False` fallback.
