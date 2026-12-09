"""Desktop window for PDF page images and Tesseract OCR."""

from __future__ import annotations

import importlib
import json
import os
import queue
import sys
import threading
import time
import traceback
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
SETTINGS_PATH = APP_DIR / "settings.json"
CRASH_PATH = APP_DIR / "crash.log"

if __name__ == "__main__" and "--self-test" in sys.argv:
    from engine import run_self_test

    raise SystemExit(run_self_test())


def _bootstrap() -> None:
    missing: list[str] = []
    for module_name, label in (
        ("customtkinter", "customtkinter"),
        ("pymupdf", "PyMuPDF"),
        ("PIL", "Pillow"),
        ("pytesseract", "pytesseract"),
    ):
        try:
            importlib.import_module(module_name)
        except Exception:
            missing.append(label)
    if not missing:
        return
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.withdraw()
    messagebox.showerror(
        "PDF Page OCR",
        "Python packages for this app are not installed yet:\n\n- "
        + "\n- ".join(missing)
        + "\n\nDouble-click run.bat in this folder. It installs them, then opens the app.",
    )
    root.destroy()
    raise SystemExit(1)


_bootstrap()

import customtkinter as ctk
from tkinter import filedialog, messagebox

from engine import (
    JobConfig,
    JobError,
    JobSummary,
    environment_report,
    find_tesseract,
    format_duration,
    inspect_pdf,
    resolve_tessdata_prefix,
    install_urdu,
    installed_languages,
    process_pdf,
    tessdata_dir,
)

PAPER = "#f3f0e8"
CARD = "#ffffff"
INK = "#1c1915"
MUTED = "#6f675e"
ACCENT = "#0f6e56"
ACCENT_DARK = "#0c5946"
LINE = "#e4ddd0"
DANGER = "#8f2d2d"
LOG_BG = "#1e1c19"
LOG_FG = "#f3f0e8"

LANG_PRESETS = {
    "English": "eng",
    "Urdu": "urd",
    "Urdu + English": "urd+eng",
    "Arabic": "ara",
    "Hindi": "hin",
    "Custom": None,
}
PSM_OPTIONS = [
    "3  Automatic page",
    "4  Single column, for most textbooks",
    "6  One block of text",
    "11 Sparse text",
]
DPI_HINTS = {
    "150": "Fast, and weaker on small print.",
    "200": "A balance of speed and detail.",
    "300": "Best default for textbooks.",
    "400": "Slowest. Use it when 300 misses small type.",
}


def _write_crash(exc_type, exc, tb) -> None:
    try:
        with CRASH_PATH.open("a", encoding="utf-8") as handle:
            handle.write("\n" + time.strftime("%Y-%m-%d %H:%M:%S") + "\n")
            traceback.print_exception(exc_type, exc, tb, file=handle)
    except OSError:
        pass


def _excepthook(exc_type, exc, tb) -> None:
    _write_crash(exc_type, exc, tb)
    sys.__excepthook__(exc_type, exc, tb)


def _thread_excepthook(args) -> None:
    _excepthook(args.exc_type, args.exc_value, args.exc_traceback)


sys.excepthook = _excepthook
threading.excepthook = _thread_excepthook


def open_in_file_manager(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform.startswith("win"):
        os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        import subprocess

        subprocess.run(["open", str(path)], check=False)
    else:
        import subprocess

        subprocess.run(["xdg-open", str(path)], check=False)


def _clean(value: str) -> str:
    return value.strip().strip('"')


class SetupWindow(ctk.CTkToplevel):
    def __init__(self, master, report: str, language_folder: Path | None) -> None:
        super().__init__(master)
        self.title("Setup check")
        self.geometry("720x580")
        self.minsize(560, 420)
        self.configure(fg_color=PAPER)
        self.language_folder = language_folder
        self.transient(master)

        title = ctk.CTkLabel(
            self,
            text="Setup check",
            text_color=INK,
            font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"),
        )
        title.pack(anchor="w", padx=18, pady=(16, 6))

        box = ctk.CTkTextbox(
            self,
            fg_color=CARD,
            text_color=INK,
            font=ctk.CTkFont(family="Consolas", size=12),
            wrap="word",
            corner_radius=10,
        )
        box.pack(fill="both", expand=True, padx=18, pady=(0, 12))
        box.insert("end", report)

        buttons = ctk.CTkFrame(self, fg_color="transparent")
        buttons.pack(fill="x", padx=18, pady=(0, 16))
        ctk.CTkButton(
            buttons,
            text="Open language folder",
            command=self._open_languages,
            state="normal" if language_folder else "disabled",
            fg_color=LINE,
            hover_color="#d9d0c3",
            text_color=INK,
            width=180,
        ).pack(side="left")
        ctk.CTkButton(
            buttons,
            text="Close",
            command=self.destroy,
            fg_color=ACCENT,
            hover_color=ACCENT_DARK,
            text_color="#ffffff",
            width=100,
        ).pack(side="right")
        self.after(50, self.lift)

    def _open_languages(self) -> None:
        if self.language_folder is not None:
            open_in_file_manager(self.language_folder)


class App(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()
        self.title("PDF Page OCR")
        self.configure(fg_color=PAPER)
        self.minsize(880, 640)
        try:
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("pdfpageocr.desktop")
        except Exception:
            pass

        self.font_title = ctk.CTkFont(family="Segoe UI", size=22, weight="bold")
        self.font_body = ctk.CTkFont(family="Segoe UI", size=13)
        self.font_small = ctk.CTkFont(family="Segoe UI", size=12)
        self.font_button = ctk.CTkFont(family="Segoe UI", size=13, weight="bold")
        self.font_log = ctk.CTkFont(family="Consolas", size=12)

        self.events: queue.Queue = queue.Queue()
        self.pause_event = threading.Event()
        self.pause_event.set()
        self.cancel_event = threading.Event()
        self.running = False
        self._urdu_busy = False
        self.output_root: Path | None = None
        self.tessdata_prefix = ""
        self._worker: threading.Thread | None = None

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)
        self.grid_rowconfigure(5, weight=2)

        self._build()
        self._apply_settings(self._load_settings())
        self._place()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.report_callback_exception = self._on_tk_error  # type: ignore[method-assign]
        self.after(100, self._poll)
        self._refresh_tool_status()
        self._startup_message()

    def _on_tk_error(self, exc_type, exc, tb) -> None:
        _write_crash(exc_type, exc, tb)
        try:
            self._append_log(f"Error: {exc}")
        except Exception:
            pass

    def _place(self) -> None:
        width, height = 1040, 820
        self.update_idletasks()
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        width = min(width, max(880, screen_w - 40))
        height = min(height, max(640, screen_h - 80))
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 2)
        self.geometry(f"{width}x{height}+{x}+{y}")

    def _build(self) -> None:
        accent = ctk.CTkFrame(self, height=4, fg_color=ACCENT, corner_radius=0)
        accent.grid(row=0, column=0, sticky="ew")

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=1, column=0, sticky="ew", padx=18, pady=(12, 4))
        ctk.CTkLabel(header, text="PDF Page OCR", text_color=INK, font=self.font_title).pack(anchor="w")
        ctk.CTkLabel(
            header,
            text="Each page becomes a JPEG and a text file on this computer. Nothing is uploaded.",
            text_color=MUTED,
            font=self.font_body,
        ).pack(anchor="w", pady=(2, 0))

        self.body = ctk.CTkScrollableFrame(self, fg_color="transparent", height=320)
        self.body.grid(row=2, column=0, sticky="nsew", padx=12, pady=4)
        self._build_files()
        self._build_settings()

        actions = ctk.CTkFrame(self, fg_color="transparent")
        actions.grid(row=3, column=0, sticky="ew", padx=18, pady=(2, 4))
        self.setup_btn = self._button(actions, "Check setup", self._show_setup, "secondary", 120)
        self.start_btn = self._button(actions, "Start processing", self._start, "primary", 170)
        self.pause_btn = self._button(actions, "Pause", self._toggle_pause, "secondary", 100)
        self.cancel_btn = self._button(actions, "Cancel", self._cancel, "danger", 100)
        self.open_btn = self._button(actions, "Open output folder", self._open_output, "secondary", 170)
        for button in (self.setup_btn, self.start_btn, self.pause_btn, self.cancel_btn, self.open_btn):
            button.pack(side="left", padx=(0, 8))
        self.pause_btn.configure(state="disabled")
        self.cancel_btn.configure(state="disabled")
        self.open_btn.configure(state="disabled")

        progress = ctk.CTkFrame(self, fg_color="transparent")
        progress.grid(row=4, column=0, sticky="ew", padx=18, pady=(2, 0))
        self.status_label = ctk.CTkLabel(
            progress,
            text="Choose a PDF to begin.",
            text_color=INK,
            font=self.font_body,
            anchor="w",
        )
        self.status_label.pack(fill="x")
        self.bar = ctk.CTkProgressBar(progress, height=12, progress_color=ACCENT, fg_color=LINE)
        self.bar.pack(fill="x", pady=(6, 0))
        self.bar.set(0)

        self.logbox = ctk.CTkTextbox(
            self,
            fg_color=LOG_BG,
            text_color=LOG_FG,
            font=self.font_log,
            wrap="word",
            corner_radius=10,
            height=160,
        )
        self.logbox.grid(row=5, column=0, sticky="nsew", padx=18, pady=10)

        self.footer = ctk.CTkLabel(self, text="", text_color=MUTED, font=self.font_small, anchor="w")
        self.footer.grid(row=6, column=0, sticky="ew", padx=18, pady=(0, 10))

    def _button(self, parent, text: str, command, kind: str, width: int):
        styles = {
            "primary": dict(fg_color=ACCENT, hover_color=ACCENT_DARK, text_color="#ffffff"),
            "secondary": dict(fg_color=LINE, hover_color="#d9d0c3", text_color=INK),
            "danger": dict(fg_color=DANGER, hover_color="#742424", text_color="#ffffff"),
        }
        return ctk.CTkButton(
            parent,
            text=text,
            command=command,
            width=width,
            height=36,
            corner_radius=8,
            font=self.font_button,
            **styles[kind],
        )

    def _card(self, title: str) -> ctk.CTkFrame:
        wrap = ctk.CTkFrame(self.body, fg_color=CARD, corner_radius=12)
        wrap.pack(fill="x", pady=(0, 10), padx=6)
        ctk.CTkLabel(wrap, text=title, text_color=ACCENT, font=self.font_button).pack(
            anchor="w", padx=14, pady=(12, 2)
        )
        inner = ctk.CTkFrame(wrap, fg_color="transparent")
        inner.pack(fill="x", padx=14, pady=(4, 12))
        inner.grid_columnconfigure(1, weight=1)
        return inner

    def _label(self, parent, text: str, row: int) -> None:
        ctk.CTkLabel(parent, text=text, text_color=INK, font=self.font_body, width=110, anchor="w").grid(
            row=row, column=0, sticky="w", pady=4
        )

    def _entry(self, parent, placeholder: str, show: str | None = None) -> ctk.CTkEntry:
        options = {}
        if show:
            options["show"] = show
        return ctk.CTkEntry(
            parent,
            placeholder_text=placeholder,
            font=self.font_body,
            text_color=INK,
            fg_color="#fffcf7",
            border_color=LINE,
            height=36,
            **options,
        )

    def _build_files(self) -> None:
        card = self._card("Files")
        self._label(card, "PDF", 0)
        self.pdf_entry = self._entry(card, "Choose a textbook or any PDF")
        self.pdf_entry.grid(row=0, column=1, sticky="ew", padx=8, pady=4)
        self._button(card, "Browse", self._browse_pdf, "secondary", 96).grid(row=0, column=2, pady=4)
        self.pdf_entry.bind("<FocusOut>", lambda _event: self._inspect_selected_pdf())
        self.pdf_entry.bind("<Return>", lambda _event: self._inspect_selected_pdf())

        self._label(card, "Output", 1)
        self.output_entry = self._entry(card, "Folder for the page images and text")
        self.output_entry.grid(row=1, column=1, sticky="ew", padx=8, pady=4)
        self._button(card, "Browse", self._browse_output, "secondary", 96).grid(row=1, column=2, pady=4)

        self._label(card, "Password", 2)
        self.password = self._entry(card, "Only if the PDF asks for one", show="•")
        self.password.grid(row=2, column=1, sticky="ew", padx=8, pady=4)
        self.show_password = ctk.CTkCheckBox(
            card,
            text="Show",
            font=self.font_small,
            text_color=MUTED,
            command=self._toggle_password,
            width=70,
        )
        self.show_password.grid(row=2, column=2, sticky="w")
        self.password.bind("<FocusOut>", lambda _event: self._inspect_selected_pdf())

    def _build_settings(self) -> None:
        card = self._card("Settings")
        self._label(card, "Resolution", 0)
        dpi_row = ctk.CTkFrame(card, fg_color="transparent")
        dpi_row.grid(row=0, column=1, columnspan=2, sticky="ew", padx=8, pady=4)
        self.dpi_pick = ctk.CTkSegmentedButton(
            dpi_row,
            values=["150", "200", "300", "400"],
            command=self._on_dpi,
            font=self.font_body,
            selected_color="#cfe7dc",
            selected_hover_color="#b7dccf",
            unselected_color="#efeae2",
            unselected_hover_color="#e4ddd0",
            text_color=INK,
        )
        self.dpi_pick.set("300")
        self.dpi_pick.pack(side="left")
        self.dpi_hint = ctk.CTkLabel(dpi_row, text=DPI_HINTS["300"], text_color=MUTED, font=self.font_small)
        self.dpi_hint.pack(side="left", padx=(12, 0))

        self._label(card, "JPEG quality", 1)
        quality_row = ctk.CTkFrame(card, fg_color="transparent")
        quality_row.grid(row=1, column=1, columnspan=2, sticky="ew", padx=8, pady=4)
        self.quality = ctk.CTkSlider(
            quality_row,
            from_=60,
            to=95,
            number_of_steps=35,
            command=self._on_quality,
            progress_color=ACCENT,
            button_color=ACCENT,
            button_hover_color=ACCENT_DARK,
            fg_color=LINE,
        )
        self.quality.set(85)
        self.quality.pack(side="left", fill="x", expand=True)
        self.quality_label = ctk.CTkLabel(quality_row, text="85", text_color=INK, font=self.font_body, width=36)
        self.quality_label.pack(side="left", padx=(10, 0))

        self._label(card, "Language", 2)
        lang_row = ctk.CTkFrame(card, fg_color="transparent")
        lang_row.grid(row=2, column=1, columnspan=2, sticky="ew", padx=8, pady=4)
        self.lang_preset = ctk.CTkOptionMenu(
            lang_row,
            values=list(LANG_PRESETS),
            command=self._on_preset,
            font=self.font_body,
            fg_color=ACCENT,
            button_color=ACCENT_DARK,
            button_hover_color=ACCENT_DARK,
            text_color="#ffffff",
            width=170,
        )
        self.lang_preset.set("English")
        self.lang_preset.pack(side="left")
        self.lang_code = self._entry(lang_row, "eng")
        self.lang_code.pack(side="left", padx=(8, 8))
        self.lang_code.insert(0, "eng")
        self.urdu_btn = self._button(lang_row, "Add Urdu", self._add_urdu, "secondary", 110)
        self.urdu_btn.pack(side="left")

        self.lang_info = ctk.CTkLabel(card, text="", text_color=MUTED, font=self.font_small, anchor="w")
        self.lang_info.grid(row=3, column=1, columnspan=2, sticky="w", padx=8)

        self._label(card, "Reading", 4)
        self.psm = ctk.CTkOptionMenu(
            card,
            values=PSM_OPTIONS,
            font=self.font_body,
            fg_color="#fffcf7",
            button_color=LINE,
            button_hover_color="#d9d0c3",
            text_color=INK,
            width=320,
        )
        self.psm.set(PSM_OPTIONS[0])
        self.psm.grid(row=4, column=1, columnspan=2, sticky="w", padx=8, pady=4)

        self._label(card, "Pages", 5)
        page_row = ctk.CTkFrame(card, fg_color="transparent")
        page_row.grid(row=5, column=1, columnspan=2, sticky="w", padx=8, pady=4)
        self.page_start = self._entry(page_row, "1")
        self.page_start.configure(width=70)
        self.page_start.insert(0, "1")
        self.page_start.pack(side="left")
        ctk.CTkLabel(page_row, text="to", text_color=MUTED, font=self.font_body).pack(side="left", padx=8)
        self.page_end = self._entry(page_row, "last")
        self.page_end.configure(width=80)
        self.page_end.pack(side="left")
        self.page_info = ctk.CTkLabel(page_row, text="No PDF selected", text_color=MUTED, font=self.font_small)
        self.page_info.pack(side="left", padx=(12, 0))

        checks = ctk.CTkFrame(card, fg_color="transparent")
        checks.grid(row=6, column=0, columnspan=3, sticky="ew", pady=(6, 2))
        checks.grid_columnconfigure((0, 1), weight=1)
        self.grayscale = self._check(checks, "Save grayscale JPEGs", 0, 0, True)
        self.autocontrast = self._check(checks, "Autocontrast before OCR", 0, 1, True)
        self.skip_existing = self._check(checks, "Skip finished pages so a stopped job can resume", 1, 0, True)
        self.nest = self._check(checks, "Put results in a folder named after the PDF", 1, 1, True)
        self.sidecars = self._check(
            checks, "Also write combined.txt, index.csv, and manifest.json", 2, 0, True, columnspan=2
        )

        self._label(card, "Tesseract", 7)
        tess_row = ctk.CTkFrame(card, fg_color="transparent")
        tess_row.grid(row=7, column=1, columnspan=2, sticky="ew", padx=8, pady=4)
        tess_row.grid_columnconfigure(0, weight=1)
        self.tess_entry = self._entry(tess_row, "Leave blank to detect automatically")
        self.tess_entry.grid(row=0, column=0, sticky="ew")
        self._button(tess_row, "Browse", self._browse_tesseract, "secondary", 90).grid(row=0, column=1, padx=(8, 0))
        self._button(tess_row, "Detect", self._detect_tesseract, "secondary", 90).grid(row=0, column=2, padx=(8, 0))

    def _check(
        self, parent, text: str, row: int, column: int, selected: bool, columnspan: int = 1
    ) -> ctk.CTkCheckBox:
        box = ctk.CTkCheckBox(
            parent,
            text=text,
            font=self.font_small,
            text_color=INK,
            fg_color=ACCENT,
            hover_color=ACCENT_DARK,
            border_color=LINE,
        )
        box.grid(row=row, column=column, columnspan=columnspan, sticky="w", padx=(0, 12), pady=3)
        if selected:
            box.select()
        return box

    def _load_settings(self) -> dict:
        try:
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _apply_settings(self, data: dict) -> None:
        self._set_entry(self.pdf_entry, str(data.get("pdf") or ""))
        self._set_entry(self.output_entry, str(data.get("output") or ""))
        dpi = str(data.get("dpi") or "300")
        if dpi in DPI_HINTS:
            self.dpi_pick.set(dpi)
            self._on_dpi(dpi)
        quality = data.get("jpeg_quality", 85)
        try:
            quality = int(quality)
        except (TypeError, ValueError):
            quality = 85
        quality = min(95, max(60, quality))
        self.quality.set(quality)
        self._on_quality(quality)

        code = str(data.get("language") or "eng")
        preset = str(data.get("language_preset") or "")
        if preset not in LANG_PRESETS:
            preset = next((name for name, value in LANG_PRESETS.items() if value == code), "Custom")
        self.lang_preset.set(preset)
        self._set_entry(self.lang_code, code)

        psm = str(data.get("psm") or PSM_OPTIONS[0])
        if psm not in PSM_OPTIONS:
            psm = next((item for item in PSM_OPTIONS if item.startswith(str(psm).split()[0])), PSM_OPTIONS[0])
        self.psm.set(psm)
        self._set_entry(self.page_start, str(data.get("page_start") or "1"))
        self._set_entry(self.page_end, str(data.get("page_end") or ""))
        self._set_entry(self.tess_entry, str(data.get("tesseract") or ""))
        self._set_check(self.grayscale, data.get("grayscale"), True)
        self._set_check(self.autocontrast, data.get("autocontrast"), True)
        self._set_check(self.skip_existing, data.get("skip_existing"), True)
        self._set_check(self.nest, data.get("nest"), True)
        self._set_check(self.sidecars, data.get("sidecars"), True)
        self.tessdata_prefix = str(data.get("tessdata_prefix") or "")
        if self.tessdata_prefix:
            os.environ["TESSDATA_PREFIX"] = self.tessdata_prefix
        if not _clean(self.tess_entry.get()):
            found = find_tesseract(None)
            if found:
                self._set_entry(self.tess_entry, found)
        detected = find_tesseract(_clean(self.tess_entry.get()) or None)
        if detected:
            resolved = resolve_tessdata_prefix(detected, self.tessdata_prefix)
            if resolved:
                self.tessdata_prefix = resolved
                os.environ["TESSDATA_PREFIX"] = resolved
        if _clean(self.pdf_entry.get()):
            self._inspect_selected_pdf()
        self._sync_open_button()

    def _set_entry(self, entry: ctk.CTkEntry, value: str) -> None:
        entry.delete(0, "end")
        if value:
            entry.insert(0, value)

    def _set_check(self, box: ctk.CTkCheckBox, value, default: bool) -> None:
        chosen = default if value is None else bool(value)
        if chosen:
            box.select()
        else:
            box.deselect()

    def _collect_settings(self) -> dict:
        return {
            "version": 1,
            "pdf": self.pdf_entry.get().strip(),
            "output": self.output_entry.get().strip(),
            "dpi": self.dpi_pick.get(),
            "jpeg_quality": int(round(float(self.quality.get()))),
            "language_preset": self.lang_preset.get(),
            "language": self.lang_code.get().strip(),
            "psm": self.psm.get(),
            "page_start": self.page_start.get().strip(),
            "page_end": self.page_end.get().strip(),
            "tesseract": self.tess_entry.get().strip(),
            "grayscale": bool(self.grayscale.get()),
            "autocontrast": bool(self.autocontrast.get()),
            "skip_existing": bool(self.skip_existing.get()),
            "nest": bool(self.nest.get()),
            "sidecars": bool(self.sidecars.get()),
            "tessdata_prefix": self.tessdata_prefix,
        }

    def _save_settings(self) -> None:
        try:
            SETTINGS_PATH.write_text(json.dumps(self._collect_settings(), indent=2), encoding="utf-8")
        except OSError as exc:
            self._append_log(f"Could not save settings. {exc}")

    def _startup_message(self) -> None:
        self._append_log("Ready. Choose a PDF and an output folder, then start processing.")
        self._append_log("Pause and Cancel take effect after the current page. Finished pages are kept.")
        tess = find_tesseract(_clean(self.tess_entry.get()) or None)
        if tess:
            self._append_log(f"Tesseract: {tess}")
        else:
            self._append_log("Tesseract was not found. Open Check setup for the install steps.")

    def _dialog_dir(self, entry: ctk.CTkEntry) -> str:
        raw = _clean(entry.get())
        if raw:
            path = Path(raw)
            if path.is_dir():
                return str(path)
            if path.parent.is_dir():
                return str(path.parent)
        downloads = Path.home() / "Downloads"
        return str(downloads if downloads.is_dir() else Path.home())

    def _browse_pdf(self) -> None:
        chosen = filedialog.askopenfilename(
            title="Select a PDF",
            initialdir=self._dialog_dir(self.pdf_entry),
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if not chosen:
            return
        self._set_entry(self.pdf_entry, chosen)
        if not _clean(self.output_entry.get()):
            self._set_entry(self.output_entry, str(Path(chosen).parent))
            self._append_log(f"Output folder set to {Path(chosen).parent}.")
        self._inspect_selected_pdf()
        self._sync_open_button()

    def _browse_output(self) -> None:
        chosen = filedialog.askdirectory(title="Select an output folder", initialdir=self._dialog_dir(self.output_entry))
        if not chosen:
            return
        self.output_root = None
        self._set_entry(self.output_entry, chosen)
        self._sync_open_button()

    def _browse_tesseract(self) -> None:
        types = [("Tesseract", "tesseract.exe"), ("All files", "*.*")]
        if not sys.platform.startswith("win"):
            types = [("All files", "*")]
        chosen = filedialog.askopenfilename(
            title="Select tesseract",
            initialdir=self._dialog_dir(self.tess_entry),
            filetypes=types,
        )
        if not chosen:
            return
        self._set_entry(self.tess_entry, chosen)
        self._refresh_tool_status()
        self._append_log(f"Tesseract: {chosen}")

    def _detect_tesseract(self) -> None:
        found = find_tesseract(None)
        if not found:
            self._set_status("Tesseract was not found. Open Check setup for the install steps.")
            self._append_log("Detect: Tesseract is not installed or not on PATH.")
            self._refresh_tool_status()
            return
        self._set_entry(self.tess_entry, found)
        self._refresh_tool_status()
        self._append_log(f"Detect: using {found}")
        self._set_status("Tesseract found.")

    def _inspect_selected_pdf(self) -> None:
        raw = _clean(self.pdf_entry.get())
        if not raw:
            self.page_info.configure(text="No PDF selected")
            return
        path = Path(raw)
        if not path.is_file():
            self.page_info.configure(text="File not found")
            return
        try:
            count = inspect_pdf(path, self.password.get())
        except JobError as exc:
            message = str(exc)
            self.page_info.configure(text="Password required" if "locked" in message.lower() else "Could not read")
            return
        self.page_info.configure(text="1 page" if count == 1 else f"{count} pages")

    def _toggle_password(self) -> None:
        self.password.configure(show="" if self.show_password.get() else "•")

    def _on_dpi(self, value: str) -> None:
        self.dpi_hint.configure(text=DPI_HINTS.get(value, ""))

    def _on_quality(self, value: float) -> None:
        self.quality_label.configure(text=str(int(round(float(value)))))

    def _on_preset(self, choice: str) -> None:
        code = LANG_PRESETS.get(choice)
        if code:
            self._set_entry(self.lang_code, code)

    def _refresh_tool_status(self) -> None:
        parts: list[str] = []
        for label, module_name in (("PyMuPDF", "pymupdf"), ("Pillow", "PIL"), ("pytesseract", "pytesseract")):
            try:
                importlib.import_module(module_name)
            except Exception:
                parts.append(f"{label} missing")
            else:
                parts.append(f"{label} ready")
        tess = find_tesseract(_clean(self.tess_entry.get()) or None)
        if not tess:
            parts.append("Tesseract not found")
            self.lang_info.configure(text="Installed languages: Tesseract not found")
        else:
            try:
                languages = installed_languages(tess, self.tessdata_prefix)
            except JobError:
                languages = []
            shown = ", ".join(languages[:12]) + ("..." if len(languages) > 12 else "")
            if not shown:
                shown = "none"
            parts.append("Tesseract ready")
            self.lang_info.configure(text=f"Installed languages: {shown}")
        self.footer.configure(text="   ·   ".join(parts) + "    ·    Local only, no per-page fee")

    def _show_setup(self) -> None:
        tess = find_tesseract(_clean(self.tess_entry.get()) or None)
        report = environment_report(tess or "", self.tessdata_prefix)
        SetupWindow(self, report, tessdata_dir(tess) if tess else None)

    def _add_urdu(self) -> None:
        if self.running or self._urdu_busy:
            return
        command = _clean(self.tess_entry.get())
        if not find_tesseract(command or None):
            self._set_status("Install Tesseract first. Check setup has the steps.")
            self._show_setup()
            return
        self._urdu_busy = True
        self.urdu_btn.configure(state="disabled")
        self._append_log("Downloading Urdu language data...")
        self._set_status("Downloading Urdu language data...")

        def work() -> None:
            try:
                message, prefix = install_urdu(command)
            except Exception as exc:
                self.events.put(("urdu_error", str(exc)))
            else:
                self.events.put(("urdu", (message, prefix)))

        threading.Thread(target=work, daemon=True).start()

    def _config_from_form(self) -> JobConfig:
        pdf_raw = _clean(self.pdf_entry.get())
        if not pdf_raw:
            raise JobError("Choose a PDF file.")
        pdf_path = Path(pdf_raw)
        if not pdf_path.is_file():
            raise JobError("That PDF was not found. Choose it again.")
        output_raw = _clean(self.output_entry.get())
        if not output_raw:
            output_raw = str(pdf_path.parent)
            self._set_entry(self.output_entry, output_raw)
            self._append_log(f"No output folder was selected. Using {output_raw}.")
        try:
            dpi = int(self.dpi_pick.get())
            quality = int(round(float(self.quality.get())))
            psm = int(self.psm.get().split()[0])
            page_start = int((self.page_start.get().strip() or "1"))
            end_raw = self.page_end.get().strip()
            page_end = None if end_raw == "" else int(end_raw)
        except ValueError as exc:
            raise JobError("Page numbers, DPI, and JPEG quality need to be whole numbers.") from exc
        if page_start < 1 or (page_end is not None and page_end < page_start):
            raise JobError("The page range is not valid. Use a start page and a later end page, or leave the end blank.")
        language = self.lang_code.get().strip() or "eng"
        return JobConfig(
            pdf_path=pdf_path,
            output_dir=Path(output_raw),
            dpi=dpi,
            jpeg_quality=quality,
            language=language,
            tesseract_cmd=_clean(self.tess_entry.get()),
            tessdata_prefix=self.tessdata_prefix,
            page_start=page_start,
            page_end=page_end,
            grayscale=bool(self.grayscale.get()),
            autocontrast=bool(self.autocontrast.get()),
            skip_existing=bool(self.skip_existing.get()),
            psm=psm,
            password=self.password.get(),
            write_sidecars=bool(self.sidecars.get()),
            nest_pdf_folder=bool(self.nest.get()),
        )

    def _start(self) -> None:
        if self.running:
            return
        try:
            config = self._config_from_form()
        except JobError as exc:
            self._set_status(str(exc))
            self._append_log(str(exc))
            return
        self._save_settings()
        self.output_root = None
        self.cancel_event.clear()
        self.pause_event.set()
        self.pause_btn.configure(text="Pause")
        self.bar.set(0)
        self._set_running(True)
        self._set_status("Starting...")
        self._append_log("Starting.")
        self._worker = threading.Thread(target=self._thread_main, args=(config,), daemon=True)
        self._worker.start()

    def _thread_main(self, config: JobConfig) -> None:
        try:
            summary = process_pdf(
                config,
                on_log=lambda message: self.events.put(("log", message)),
                on_status=lambda message: self.events.put(("status", message)),
                on_progress=lambda value: self.events.put(("progress", value)),
                on_output=lambda path: self.events.put(("output", path)),
                should_cancel=self.cancel_event.is_set,
                wait_if_paused=self._wait_if_paused,
            )
            self.events.put(("finished", summary))
        except JobError as exc:
            self.events.put(("fatal", str(exc)))
        except Exception:
            self.events.put(("fatal", traceback.format_exc()))
        finally:
            self.events.put(("idle", None))

    def _wait_if_paused(self) -> None:
        if self.pause_event.is_set():
            return
        self.events.put(("status", "Paused. The current page will finish, then processing waits."))
        self.events.put(("log", "Paused. Click Resume to continue."))
        while not self.pause_event.is_set():
            if self.cancel_event.is_set():
                return
            time.sleep(0.1)
        if not self.cancel_event.is_set():
            self.events.put(("log", "Resumed."))

    def _toggle_pause(self) -> None:
        if not self.running:
            return
        if self.pause_event.is_set():
            self.pause_event.clear()
            self.pause_btn.configure(text="Resume")
            self._set_status("Pausing after the current page...")
        else:
            self.pause_event.set()
            self.pause_btn.configure(text="Pause")
            self._set_status("Resuming...")

    def _cancel(self) -> None:
        if not self.running:
            return
        self.cancel_event.set()
        self.pause_event.set()
        self._set_status("Stopping after the current page...")
        self._append_log("Cancel requested. The current page will finish, then the run stops.")

    def _open_output(self) -> None:
        path = self.output_root
        if path is None:
            raw = _clean(self.output_entry.get())
            path = Path(raw) if raw else None
        if path is None or not path.exists():
            self._set_status("The output folder is not there yet.")
            return
        open_in_file_manager(path)

    def _sync_open_button(self) -> None:
        path = self.output_root
        if path is None:
            raw = _clean(self.output_entry.get())
            path = Path(raw) if raw else None
        enabled = path is not None and path.exists()
        self.open_btn.configure(state="normal" if enabled else "disabled")

    def _set_running(self, running: bool) -> None:
        self.running = running
        self.start_btn.configure(state="disabled" if running else "normal")
        self.pause_btn.configure(state="normal" if running else "disabled", text="Pause")
        self.cancel_btn.configure(state="normal" if running else "disabled")
        if not running:
            self.pause_event.set()
        if not self._urdu_busy:
            self.urdu_btn.configure(state="normal")

    def _handle(self, kind: str, payload) -> None:
        if kind == "log":
            self._append_log(str(payload))
        elif kind == "status":
            self._set_status(str(payload))
        elif kind == "progress":
            self.bar.set(max(0.0, min(1.0, float(payload))))
        elif kind == "output":
            self.output_root = Path(payload)
            self._sync_open_button()
        elif kind == "finished":
            self._on_finished(payload)
        elif kind == "fatal":
            message = str(payload).strip()
            self._append_log(message)
            first = message.splitlines()[0] if message else "Something went wrong."
            if len(first) > 220:
                first = "Something went wrong. The details are in the log."
            self._set_status(first)
            self._set_running(False)
        elif kind == "idle":
            if self.running:
                self._set_running(False)
        elif kind == "urdu":
            message, prefix = payload
            self.tessdata_prefix = prefix or ""
            if prefix:
                os.environ["TESSDATA_PREFIX"] = prefix
            self._append_log(message)
            self._set_status(message)
            self._urdu_busy = False
            self.urdu_btn.configure(state="normal")
            self._save_settings()
            self._refresh_tool_status()
        elif kind == "urdu_error":
            self._append_log(str(payload))
            self._set_status(str(payload))
            self._urdu_busy = False
            self.urdu_btn.configure(state="normal")

    def _on_finished(self, summary: JobSummary) -> None:
        self.output_root = summary.output_root
        self._sync_open_button()
        if summary.cancelled:
            text = (
                f"Stopped. Wrote {summary.written}, skipped {summary.skipped}, failed {summary.failed}. "
                "Finished pages were kept."
            )
        elif summary.written == 0 and summary.failed == 0:
            self.bar.set(1)
            text = "Those pages were already finished. Nothing new to do."
        else:
            self.bar.set(1)
            text = (
                f"Finished in {format_duration(summary.elapsed_seconds)}. "
                f"Wrote {summary.written}, skipped {summary.skipped}, failed {summary.failed}."
            )
        self._set_status(text)
        self._set_running(False)

    def _poll(self) -> None:
        if not self.winfo_exists():
            return
        try:
            while True:
                kind, payload = self.events.get_nowait()
                try:
                    self._handle(kind, payload)
                except Exception as exc:
                    self._append_log(f"Error: {exc}")
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(100, self._poll)

    def _append_log(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.logbox.configure(state="normal")
        self.logbox.insert("end", f"{stamp}  {message}\n")
        line_count = int(float(self.logbox.index("end-1c").split(".")[0]))
        if line_count > 4000:
            self.logbox.delete("1.0", f"{line_count - 3000}.0")
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def _set_status(self, message: str) -> None:
        self.status_label.configure(text=message)

    def _on_close(self) -> None:
        if self.running:
            if not messagebox.askokcancel("Stop and close", "A PDF is still processing. Stop and close?"):
                return
            self.cancel_event.set()
            self.pause_event.set()
        self._save_settings()
        self.destroy()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    ctk.set_appearance_mode("light")
    ctk.set_default_color_theme("green")
    if "--smoke" in args:
        app = App()
        app.update_idletasks()
        app.update()
        title = app.title()
        exists = bool(app.winfo_exists())
        app.destroy()
        if not exists or title != "PDF Page OCR":
            print("SMOKE FAILED")
            return 1
        print("SMOKE OK")
        return 0
    app = App()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
