"""
AI Subtitles Studio — Mode-Based Workspace (Obsidian Edition).

Entry Hub presents 3 uncluttered workflows:
1. From Video URL       — Extract/generate SRT captions from YouTube, TikTok, Instagram, X, Kick.
2. Local GPU Transcribe — Batch transcribe local video/audio files via faster-whisper (CUDA).
3. AI Batch Correction  — Raselkhit daily-folder matching, multi-provider AI correction & planning.
"""

from __future__ import annotations

import copy
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Callable, Optional

import customtkinter as ctk

from core.srt_extractor import (
    DEFAULT_WORDS_PER_BLOCK,
    LANGUAGE_OPTIONS,
    MODE_PRECISION,
    MODE_SMART,
    MODEL_OPTIONS,
    WORDS_PER_BLOCK_OPTIONS,
    ExtractionCancelledError,
    NoTranscriptionBackendError,
    SRTExtractionResult,
    SRTExtractor,
    clear_whisper_model_cache,
    count_srt_cues_and_duration,
    detect_whisper_backend,
    format_duration_label,
    resolve_srt_output_path,
    resolve_words_per_block,
    save_srt_to_target,
)
from gui.icons import get_icon
from gui.raselkhit_batch_view import RaselkhitBatchView
from gui.theme import (
    ACCENT_GLOW,
    ACCENT_HOVER,
    ACCENT_PRIMARY,
    ACCENT_SOFT_BG,
    ACCENT_TEXT,
    BG_CARD,
    BG_CARD_HOVER,
    BG_INPUT,
    BG_PANEL,
    BG_ROOT,
    BORDER_DASHED,
    BORDER_SUBTLE,
    CANCEL_BG,
    CANCEL_HOVER,
    FONT_FAMILY,
    FONT_MONO,
    RADIUS_BTN,
    RADIUS_CARD,
    RADIUS_PANEL,
    STATUS_ERROR,
    STATUS_ERROR_BG,
    STATUS_SUCCESS,
    STATUS_SUCCESS_BG,
    STATUS_WARNING,
    STATUS_WARNING_BG,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
)
from utils.config import DEFAULT_TERM_CORRECTIONS, load_settings, save_settings
from utils.logger import get_logger
from utils.validators import is_valid_url, platform_display_name

log = get_logger(__name__)

_MODE_HUB = "hub"
_MODE_URL = "url"
_MODE_LOCAL = "local"
_MODE_RASELKHIT = "raselkhit"

_MEDIA_EXTENSIONS = {
    ".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v",
    ".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac",
}

_MEDIA_FILETYPES = [
    ("Video & Audio Files", "*.mp4 *.mkv *.mov *.webm *.avi *.m4v *.mp3 *.wav *.m4a *.flac *.ogg *.aac"),
    ("Video Files", "*.mp4 *.mkv *.mov *.webm *.avi *.m4v"),
    ("Audio Files", "*.mp3 *.wav *.m4a *.flac *.ogg *.aac"),
    ("All Files", "*.*"),
]

_PLACEHOLDER_HINT = (
    "Generated or extracted .SRT subtitles will appear here.\n\n"
    "Click any completed queue item on the left to inspect, edit, export, or send to Viral Clipper."
)


@dataclass
class _SubtitleQueueItem:
    item_id: str
    source: str
    is_url: bool
    title: str
    meta_badge: str
    status: str = "queued"
    status_text: str = "Queued"
    progress: float = 0.0
    srt_text: str = ""
    saved_srt_path: str = ""
    result: Optional[SRTExtractionResult] = None
    error_msg: str = ""


class _WhisperApiDialog(ctk.CTkToplevel):
    """Compact Obsidian dialog for configuring optional OpenAI / Groq Whisper API fallback."""

    def __init__(self, master, settings: dict, on_saved: Callable[[], None]) -> None:
        super().__init__(master)
        self.title("Whisper API Fallback Settings")
        self.geometry("500x390")
        self.resizable(False, False)
        self.configure(fg_color=BG_ROOT)
        self.settings = settings
        self.on_saved = on_saved

        self.transient(master)
        self.grab_set()
        self._build()

    def _build(self) -> None:
        shell = ctk.CTkFrame(
            self,
            fg_color=BG_PANEL,
            corner_radius=RADIUS_PANEL,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        shell.pack(fill="both", expand=True, padx=16, pady=16)

        ctk.CTkLabel(
            shell,
            text="Cloud Whisper API Fallback",
            font=(FONT_FAMILY, 15, "bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=16, pady=(14, 2))

        ctk.CTkLabel(
            shell,
            text="Optional cloud transcription endpoint when local GPU Whisper is unavailable.",
            font=(FONT_FAMILY, 11),
            text_color=TEXT_SECONDARY,
            wraplength=435,
            justify="left",
        ).pack(anchor="w", padx=16, pady=(0, 10))

        preset_row = ctk.CTkFrame(shell, fg_color="transparent")
        preset_row.pack(fill="x", padx=16, pady=(0, 8))
        ctk.CTkLabel(
            preset_row, text="Presets:", font=(FONT_FAMILY, 10, "bold"), text_color=TEXT_MUTED
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            preset_row,
            text="Groq (Fastest)",
            height=26,
            width=105,
            font=(FONT_FAMILY, 10, "bold"),
            fg_color=BG_CARD,
            hover_color=ACCENT_PRIMARY,
            command=lambda: self._apply_preset(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                "whisper-large-v3-turbo",
            ),
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            preset_row,
            text="OpenAI (whisper-1)",
            height=26,
            width=125,
            font=(FONT_FAMILY, 10, "bold"),
            fg_color=BG_CARD,
            hover_color=ACCENT_PRIMARY,
            command=lambda: self._apply_preset(
                "https://api.openai.com/v1/audio/transcriptions",
                "whisper-1",
            ),
        ).pack(side="left")

        ctk.CTkLabel(
            shell, text="API KEY", font=(FONT_FAMILY, 10, "bold"), text_color=TEXT_SECONDARY
        ).pack(anchor="w", padx=16, pady=(4, 2))

        self.entry_key = ctk.CTkEntry(
            shell,
            placeholder_text="sk-... or gsk_...",
            show="•",
            height=34,
            font=(FONT_MONO, 11),
            fg_color=BG_INPUT,
            border_color=BORDER_SUBTLE,
        )
        self.entry_key.pack(fill="x", padx=16, pady=(0, 8))
        if self.settings.get("whisper_api_key"):
            self.entry_key.insert(0, str(self.settings["whisper_api_key"]))

        ctk.CTkLabel(
            shell, text="API ENDPOINT", font=(FONT_FAMILY, 10, "bold"), text_color=TEXT_SECONDARY
        ).pack(anchor="w", padx=16, pady=(2, 2))

        self.entry_endpoint = ctk.CTkEntry(
            shell,
            height=34,
            font=(FONT_MONO, 10),
            fg_color=BG_INPUT,
            border_color=BORDER_SUBTLE,
        )
        self.entry_endpoint.pack(fill="x", padx=16, pady=(0, 8))
        self.entry_endpoint.insert(
            0,
            str(self.settings.get("whisper_api_endpoint") or "https://api.openai.com/v1/audio/transcriptions"),
        )

        ctk.CTkLabel(
            shell, text="CLOUD MODEL", font=(FONT_FAMILY, 10, "bold"), text_color=TEXT_SECONDARY
        ).pack(anchor="w", padx=16, pady=(2, 2))

        self.entry_model = ctk.CTkEntry(
            shell,
            height=34,
            font=(FONT_MONO, 11),
            fg_color=BG_INPUT,
            border_color=BORDER_SUBTLE,
        )
        self.entry_model.pack(fill="x", padx=16, pady=(0, 8))
        self.entry_model.insert(0, str(self.settings.get("whisper_api_model") or "whisper-1"))

        self.var_prefer_cloud = ctk.BooleanVar(value=bool(self.settings.get("whisper_prefer_cloud", False)))
        ctk.CTkCheckBox(
            shell,
            text="Prefer Cloud Whisper API over local GPU/CPU Whisper when key is set",
            variable=self.var_prefer_cloud,
            font=(FONT_FAMILY, 11),
            fg_color=ACCENT_PRIMARY,
            hover_color=ACCENT_HOVER,
        ).pack(anchor="w", padx=16, pady=(4, 12))

        btn_row = ctk.CTkFrame(shell, fg_color="transparent")
        btn_row.pack(fill="x", padx=16, pady=(0, 14))

        ctk.CTkButton(
            btn_row,
            text="Cancel",
            width=90,
            height=34,
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            font=(FONT_FAMILY, 11, "bold"),
            command=self.destroy,
        ).pack(side="right", padx=(6, 0))

        ctk.CTkButton(
            btn_row,
            text="Save API Settings",
            width=145,
            height=34,
            fg_color=ACCENT_PRIMARY,
            hover_color=ACCENT_HOVER,
            font=(FONT_FAMILY, 11, "bold"),
            command=self._save,
        ).pack(side="right")

    def _apply_preset(self, endpoint: str, model: str) -> None:
        self.entry_endpoint.delete(0, "end")
        self.entry_endpoint.insert(0, endpoint)
        self.entry_model.delete(0, "end")
        self.entry_model.insert(0, model)

    def _save(self) -> None:
        self.settings["whisper_api_key"] = self.entry_key.get().strip()
        self.settings["whisper_api_endpoint"] = (
            self.entry_endpoint.get().strip() or "https://api.openai.com/v1/audio/transcriptions"
        )
        self.settings["whisper_api_model"] = self.entry_model.get().strip() or "whisper-1"
        self.settings["whisper_prefer_cloud"] = bool(self.var_prefer_cloud.get())
        save_settings(self.settings)
        self.on_saved()
        self.destroy()


class _DictionaryDialog(ctk.CTkToplevel):
    """Obsidian modal dialog for editing persistent `term_corrections` in `settings.json`."""

    def __init__(self, master, settings: dict, on_saved: Optional[Callable[[], None]] = None) -> None:
        super().__init__(master)
        self.title("Custom Term Corrections Dictionary")
        self.geometry("560x490")
        self.resizable(False, False)
        self.configure(fg_color=BG_ROOT)
        self.settings = settings
        self.on_saved = on_saved

        raw_terms = settings.get("term_corrections")
        self._terms: dict[str, str] = (
            dict(raw_terms) if isinstance(raw_terms, dict) else copy.deepcopy(DEFAULT_TERM_CORRECTIONS)
        )

        self.transient(master)
        self.grab_set()
        self._build()
        self._render_terms()

    def _build(self) -> None:
        shell = ctk.CTkFrame(
            self,
            fg_color=BG_PANEL,
            corner_radius=RADIUS_PANEL,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        shell.pack(fill="both", expand=True, padx=16, pady=16)
        shell.grid_rowconfigure(2, weight=1)
        shell.grid_columnconfigure(0, weight=1)

        hdr = ctk.CTkFrame(shell, fg_color="transparent")
        hdr.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 6))
        ctk.CTkLabel(
            hdr,
            text="Custom Term Dictionary",
            font=(FONT_FAMILY, 15, "bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w")
        ctk.CTkLabel(
            hdr,
            text="Automatically replaces common mis-transcribed terms (Darija / French / English) in generated .SRT files.",
            font=(FONT_FAMILY, 11),
            text_color=TEXT_SECONDARY,
            wraplength=500,
            justify="left",
        ).pack(anchor="w", pady=(2, 0))

        add_row = ctk.CTkFrame(
            shell, fg_color=BG_CARD, corner_radius=RADIUS_CARD, border_width=1, border_color=BORDER_SUBTLE
        )
        add_row.grid(row=1, column=0, sticky="ew", padx=16, pady=(4, 10))
        add_row.grid_columnconfigure(0, weight=1)
        add_row.grid_columnconfigure(2, weight=1)

        self.entry_wrong = ctk.CTkEntry(
            add_row,
            placeholder_text="Wrong term (e.g. بلاتفورم)",
            height=34,
            font=(FONT_FAMILY, 11),
            fg_color=BG_INPUT,
            border_color=BORDER_SUBTLE,
        )
        self.entry_wrong.grid(row=0, column=0, sticky="ew", padx=(10, 6), pady=10)

        ctk.CTkLabel(
            add_row, text="→", font=(FONT_FAMILY, 13, "bold"), text_color=ACCENT_TEXT
        ).grid(row=0, column=1, padx=2)

        self.entry_right = ctk.CTkEntry(
            add_row,
            placeholder_text="Replacement (e.g. plateforme)",
            height=34,
            font=(FONT_FAMILY, 11),
            fg_color=BG_INPUT,
            border_color=BORDER_SUBTLE,
        )
        self.entry_right.grid(row=0, column=2, sticky="ew", padx=(6, 8), pady=10)
        self.entry_right.bind("<Return>", lambda _e: self._add_term())

        ctk.CTkButton(
            add_row,
            text="+ Add",
            width=72,
            height=34,
            corner_radius=8,
            font=(FONT_FAMILY, 11, "bold"),
            fg_color=ACCENT_PRIMARY,
            hover_color=ACCENT_HOVER,
            command=self._add_term,
        ).grid(row=0, column=3, padx=(0, 10), pady=10)

        self.terms_scroll = ctk.CTkScrollableFrame(
            shell,
            fg_color=BG_INPUT,
            corner_radius=RADIUS_CARD,
            border_width=1,
            border_color=BORDER_SUBTLE,
            scrollbar_button_color=BG_CARD_HOVER,
            scrollbar_button_hover_color=ACCENT_PRIMARY,
        )
        self.terms_scroll.grid(row=2, column=0, sticky="nsew", padx=16, pady=(0, 12))
        self.terms_scroll.grid_columnconfigure(0, weight=1)

        btn_row = ctk.CTkFrame(shell, fg_color="transparent")
        btn_row.grid(row=3, column=0, sticky="ew", padx=16, pady=(0, 14))

        ctk.CTkButton(
            btn_row,
            text="Reset Defaults",
            width=115,
            height=34,
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            border_width=1,
            border_color=BORDER_SUBTLE,
            font=(FONT_FAMILY, 11, "bold"),
            command=self._reset_defaults,
        ).pack(side="left")

        ctk.CTkButton(
            btn_row,
            text="Cancel",
            width=86,
            height=34,
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            font=(FONT_FAMILY, 11, "bold"),
            command=self.destroy,
        ).pack(side="right", padx=(6, 0))

        ctk.CTkButton(
            btn_row,
            text="Save Dictionary",
            width=135,
            height=34,
            fg_color=ACCENT_PRIMARY,
            hover_color=ACCENT_HOVER,
            font=(FONT_FAMILY, 11, "bold"),
            command=self._save,
        ).pack(side="right")

    def _render_terms(self) -> None:
        for child in self.terms_scroll.winfo_children():
            child.destroy()

        if not self._terms:
            ctk.CTkLabel(
                self.terms_scroll,
                text="No custom replacements configured yet.",
                font=(FONT_FAMILY, 11),
                text_color=TEXT_MUTED,
            ).pack(pady=36)
            return

        for idx, (wrong, right) in enumerate(self._terms.items()):
            row = ctk.CTkFrame(
                self.terms_scroll,
                fg_color=BG_CARD,
                corner_radius=8,
                border_width=1,
                border_color=BORDER_SUBTLE,
            )
            row.grid(row=idx, column=0, sticky="ew", padx=6, pady=4)
            row.grid_columnconfigure(0, weight=1)
            row.grid_columnconfigure(2, weight=1)

            ctk.CTkLabel(
                row, text=wrong, font=(FONT_FAMILY, 12, "bold"), text_color=TEXT_PRIMARY, anchor="w"
            ).grid(row=0, column=0, sticky="ew", padx=(12, 6), pady=8)

            ctk.CTkLabel(
                row, text="→", font=(FONT_FAMILY, 12, "bold"), text_color=ACCENT_TEXT
            ).grid(row=0, column=1, padx=4)

            ctk.CTkLabel(
                row, text=right, font=(FONT_MONO, 12, "bold"), text_color=STATUS_SUCCESS, anchor="w"
            ).grid(row=0, column=2, sticky="ew", padx=(8, 6), pady=8)

            ctk.CTkButton(
                row,
                text="×",
                width=28,
                height=26,
                corner_radius=6,
                fg_color=BG_INPUT,
                hover_color=STATUS_ERROR_BG,
                text_color=TEXT_SECONDARY,
                font=(FONT_FAMILY, 13, "bold"),
                command=lambda k=wrong: self._delete_term(k),
            ).grid(row=0, column=3, padx=(4, 8), pady=6)

    def _add_term(self) -> None:
        wrong = self.entry_wrong.get().strip()
        right = self.entry_right.get().strip()
        if not wrong or not right:
            return
        self._terms[wrong] = right
        self.entry_wrong.delete(0, "end")
        self.entry_right.delete(0, "end")
        self.entry_wrong.focus_set()
        self._render_terms()

    def _delete_term(self, key: str) -> None:
        self._terms.pop(key, None)
        self._render_terms()

    def _reset_defaults(self) -> None:
        self._terms = copy.deepcopy(DEFAULT_TERM_CORRECTIONS)
        self._render_terms()

    def _save(self) -> None:
        self.settings["term_corrections"] = dict(self._terms)
        save_settings(self.settings)
        if self.on_saved:
            self.on_saved()
        self.destroy()


class _SubtitleQueueCard(ctk.CTkFrame):
    """Interactive queue item card showing file/URL, metadata badge, status pill, and remove button."""

    def __init__(
        self,
        master,
        item: _SubtitleQueueItem,
        on_select: Callable[[str], None],
        on_remove: Callable[[str], None],
    ) -> None:
        super().__init__(
            master,
            fg_color=BG_CARD,
            corner_radius=RADIUS_CARD,
            border_width=1,
            border_color=BORDER_SUBTLE,
            cursor="hand2",
        )
        self.item_id = item.item_id
        self._on_select = on_select
        self._on_remove = on_remove

        self.grid_columnconfigure(0, weight=1)

        top = ctk.CTkFrame(self, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 4))
        top.grid_columnconfigure(0, weight=1)

        disp_title = item.title
        if len(disp_title) > 38:
            disp_title = disp_title[:35] + "…"

        self.lbl_title = ctk.CTkLabel(
            top,
            text=disp_title,
            font=(FONT_FAMILY, 11, "bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        )
        self.lbl_title.grid(row=0, column=0, sticky="ew", padx=(0, 6))

        self.lbl_meta = ctk.CTkLabel(
            top,
            text=item.meta_badge,
            font=(FONT_MONO, 9, "bold"),
            text_color=TEXT_SECONDARY,
            fg_color=BG_INPUT,
            corner_radius=6,
            padx=7,
            pady=2,
        )
        self.lbl_meta.grid(row=0, column=1, padx=(0, 6))

        self.btn_remove = ctk.CTkButton(
            top,
            text="×",
            width=24,
            height=24,
            corner_radius=6,
            fg_color="transparent",
            hover_color=STATUS_ERROR_BG,
            text_color=TEXT_MUTED,
            font=(FONT_FAMILY, 13, "bold"),
            command=lambda: self._on_remove(self.item_id),
        )
        self.btn_remove.grid(row=0, column=2)

        bottom = ctk.CTkFrame(self, fg_color="transparent")
        bottom.grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 8))
        bottom.grid_columnconfigure(1, weight=1)

        self.lbl_status = ctk.CTkLabel(
            bottom,
            text=item.status_text,
            font=(FONT_FAMILY, 10, "bold"),
            text_color=TEXT_SECONDARY,
            fg_color=BG_INPUT,
            corner_radius=6,
            padx=8,
            pady=2,
            anchor="w",
        )
        self.lbl_status.grid(row=0, column=0, sticky="w")

        self.mini_bar = ctk.CTkProgressBar(
            bottom,
            height=4,
            corner_radius=2,
            progress_color=ACCENT_PRIMARY,
            fg_color=BG_INPUT,
        )
        self.mini_bar.set(item.progress)
        self.mini_bar.grid(row=0, column=1, sticky="ew", padx=(8, 0))

        for widget in (self, top, bottom, self.lbl_title, self.lbl_meta, self.lbl_status):
            widget.bind("<Button-1>", lambda _e: self._on_select(self.item_id))

        self.update_from_item(item, selected=False)

    def set_selected(self, selected: bool) -> None:
        self.configure(
            border_color=ACCENT_GLOW if selected else BORDER_SUBTLE,
            border_width=2 if selected else 1,
            fg_color=BG_CARD_HOVER if selected else BG_CARD,
        )

    def update_from_item(self, item: _SubtitleQueueItem, selected: Optional[bool] = None) -> None:
        if selected is not None:
            self.set_selected(selected)

        disp_title = item.title
        if len(disp_title) > 38:
            disp_title = disp_title[:35] + "…"
        self.lbl_title.configure(text=disp_title)
        self.lbl_meta.configure(text=item.meta_badge)

        palette = {
            "queued": (BG_INPUT, TEXT_SECONDARY),
            "working": (ACCENT_SOFT_BG, ACCENT_TEXT),
            "done": (STATUS_SUCCESS_BG, STATUS_SUCCESS),
            "skipped": (STATUS_WARNING_BG, STATUS_WARNING),
            "error": (STATUS_ERROR_BG, STATUS_ERROR),
            "cancelled": (STATUS_ERROR_BG, STATUS_ERROR),
        }
        st_bg, st_fg = palette.get(item.status, palette["queued"])
        st_txt = item.status_text
        if len(st_txt) > 34:
            st_txt = st_txt[:31] + "…"
        self.lbl_status.configure(text=st_txt, fg_color=st_bg, text_color=st_fg)
        self.mini_bar.set(max(0.0, min(1.0, float(item.progress))))
        self.btn_remove.configure(state="disabled" if item.status == "working" else "normal")


class _ModeCard(ctk.CTkFrame):
    """Clickable Obsidian launcher card for the AI Subtitles Studio Entry Hub."""

    def __init__(
        self,
        master,
        icon_name: str,
        title: str,
        description: str,
        on_click: Callable[[], None],
    ) -> None:
        super().__init__(
            master,
            fg_color=BG_PANEL,
            corner_radius=RADIUS_PANEL,
            border_width=1,
            border_color=BORDER_SUBTLE,
            cursor="hand2",
        )
        self._on_click = on_click
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        top_row = ctk.CTkFrame(self, fg_color="transparent")
        top_row.grid(row=0, column=0, sticky="ew", padx=22, pady=(22, 16))
        top_row.grid_columnconfigure(1, weight=1)

        icon_box = ctk.CTkLabel(
            top_row,
            text="",
            image=get_icon(icon_name, size=24, color=TEXT_PRIMARY, accent=ACCENT_TEXT),
            width=46,
            height=46,
            fg_color=ACCENT_SOFT_BG,
            corner_radius=12,
        )
        icon_box.grid(row=0, column=0, sticky="w")

        lbl_arrow = ctk.CTkLabel(
            top_row,
            text="→",
            font=(FONT_FAMILY, 18, "bold"),
            text_color=TEXT_MUTED,
        )
        lbl_arrow.grid(row=0, column=1, sticky="e")

        lbl_title = ctk.CTkLabel(
            self,
            text=title,
            font=(FONT_FAMILY, 16, "bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        )
        lbl_title.grid(row=1, column=0, sticky="ew", padx=22, pady=(0, 8))

        lbl_desc = ctk.CTkLabel(
            self,
            text=description,
            font=(FONT_FAMILY, 12),
            text_color=TEXT_SECONDARY,
            anchor="nw",
            justify="left",
            wraplength=255,
        )
        lbl_desc.grid(row=2, column=0, sticky="new", padx=22, pady=(0, 24))

        widgets = [self, top_row, icon_box, lbl_arrow, lbl_title, lbl_desc]

        def _enter(_e=None) -> None:
            self.configure(fg_color=BG_CARD, border_color=ACCENT_PRIMARY)
            lbl_arrow.configure(text_color=ACCENT_TEXT)

        def _leave(_e=None) -> None:
            self.configure(fg_color=BG_PANEL, border_color=BORDER_SUBTLE)
            lbl_arrow.configure(text_color=TEXT_MUTED)

        for w in widgets:
            w.bind("<Button-1>", lambda _e: self._on_click())
            w.bind("<Enter>", _enter)
            w.bind("<Leave>", _leave)


class SubtitleWidget(ctk.CTkFrame):
    """
    Mode-Based AI Subtitles Studio:
    - Hub View: 3 clean clickable mode cards
    - Dedicated View 1: From Video URL
    - Dedicated View 2: Local GPU Transcribe
    - Dedicated View 3: AI Batch Correction (Raselkhit)
    """

    def __init__(
        self,
        master,
        settings: Optional[dict] = None,
        on_send_to_viral: Optional[Callable[[str, str, bool, str, float, str], None]] = None,
        bg_color: str = BG_ROOT,
        panel_color: str = BG_PANEL,
        accent_color: str = ACCENT_PRIMARY,
        **kwargs,
    ) -> None:
        super().__init__(master, fg_color=bg_color or BG_ROOT, **kwargs)
        self.settings = settings if settings is not None else load_settings()
        self.on_send_to_viral = on_send_to_viral
        self.bg_color = bg_color or BG_ROOT
        self.panel_color = panel_color or BG_PANEL
        self.accent_color = accent_color or ACCENT_PRIMARY

        self.filepath: Optional[str] = None
        self.temp_dir: Optional[str] = None

        self._current_mode: str = _MODE_HUB
        self._last_result: Optional[SRTExtractionResult] = None
        self._active_extractor: Optional[SRTExtractor] = None
        self._is_extracting: bool = False
        self._cancel_batch: bool = False
        self._polling_active: bool = False
        self._has_srt_content: bool = False
        self._ui_queue: queue.SimpleQueue = queue.SimpleQueue()

        self._queue_items: list[_SubtitleQueueItem] = []
        self._queue_cards: dict[str, _SubtitleQueueCard] = {}
        self._selected_item_id: Optional[str] = None
        self._last_saved_folder: str = ""
        self._toast_after_id: Optional[str] = None

        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)

        self._build_hub_view()
        self._build_transcribe_view()
        self.raselkhit_view = RaselkhitBatchView(
            self,
            settings=self.settings,
            on_back=lambda: self._show_mode(_MODE_HUB),
        )

        self._refresh_backend_badge()
        self._show_mode(_MODE_HUB)

    def cleanup(self) -> None:
        """Cancel active jobs, release GPU model cache, and clean up temporary directories."""
        self._cancel_batch = True
        if self._active_extractor is not None:
            try:
                self._active_extractor.cancel()
            except Exception:
                pass
        self._is_extracting = False
        self._polling_active = False
        if hasattr(self, "raselkhit_view"):
            self.raselkhit_view.cleanup()
        clear_whisper_model_cache()
        if self.temp_dir and os.path.isdir(self.temp_dir):
            shutil.rmtree(self.temp_dir, ignore_errors=True)
            self.temp_dir = None

    def get_dnd_targets(self) -> list:
        """Return inner widgets accepting local drag-and-drop."""
        targets = [
            self,
            self.hub_view,
            self.file_dropzone,
            self.lbl_selected_file,
            self.queue_scroll,
            getattr(self.queue_scroll, "_parent_canvas", None),
            self.lbl_queue_empty,
            self.srt_textbox,
        ]
        if hasattr(self, "raselkhit_view"):
            targets.extend(self.raselkhit_view.get_dnd_targets())
        return [t for t in targets if t is not None]

    # ══════════════════════════════════════════════════════════════════════════
    #  Entry Hub (3 Mode Cards)
    # ══════════════════════════════════════════════════════════════════════════

    def _build_hub_view(self) -> None:
        self.hub_view = ctk.CTkFrame(self, fg_color="transparent")
        self.hub_view.grid_columnconfigure(0, weight=1)
        self.hub_view.grid_rowconfigure(1, weight=1)

        # Clean Header
        hdr = ctk.CTkFrame(
            self.hub_view,
            fg_color=BG_PANEL,
            corner_radius=RADIUS_PANEL,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        hdr.grid(row=0, column=0, sticky="ew", pady=(0, 20))
        hdr.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            hdr,
            text="",
            image=get_icon("subtitles", size=22, color=TEXT_PRIMARY, accent=ACCENT_TEXT),
            width=40,
            height=40,
            fg_color=ACCENT_SOFT_BG,
            corner_radius=10,
        ).grid(row=0, column=0, padx=(16, 12), pady=14)

        hdr_txt = ctk.CTkFrame(hdr, fg_color="transparent")
        hdr_txt.grid(row=0, column=1, sticky="ew", pady=12)
        ctk.CTkLabel(
            hdr_txt,
            text="AI Subtitles Studio",
            font=(FONT_FAMILY, 17, "bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).pack(anchor="w")
        ctk.CTkLabel(
            hdr_txt,
            text="Select a subtitle workflow",
            font=(FONT_FAMILY, 12),
            text_color=TEXT_SECONDARY,
            anchor="w",
        ).pack(anchor="w")

        self.lbl_hub_engine = ctk.CTkLabel(
            hdr,
            text="Engine: Checking…",
            font=(FONT_MONO, 10, "bold"),
            text_color=ACCENT_TEXT,
            fg_color=ACCENT_SOFT_BG,
            corner_radius=8,
            padx=12,
            pady=5,
        )
        self.lbl_hub_engine.grid(row=0, column=2, padx=16, pady=14)

        # Centered 3-Card Grid
        cards_wrap = ctk.CTkFrame(self.hub_view, fg_color="transparent")
        cards_wrap.grid(row=1, column=0, sticky="nsew")
        cards_wrap.grid_rowconfigure(0, weight=1)
        cards_wrap.grid_rowconfigure(2, weight=2)
        cards_wrap.grid_columnconfigure((0, 1, 2), weight=1)

        _ModeCard(
            cards_wrap,
            icon_name="download",
            title="From Video URL",
            description="Extract or generate SRT captions from YouTube, TikTok, Instagram, X, or Kick links.",
            on_click=lambda: self._show_mode(_MODE_URL),
        ).grid(row=1, column=0, sticky="nsew", padx=(0, 12), ipady=10)

        _ModeCard(
            cards_wrap,
            icon_name="subtitles",
            title="Local GPU Transcribe",
            description="Batch transcribe local video/audio files using faster-whisper (CUDA) with word-level pacing.",
            on_click=lambda: self._show_mode(_MODE_LOCAL),
        ).grid(row=1, column=1, sticky="nsew", padx=6, ipady=10)

        _ModeCard(
            cards_wrap,
            icon_name="ai_tools",
            title="AI Batch Correction (Raselkhit)",
            description="Import an existing batch folder, match videos with srt/ and task .md files, and run AI-powered Darija/French/English correction and planning.",
            on_click=lambda: self._show_mode(_MODE_RASELKHIT),
        ).grid(row=1, column=2, sticky="nsew", padx=(12, 0), ipady=10)

    def _show_mode(self, mode: str) -> None:
        if mode != self._current_mode and self._is_extracting:
            if not messagebox.askyesno("Extraction Active", "Cancel active transcription and switch mode?"):
                return
            self.cancel_extraction()

        self._current_mode = mode
        self.hub_view.grid_forget()
        self.transcribe_view.grid_forget()
        self.raselkhit_view.grid_forget()

        if mode == _MODE_HUB:
            self.hub_view.grid(row=0, column=0, sticky="nsew")
        elif mode == _MODE_RASELKHIT:
            self.raselkhit_view.grid(row=0, column=0, sticky="nsew")
        else:
            self.transcribe_view.grid(row=0, column=0, sticky="nsew")
            self._configure_transcribe_submode(mode)

    # ══════════════════════════════════════════════════════════════════════════
    #  Dedicated URL & Local GPU Transcribe Workspace
    # ══════════════════════════════════════════════════════════════════════════

    def _build_transcribe_view(self) -> None:
        self.transcribe_view = ctk.CTkFrame(self, fg_color="transparent")
        self.transcribe_view.grid_rowconfigure(3, weight=1)
        self.transcribe_view.grid_columnconfigure(0, weight=1)

        # ── 1. Header with Back to Modes ─────────────────────────────────────
        hdr = ctk.CTkFrame(
            self.transcribe_view,
            fg_color=BG_PANEL,
            corner_radius=RADIUS_PANEL,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        hdr.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        hdr.grid_columnconfigure(1, weight=1)

        self.btn_back_modes = ctk.CTkButton(
            hdr,
            text="← Back to Modes",
            height=32,
            width=124,
            corner_radius=8,
            font=(FONT_FAMILY, 11, "bold"),
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            border_width=1,
            border_color=BORDER_SUBTLE,
            text_color=TEXT_PRIMARY,
            command=lambda: self._show_mode(_MODE_HUB),
        )
        self.btn_back_modes.grid(row=0, column=0, padx=(12, 12), pady=10)

        hdr_text = ctk.CTkFrame(hdr, fg_color="transparent")
        hdr_text.grid(row=0, column=1, sticky="ew", pady=8)
        self.lbl_view_title = ctk.CTkLabel(
            hdr_text,
            text="Local GPU Transcribe",
            font=(FONT_FAMILY, 15, "bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        )
        self.lbl_view_title.pack(anchor="w")
        self.lbl_view_subtitle = ctk.CTkLabel(
            hdr_text,
            text="",
            font=(FONT_FAMILY, 11),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self.lbl_view_subtitle.pack(anchor="w")

        hdr_right = ctk.CTkFrame(hdr, fg_color="transparent")
        hdr_right.grid(row=0, column=2, padx=12, pady=10)

        self.lbl_backend_badge = ctk.CTkLabel(
            hdr_right,
            text="Engine: Checking…",
            font=(FONT_MONO, 10, "bold"),
            text_color=ACCENT_TEXT,
            fg_color=ACCENT_SOFT_BG,
            corner_radius=8,
            padx=10,
            pady=5,
        )
        self.lbl_backend_badge.pack(side="left", padx=(0, 8))

        self.btn_dictionary = ctk.CTkButton(
            hdr_right,
            text="Dictionary",
            height=32,
            width=96,
            corner_radius=8,
            font=(FONT_FAMILY, 11, "bold"),
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            border_width=1,
            border_color=BORDER_SUBTLE,
            text_color=TEXT_PRIMARY,
            command=self._open_dictionary_dialog,
        )
        self.btn_dictionary.pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            hdr_right,
            text="Whisper API",
            height=32,
            width=102,
            corner_radius=8,
            font=(FONT_FAMILY, 11, "bold"),
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            border_width=1,
            border_color=BORDER_SUBTLE,
            text_color=TEXT_PRIMARY,
            command=self._open_api_dialog,
        ).pack(side="left")

        # ── 2. Dedicated Input & Controls Card ───────────────────────────────
        source_card = ctk.CTkFrame(
            self.transcribe_view,
            fg_color=BG_PANEL,
            corner_radius=RADIUS_PANEL,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        source_card.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        source_card.grid_columnconfigure(0, weight=1)

        # Input Container (swaps cleanly between URL-only and Local-File-only)
        self.input_container = ctk.CTkFrame(source_card, fg_color="transparent")
        self.input_container.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 8))
        self.input_container.grid_columnconfigure(0, weight=1)

        # URL Input Row
        self.url_panel = ctk.CTkFrame(self.input_container, fg_color="transparent")
        self.url_panel.grid_columnconfigure(0, weight=1)

        self.entry_url = ctk.CTkEntry(
            self.url_panel,
            placeholder_text="Paste video URL(s) (YouTube, Twitch, Kick, TikTok, Instagram, X)…",
            height=40,
            corner_radius=RADIUS_BTN,
            fg_color=BG_INPUT,
            border_width=1,
            border_color=BORDER_SUBTLE,
            font=(FONT_FAMILY, 12),
        )
        self.entry_url.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.entry_url.bind("<Return>", lambda _e: self.add_urls_from_entry())

        self.btn_add_url = ctk.CTkButton(
            self.url_panel,
            text="+ Add to Queue",
            height=40,
            width=126,
            corner_radius=RADIUS_BTN,
            font=(FONT_FAMILY, 11, "bold"),
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            border_width=1,
            border_color=BORDER_SUBTLE,
            command=self.add_urls_from_entry,
        )
        self.btn_add_url.grid(row=0, column=1, padx=(0, 8))

        self.btn_url_fetch = ctk.CTkButton(
            self.url_panel,
            text="Fetch / Generate SRT",
            image=get_icon("subtitles", size=15, color=TEXT_PRIMARY, accent=ACCENT_TEXT),
            compound="left",
            height=40,
            width=185,
            corner_radius=RADIUS_BTN,
            font=(FONT_FAMILY, 12, "bold"),
            fg_color=ACCENT_PRIMARY,
            hover_color=ACCENT_HOVER,
            command=self.start_extraction,
        )
        self.btn_url_fetch.grid(row=0, column=2)

        # Local File Multi-Select Row
        self.file_panel = ctk.CTkFrame(self.input_container, fg_color="transparent")
        self.file_panel.grid_columnconfigure(0, weight=1)

        self.file_dropzone = ctk.CTkFrame(
            self.file_panel,
            height=46,
            fg_color=BG_INPUT,
            corner_radius=RADIUS_CARD,
            border_width=1,
            border_color=BORDER_DASHED,
            cursor="hand2",
        )
        self.file_dropzone.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.file_dropzone.grid_propagate(False)
        self.file_dropzone.grid_columnconfigure(1, weight=1)
        self.file_dropzone.grid_rowconfigure(0, weight=1)

        dz_icon = ctk.CTkLabel(
            self.file_dropzone,
            text="",
            image=get_icon("upload", size=18, color=TEXT_PRIMARY, accent=ACCENT_TEXT),
        )
        dz_icon.grid(row=0, column=0, padx=(14, 10))

        self.lbl_selected_file = ctk.CTkLabel(
            self.file_dropzone,
            text="Drag & drop video/audio files here, or click to select multiple",
            font=(FONT_FAMILY, 11),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self.lbl_selected_file.grid(row=0, column=1, sticky="ew", padx=(0, 12))

        for w in (self.file_dropzone, dz_icon, self.lbl_selected_file):
            w.bind("<Button-1>", lambda _e: self.load_file())

        self.btn_select_file = ctk.CTkButton(
            self.file_panel,
            text="+ Select Files",
            height=40,
            width=140,
            corner_radius=RADIUS_BTN,
            font=(FONT_FAMILY, 12, "bold"),
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            border_width=1,
            border_color=BORDER_SUBTLE,
            command=self.load_file,
        )
        self.btn_select_file.grid(row=0, column=1, padx=(0, 8))

        self.btn_file_generate = ctk.CTkButton(
            self.file_panel,
            text="Generate SRT",
            image=get_icon("subtitles", size=15, color=TEXT_PRIMARY, accent=ACCENT_TEXT),
            compound="left",
            height=40,
            width=165,
            corner_radius=RADIUS_BTN,
            font=(FONT_FAMILY, 12, "bold"),
            fg_color=ACCENT_PRIMARY,
            hover_color=ACCENT_HOVER,
            state="disabled",
            command=self.start_extraction,
        )
        self.btn_file_generate.grid(row=0, column=2)

        # Controls Bar
        ctrl_bar = ctk.CTkFrame(
            source_card,
            fg_color=BG_CARD,
            corner_radius=RADIUS_CARD,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        ctrl_bar.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 8))
        ctrl_bar.grid_columnconfigure((0, 1, 2, 3), weight=1)

        self.col_mode = ctk.CTkFrame(ctrl_bar, fg_color="transparent")
        self.col_mode.grid(row=0, column=0, sticky="ew", padx=(10, 6), pady=8)
        ctk.CTkLabel(
            self.col_mode, text="EXTRACTION MODE", font=(FONT_FAMILY, 9, "bold"), text_color=TEXT_MUTED, anchor="w"
        ).pack(fill="x", pady=(0, 3))
        self.mode_menu = ctk.CTkOptionMenu(
            self.col_mode,
            values=[MODE_SMART, MODE_PRECISION],
            height=32,
            corner_radius=8,
            fg_color=BG_INPUT,
            button_color=BG_CARD_HOVER,
            button_hover_color=ACCENT_PRIMARY,
            font=(FONT_FAMILY, 11, "bold"),
        )
        self.mode_menu.set(MODE_SMART)
        self.mode_menu.pack(fill="x")

        col_lang = ctk.CTkFrame(ctrl_bar, fg_color="transparent")
        col_lang.grid(row=0, column=1, sticky="ew", padx=6, pady=8)
        ctk.CTkLabel(
            col_lang, text="LANGUAGE", font=(FONT_FAMILY, 9, "bold"), text_color=TEXT_MUTED, anchor="w"
        ).pack(fill="x", pady=(0, 3))
        self.lang_menu = ctk.CTkOptionMenu(
            col_lang,
            values=list(LANGUAGE_OPTIONS.keys()),
            height=32,
            corner_radius=8,
            fg_color=BG_INPUT,
            button_color=BG_CARD_HOVER,
            button_hover_color=ACCENT_PRIMARY,
            font=(FONT_FAMILY, 11, "bold"),
            command=self._on_lang_changed,
        )
        saved_lang = str(self.settings.get("whisper_language") or "auto").lower()
        default_lang_label = next(
            (lbl for lbl, code in LANGUAGE_OPTIONS.items() if (code or "auto") == saved_lang),
            "Auto-Detect",
        )
        self.lang_menu.set(default_lang_label)
        self.lang_menu.pack(fill="x")

        col_model = ctk.CTkFrame(ctrl_bar, fg_color="transparent")
        col_model.grid(row=0, column=2, sticky="ew", padx=6, pady=8)
        ctk.CTkLabel(
            col_model, text="WHISPER MODEL", font=(FONT_FAMILY, 9, "bold"), text_color=TEXT_MUTED, anchor="w"
        ).pack(fill="x", pady=(0, 3))
        self.model_menu = ctk.CTkOptionMenu(
            col_model,
            values=list(MODEL_OPTIONS.keys()),
            height=32,
            corner_radius=8,
            fg_color=BG_INPUT,
            button_color=BG_CARD_HOVER,
            button_hover_color=ACCENT_PRIMARY,
            font=(FONT_FAMILY, 11, "bold"),
            command=self._on_model_changed,
        )
        saved_model = str(self.settings.get("whisper_model") or "small").lower()
        default_model_label = next(
            (lbl for lbl, code in MODEL_OPTIONS.items() if code == saved_model),
            "small (Balanced)",
        )
        self.model_menu.set(default_model_label)
        self.model_menu.pack(fill="x")

        col_words = ctk.CTkFrame(ctrl_bar, fg_color="transparent")
        col_words.grid(row=0, column=3, sticky="ew", padx=(6, 10), pady=8)
        ctk.CTkLabel(
            col_words, text="WORDS / BLOCK", font=(FONT_FAMILY, 9, "bold"), text_color=TEXT_MUTED, anchor="w"
        ).pack(fill="x", pady=(0, 3))
        self.words_menu = ctk.CTkOptionMenu(
            col_words,
            values=list(WORDS_PER_BLOCK_OPTIONS.keys()),
            height=32,
            corner_radius=8,
            fg_color=BG_INPUT,
            button_color=BG_CARD_HOVER,
            button_hover_color=ACCENT_PRIMARY,
            font=(FONT_FAMILY, 11, "bold"),
            command=self._on_words_changed,
        )
        saved_wpb = resolve_words_per_block(
            self.settings.get("subtitle_words_per_block", DEFAULT_WORDS_PER_BLOCK)
        )
        default_wpb_label = next(
            (lbl for lbl, val in WORDS_PER_BLOCK_OPTIONS.items() if val == saved_wpb),
            "4 Words (Default)",
        )
        self.words_menu.set(default_wpb_label)
        self.words_menu.pack(fill="x")

        # Export Toggles Row
        toggles_row = ctk.CTkFrame(source_card, fg_color="transparent")
        toggles_row.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 10))

        self.var_auto_save = ctk.BooleanVar(
            value=bool(self.settings.get("subtitle_auto_save_srt", True))
        )
        self.switch_auto_save = ctk.CTkSwitch(
            toggles_row,
            text="Auto-Save to source/srt/",
            variable=self.var_auto_save,
            font=(FONT_FAMILY, 11, "bold"),
            text_color=TEXT_PRIMARY,
            progress_color=ACCENT_PRIMARY,
            button_color=TEXT_PRIMARY,
            button_hover_color=ACCENT_TEXT,
            command=self._on_auto_save_changed,
        )
        self.switch_auto_save.pack(side="left")

        self.var_skip_existing = ctk.BooleanVar(
            value=bool(self.settings.get("subtitle_skip_existing", False))
        )
        self.chk_skip_existing = ctk.CTkCheckBox(
            toggles_row,
            text="Skip if .srt exists",
            variable=self.var_skip_existing,
            font=(FONT_FAMILY, 11),
            text_color=TEXT_SECONDARY,
            fg_color=ACCENT_PRIMARY,
            hover_color=ACCENT_HOVER,
            checkbox_width=18,
            checkbox_height=18,
            command=self._on_skip_existing_changed,
        )
        self.chk_skip_existing.pack(side="left", padx=(18, 0))

        # ── 3. Progress & Status Pill Bar ────────────────────────────────────
        status_bar = ctk.CTkFrame(
            self.transcribe_view,
            fg_color=BG_PANEL,
            corner_radius=RADIUS_CARD,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        status_bar.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        status_bar.grid_columnconfigure(2, weight=1)

        self.lbl_status_pill = ctk.CTkLabel(
            status_bar,
            text="Ready",
            font=(FONT_FAMILY, 10, "bold"),
            text_color=TEXT_SECONDARY,
            fg_color=BG_CARD,
            corner_radius=7,
            padx=10,
            pady=4,
        )
        self.lbl_status_pill.grid(row=0, column=0, padx=(12, 10), pady=8)

        self.lbl_progress_msg = ctk.CTkLabel(
            status_bar,
            text="Ready.",
            font=(FONT_FAMILY, 11),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self.lbl_progress_msg.grid(row=0, column=1, sticky="w", padx=(0, 14), pady=8)

        self.progress_bar = ctk.CTkProgressBar(
            status_bar,
            height=6,
            corner_radius=3,
            progress_color=ACCENT_PRIMARY,
            fg_color=BG_INPUT,
        )
        self.progress_bar.set(0)
        self.progress_bar.grid(row=0, column=2, sticky="ew", padx=(6, 12), pady=8)

        self.btn_cancel = ctk.CTkButton(
            status_bar,
            text="Cancel",
            image=get_icon("close", size=12, color=TEXT_PRIMARY),
            compound="left",
            height=28,
            width=86,
            corner_radius=8,
            font=(FONT_FAMILY, 11, "bold"),
            fg_color=CANCEL_BG,
            hover_color=CANCEL_HOVER,
            command=self.cancel_extraction,
        )

        # ── 4. Split Workspace: Queue + SRT Editor ───────────────────────────
        workspace = ctk.CTkFrame(self.transcribe_view, fg_color="transparent")
        workspace.grid(row=3, column=0, sticky="nsew", pady=(0, 10))
        workspace.grid_rowconfigure(0, weight=1)
        workspace.grid_columnconfigure(0, weight=2, minsize=340)
        workspace.grid_columnconfigure(1, weight=3, minsize=460)

        queue_card = ctk.CTkFrame(
            workspace,
            fg_color=BG_PANEL,
            corner_radius=RADIUS_PANEL,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        queue_card.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        queue_card.grid_rowconfigure(1, weight=1)
        queue_card.grid_columnconfigure(0, weight=1)

        q_hdr = ctk.CTkFrame(queue_card, fg_color="transparent")
        q_hdr.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 6))
        q_hdr.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            q_hdr, text="QUEUE", font=(FONT_FAMILY, 10, "bold"), text_color=TEXT_MUTED
        ).grid(row=0, column=0, sticky="w")

        self.lbl_queue_count = ctk.CTkLabel(
            q_hdr,
            text="0 items",
            font=(FONT_MONO, 10, "bold"),
            text_color=ACCENT_TEXT,
            fg_color=ACCENT_SOFT_BG,
            corner_radius=6,
            padx=8,
            pady=2,
        )
        self.lbl_queue_count.grid(row=0, column=1, sticky="w", padx=(8, 0))

        self.btn_clear_completed = ctk.CTkButton(
            q_hdr,
            text="Clear Completed",
            height=26,
            width=112,
            corner_radius=7,
            font=(FONT_FAMILY, 10, "bold"),
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            border_width=1,
            border_color=BORDER_SUBTLE,
            text_color=TEXT_SECONDARY,
            command=self.clear_completed_queue,
        )
        self.btn_clear_completed.grid(row=0, column=2, sticky="e")

        self.queue_scroll = ctk.CTkScrollableFrame(
            queue_card,
            fg_color=BG_INPUT,
            corner_radius=RADIUS_CARD,
            border_width=1,
            border_color=BORDER_SUBTLE,
            scrollbar_button_color=BG_CARD_HOVER,
            scrollbar_button_hover_color=ACCENT_PRIMARY,
        )
        self.queue_scroll.grid(row=1, column=0, sticky="nsew", padx=12, pady=(2, 12))
        self.queue_scroll.grid_columnconfigure(0, weight=1)

        self.lbl_queue_empty = ctk.CTkLabel(
            self.queue_scroll,
            text="Queue is empty.",
            font=(FONT_FAMILY, 11),
            text_color=TEXT_MUTED,
            justify="center",
        )
        self.lbl_queue_empty.grid(row=0, column=0, pady=48, padx=16)

        preview_card = ctk.CTkFrame(
            workspace,
            fg_color=BG_PANEL,
            corner_radius=RADIUS_PANEL,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        preview_card.grid(row=0, column=1, sticky="nsew")
        preview_card.grid_rowconfigure(2, weight=1)
        preview_card.grid_columnconfigure(0, weight=1)

        prev_hdr = ctk.CTkFrame(preview_card, fg_color="transparent")
        prev_hdr.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 6))
        prev_hdr.grid_columnconfigure(0, weight=1)

        title_wrap = ctk.CTkFrame(prev_hdr, fg_color="transparent")
        title_wrap.grid(row=0, column=0, sticky="w")

        ctk.CTkLabel(
            title_wrap, text="SRT PREVIEW & EDITOR", font=(FONT_FAMILY, 10, "bold"), text_color=TEXT_MUTED
        ).pack(side="left")

        self.lbl_media_title = ctk.CTkLabel(
            title_wrap, text="", font=(FONT_FAMILY, 11, "bold"), text_color=TEXT_PRIMARY
        )
        self.lbl_media_title.pack(side="left", padx=(8, 0))

        pills_wrap = ctk.CTkFrame(prev_hdr, fg_color="transparent")
        pills_wrap.grid(row=0, column=1, sticky="e")

        self.pill_cues = self._make_meta_pill(pills_wrap, "Cues: 0")
        self.pill_cues.pack(side="left", padx=(0, 6))

        self.pill_duration = self._make_meta_pill(pills_wrap, "Duration: 00:00")
        self.pill_duration.pack(side="left", padx=(0, 6))

        self.pill_source = self._make_meta_pill(pills_wrap, "Source: —", accent=True)
        self.pill_source.pack(side="left")

        self.notice_banner = ctk.CTkFrame(
            preview_card,
            fg_color=STATUS_WARNING_BG,
            corner_radius=RADIUS_CARD,
            border_width=1,
            border_color=STATUS_WARNING,
        )
        self.notice_banner.grid_columnconfigure(0, weight=1)

        self.lbl_notice_text = ctk.CTkLabel(
            self.notice_banner,
            text="",
            font=(FONT_FAMILY, 11),
            text_color=TEXT_PRIMARY,
            justify="left",
            wraplength=460,
            anchor="w",
        )
        self.lbl_notice_text.grid(row=0, column=0, sticky="ew", padx=12, pady=10)

        ctk.CTkButton(
            self.notice_banner,
            text="Configure Whisper API",
            height=30,
            corner_radius=8,
            font=(FONT_FAMILY, 11, "bold"),
            fg_color=ACCENT_PRIMARY,
            hover_color=ACCENT_HOVER,
            command=self._open_api_dialog,
        ).grid(row=0, column=1, padx=(8, 12), pady=10)

        self.srt_textbox = ctk.CTkTextbox(
            preview_card,
            fg_color=BG_INPUT,
            border_color=BORDER_SUBTLE,
            border_width=1,
            corner_radius=RADIUS_CARD,
            font=(FONT_MONO, 12),
            text_color=TEXT_MUTED,
            wrap="word",
            scrollbar_button_color=BG_CARD_HOVER,
            scrollbar_button_hover_color=ACCENT_PRIMARY,
        )
        self.srt_textbox.grid(row=2, column=0, sticky="nsew", padx=14, pady=(2, 12))
        self.srt_textbox.insert("1.0", _PLACEHOLDER_HINT)
        self.srt_textbox.bind("<KeyRelease>", self._on_editor_key_release)
        self.srt_textbox.bind("<FocusIn>", self._on_editor_focus_in)

        # ── 5. Bottom Action Bar ─────────────────────────────────────────────
        action_bar = ctk.CTkFrame(
            self.transcribe_view,
            fg_color=BG_PANEL,
            corner_radius=RADIUS_PANEL,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        action_bar.grid(row=4, column=0, sticky="ew")

        left_acts = ctk.CTkFrame(action_bar, fg_color="transparent")
        left_acts.pack(side="left", padx=14, pady=9)

        self.btn_export_srt = ctk.CTkButton(
            left_acts,
            text="Export .SRT",
            image=get_icon("export", size=14, color=TEXT_PRIMARY),
            compound="left",
            height=36,
            width=136,
            corner_radius=RADIUS_BTN,
            font=(FONT_FAMILY, 12, "bold"),
            fg_color=ACCENT_PRIMARY,
            hover_color=ACCENT_HOVER,
            state="disabled",
            command=self.export_srt,
        )
        self.btn_export_srt.pack(side="left", padx=(0, 8))

        self.btn_copy_srt = ctk.CTkButton(
            left_acts,
            text="Copy SRT",
            height=36,
            width=110,
            corner_radius=RADIUS_BTN,
            font=(FONT_FAMILY, 12, "bold"),
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            border_width=1,
            border_color=BORDER_SUBTLE,
            state="disabled",
            command=self.copy_srt,
        )
        self.btn_copy_srt.pack(side="left", padx=(0, 10))

        self.toast_frame = ctk.CTkFrame(
            left_acts,
            fg_color=STATUS_SUCCESS_BG,
            corner_radius=8,
            border_width=1,
            border_color=STATUS_SUCCESS,
        )
        self.lbl_toast = ctk.CTkLabel(
            self.toast_frame,
            text="",
            font=(FONT_FAMILY, 11, "bold"),
            text_color=STATUS_SUCCESS,
        )
        self.lbl_toast.pack(side="left", padx=(10, 8), pady=5)

        self.btn_open_srt_folder = ctk.CTkButton(
            self.toast_frame,
            text="Open srt/",
            height=26,
            width=84,
            corner_radius=6,
            font=(FONT_FAMILY, 10, "bold"),
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            text_color=TEXT_PRIMARY,
            command=self._open_last_srt_folder,
        )
        self.btn_open_srt_folder.pack(side="left", padx=(0, 6), pady=4)

        right_acts = ctk.CTkFrame(action_bar, fg_color="transparent")
        right_acts.pack(side="right", padx=14, pady=9)

        self.btn_send_viral = ctk.CTkButton(
            right_acts,
            text="Send to Viral Clipper",
            height=36,
            width=175,
            corner_radius=RADIUS_BTN,
            font=(FONT_FAMILY, 12, "bold"),
            fg_color="#5B21B6",
            hover_color=ACCENT_HOVER,
            border_width=1,
            border_color=ACCENT_PRIMARY,
            state="disabled",
            command=self.send_to_viral_clipper,
        )
        self.btn_send_viral.pack(side="right")

    def _configure_transcribe_submode(self, mode: str) -> None:
        if mode == _MODE_URL:
            self.lbl_view_title.configure(text="From Video URL")
            self.lbl_view_subtitle.configure(
                text="Extract captions or audio-transcribe links from YouTube, TikTok, Instagram, X, or Kick"
            )
            self.file_panel.grid_remove()
            self.url_panel.grid(row=0, column=0, sticky="ew")
            self.col_mode.grid(row=0, column=0, sticky="ew", padx=(10, 6), pady=8)
            self.chk_skip_existing.pack_forget()
            self.btn_dictionary.pack_forget()
            if not self._is_extracting:
                self.lbl_progress_msg.configure(text="Paste one or more video URLs to extract clean .SRT.")
        else:
            self.lbl_view_title.configure(text="Local GPU Transcribe")
            self.lbl_view_subtitle.configure(
                text="Batch transcribe local video or audio files with faster-whisper CUDA & word-level pacing"
            )
            self.url_panel.grid_remove()
            self.file_panel.grid(row=0, column=0, sticky="ew")
            self.col_mode.grid_remove()
            if not self.chk_skip_existing.winfo_ismapped():
                self.chk_skip_existing.pack(side="left", padx=(18, 0))
            if not self.btn_dictionary.winfo_ismapped():
                self.btn_dictionary.pack(side="left", padx=(0, 8))
            if not self._is_extracting:
                self.lbl_progress_msg.configure(text="Select or drop local media files to transcribe.")

    @staticmethod
    def _make_meta_pill(parent, text: str, accent: bool = False) -> ctk.CTkLabel:
        return ctk.CTkLabel(
            parent,
            text=text,
            font=(FONT_MONO, 10, "bold"),
            text_color=ACCENT_TEXT if accent else TEXT_SECONDARY,
            fg_color=ACCENT_SOFT_BG if accent else BG_CARD,
            corner_radius=7,
            padx=9,
            pady=4,
        )

    # ══════════════════════════════════════════════════════════════════════════
    #  Settings & Dialogs
    # ══════════════════════════════════════════════════════════════════════════

    def _on_lang_changed(self, label: str) -> None:
        code = LANGUAGE_OPTIONS.get(label)
        self.settings["whisper_language"] = code or "auto"
        save_settings(self.settings)

    def _on_model_changed(self, label: str) -> None:
        model = MODEL_OPTIONS.get(label, "small")
        self.settings["whisper_model"] = model
        save_settings(self.settings)

    def _on_words_changed(self, label: str) -> None:
        self.settings["subtitle_words_per_block"] = resolve_words_per_block(label)
        save_settings(self.settings)

    def _on_auto_save_changed(self) -> None:
        self.settings["subtitle_auto_save_srt"] = bool(self.var_auto_save.get())
        save_settings(self.settings)

    def _on_skip_existing_changed(self) -> None:
        self.settings["subtitle_skip_existing"] = bool(self.var_skip_existing.get())
        save_settings(self.settings)

    def _open_api_dialog(self) -> None:
        _WhisperApiDialog(self.winfo_toplevel(), self.settings, self._refresh_backend_badge)

    def _open_dictionary_dialog(self) -> None:
        _DictionaryDialog(self.winfo_toplevel(), self.settings)

    def _refresh_backend_badge(self) -> None:
        backend_id, label = detect_whisper_backend(self.settings)
        if backend_id in ("faster-whisper", "openai-whisper", "cloud-api"):
            txt = f"Engine: {label}"
            self.lbl_backend_badge.configure(text=txt, fg_color=ACCENT_SOFT_BG, text_color=ACCENT_TEXT)
            self.lbl_hub_engine.configure(text=txt, fg_color=ACCENT_SOFT_BG, text_color=ACCENT_TEXT)
            if self.notice_banner.winfo_ismapped():
                self.notice_banner.grid_remove()
        else:
            txt = "Engine: Captions / Cloud API"
            self.lbl_backend_badge.configure(text=txt, fg_color=BG_CARD, text_color=TEXT_SECONDARY)
            self.lbl_hub_engine.configure(text=txt, fg_color=BG_CARD, text_color=TEXT_SECONDARY)

    def _default_output_folder(self) -> str:
        for key in ("subtitle_output_dir", "download_output_dir", "custom_output_dir"):
            val = str(self.settings.get(key) or "").strip()
            if val:
                return val
        return str(Path.home() / "Downloads")

    # ══════════════════════════════════════════════════════════════════════════
    #  Queue & Drag-and-Drop Routing
    # ══════════════════════════════════════════════════════════════════════════

    def load_file(self) -> None:
        filepaths = filedialog.askopenfilenames(
            title="Select Video or Audio Files",
            filetypes=_MEDIA_FILETYPES,
        )
        if filepaths:
            self.load_from_paths(list(filepaths))

    def load_from_paths(self, paths: list[str]) -> None:
        added = 0
        for p in paths:
            if self._enqueue_source(p, switch_mode=True):
                added += 1
        if added > 0 and not self._is_extracting:
            self._set_status(
                "Ready",
                f"Added {added} item{'s' if added != 1 else ''} to queue ({len(self._queue_items)} total).",
                "idle",
            )

    def load_from_path(self, filepath: str) -> None:
        """Accept a dropped/selected local media path, folder, or URL."""
        cleaned = (filepath or "").strip().strip("{}").strip('"').strip("'")
        if not cleaned:
            return

        if os.path.isdir(cleaned):
            # If user is in Raselkhit mode, or folder contains mapping .md, load Raselkhit Batch Correction
            has_mapping = any(
                "mapping" in fn.lower() and fn.lower().endswith(".md")
                for fn in os.listdir(cleaned)
                if os.path.isfile(os.path.join(cleaned, fn))
            )
            if self._current_mode == _MODE_RASELKHIT or has_mapping:
                self._show_mode(_MODE_RASELKHIT)
                self.raselkhit_view.load_folder(cleaned)
                return

            dir_files = sorted(
                os.path.join(cleaned, fn)
                for fn in os.listdir(cleaned)
                if os.path.isfile(os.path.join(cleaned, fn))
                and Path(fn).suffix.lower() in _MEDIA_EXTENSIONS
            )
            if not dir_files:
                messagebox.showwarning("No Media Found", f"No video/audio files found in:\n{cleaned}")
                return
            self.load_from_paths(dir_files)
            return

        added = self._enqueue_source(cleaned, switch_mode=True)
        if added and not self._is_extracting:
            self._set_status(
                "Ready",
                f"Queued '{os.path.basename(cleaned) if not is_valid_url(cleaned) else cleaned[:48]}'.",
                "idle",
            )

    def add_urls_from_entry(self) -> None:
        raw = self.entry_url.get().strip()
        if not raw:
            return
        tokens = [t.strip() for t in re.split(r"[\s\n]+", raw) if t.strip()]
        valid_urls = [u for u in tokens if is_valid_url(u)]
        if not valid_urls:
            self._set_status("Invalid URL", "Please paste valid HTTP/HTTPS video URL(s).", "error")
            return
        added = 0
        for u in valid_urls:
            if self._enqueue_source(u, switch_mode=False):
                added += 1
        self.entry_url.delete(0, "end")
        if added > 0 and not self._is_extracting:
            self._set_status(
                "Ready",
                f"Queued {added} URL{'s' if added != 1 else ''} ({len(self._queue_items)} total).",
                "idle",
            )

    def _enqueue_source(self, raw_source: str, switch_mode: bool = False) -> bool:
        cleaned = (raw_source or "").strip().strip("{}").strip('"').strip("'")
        if not cleaned:
            return False

        is_url = is_valid_url(cleaned)
        if not is_url and not os.path.isfile(cleaned):
            messagebox.showwarning("File Not Found", f"Could not find media file:\n{cleaned}")
            return False

        norm_cmp = cleaned.casefold() if is_url else os.path.normcase(os.path.abspath(cleaned))
        for existing in self._queue_items:
            ex_cmp = (
                existing.source.casefold()
                if existing.is_url
                else os.path.normcase(os.path.abspath(existing.source))
            )
            if ex_cmp == norm_cmp:
                return False

        if is_url:
            title = cleaned
            meta_badge = platform_display_name(cleaned)
            if switch_mode and self._current_mode != _MODE_URL:
                self._show_mode(_MODE_URL)
        else:
            self.filepath = cleaned
            title = os.path.basename(cleaned)
            mb = os.path.getsize(cleaned) / (1024 * 1024)
            meta_badge = f"{mb:.1f} MB"
            if switch_mode and self._current_mode != _MODE_LOCAL:
                self._show_mode(_MODE_LOCAL)

        item = _SubtitleQueueItem(
            item_id=uuid.uuid4().hex[:10],
            source=cleaned,
            is_url=is_url,
            title=title,
            meta_badge=meta_badge,
        )
        self._queue_items.append(item)
        self._add_queue_card(item)
        self._refresh_queue_header()

        if self._selected_item_id is None:
            self._select_queue_item(item.item_id)
        return True

    def _add_queue_card(self, item: _SubtitleQueueItem) -> None:
        if self.lbl_queue_empty.winfo_ismapped():
            self.lbl_queue_empty.grid_forget()
        card = _SubtitleQueueCard(
            self.queue_scroll,
            item=item,
            on_select=self._select_queue_item,
            on_remove=self._remove_queue_item,
        )
        self._queue_cards[item.item_id] = card
        self._repack_queue_cards()

    def _repack_queue_cards(self) -> None:
        for idx, item in enumerate(self._queue_items):
            card = self._queue_cards.get(item.item_id)
            if card is not None:
                card.grid(row=idx, column=0, sticky="ew", padx=4, pady=(4 if idx == 0 else 0, 6))
                card.set_selected(item.item_id == self._selected_item_id)
        if not self._queue_items:
            self.lbl_queue_empty.grid(row=0, column=0, pady=48, padx=16)

    def _refresh_queue_header(self) -> None:
        total = len(self._queue_items)
        self.lbl_queue_count.configure(text=f"{total} item{'s' if total != 1 else ''}")

        local_count = sum(1 for it in self._queue_items if not it.is_url)
        if local_count > 0:
            self.lbl_selected_file.configure(
                text=f"{local_count} local media file{'s' if local_count != 1 else ''} in queue (drop or click to add more)",
                text_color=TEXT_PRIMARY,
            )
        else:
            self.lbl_selected_file.configure(
                text="Drag & drop video/audio files here, or click to select multiple",
                text_color=TEXT_SECONDARY,
            )

        if not self._is_extracting:
            pending_count = sum(1 for it in self._queue_items if it.status in ("queued", "cancelled", "error"))
            self.btn_file_generate.configure(
                state="normal" if total > 0 else "disabled",
                text=f"Generate SRT ({pending_count})" if pending_count > 0 else "Generate SRT",
            )
            self.btn_url_fetch.configure(
                text=f"Start Queue ({pending_count})" if pending_count > 1 else "Fetch / Generate SRT"
            )

    def _get_item(self, item_id: Optional[str]) -> Optional[_SubtitleQueueItem]:
        if not item_id:
            return None
        for item in self._queue_items:
            if item.item_id == item_id:
                return item
        return None

    def _select_queue_item(self, item_id: str) -> None:
        self._selected_item_id = item_id
        for iid, card in self._queue_cards.items():
            card.set_selected(iid == item_id)

        item = self._get_item(item_id)
        if item is None:
            return

        if item.srt_text.strip():
            self._last_result = item.result
            self._set_editor_srt(item.srt_text)
            cues, dur = count_srt_cues_and_duration(item.srt_text)
            eff_dur = max(dur, item.result.duration_sec if item.result else 0.0)
            src_lbl = item.result.source_label if item.result else "Subtitles"
            self._update_metadata_pills(cues=cues, duration_sec=eff_dur, source_label=src_lbl, title=item.title)
            self._set_action_buttons_enabled(cues > 0)
        else:
            self._last_result = item.result
            self._set_editor_srt("")
            self._update_metadata_pills(cues=0, duration_sec=0.0, source_label=item.status_text, title=item.title)
            self._set_action_buttons_enabled(False)

    def _remove_queue_item(self, item_id: str) -> None:
        item = self._get_item(item_id)
        if item is None or item.status == "working":
            return
        self._queue_items = [it for it in self._queue_items if it.item_id != item_id]
        card = self._queue_cards.pop(item_id, None)
        if card is not None:
            card.destroy()

        if self._selected_item_id == item_id:
            self._selected_item_id = self._queue_items[0].item_id if self._queue_items else None
            if self._selected_item_id:
                self._select_queue_item(self._selected_item_id)
            else:
                self._last_result = None
                self._set_editor_srt("")
                self._update_metadata_pills(0, 0.0, "—", "")
                self._set_action_buttons_enabled(False)

        self._repack_queue_cards()
        self._refresh_queue_header()

    def clear_completed_queue(self) -> None:
        if self._is_extracting:
            remove_ids = [it.item_id for it in self._queue_items if it.status in ("done", "skipped")]
        else:
            remove_ids = [
                it.item_id for it in self._queue_items if it.status in ("done", "skipped", "error", "cancelled")
            ]
        for iid in remove_ids:
            self._remove_queue_item(iid)

    # ══════════════════════════════════════════════════════════════════════════
    #  Batch Extraction Execution & Thread-Safe UI Queue
    # ══════════════════════════════════════════════════════════════════════════

    def _ensure_polling(self) -> None:
        if not self._polling_active:
            self._polling_active = True
            self.after(40, self._poll_ui_queue)

    def _poll_ui_queue(self) -> None:
        if not self.winfo_exists():
            self._polling_active = False
            return

        try:
            while True:
                fn = self._ui_queue.get_nowait()
                try:
                    fn()
                except Exception as ex:
                    log.debug("Subtitle UI dispatch error: %s", ex)
        except queue.Empty:
            pass

        if self._is_extracting or not self._ui_queue.empty():
            self.after(40, self._poll_ui_queue)
        else:
            self._polling_active = False

    def start_extraction(self) -> None:
        if self._is_extracting:
            return

        if self._current_mode == _MODE_URL and self.entry_url.get().strip():
            self.add_urls_from_entry()

        if not self._queue_items:
            if self._current_mode == _MODE_URL:
                self._set_status("No URL", "Please paste a valid HTTP/HTTPS video URL.", "error")
            else:
                self._set_status("No Files", "Please select one or more video/audio files first.", "error")
            return

        pending_ids = [
            it.item_id for it in self._queue_items if it.status in ("queued", "cancelled", "error")
        ]
        if not pending_ids:
            self._set_status("Complete", "All items in the queue are already completed.", "success")
            return

        mode = self.mode_menu.get() if self._current_mode == _MODE_URL else MODE_PRECISION
        language = self.lang_menu.get()
        model_size = self.model_menu.get()
        words_per_block = resolve_words_per_block(self.words_menu.get())
        auto_save = bool(self.var_auto_save.get())
        skip_existing = bool(self.var_skip_existing.get()) if self._current_mode == _MODE_LOCAL else False
        default_out = self._default_output_folder()
        settings_snapshot = copy.deepcopy(self.settings)

        self.notice_banner.grid_remove()
        self._cancel_batch = False
        self._set_busy_ui(True)
        self.progress_bar.set(0.02)
        self._set_status("Running Batch", f"Processing {len(pending_ids)} queued item(s)…", "working")

        def _worker() -> None:
            total = len(pending_ids)
            completed_count = 0
            skipped_count = 0
            error_count = 0

            for idx, item_id in enumerate(pending_ids):
                if self._cancel_batch:
                    break

                item = self._get_item(item_id)
                if item is None:
                    continue

                if skip_existing and not item.is_url:
                    expected_srt = resolve_srt_output_path(item.source, is_url=False)
                    if os.path.isfile(expected_srt) and os.path.getsize(expected_srt) > 0:
                        try:
                            with open(expected_srt, "r", encoding="utf-8", errors="replace") as fh:
                                existing_text = fh.read()
                            cues, dur = count_srt_cues_and_duration(existing_text)
                            res = SRTExtractionResult(
                                srt_text=existing_text,
                                cues_count=cues,
                                duration_sec=dur,
                                source_label="Existing .SRT",
                                title=Path(item.source).stem,
                                source_input=item.source,
                                is_url=False,
                            )
                            skipped_count += 1
                            self._ui_queue.put(
                                lambda iid=item_id, r=res, sp=expected_srt, n=idx + 1, t=total: self._on_item_skipped(
                                    iid, r, sp, n, t
                                )
                            )
                            continue
                        except Exception as read_exc:
                            log.warning("Could not read existing SRT %s: %s", expected_srt, read_exc)

                self._ui_queue.put(lambda iid=item_id, n=idx + 1, t=total: self._on_item_started(iid, n, t))

                extractor = SRTExtractor(settings=settings_snapshot)
                self._active_extractor = extractor

                def _on_progress(msg: str, pct: Optional[float], iid=item_id, n=idx + 1, t=total) -> None:
                    self._ui_queue.put(
                        lambda m=msg, p=pct, i=iid, num=n, tot=t: self._on_item_progress(i, m, p, num, tot)
                    )

                try:
                    result = extractor.extract(
                        source=item.source,
                        is_url=item.is_url,
                        mode=mode,
                        language=language,
                        model_size=model_size,
                        words_per_block=words_per_block,
                        progress_callback=_on_progress,
                    )

                    saved_path = ""
                    if auto_save and result.srt_text.strip():
                        saved_path = save_srt_to_target(
                            srt_text=result.srt_text,
                            source=item.source,
                            is_url=item.is_url,
                            title=result.title,
                            default_output_folder=default_out,
                        )

                    completed_count += 1
                    self._ui_queue.put(
                        lambda iid=item_id, r=result, sp=saved_path, n=idx + 1, t=total: self._on_item_success(
                            iid, r, sp, n, t
                        )
                    )
                except ExtractionCancelledError:
                    self._ui_queue.put(lambda iid=item_id: self._on_item_cancelled(iid))
                    break
                except NoTranscriptionBackendError as nb_exc:
                    error_count += 1
                    self._ui_queue.put(lambda iid=item_id, msg=str(nb_exc): self._on_item_missing_backend(iid, msg))
                    break
                except Exception as exc:
                    error_count += 1
                    log.exception("Subtitle extraction failed for %s: %s", item.source, exc)
                    self._ui_queue.put(lambda iid=item_id, err=str(exc): self._on_item_error(iid, err))
                finally:
                    self._active_extractor = None

            self._ui_queue.put(
                lambda c=completed_count, s=skipped_count, e=error_count: self._on_batch_finished(c, s, e)
            )

        self._ensure_polling()
        threading.Thread(target=_worker, daemon=True).start()

    def cancel_extraction(self) -> None:
        self._cancel_batch = True
        if self._active_extractor is not None:
            self._active_extractor.cancel()
        self.btn_cancel.configure(state="disabled")
        self._set_status("Cancelling", "Stopping active transcription / FFmpeg processes…", "error")

    def _on_item_started(self, item_id: str, idx: int, total: int) -> None:
        item = self._get_item(item_id)
        if item is None:
            return
        item.status = "working"
        item.status_text = "Starting…"
        item.progress = 0.04
        card = self._queue_cards.get(item_id)
        if card is not None:
            card.update_from_item(item)
        self._set_status("Transcribing", f"[{idx}/{total}] Processing '{item.title[:42]}'…", "working")

    def _on_item_progress(self, item_id: str, msg: str, pct: Optional[float], idx: int, total: int) -> None:
        item = self._get_item(item_id)
        if item is None:
            return
        item.status_text = msg
        if pct is not None:
            item.progress = max(0.0, min(1.0, float(pct)))
        card = self._queue_cards.get(item_id)
        if card is not None:
            card.update_from_item(item)

        overall = ((idx - 1) + item.progress) / max(1, total)
        self.progress_bar.set(max(0.02, min(0.99, overall)))
        self.lbl_progress_msg.configure(text=f"[{idx}/{total}] {msg}", text_color=TEXT_PRIMARY)

    def _on_item_skipped(
        self, item_id: str, result: SRTExtractionResult, saved_path: str, idx: int, total: int
    ) -> None:
        item = self._get_item(item_id)
        if item is None:
            return
        item.status = "skipped"
        item.status_text = f"Skipped -> srt/{os.path.basename(saved_path)}"
        item.progress = 1.0
        item.srt_text = result.srt_text
        item.saved_srt_path = saved_path
        item.result = result
        if result.duration_sec > 0:
            item.meta_badge = format_duration_label(result.duration_sec)
        card = self._queue_cards.get(item_id)
        if card is not None:
            card.update_from_item(item)

        self.progress_bar.set(idx / max(1, total))
        if self._selected_item_id == item_id or not self._has_srt_content:
            self._select_queue_item(item_id)

    def _on_item_success(
        self, item_id: str, result: SRTExtractionResult, saved_path: str, idx: int, total: int
    ) -> None:
        item = self._get_item(item_id)
        if item is None:
            return
        if result.title:
            item.title = result.title
        if result.duration_sec > 0:
            item.meta_badge = format_duration_label(result.duration_sec)

        item.status = "done"
        item.progress = 1.0
        item.srt_text = result.srt_text
        item.saved_srt_path = saved_path
        item.result = result
        if saved_path:
            item.status_text = f"Saved -> srt/{os.path.basename(saved_path)}"
            self._last_saved_folder = os.path.dirname(saved_path)
        else:
            item.status_text = f"Done • {result.cues_count} cues"

        card = self._queue_cards.get(item_id)
        if card is not None:
            card.update_from_item(item)

        self.progress_bar.set(idx / max(1, total))
        if self._selected_item_id == item_id or not self._has_srt_content:
            self._select_queue_item(item_id)

        if saved_path:
            self._show_save_toast(saved_path)

    def _on_item_cancelled(self, item_id: str) -> None:
        item = self._get_item(item_id)
        if item is not None:
            item.status = "cancelled"
            item.status_text = "Cancelled"
            item.progress = 0.0
            card = self._queue_cards.get(item_id)
            if card is not None:
                card.update_from_item(item)

    def _on_item_missing_backend(self, item_id: str, notice_msg: str) -> None:
        item = self._get_item(item_id)
        if item is not None:
            item.status = "error"
            item.status_text = "Engine Missing"
            item.progress = 0.0
            card = self._queue_cards.get(item_id)
            if card is not None:
                card.update_from_item(item)
        self._set_status("Setup Needed", "No local Whisper engine or Whisper API key configured.", "warning")
        self.lbl_notice_text.configure(text=notice_msg)
        self.notice_banner.grid(row=1, column=0, sticky="ew", padx=14, pady=(2, 8))

    def _on_item_error(self, item_id: str, err_msg: str) -> None:
        item = self._get_item(item_id)
        if item is not None:
            item.status = "error"
            item.error_msg = err_msg
            item.status_text = "Error"
            item.progress = 0.0
            card = self._queue_cards.get(item_id)
            if card is not None:
                card.update_from_item(item)

    def _on_batch_finished(self, completed: int, skipped: int, errors: int) -> None:
        self._active_extractor = None
        self._set_busy_ui(False)
        self._refresh_queue_header()

        if self._cancel_batch:
            self.progress_bar.set(0.0)
            self._set_status("Cancelled", "Batch transcription cancelled cleanly.", "error")
            return

        if errors > 0 and completed == 0 and skipped == 0:
            self.progress_bar.set(0.0)
            if not self.notice_banner.winfo_ismapped():
                first_err = next((it.error_msg for it in self._queue_items if it.error_msg), "Extraction failed.")
                short = first_err if len(first_err) <= 95 else first_err[:92] + "…"
                self._set_status("Error", short, "error")
                messagebox.showerror("Subtitle Extraction Error", f"Failed to extract subtitles:\n\n{first_err}")
            return

        self.progress_bar.set(1.0)
        parts: list[str] = []
        if completed:
            parts.append(f"{completed} transcribed")
        if skipped:
            parts.append(f"{skipped} skipped")
        if errors:
            parts.append(f"{errors} failed")
        summary = ", ".join(parts) if parts else "Done"
        kind = "warning" if errors > 0 else "success"
        self._set_status("Batch Complete", f"Queue finished: {summary}.", kind)

    def _set_busy_ui(self, busy: bool) -> None:
        self._is_extracting = busy
        state = "disabled" if busy else "normal"
        self.btn_url_fetch.configure(state=state, text="Running Queue…" if busy else "Fetch / Generate SRT")
        self.btn_add_url.configure(state=state)
        self.btn_file_generate.configure(
            state="disabled" if (busy or len(self._queue_items) == 0) else "normal",
            text="Transcribing…" if busy else "Generate SRT",
        )
        self.btn_select_file.configure(state=state)
        self.mode_menu.configure(state=state)
        self.lang_menu.configure(state=state)
        self.model_menu.configure(state=state)
        self.words_menu.configure(state=state)
        self.switch_auto_save.configure(state=state)
        self.chk_skip_existing.configure(state=state)

        if busy:
            self.btn_cancel.configure(state="normal")
            self.btn_cancel.grid(row=0, column=3, padx=(0, 12), pady=8)
        else:
            self.btn_cancel.grid_remove()

    def _set_status(self, pill_text: str, msg: str, kind: str = "idle") -> None:
        palette = {
            "idle": (BG_CARD, TEXT_SECONDARY, TEXT_SECONDARY),
            "working": (ACCENT_SOFT_BG, ACCENT_TEXT, TEXT_PRIMARY),
            "success": (STATUS_SUCCESS_BG, STATUS_SUCCESS, TEXT_PRIMARY),
            "warning": (STATUS_WARNING_BG, STATUS_WARNING, TEXT_PRIMARY),
            "error": (STATUS_ERROR_BG, STATUS_ERROR, STATUS_ERROR),
        }
        pill_bg, pill_fg, msg_fg = palette.get(kind, palette["idle"])
        self.lbl_status_pill.configure(text=pill_text, fg_color=pill_bg, text_color=pill_fg)
        self.lbl_progress_msg.configure(text=msg, text_color=msg_fg)

    # ══════════════════════════════════════════════════════════════════════════
    #  Interactive SRT Preview / Editor & Actions
    # ══════════════════════════════════════════════════════════════════════════

    def _set_editor_srt(self, srt_text: str) -> None:
        self.srt_textbox.delete("1.0", "end")
        if srt_text.strip():
            self._has_srt_content = True
            self.srt_textbox.configure(text_color=TEXT_PRIMARY)
            self.srt_textbox.insert("1.0", srt_text)
        else:
            self._has_srt_content = False
            self.srt_textbox.configure(text_color=TEXT_MUTED)
            self.srt_textbox.insert("1.0", _PLACEHOLDER_HINT)

    def _on_editor_focus_in(self, _event=None) -> None:
        if not self._has_srt_content:
            current = self.srt_textbox.get("1.0", "end-1c")
            if current.strip() == _PLACEHOLDER_HINT.strip():
                self.srt_textbox.delete("1.0", "end")
                self.srt_textbox.configure(text_color=TEXT_PRIMARY)

    def _on_editor_key_release(self, _event=None) -> None:
        content = self.srt_textbox.get("1.0", "end-1c")
        if content.strip() == _PLACEHOLDER_HINT.strip():
            return
        has_text = bool(content.strip())
        self._has_srt_content = has_text

        sel = self._get_item(self._selected_item_id)
        if sel is not None:
            sel.srt_text = (content.strip() + "\n") if has_text else ""

        if has_text:
            cues, dur = count_srt_cues_and_duration(content)
            self.pill_cues.configure(text=f"Cues: {cues}")
            if dur > 0:
                self.pill_duration.configure(text=f"Duration: {format_duration_label(dur)}")
            self._set_action_buttons_enabled(cues > 0)
        else:
            self.pill_cues.configure(text="Cues: 0")
            self._set_action_buttons_enabled(False)

    def _update_metadata_pills(self, cues: int, duration_sec: float, source_label: str, title: str = "") -> None:
        self.pill_cues.configure(text=f"Cues: {cues}")
        self.pill_duration.configure(text=f"Duration: {format_duration_label(duration_sec)}")
        self.pill_source.configure(text=f"Source: {source_label or '—'}")
        clean_t = (title or "").strip()
        if len(clean_t) > 42:
            clean_t = clean_t[:39] + "…"
        self.lbl_media_title.configure(text=f"• {clean_t}" if clean_t else "")

    def _set_action_buttons_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        self.btn_export_srt.configure(state=state)
        self.btn_copy_srt.configure(state=state)
        self.btn_send_viral.configure(state=state if self.on_send_to_viral else "disabled")

    def get_srt_text(self) -> str:
        if not self._has_srt_content:
            return ""
        txt = self.srt_textbox.get("1.0", "end-1c").strip()
        if not txt or txt == _PLACEHOLDER_HINT.strip():
            return ""
        return txt + "\n"

    def _show_save_toast(self, saved_path: str) -> None:
        self._last_saved_folder = os.path.dirname(saved_path)
        self.lbl_toast.configure(text=f"Saved → srt/{os.path.basename(saved_path)}")
        self.toast_frame.pack(side="left")
        if self._toast_after_id is not None:
            try:
                self.after_cancel(self._toast_after_id)
            except Exception:
                pass
        self._toast_after_id = self.after(
            8000,
            lambda: self.toast_frame.winfo_exists() and self.toast_frame.pack_forget(),
        )

    def _open_last_srt_folder(self) -> None:
        folder = self._last_saved_folder
        if not folder or not os.path.isdir(folder):
            return
        try:
            if sys.platform == "win32":
                os.startfile(folder)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
        except Exception as exc:
            log.warning("Could not open srt folder %s: %s", folder, exc)

    def export_srt(self) -> None:
        srt_text = self.get_srt_text()
        if not srt_text:
            return

        sel = self._get_item(self._selected_item_id)
        if sel is not None:
            source = sel.source
            is_url = sel.is_url
            title = sel.result.title if sel.result and sel.result.title else sel.title
        elif self._last_result is not None:
            source = self._last_result.source_input
            is_url = self._last_result.is_url
            title = self._last_result.title
        else:
            is_url = self._current_mode == _MODE_URL
            source = self.entry_url.get().strip() if is_url else (self.filepath or "")
            title = Path(source).stem if (source and not is_url) else "subtitles"

        try:
            save_path = save_srt_to_target(
                srt_text=srt_text,
                source=source,
                is_url=is_url,
                title=title,
                default_output_folder=self._default_output_folder(),
            )
            if sel is not None:
                sel.srt_text = srt_text
                sel.saved_srt_path = save_path
                sel.status = "done"
                sel.status_text = f"Saved -> srt/{os.path.basename(save_path)}"
                card = self._queue_cards.get(sel.item_id)
                if card is not None:
                    card.update_from_item(sel)

            self._set_status("Exported", f"Saved to srt/{os.path.basename(save_path)}.", "success")
            self._show_save_toast(save_path)
        except Exception as exc:
            messagebox.showerror("Export Error", f"Could not save .srt file:\n{exc}")

    def copy_srt(self) -> None:
        srt_text = self.get_srt_text()
        if not srt_text:
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(srt_text)
            self.update_idletasks()
            self.btn_copy_srt.configure(text="Copied!")
            self.after(1500, lambda: self.btn_copy_srt.winfo_exists() and self.btn_copy_srt.configure(text="Copy SRT"))
        except Exception as exc:
            messagebox.showerror("Clipboard Error", f"Failed copying SRT:\n{exc}")

    def send_to_viral_clipper(self) -> None:
        srt_text = self.get_srt_text()
        if not srt_text or not self.on_send_to_viral:
            return

        sel = self._get_item(self._selected_item_id)
        if sel is not None and sel.result is not None:
            src_input = sel.result.source_input or sel.source
            is_url = sel.result.is_url
            title = sel.result.title or sel.title
            dur = sel.result.duration_sec
            src_lbl = sel.result.source_label
        elif sel is not None:
            src_input = sel.source
            is_url = sel.is_url
            title = sel.title if is_url else Path(sel.source).stem
            _, dur = count_srt_cues_and_duration(srt_text)
            src_lbl = "AI Subtitles"
        elif self._last_result and self._last_result.source_input:
            src_input = self._last_result.source_input
            is_url = self._last_result.is_url
            title = self._last_result.title
            dur = self._last_result.duration_sec
            src_lbl = self._last_result.source_label
        else:
            is_url = self._current_mode == _MODE_URL
            src_input = self.entry_url.get().strip() if is_url else (self.filepath or "")
            title = "" if is_url else (Path(src_input).stem if src_input else "")
            _, dur = count_srt_cues_and_duration(srt_text)
            src_lbl = "AI Subtitles"

        self.on_send_to_viral(src_input, srt_text, is_url, title, dur, src_lbl)
