"""
AudioMorph — entry point.

Initializes structured logging, optionally triggers a background
yt-dlp update, then launches the CustomTkinter GUI.
"""

import sys
import os
import threading
import ctypes
ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("evoless.audiomorph.studio.2.4")
# Ensure the project root is on sys.path (for dev and frozen builds)
_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from utils.logger import setup_logging, get_logger  # noqa: E402

setup_logging()
log = get_logger("audiomorph")


def _try_update_ytdlp() -> None:
    """Best-effort background update of yt-dlp throttled to once every 7 days."""
    if getattr(sys, "frozen", False):
        log.info("Running as frozen app — skipping auto-update.")
        return

    try:
        import time
        from utils.config import load_settings, save_settings

        settings = load_settings()
        last_check = float(settings.get("last_ytdlp_check", 0.0) or 0.0)
        now = time.time()
        if now - last_check < 7 * 86400:
            log.debug("yt-dlp update check throttled (last checked %.1f days ago).", (now - last_check) / 86400.0)
            return

        import subprocess
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            creationflags=creationflags,
        )
        settings["last_ytdlp_check"] = now
        save_settings(settings)
        log.info("yt-dlp auto-update check completed.")
    except Exception as exc:
        log.debug("yt-dlp auto-update skipped: %s", exc)


def _run_subtitle_self_test(out_json: str, wav_path: str = "") -> int:
    """Headless diagnostic verifying frozen onnxruntime, silero_vad, and faster-whisper."""
    import json
    report: dict = {"frozen": getattr(sys, "frozen", False), "ok": False}
    try:
        import onnxruntime  # type: ignore
        import faster_whisper  # type: ignore
        import ctranslate2  # type: ignore
        import core.srt_extractor as se

        assets_dir = os.path.join(os.path.dirname(faster_whisper.__file__), "assets")
        vad_files = [fn for fn in os.listdir(assets_dir) if fn.endswith(".onnx")] if os.path.isdir(assets_dir) else []
        backend_id, backend_label = se.detect_whisper_backend({})
        report.update({
            "onnxruntime_version": getattr(onnxruntime, "__version__", ""),
            "has_onnxruntime_flag": bool(se._HAS_ONNXRUNTIME),
            "vad_assets": vad_files,
            "ctranslate2_version": getattr(ctranslate2, "__version__", ""),
            "cuda_available": se._is_cuda_available(),
            "backend_id": backend_id,
            "backend_label": backend_label,
        })
        if wav_path and os.path.isfile(wav_path):
            ext = se.SRTExtractor(settings={})
            res = ext.extract(
                source=wav_path,
                is_url=False,
                mode=se.MODE_PRECISION,
                language="en",
                model_size="medium",
                words_per_block=4,
            )
            report["transcribed_cues"] = res.cues_count
            report["transcribed_label"] = res.source_label
            report["transcribed_srt"] = res.srt_text
        report["ok"] = bool(se._HAS_ONNXRUNTIME and vad_files)
    except Exception as exc:
        report["error"] = repr(exc)
    with open(out_json, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
    return 0 if report.get("ok") else 1


def main() -> None:
    """Application entry point."""
    if "--self-test-subtitles" in sys.argv:
        idx = sys.argv.index("--self-test-subtitles")
        out_json = sys.argv[idx + 1] if idx + 1 < len(sys.argv) else "subtitle_selftest.json"
        wav_arg = sys.argv[idx + 2] if idx + 2 < len(sys.argv) else ""
        sys.exit(_run_subtitle_self_test(out_json, wav_arg))

    log.info("AudioMorph starting...")

    # Background yt-dlp update (fire-and-forget)
    threading.Thread(target=_try_update_ytdlp, daemon=True).start()

    try:
        from gui.app_window import AudioMorphApp
        app = AudioMorphApp()
        app.mainloop()
    except Exception:
        log.exception("Fatal error — AudioMorph is shutting down.")
        sys.exit(1)

    log.info("AudioMorph exited normally.")


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    main()