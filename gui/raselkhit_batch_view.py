"""
AI Batch Correction (Raselkhit) View for AI Subtitles Studio.

Obsidian Edition pro-tool interface wrapping `core.raselkhit_batch` (`batch_prepare.py`):
- Daily/Draft folder picker (Browse + Drag & Drop) with Explorer-style table
- Multi-provider AI config (Google Gemini default with `gemini-3.5-flash-lite`,
  OpenAI, Anthropic, Custom OpenAI-Compatible) + live `Check API` validation
- SRT Save Location modes (Replace, Alongside `_clean`/`_edited`, `_prepared/`)
- Granular decoupled output checkboxes + `SRT Only` / `Select All` presets
- Rate-limit delay, Pause/Resume/Stop controls, progress bar, and toggleable log drawer
"""

from __future__ import annotations

import copy
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Callable, Optional

import customtkinter as ctk

from core.raselkhit_batch import (
    DEFAULT_MODELS_BY_PROVIDER,
    PROVIDER_CUSTOM,
    PROVIDER_GEMINI,
    PROVIDER_OPTIONS,
    ApiCheckResult,
    BatchVideoItem,
    RaselkhitBatchConfig,
    RaselkhitBatchRunner,
    RaselkhitOutputSelection,
    check_api_key,
    resolve_default_api_key,
    scan_batch_folder,
)
from core.srt_extractor import format_duration_label
from gui.icons import get_icon
from gui.theme import (
    ACCENT_HOVER,
    ACCENT_PRIMARY,
    ACCENT_SOFT_BG,
    ACCENT_TEXT,
    BG_CARD,
    BG_CARD_HOVER,
    BG_INPUT,
    BG_PANEL,
    BG_ROOT,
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
from utils.config import save_settings
from utils.logger import get_logger

log = get_logger(__name__)


class _ExplorerVideoRow(ctk.CTkFrame):
    """Single Windows Explorer-style table row for a scanned batch video."""

    def __init__(
        self,
        master,
        item: BatchVideoItem,
        on_toggle: Callable[[str, bool], None],
    ) -> None:
        super().__init__(
            master,
            fg_color=BG_CARD,
            corner_radius=6,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        self.item_id = item.item_id
        self._on_toggle = on_toggle

        self.grid_columnconfigure(1, weight=3)
        self.grid_columnconfigure(2, weight=2)
        self.grid_columnconfigure(3, weight=1)
        self.grid_columnconfigure(4, weight=1)
        self.grid_columnconfigure(5, weight=2)

        self.var_sel = ctk.BooleanVar(value=item.selected)
        self.chk = ctk.CTkCheckBox(
            self,
            text="",
            variable=self.var_sel,
            width=22,
            height=22,
            checkbox_width=16,
            checkbox_height=16,
            fg_color=ACCENT_PRIMARY,
            hover_color=ACCENT_HOVER,
            command=lambda: self._on_toggle(self.item_id, bool(self.var_sel.get())),
        )
        self.chk.grid(row=0, column=0, padx=(8, 4), pady=6)

        fname = item.mp4_path.name
        if len(fname) > 30:
            fname = fname[:27] + "..."
        self.lbl_name = ctk.CTkLabel(
            self,
            text=fname,
            font=(FONT_MONO, 11, "bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        )
        self.lbl_name.grid(row=0, column=1, sticky="ew", padx=(4, 6), pady=6)

        dur_txt = format_duration_label(item.duration_sec) if item.duration_sec else "--:--"
        self.lbl_meta = ctk.CTkLabel(
            self,
            text=f"{item.size_mb:.1f} MB • {dur_txt}",
            font=(FONT_MONO, 10),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self.lbl_meta.grid(row=0, column=2, sticky="ew", padx=4, pady=6)

        srt_ok = bool(item.srt_path and item.srt_path.is_file())
        self.lbl_srt = ctk.CTkLabel(
            self,
            text="Found" if srt_ok else "Missing",
            font=(FONT_FAMILY, 10, "bold"),
            text_color=STATUS_SUCCESS if srt_ok else STATUS_WARNING,
            fg_color=STATUS_SUCCESS_BG if srt_ok else STATUS_WARNING_BG,
            corner_radius=5,
            padx=7,
            pady=2,
        )
        self.lbl_srt.grid(row=0, column=3, padx=4, pady=6)

        brief_ok = item.brief_matched
        self.lbl_brief = ctk.CTkLabel(
            self,
            text="Matched" if brief_ok else "Missing",
            font=(FONT_FAMILY, 10, "bold"),
            text_color=STATUS_SUCCESS if brief_ok else TEXT_MUTED,
            fg_color=STATUS_SUCCESS_BG if brief_ok else BG_INPUT,
            corner_radius=5,
            padx=7,
            pady=2,
        )
        self.lbl_brief.grid(row=0, column=4, padx=4, pady=6)

        self.lbl_state = ctk.CTkLabel(
            self,
            text=item.state,
            font=(FONT_FAMILY, 10, "bold"),
            text_color=TEXT_SECONDARY,
            fg_color=BG_INPUT,
            corner_radius=5,
            padx=8,
            pady=2,
        )
        self.lbl_state.grid(row=0, column=5, sticky="e", padx=(4, 8), pady=6)

    def set_checked(self, val: bool) -> None:
        self.var_sel.set(bool(val))

    def set_state(self, state: str, detail: str = "") -> None:
        palette = {
            "Queued": (BG_INPUT, TEXT_SECONDARY),
            "Processing": (ACCENT_SOFT_BG, ACCENT_TEXT),
            "Done": (STATUS_SUCCESS_BG, STATUS_SUCCESS),
            "Skipped": (STATUS_WARNING_BG, STATUS_WARNING),
            "Error": (STATUS_ERROR_BG, STATUS_ERROR),
        }
        bg, fg = palette.get(state, palette["Queued"])
        txt = state if not detail or state in ("Queued", "Done", "Skipped") else f"{state}: {detail[:18]}"
        self.lbl_state.configure(text=txt, fg_color=bg, text_color=fg)


class RaselkhitBatchView(ctk.CTkFrame):
    """Dedicated Obsidian view for AI Batch Correction (Raselkhit)."""

    def __init__(
        self,
        master,
        settings: dict,
        on_back: Callable[[], None],
        **kwargs,
    ) -> None:
        super().__init__(master, fg_color=BG_ROOT, **kwargs)
        self.settings = settings
        self.on_back = on_back

        self._daily_dir: Optional[Path] = None
        self._items: list[BatchVideoItem] = []
        self._rows: dict[str, _ExplorerVideoRow] = {}
        self._runner: Optional[RaselkhitBatchRunner] = None
        self._is_running: bool = False
        self._is_scanning: bool = False
        self._log_visible: bool = False
        self._key_visible: bool = False
        self._ui_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._polling: bool = False

        self._build_ui()
        self._restore_saved_folder()

    def get_dnd_targets(self) -> list:
        targets = [
            self,
            self.folder_bar,
            self.entry_folder,
            self.table_scroll,
            getattr(self.table_scroll, "_parent_canvas", None),
        ]
        return [t for t in targets if t is not None]

    def cleanup(self) -> None:
        if self._runner is not None:
            self._runner.stop()
        self._is_running = False
        self._polling = False

    # ══════════════════════════════════════════════════════════════════════════
    #  UI Construction
    # ══════════════════════════════════════════════════════════════════════════

    def _build_ui(self) -> None:
        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)

        # ── Top Header Bar ────────────────────────────────────────────────────
        hdr = ctk.CTkFrame(
            self,
            fg_color=BG_PANEL,
            corner_radius=RADIUS_PANEL,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        hdr.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        hdr.grid_columnconfigure(1, weight=1)

        ctk.CTkButton(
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
            command=self._handle_back,
        ).grid(row=0, column=0, padx=(12, 10), pady=10)

        title_box = ctk.CTkFrame(hdr, fg_color="transparent")
        title_box.grid(row=0, column=1, sticky="ew", pady=8)
        ctk.CTkLabel(
            title_box,
            text="AI Batch Correction (Raselkhit)",
            font=(FONT_FAMILY, 15, "bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).pack(anchor="w")
        ctk.CTkLabel(
            title_box,
            text="Match daily folder videos with srt/ and task briefs for Darija/French/English correction and planning",
            font=(FONT_FAMILY, 11),
            text_color=TEXT_SECONDARY,
            anchor="w",
        ).pack(anchor="w")

        hdr_right = ctk.CTkFrame(hdr, fg_color="transparent")
        hdr_right.grid(row=0, column=2, padx=12, pady=10)

        self.lbl_hdr_api_pill = ctk.CTkLabel(
            hdr_right,
            text="API: Not Checked",
            font=(FONT_MONO, 10, "bold"),
            text_color=TEXT_SECONDARY,
            fg_color=BG_CARD,
            corner_radius=7,
            padx=10,
            pady=4,
        )
        self.lbl_hdr_api_pill.pack(side="left", padx=(0, 8))

        self.btn_open_out = ctk.CTkButton(
            hdr_right,
            text="Open Output Folder",
            image=get_icon("folder", size=14, color=TEXT_PRIMARY, accent=ACCENT_TEXT),
            compound="left",
            height=32,
            width=155,
            corner_radius=8,
            font=(FONT_FAMILY, 11, "bold"),
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            border_width=1,
            border_color=BORDER_SUBTLE,
            command=self._open_output_folder,
        )
        self.btn_open_out.pack(side="left")

        # ── Main 2-Column Workspace ───────────────────────────────────────────
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew")
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=3, minsize=460)
        body.grid_columnconfigure(1, weight=2, minsize=340)

        # Left Column: Folder Picker + Explorer Table + Execution Bar + Log
        left_col = ctk.CTkFrame(body, fg_color="transparent")
        left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        left_col.grid_rowconfigure(1, weight=1)
        left_col.grid_columnconfigure(0, weight=1)

        # Folder Picker Card
        self.folder_bar = ctk.CTkFrame(
            left_col,
            fg_color=BG_PANEL,
            corner_radius=RADIUS_PANEL,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        self.folder_bar.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        self.folder_bar.grid_columnconfigure(0, weight=1)

        self.entry_folder = ctk.CTkEntry(
            self.folder_bar,
            placeholder_text="Select or drop daily batch folder (e.g. 16-12-26 or Draft/)...",
            height=36,
            corner_radius=8,
            fg_color=BG_INPUT,
            border_width=1,
            border_color=BORDER_SUBTLE,
            font=(FONT_MONO, 11),
        )
        self.entry_folder.grid(row=0, column=0, sticky="ew", padx=(12, 8), pady=10)
        self.entry_folder.bind("<Return>", lambda _e: self.load_folder(self.entry_folder.get().strip()))

        self.btn_browse = ctk.CTkButton(
            self.folder_bar,
            text="Browse Folder",
            image=get_icon("folder", size=14, color=TEXT_PRIMARY, accent=ACCENT_TEXT),
            compound="left",
            height=36,
            width=128,
            corner_radius=8,
            font=(FONT_FAMILY, 11, "bold"),
            fg_color=ACCENT_PRIMARY,
            hover_color=ACCENT_HOVER,
            command=self._browse_folder,
        )
        self.btn_browse.grid(row=0, column=1, padx=(0, 6), pady=10)

        self.btn_rescan = ctk.CTkButton(
            self.folder_bar,
            text="Rescan",
            height=36,
            width=74,
            corner_radius=8,
            font=(FONT_FAMILY, 11, "bold"),
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            border_width=1,
            border_color=BORDER_SUBTLE,
            command=lambda: self.load_folder(self.entry_folder.get().strip()),
        )
        self.btn_rescan.grid(row=0, column=2, padx=(0, 12), pady=10)

        # Explorer Table Card
        table_card = ctk.CTkFrame(
            left_col,
            fg_color=BG_PANEL,
            corner_radius=RADIUS_PANEL,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        table_card.grid(row=1, column=0, sticky="nsew", pady=(0, 10))
        table_card.grid_rowconfigure(2, weight=1)
        table_card.grid_columnconfigure(0, weight=1)

        # Table Toolbar
        tbl_top = ctk.CTkFrame(table_card, fg_color="transparent")
        tbl_top.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 4))
        tbl_top.grid_columnconfigure(0, weight=1)

        self.lbl_table_summary = ctk.CTkLabel(
            tbl_top,
            text="0 videos matched",
            font=(FONT_FAMILY, 11, "bold"),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self.lbl_table_summary.grid(row=0, column=0, sticky="w")

        ctk.CTkButton(
            tbl_top,
            text="Select All",
            height=24,
            width=78,
            corner_radius=6,
            font=(FONT_FAMILY, 10, "bold"),
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            border_width=1,
            border_color=BORDER_SUBTLE,
            command=lambda: self._set_all_selected(True),
        ).grid(row=0, column=1, padx=(0, 6))

        ctk.CTkButton(
            tbl_top,
            text="None",
            height=24,
            width=56,
            corner_radius=6,
            font=(FONT_FAMILY, 10, "bold"),
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            border_width=1,
            border_color=BORDER_SUBTLE,
            command=lambda: self._set_all_selected(False),
        ).grid(row=0, column=2)

        # Explorer Column Header Row
        col_hdr = ctk.CTkFrame(table_card, fg_color=BG_CARD, corner_radius=6, height=28)
        col_hdr.grid(row=1, column=0, sticky="ew", padx=12, pady=(2, 4))
        col_hdr.grid_columnconfigure(1, weight=3)
        col_hdr.grid_columnconfigure(2, weight=2)
        col_hdr.grid_columnconfigure(3, weight=1)
        col_hdr.grid_columnconfigure(4, weight=1)
        col_hdr.grid_columnconfigure(5, weight=2)

        for ci, label, st in (
            (0, "  ", "w"),
            (1, "VIDEO FILE", "w"),
            (2, "SIZE / DUR", "w"),
            (3, "RAW .SRT", ""),
            (4, "BRIEF", ""),
            (5, "STATE", "e"),
        ):
            ctk.CTkLabel(
                col_hdr,
                text=label,
                font=(FONT_FAMILY, 9, "bold"),
                text_color=TEXT_MUTED,
            ).grid(row=0, column=ci, sticky=st, padx=8, pady=4)

        self.table_scroll = ctk.CTkScrollableFrame(
            table_card,
            fg_color=BG_INPUT,
            corner_radius=RADIUS_CARD,
            border_width=1,
            border_color=BORDER_SUBTLE,
            scrollbar_button_color=BG_CARD_HOVER,
            scrollbar_button_hover_color=ACCENT_PRIMARY,
        )
        self.table_scroll.grid(row=2, column=0, sticky="nsew", padx=12, pady=(0, 12))
        self.table_scroll.grid_columnconfigure(0, weight=1)

        self.lbl_table_empty = ctk.CTkLabel(
            self.table_scroll,
            text="Browse or drop a batch folder containing .mp4 videos,\noptional srt/ subfolder, and optional mapping .md.",
            font=(FONT_FAMILY, 11),
            text_color=TEXT_MUTED,
            justify="center",
        )
        self.lbl_table_empty.grid(row=0, column=0, pady=56, padx=16)

        # Progress & Log Drawer Card
        exec_bar = ctk.CTkFrame(
            left_col,
            fg_color=BG_PANEL,
            corner_radius=RADIUS_PANEL,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        exec_bar.grid(row=2, column=0, sticky="ew")
        exec_bar.grid_columnconfigure(1, weight=1)

        self.lbl_batch_progress = ctk.CTkLabel(
            exec_bar,
            text="Idle",
            font=(FONT_MONO, 11, "bold"),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self.lbl_batch_progress.grid(row=0, column=0, padx=(12, 10), pady=10)

        self.batch_progress_bar = ctk.CTkProgressBar(
            exec_bar,
            height=6,
            corner_radius=3,
            progress_color=ACCENT_PRIMARY,
            fg_color=BG_INPUT,
        )
        self.batch_progress_bar.set(0)
        self.batch_progress_bar.grid(row=0, column=1, sticky="ew", padx=6, pady=10)

        self.btn_toggle_log = ctk.CTkButton(
            exec_bar,
            text="Show Log",
            height=26,
            width=84,
            corner_radius=6,
            font=(FONT_FAMILY, 10, "bold"),
            fg_color=BG_CARD,
            hover_color=BG_CARD_HOVER,
            border_width=1,
            border_color=BORDER_SUBTLE,
            command=self._toggle_log_drawer,
        )
        self.btn_toggle_log.grid(row=0, column=2, padx=(6, 12), pady=10)

        self.log_textbox = ctk.CTkTextbox(
            exec_bar,
            height=110,
            fg_color=BG_INPUT,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=8,
            font=(FONT_MONO, 10),
            text_color=TEXT_SECONDARY,
            wrap="word",
        )

        # Right Column: Scrollable Configuration & Run Panel
        right_scroll = ctk.CTkScrollableFrame(
            body,
            fg_color=BG_PANEL,
            corner_radius=RADIUS_PANEL,
            border_width=1,
            border_color=BORDER_SUBTLE,
            scrollbar_button_color=BG_CARD_HOVER,
            scrollbar_button_hover_color=ACCENT_PRIMARY,
        )
        right_scroll.grid(row=0, column=1, sticky="nsew")
        right_scroll.grid_columnconfigure(0, weight=1)

        # ── Section B: Multi-Provider AI API & Check Button ───────────────────
        api_sec = self._make_section(right_scroll, 0, "AI PROVIDER & API KEY")

        ctk.CTkLabel(
            api_sec, text="Provider", font=(FONT_FAMILY, 10, "bold"), text_color=TEXT_SECONDARY, anchor="w"
        ).pack(fill="x", padx=10, pady=(4, 2))
        self.opt_provider = ctk.CTkOptionMenu(
            api_sec,
            values=PROVIDER_OPTIONS,
            height=32,
            corner_radius=8,
            fg_color=BG_INPUT,
            button_color=BG_CARD_HOVER,
            button_hover_color=ACCENT_PRIMARY,
            font=(FONT_FAMILY, 11, "bold"),
            command=self._on_provider_changed,
        )
        saved_provider = str(self.settings.get("raselkhit_provider") or PROVIDER_GEMINI)
        if saved_provider not in PROVIDER_OPTIONS:
            saved_provider = PROVIDER_GEMINI
        self.opt_provider.set(saved_provider)
        self.opt_provider.pack(fill="x", padx=10, pady=(0, 8))

        # API Key + Show/Hide + Check API
        ctk.CTkLabel(
            api_sec, text="API Key", font=(FONT_FAMILY, 10, "bold"), text_color=TEXT_SECONDARY, anchor="w"
        ).pack(fill="x", padx=10, pady=(0, 2))
        key_row = ctk.CTkFrame(api_sec, fg_color="transparent")
        key_row.pack(fill="x", padx=10, pady=(0, 6))
        key_row.grid_columnconfigure(0, weight=1)

        self.entry_api_key = ctk.CTkEntry(
            key_row,
            placeholder_text="AQ... or sk-...",
            show="•",
            height=32,
            font=(FONT_MONO, 11),
            fg_color=BG_INPUT,
            border_color=BORDER_SUBTLE,
        )
        self.entry_api_key.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        init_key = resolve_default_api_key(saved_provider, self.settings)
        if init_key:
            self.entry_api_key.insert(0, init_key)
        self.entry_api_key.bind("<FocusOut>", lambda _e: self._persist_api_fields())

        self.btn_toggle_key = ctk.CTkButton(
            key_row,
            text="Show",
            width=52,
            height=32,
            corner_radius=8,
            font=(FONT_FAMILY, 10, "bold"),
            fg_color=BG_PANEL,
            hover_color=BG_CARD_HOVER,
            border_width=1,
            border_color=BORDER_SUBTLE,
            command=self._toggle_key_visibility,
        )
        self.btn_toggle_key.grid(row=0, column=1, padx=(0, 4))

        self.btn_check_api = ctk.CTkButton(
            key_row,
            text="Check API",
            width=84,
            height=32,
            corner_radius=8,
            font=(FONT_FAMILY, 10, "bold"),
            fg_color=ACCENT_PRIMARY,
            hover_color=ACCENT_HOVER,
            command=self._run_check_api,
        )
        self.btn_check_api.grid(row=0, column=2)

        self.lbl_api_status = ctk.CTkLabel(
            api_sec,
            text="Enter API key and click Check API to verify",
            font=(FONT_FAMILY, 10),
            text_color=TEXT_MUTED,
            anchor="w",
            wraplength=290,
            justify="left",
        )
        self.lbl_api_status.pack(fill="x", padx=10, pady=(0, 6))

        # Custom endpoint row (visible only for Custom OpenAI-Compatible)
        self.custom_ep_wrap = ctk.CTkFrame(api_sec, fg_color="transparent")
        ctk.CTkLabel(
            self.custom_ep_wrap,
            text="Custom Endpoint URL",
            font=(FONT_FAMILY, 10, "bold"),
            text_color=TEXT_SECONDARY,
            anchor="w",
        ).pack(fill="x", pady=(0, 2))
        self.entry_custom_ep = ctk.CTkEntry(
            self.custom_ep_wrap,
            height=30,
            font=(FONT_MONO, 10),
            fg_color=BG_INPUT,
            border_color=BORDER_SUBTLE,
        )
        self.entry_custom_ep.insert(
            0, str(self.settings.get("raselkhit_custom_endpoint") or "https://api.openai.com/v1/chat/completions")
        )
        self.entry_custom_ep.pack(fill="x", pady=(0, 6))
        self.entry_custom_ep.bind("<FocusOut>", lambda _e: self._persist_api_fields())
        if saved_provider == PROVIDER_CUSTOM:
            self.custom_ep_wrap.pack(fill="x", padx=10)

        # Model Dropdown
        ctk.CTkLabel(
            api_sec, text="Model", font=(FONT_FAMILY, 10, "bold"), text_color=TEXT_SECONDARY, anchor="w"
        ).pack(fill="x", padx=10, pady=(0, 2))
        init_models = list(DEFAULT_MODELS_BY_PROVIDER.get(saved_provider, ["gemini-3.5-flash-lite"]))
        saved_model = str(self.settings.get("raselkhit_model") or init_models[0])
        if saved_model not in init_models:
            init_models.insert(0, saved_model)
        self.opt_model = ctk.CTkOptionMenu(
            api_sec,
            values=init_models,
            height=32,
            corner_radius=8,
            fg_color=BG_INPUT,
            button_color=BG_CARD_HOVER,
            button_hover_color=ACCENT_PRIMARY,
            font=(FONT_MONO, 11, "bold"),
            command=self._on_model_changed,
        )
        self.opt_model.set(saved_model)
        self.opt_model.pack(fill="x", padx=10, pady=(0, 10))

        # ── Section C: SRT Save Location & Conflict Handling ──────────────────
        save_sec = self._make_section(right_scroll, 1, "SRT SAVE LOCATION")

        self.var_save_mode = ctk.StringVar(value=str(self.settings.get("raselkhit_save_mode") or "alongside"))
        for val, lbl in (
            ("replace", "Replace existing .srt (overwrites raw file)"),
            ("alongside", "Save alongside existing (keeps original untouched)"),
            ("prepared", "Dedicated _prepared/<POST_ID>/ subfolder"),
        ):
            ctk.CTkRadioButton(
                save_sec,
                text=lbl,
                variable=self.var_save_mode,
                value=val,
                font=(FONT_FAMILY, 11),
                text_color=TEXT_PRIMARY,
                fg_color=ACCENT_PRIMARY,
                hover_color=ACCENT_HOVER,
                command=self._on_save_mode_changed,
            ).pack(anchor="w", padx=10, pady=3)

        self.suffix_row = ctk.CTkFrame(save_sec, fg_color="transparent")
        ctk.CTkLabel(
            self.suffix_row, text="Suffix:", font=(FONT_FAMILY, 10, "bold"), text_color=TEXT_SECONDARY
        ).pack(side="left", padx=(0, 8))
        self.seg_suffix = ctk.CTkSegmentedButton(
            self.suffix_row,
            values=["_clean", "_edited"],
            height=26,
            font=(FONT_MONO, 10, "bold"),
            fg_color=BG_INPUT,
            selected_color=ACCENT_PRIMARY,
            selected_hover_color=ACCENT_HOVER,
            command=self._on_suffix_changed,
        )
        saved_suf = str(self.settings.get("raselkhit_alongside_suffix") or "clean")
        self.seg_suffix.set("_edited" if saved_suf == "edited" else "_clean")
        self.seg_suffix.pack(side="left")
        if self.var_save_mode.get() == "alongside":
            self.suffix_row.pack(fill="x", padx=28, pady=(2, 8))
        else:
            self.suffix_row.pack_forget()

        # ── Section E: Granular Output Selector ───────────────────────────────
        out_sec = self._make_section(right_scroll, 2, "OUTPUTS TO GENERATE")

        preset_row = ctk.CTkFrame(out_sec, fg_color="transparent")
        preset_row.pack(fill="x", padx=10, pady=(2, 6))
        ctk.CTkButton(
            preset_row,
            text="SRT Only",
            height=24,
            width=82,
            corner_radius=6,
            font=(FONT_FAMILY, 10, "bold"),
            fg_color=BG_PANEL,
            hover_color=ACCENT_PRIMARY,
            border_width=1,
            border_color=BORDER_SUBTLE,
            command=self._preset_srt_only,
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            preset_row,
            text="Select All",
            height=24,
            width=82,
            corner_radius=6,
            font=(FONT_FAMILY, 10, "bold"),
            fg_color=BG_PANEL,
            hover_color=ACCENT_PRIMARY,
            border_width=1,
            border_color=BORDER_SUBTLE,
            command=self._preset_select_all,
        ).pack(side="left")

        outs_cfg = self.settings.get("raselkhit_outputs") or {}
        self.var_out_clean = ctk.BooleanVar(value=bool(outs_cfg.get("clean_srt", True)))
        self.var_out_hook = ctk.BooleanVar(value=bool(outs_cfg.get("hook_srt", False)))
        self.var_out_plan = ctk.BooleanVar(value=bool(outs_cfg.get("plan_md", False)))
        self.var_out_note = ctk.BooleanVar(value=bool(outs_cfg.get("clickup_note", False)))
        self.var_out_summary = ctk.BooleanVar(value=bool(outs_cfg.get("batch_summary", False)))

        for var, label in (
            (self.var_out_clean, "Clean SRT (_clean.srt — 1-3 words, no punct)"),
            (self.var_out_hook, "Hook-Only SRT (_hook_only.srt)"),
            (self.var_out_plan, "Edit Plan & Summary MD (_plan.md)"),
            (self.var_out_note, "ClickUp Note (_note.txt — zero hyphens)"),
            (self.var_out_summary, "Batch Summary / State MD (BATCH_SUMMARY.md)"),
        ):
            ctk.CTkCheckBox(
                out_sec,
                text=label,
                variable=var,
                font=(FONT_FAMILY, 11),
                fg_color=ACCENT_PRIMARY,
                hover_color=ACCENT_HOVER,
                checkbox_width=17,
                checkbox_height=17,
                command=self._persist_outputs,
            ).pack(anchor="w", padx=10, pady=3)

        # ── Section D: Batch Execution & Rate-Limit Protection ────────────────
        run_sec = self._make_section(right_scroll, 3, "EXECUTION & RATE LIMITS")

        delay_row = ctk.CTkFrame(run_sec, fg_color="transparent")
        delay_row.pack(fill="x", padx=10, pady=(4, 6))
        ctk.CTkLabel(
            delay_row,
            text="Delay between videos (sec):",
            font=(FONT_FAMILY, 11),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")
        self.entry_delay = ctk.CTkEntry(
            delay_row,
            width=64,
            height=28,
            font=(FONT_MONO, 11, "bold"),
            fg_color=BG_INPUT,
            border_color=BORDER_SUBTLE,
            justify="center",
        )
        self.entry_delay.insert(0, str(self.settings.get("raselkhit_delay_sec", 4.0)))
        self.entry_delay.pack(side="right")

        self.var_skip_done = ctk.BooleanVar(value=bool(self.settings.get("raselkhit_skip_completed", True)))
        ctk.CTkCheckBox(
            run_sec,
            text="Skip already completed",
            variable=self.var_skip_done,
            font=(FONT_FAMILY, 11),
            fg_color=ACCENT_PRIMARY,
            hover_color=ACCENT_HOVER,
            checkbox_width=17,
            checkbox_height=17,
            command=lambda: self._save_bool("raselkhit_skip_completed", self.var_skip_done.get()),
        ).pack(anchor="w", padx=10, pady=3)

        self.var_auto_whisper = ctk.BooleanVar(value=bool(self.settings.get("raselkhit_auto_transcribe", True)))
        ctk.CTkCheckBox(
            run_sec,
            text="Auto-transcribe missing .srt (CUDA Whisper)",
            variable=self.var_auto_whisper,
            font=(FONT_FAMILY, 11),
            fg_color=ACCENT_PRIMARY,
            hover_color=ACCENT_HOVER,
            checkbox_width=17,
            checkbox_height=17,
            command=self._on_auto_whisper_toggled,
        ).pack(anchor="w", padx=10, pady=(3, 10))

        # Action Buttons Row
        act_row = ctk.CTkFrame(run_sec, fg_color="transparent")
        act_row.pack(fill="x", padx=10, pady=(0, 10))
        act_row.grid_columnconfigure(0, weight=2)
        act_row.grid_columnconfigure((1, 2), weight=1)

        self.btn_start = ctk.CTkButton(
            act_row,
            text="Start Batch",
            image=get_icon("play", size=14, color=TEXT_PRIMARY),
            compound="left",
            height=36,
            corner_radius=RADIUS_BTN,
            font=(FONT_FAMILY, 12, "bold"),
            fg_color=ACCENT_PRIMARY,
            hover_color=ACCENT_HOVER,
            command=self._start_batch,
        )
        self.btn_start.grid(row=0, column=0, sticky="ew", padx=(0, 6))

        self.btn_pause = ctk.CTkButton(
            act_row,
            text="Pause",
            height=36,
            corner_radius=RADIUS_BTN,
            font=(FONT_FAMILY, 11, "bold"),
            fg_color=BG_PANEL,
            hover_color=BG_CARD_HOVER,
            border_width=1,
            border_color=BORDER_SUBTLE,
            state="disabled",
            command=self._toggle_pause,
        )
        self.btn_pause.grid(row=0, column=1, sticky="ew", padx=(0, 6))

        self.btn_stop = ctk.CTkButton(
            act_row,
            text="Stop",
            height=36,
            corner_radius=RADIUS_BTN,
            font=(FONT_FAMILY, 11, "bold"),
            fg_color=CANCEL_BG,
            hover_color=CANCEL_HOVER,
            state="disabled",
            command=self._stop_batch,
        )
        self.btn_stop.grid(row=0, column=2, sticky="ew")

    @staticmethod
    def _make_section(parent, row: int, title: str) -> ctk.CTkFrame:
        frame = ctk.CTkFrame(
            parent,
            fg_color=BG_CARD,
            corner_radius=RADIUS_CARD,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        frame.grid(row=row, column=0, sticky="ew", padx=8, pady=(8 if row == 0 else 0, 8))
        ctk.CTkLabel(
            frame,
            text=title,
            font=(FONT_FAMILY, 9, "bold"),
            text_color=TEXT_MUTED,
            anchor="w",
        ).pack(fill="x", padx=10, pady=(8, 2))
        return frame

    # ══════════════════════════════════════════════════════════════════════════
    #  Folder Scanning & Explorer Table
    # ══════════════════════════════════════════════════════════════════════════

    def _restore_saved_folder(self) -> None:
        last_dir = str(self.settings.get("raselkhit_last_dir") or "").strip()
        if last_dir and os.path.isdir(last_dir):
            self.entry_folder.delete(0, "end")
            self.entry_folder.insert(0, last_dir)
            self.load_folder(last_dir)

    def _browse_folder(self) -> None:
        folder = filedialog.askdirectory(title="Select Daily Batch Folder (e.g. 16-12-26 or Draft/)")
        if folder:
            self.load_folder(folder)

    def load_folder(self, folder_path: str) -> None:
        cleaned = (folder_path or "").strip().strip("{}").strip('"').strip("'")
        if not cleaned or not os.path.isdir(cleaned):
            messagebox.showwarning("Folder Not Found", f"Could not find batch folder:\n{cleaned}")
            return
        if self._is_running or self._is_scanning:
            return

        self._daily_dir = Path(cleaned).resolve()
        self.entry_folder.delete(0, "end")
        self.entry_folder.insert(0, str(self._daily_dir))
        self.settings["raselkhit_last_dir"] = str(self._daily_dir)
        save_settings(self.settings)

        self._is_scanning = True
        self.lbl_table_summary.configure(text="Scanning folder...")
        self._ensure_polling()

        def _scan() -> None:
            try:
                items = scan_batch_folder(self._daily_dir, probe_durations=True)
                self._ui_queue.put(lambda it=items: self._on_scan_done(it))
            except Exception as exc:
                self._ui_queue.put(lambda e=str(exc): self._on_scan_error(e))

        threading.Thread(target=_scan, daemon=True).start()

    def _on_scan_done(self, items: list[BatchVideoItem]) -> None:
        self._is_scanning = False
        self._items = items
        self._apply_auto_whisper_selection()
        self._render_table()

    def _on_auto_whisper_toggled(self) -> None:
        enabled = bool(self.var_auto_whisper.get())
        self._save_bool("raselkhit_auto_transcribe", enabled)
        self._apply_auto_whisper_selection(update_rows=True)
        self._update_table_summary()

    def _apply_auto_whisper_selection(self, update_rows: bool = False) -> None:
        """When auto-transcribe is OFF, auto-uncheck rows missing a raw .srt file."""
        auto_on = bool(self.var_auto_whisper.get())
        if auto_on:
            return
        for it in self._items:
            has_srt = bool(it.srt_path and it.srt_path.is_file())
            if not has_srt:
                it.selected = False
                it.state = "Skipped"
                it.status_detail = "Missing .srt"
                if update_rows:
                    row = self._rows.get(it.item_id)
                    if row is not None:
                        row.set_checked(False)
                        row.set_state("Skipped", "Missing .srt")

    def _on_scan_error(self, err: str) -> None:
        self._is_scanning = False
        self.lbl_table_summary.configure(text="Scan failed")
        self._append_log(f"[scan error] {err}")

    def _render_table(self) -> None:
        for row in self._rows.values():
            row.destroy()
        self._rows.clear()

        if not self._items:
            self.lbl_table_empty.grid(row=0, column=0, pady=56, padx=16)
            self._update_table_summary()
            return

        if self.lbl_table_empty.winfo_ismapped():
            self.lbl_table_empty.grid_forget()

        for idx, item in enumerate(self._items):
            row = _ExplorerVideoRow(self.table_scroll, item=item, on_toggle=self._on_row_toggled)
            row.grid(row=idx, column=0, sticky="ew", padx=4, pady=(4 if idx == 0 else 0, 4))
            if item.state != "Queued":
                row.set_state(item.state, item.status_detail)
            self._rows[item.item_id] = row

        self._update_table_summary()

    def _on_row_toggled(self, item_id: str, selected: bool) -> None:
        for it in self._items:
            if it.item_id == item_id:
                it.selected = selected
                break
        self._update_table_summary()

    def _set_all_selected(self, selected: bool) -> None:
        for it in self._items:
            it.selected = selected
            row = self._rows.get(it.item_id)
            if row is not None:
                row.set_checked(selected)
        self._update_table_summary()

    def _update_table_summary(self) -> None:
        total = len(self._items)
        sel = sum(1 for it in self._items if it.selected)
        srt_cnt = sum(1 for it in self._items if it.srt_path and it.srt_path.is_file())
        brief_cnt = sum(1 for it in self._items if it.brief_matched)
        self.lbl_table_summary.configure(
            text=f"{total} videos • {sel} selected • {srt_cnt} raw .srt • {brief_cnt} briefs"
        )

    # ══════════════════════════════════════════════════════════════════════════
    #  Settings & API Verification
    # ══════════════════════════════════════════════════════════════════════════

    def _on_provider_changed(self, provider: str) -> None:
        self.settings["raselkhit_provider"] = provider
        models = list(DEFAULT_MODELS_BY_PROVIDER.get(provider, []))
        if models:
            self.opt_model.configure(values=models)
            self.opt_model.set(models[0])
            self.settings["raselkhit_model"] = models[0]
        if provider == PROVIDER_CUSTOM:
            self.custom_ep_wrap.pack(fill="x", padx=10)
        else:
            self.custom_ep_wrap.pack_forget()
        self.lbl_api_status.configure(text="Provider changed — click Check API to validate", text_color=TEXT_MUTED)
        self.lbl_hdr_api_pill.configure(text="API: Not Checked", fg_color=BG_CARD, text_color=TEXT_SECONDARY)
        save_settings(self.settings)

    def _on_model_changed(self, model_name: str) -> None:
        self.settings["raselkhit_model"] = model_name
        save_settings(self.settings)

    def _on_save_mode_changed(self) -> None:
        mode = self.var_save_mode.get()
        self.settings["raselkhit_save_mode"] = mode
        if mode == "alongside":
            self.suffix_row.pack(fill="x", padx=28, pady=(2, 8))
        else:
            self.suffix_row.pack_forget()
        save_settings(self.settings)

    def _on_suffix_changed(self, val: str) -> None:
        self.settings["raselkhit_alongside_suffix"] = "edited" if "edited" in val else "clean"
        save_settings(self.settings)

    def _persist_outputs(self) -> None:
        self.settings["raselkhit_outputs"] = {
            "clean_srt": bool(self.var_out_clean.get()),
            "hook_srt": bool(self.var_out_hook.get()),
            "plan_md": bool(self.var_out_plan.get()),
            "clickup_note": bool(self.var_out_note.get()),
            "batch_summary": bool(self.var_out_summary.get()),
        }
        save_settings(self.settings)

    def _preset_srt_only(self) -> None:
        self.var_out_clean.set(True)
        self.var_out_hook.set(False)
        self.var_out_plan.set(False)
        self.var_out_note.set(False)
        self.var_out_summary.set(False)
        self._persist_outputs()

    def _preset_select_all(self) -> None:
        self.var_out_clean.set(True)
        self.var_out_hook.set(True)
        self.var_out_plan.set(True)
        self.var_out_note.set(True)
        self.var_out_summary.set(True)
        self._persist_outputs()

    def _save_bool(self, key: str, val: bool) -> None:
        self.settings[key] = bool(val)
        save_settings(self.settings)

    def _persist_api_fields(self) -> None:
        self.settings["raselkhit_api_key"] = self.entry_api_key.get().strip()
        self.settings["raselkhit_custom_endpoint"] = self.entry_custom_ep.get().strip()
        save_settings(self.settings)

    def _toggle_key_visibility(self) -> None:
        self._key_visible = not self._key_visible
        self.entry_api_key.configure(show="" if self._key_visible else "•")
        self.btn_toggle_key.configure(text="Hide" if self._key_visible else "Show")

    def _run_check_api(self) -> None:
        self._persist_api_fields()
        provider = self.opt_provider.get()
        key = self.entry_api_key.get().strip()
        ep = self.entry_custom_ep.get().strip()

        self.btn_check_api.configure(state="disabled", text="Checking...")
        self.lbl_api_status.configure(text="Validating API key...", text_color=TEXT_SECONDARY)
        self._ensure_polling()

        def _worker() -> None:
            res = check_api_key(provider, key, ep)
            self._ui_queue.put(lambda r=res: self._on_check_api_done(r))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_check_api_done(self, res: ApiCheckResult) -> None:
        self.btn_check_api.configure(state="normal", text="Check API")
        if res.valid:
            self.lbl_api_status.configure(text=res.message, text_color=STATUS_SUCCESS)
            self.lbl_hdr_api_pill.configure(
                text=res.message,
                fg_color=STATUS_SUCCESS_BG,
                text_color=STATUS_SUCCESS,
            )
            if res.models:
                cur = self.opt_model.get()
                opts = list(res.models)
                if cur and cur not in opts:
                    opts.insert(0, cur)
                self.opt_model.configure(values=opts)
        else:
            self.lbl_api_status.configure(text=res.message, text_color=STATUS_ERROR)
            self.lbl_hdr_api_pill.configure(
                text="API: Invalid / Expired",
                fg_color=STATUS_ERROR_BG,
                text_color=STATUS_ERROR,
            )

    # ══════════════════════════════════════════════════════════════════════════
    #  Batch Execution & Thread-Safe UI Queue
    # ══════════════════════════════════════════════════════════════════════════

    def _ensure_polling(self) -> None:
        if not self._polling:
            self._polling = True
            self.after(50, self._poll_ui_queue)

    def _poll_ui_queue(self) -> None:
        if not self.winfo_exists():
            self._polling = False
            return
        try:
            while True:
                fn = self._ui_queue.get_nowait()
                try:
                    fn()
                except Exception as ex:
                    log.debug("Raselkhit UI dispatch error: %s", ex)
        except queue.Empty:
            pass

        if self._is_running or self._is_scanning or not self._ui_queue.empty():
            self.after(50, self._poll_ui_queue)
        else:
            self._polling = False

    def _start_batch(self) -> None:
        if self._is_running:
            return
        if not self._daily_dir or not self._daily_dir.is_dir():
            messagebox.showwarning("No Batch Folder", "Please select a daily batch folder first.")
            return
        # Sync item.selected strictly from live row checkboxes before building batch
        auto_whisper = bool(self.var_auto_whisper.get())
        selected: list[BatchVideoItem] = []
        for it in self._items:
            row = self._rows.get(it.item_id)
            if row is not None:
                it.selected = bool(row.var_sel.get())
            if not it.selected:
                it.state = "Skipped"
                it.status_detail = "Unchecked"
                if row is not None:
                    row.set_state("Skipped", "Unchecked")
                continue
            has_srt = bool(it.srt_path and it.srt_path.is_file())
            if not auto_whisper and not has_srt:
                it.selected = False
                it.state = "Skipped"
                it.status_detail = "Missing .srt"
                if row is not None:
                    row.set_checked(False)
                    row.set_state("Skipped", "Missing .srt")
                continue
            selected.append(it)

        self._update_table_summary()
        if not selected:
            messagebox.showwarning("No Videos Selected", "Please select at least one eligible video in the table.")
            return

        outputs = RaselkhitOutputSelection(
            clean_srt=bool(self.var_out_clean.get()),
            hook_srt=bool(self.var_out_hook.get()),
            plan_md=bool(self.var_out_plan.get()),
            clickup_note=bool(self.var_out_note.get()),
            batch_summary=bool(self.var_out_summary.get()),
        )
        if not any((outputs.clean_srt, outputs.hook_srt, outputs.plan_md, outputs.clickup_note, outputs.batch_summary)):
            messagebox.showwarning("No Outputs Selected", "Select at least one output to generate.")
            return

        self._persist_api_fields()
        self._persist_outputs()
        api_key = self.entry_api_key.get().strip()
        if not api_key:
            messagebox.showwarning("Missing API Key", "Enter an API key and click Check API before starting.")
            return

        try:
            delay_val = max(0.0, float(self.entry_delay.get().strip() or "4"))
        except ValueError:
            delay_val = 4.0
        self.settings["raselkhit_delay_sec"] = delay_val
        save_settings(self.settings)

        # Reset ONLY checked item states visually
        for it in selected:
            it.state = "Queued"
            row = self._rows.get(it.item_id)
            if row is not None:
                row.set_state("Queued")

        cfg = RaselkhitBatchConfig(
            daily_dir=self._daily_dir,
            items=[copy.copy(it) for it in selected],
            provider=self.opt_provider.get(),
            api_key=api_key,
            model_name=self.opt_model.get(),
            custom_endpoint=self.entry_custom_ep.get().strip(),
            save_mode=self.var_save_mode.get(),
            alongside_suffix="edited" if "edited" in self.seg_suffix.get() else "clean",
            delay_seconds=delay_val,
            skip_completed=bool(self.var_skip_done.get()),
            auto_transcribe=bool(self.var_auto_whisper.get()),
            outputs=outputs,
        )

        self._runner = RaselkhitBatchRunner()
        self._set_running_ui(True)
        self.batch_progress_bar.set(0.02)
        self.lbl_batch_progress.configure(text=f"[0/{len(selected)}] Starting...", text_color=TEXT_PRIMARY)

        def _on_log(msg: str) -> None:
            self._ui_queue.put(lambda m=msg: self._append_log(m))

        def _on_item_update(iid: str, state: str, detail: str) -> None:
            self._ui_queue.put(lambda i=iid, s=state, d=detail: self._update_row_state(i, s, d))

        def _on_progress(cur: int, tot: int, label: str) -> None:
            self._ui_queue.put(lambda c=cur, t=tot, lbl=label: self._update_batch_progress(c, t, lbl))

        def _worker() -> None:
            try:
                done, skipped, errs, _ = self._runner.run(
                    cfg=cfg,
                    on_log=_on_log,
                    on_item_update=_on_item_update,
                    on_progress=_on_progress,
                )
                self._ui_queue.put(lambda d=done, s=skipped, e=errs: self._on_batch_done(d, s, e))
            except Exception as exc:
                log.exception("Raselkhit batch crashed: %s", exc)
                self._ui_queue.put(lambda err=str(exc): self._on_batch_crash(err))

        self._ensure_polling()
        threading.Thread(target=_worker, daemon=True).start()

    def _toggle_pause(self) -> None:
        if self._runner is None:
            return
        if self._runner.is_paused:
            self._runner.resume()
            self.btn_pause.configure(text="Pause")
            self._append_log("Batch resumed.")
        else:
            self._runner.pause()
            self.btn_pause.configure(text="Resume")
            self._append_log("Batch paused (will pause before next step).")

    def _stop_batch(self) -> None:
        if self._runner is not None:
            self._runner.stop()
        self.btn_stop.configure(state="disabled")
        self.btn_pause.configure(state="disabled")
        self._append_log("Stop requested...")

    def _update_row_state(self, item_id: str, state: str, detail: str) -> None:
        for it in self._items:
            if it.item_id == item_id:
                it.state = state
                it.status_detail = detail
                break
        row = self._rows.get(item_id)
        if row is not None:
            row.set_state(state, detail)

    def _update_batch_progress(self, cur: int, tot: int, label: str) -> None:
        self.lbl_batch_progress.configure(text=label, text_color=TEXT_PRIMARY)
        self.batch_progress_bar.set(max(0.02, min(1.0, (cur - 1) / max(1, tot))))

    def _on_batch_done(self, done: int, skipped: int, errs: int) -> None:
        stopped = bool(self._runner and self._runner.is_stopped)
        self._runner = None
        self._set_running_ui(False)
        self.batch_progress_bar.set(0.0 if stopped else 1.0)
        summary = f"Done: {done} • Skipped: {skipped} • Errors: {errs}"
        if stopped:
            self.lbl_batch_progress.configure(text=f"Stopped ({summary})", text_color=STATUS_WARNING)
        else:
            self.lbl_batch_progress.configure(
                text=summary,
                text_color=STATUS_ERROR if (errs > 0 and done == 0) else STATUS_SUCCESS,
            )

    def _on_batch_crash(self, err: str) -> None:
        self._runner = None
        self._set_running_ui(False)
        self.batch_progress_bar.set(0.0)
        self.lbl_batch_progress.configure(text="Batch Error", text_color=STATUS_ERROR)
        self._append_log(f"[FATAL] {err}")
        messagebox.showerror("Batch Error", err)

    def _set_running_ui(self, running: bool) -> None:
        self._is_running = running
        idle_state = "disabled" if running else "normal"
        self.btn_start.configure(state=idle_state)
        self.btn_browse.configure(state=idle_state)
        self.btn_rescan.configure(state=idle_state)
        self.btn_pause.configure(state="normal" if running else "disabled", text="Pause")
        self.btn_stop.configure(state="normal" if running else "disabled")

    def _toggle_log_drawer(self) -> None:
        self._log_visible = not self._log_visible
        if self._log_visible:
            self.log_textbox.grid(row=1, column=0, columnspan=3, sticky="ew", padx=12, pady=(0, 10))
            self.btn_toggle_log.configure(text="Hide Log")
        else:
            self.log_textbox.grid_remove()
            self.btn_toggle_log.configure(text="Show Log")

    def _append_log(self, msg: str) -> None:
        self.log_textbox.insert("end", msg + "\n")
        self.log_textbox.see("end")

    def _open_output_folder(self) -> None:
        if not self._daily_dir or not self._daily_dir.is_dir():
            return
        prep = self._daily_dir / "_prepared"
        target = str(prep if prep.is_dir() else self._daily_dir)
        try:
            if sys.platform == "win32":
                os.startfile(target)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", target])
            else:
                subprocess.Popen(["xdg-open", target])
        except Exception as exc:
            log.warning("Failed opening output folder %s: %s", target, exc)

    def _handle_back(self) -> None:
        if self._is_running:
            if not messagebox.askyesno("Batch Running", "A batch run is active. Stop it and return to Modes?"):
                return
            self._stop_batch()
        self.on_back()
