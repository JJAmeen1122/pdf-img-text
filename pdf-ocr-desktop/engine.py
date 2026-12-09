"""PDF page render and Tesseract OCR.

Images are written one page at a time so a long textbook does not have to sit in memory.
"""

from __future__ import annotations

import csv
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

LogFn = Callable[[str], None]
StatusFn = Callable[[str], None]
ProgressFn = Callable[[float], None]
OutputFn = Callable[[Path], None]
CancelFn = Callable[[], bool]
PauseFn = Callable[[], None]


class JobError(RuntimeError):
    """A problem the person can fix. Shown as a normal message, not a crash."""


@dataclass
class JobConfig:
    pdf_path: Path
    output_dir: Path
    dpi: int = 300
    jpeg_quality: int = 85
    language: str = "eng"
    tesseract_cmd: str = ""
    tessdata_prefix: str = ""
    page_start: int = 1
    page_end: int | None = None
    grayscale: bool = True
    autocontrast: bool = True
    skip_existing: bool = True
    psm: int = 3
    password: str = ""
    write_sidecars: bool = True
    nest_pdf_folder: bool = True


@dataclass
class PageResult:
    page: int
    state: str
    characters: int = 0
    detail: str = ""


@dataclass
class JobSummary:
    output_root: Path
    pdf_pages: int
    range_start: int
    range_end: int
    written: int
    skipped: int
    failed: int
    cancelled: bool
    elapsed_seconds: float
    results: list[PageResult] = field(default_factory=list)


SETUP_INSTRUCTIONS = """
Install
1. Python packages (run.bat does this for you):
   python -m pip install -r requirements.txt

2. Tesseract OCR, the free engine that reads the page images.
   Windows:
     winget install -e --id UB-Mannheim.TesseractOCR
   During that install, open "Additional language data" and tick the languages you need.
   macOS:
     brew install tesseract
   Linux:
     sudo apt install tesseract-ocr

3. Restart this app, then click Detect next to the Tesseract path.
   It usually lands at:
     C:\\Program Files\\Tesseract-OCR\\tesseract.exe

Urdu textbooks
Tesseract's Urdu model is "urd". English is "eng". Both together is urd+eng.
Use the Add Urdu button to download urd into Tesseract's language folder.
Printed Nastaliq (the style in many Punjab textbooks) is difficult for Tesseract.
Use 300 or 400 DPI, then proofread the text files. This app still costs nothing to run.

What you get
  <output folder>/<pdf name>/images/page_001.jpg
  <output folder>/<pdf name>/text/page_001.txt
  combined.txt, index.csv, and manifest.json when that option is on

Resume
Leave "Skip finished pages" on. After Pause, Cancel, or a shutdown, start the same
PDF and output folder again. Finished pages are left alone.
Turn that option off if you change DPI or language and want the pages redone.

Cost
Rendering and OCR run on this computer. There is no account and no per-page charge.
PyMuPDF reads the PDF, so you do not install Poppler.
""".strip()


def format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def safe_folder_name(stem: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]', "_", stem).strip().rstrip(". ")
    return cleaned or "pdf"


def find_tesseract(explicit: str | None = None) -> str | None:
    """Return a usable tesseract executable, or None."""
    raw = (explicit or "").strip().strip('"')
    if raw:
        candidate = Path(raw)
        if candidate.is_file():
            return str(candidate)
        exe_name = "tesseract.exe" if sys.platform.startswith("win") else "tesseract"
        nested = candidate / exe_name
        if nested.is_file():
            return str(nested)
        return None

    found = shutil.which("tesseract")
    if found:
        return found

    candidates: list[Path] = []
    if sys.platform.startswith("win"):
        local = os.environ.get("LOCALAPPDATA", "")
        program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        candidates = [
            Path(program_files) / "Tesseract-OCR" / "tesseract.exe",
            Path(program_files_x86) / "Tesseract-OCR" / "tesseract.exe",
            Path(local) / "Programs" / "Tesseract-OCR" / "tesseract.exe",
        ]
    else:
        candidates = [
            Path("/opt/homebrew/bin/tesseract"),
            Path("/usr/local/bin/tesseract"),
            Path("/usr/bin/tesseract"),
        ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def resolve_tessdata_prefix(tesseract_cmd: str, requested: str = "") -> str:
    """Use an extra language folder when it adds languages the normal install lacks."""
    requested = (requested or "").strip()
    if requested and Path(requested).exists():
        return requested
    user_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "PDFPageOCR" / "tessdata"
    if not user_dir.is_dir() or not any(user_dir.glob("*.traineddata")):
        return ""
    try:
        normal = set(installed_languages(tesseract_cmd, ""))
    except JobError:
        normal = set()
    for candidate in (str(user_dir), str(user_dir.parent)):
        try:
            extra = set(installed_languages(tesseract_cmd, candidate))
        except JobError:
            continue
        if extra and (extra - normal or not normal):
            return candidate
    return ""


def tessdata_dir(tesseract_cmd: str | None) -> Path | None:
    if not tesseract_cmd:
        return None
    folder = Path(tesseract_cmd).resolve().parent / "tessdata"
    return folder if folder.is_dir() else None


def _language_lines(blob: str) -> list[str]:
    languages: list[str] = []
    for line in blob.splitlines():
        line = line.strip()
        if re.fullmatch(r"[A-Za-z0-9_]+", line):
            languages.append(line)
    return languages


def installed_languages(tesseract_cmd: str, tessdata_prefix: str = "") -> list[str]:
    """List Tesseract languages.

    An empty prefix checks the normal install and ignores any extra language folder
    previously stored in the environment.
    """
    env = os.environ.copy()
    if tessdata_prefix:
        env["TESSDATA_PREFIX"] = tessdata_prefix
    else:
        env.pop("TESSDATA_PREFIX", None)
    try:
        proc = subprocess.run(
            [tesseract_cmd, "--list-langs"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env=env,
        )
    except Exception as exc:
        raise JobError(f"Could not run Tesseract. {exc}") from exc
    return _language_lines((proc.stdout or "") + "\n" + (proc.stderr or ""))


def tesseract_version(tesseract_cmd: str) -> str:
    try:
        proc = subprocess.run(
            [tesseract_cmd, "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except Exception as exc:
        return f"could not read version ({exc})"
    lines = [line.strip() for line in (proc.stdout or proc.stderr or "").splitlines() if line.strip()]
    return lines[0] if lines else "unknown version"


def _package_version(distribution: str) -> str:
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:  # pragma: no cover
        return ""
    try:
        return version(distribution)
    except PackageNotFoundError:
        return ""


def environment_report(tesseract_cmd: str = "", tessdata_prefix: str = "") -> str:
    """Plain-text setup report. Never raises."""
    lines: list[str] = ["This computer", ""]
    packages = (
        ("PyMuPDF", "pymupdf", "PyMuPDF"),
        ("Pillow", "PIL", "Pillow"),
        ("pytesseract", "pytesseract", "pytesseract"),
        ("CustomTkinter", "customtkinter", "customtkinter"),
    )
    for label, module_name, distribution in packages:
        try:
            importlib.import_module(module_name)
        except Exception as exc:
            lines.append(f"  Missing   {label}  ({exc})")
            continue
        version = _package_version(distribution)
        suffix = f" {version}" if version else ""
        lines.append(f"  Ready     {label}{suffix}")

    lines.append("")
    resolved = find_tesseract(tesseract_cmd or None)
    if not resolved:
        lines.append("  Missing   Tesseract OCR (the program that reads page images)")
    else:
        lines.append(f"  Ready     {tesseract_version(resolved)}")
        lines.append(f"            {resolved}")
        try:
            languages = installed_languages(resolved, tessdata_prefix)
        except JobError as exc:
            lines.append(f"            Languages could not be listed: {exc}")
        else:
            shown = ", ".join(languages) if languages else "none found"
            lines.append(f"            Languages: {shown}")
        data_dir = tessdata_dir(resolved)
        if data_dir:
            lines.append(f"            Language folder: {data_dir}")
        if tessdata_prefix:
            lines.append(f"            Extra language folder: {tessdata_prefix}")

    lines.extend(["", SETUP_INSTRUCTIONS])
    return "\n".join(lines)


def inspect_pdf(pdf_path: Path, password: str = "") -> int:
    import pymupdf

    if not pdf_path.is_file():
        raise JobError("Choose a PDF file that exists.")
    try:
        document = pymupdf.open(pdf_path)
    except Exception as exc:
        raise JobError(f"Could not open this file as a PDF. {exc}") from exc
    try:
        if document.needs_pass and not document.authenticate(password or ""):
            raise JobError("This PDF is locked. Enter its password and try again.")
        if document.page_count < 1:
            raise JobError("This PDF has no pages.")
        return int(document.page_count)
    finally:
        document.close()


def _open_pdf(pdf_path: Path, password: str):
    import pymupdf

    try:
        document = pymupdf.open(pdf_path)
    except Exception as exc:
        raise JobError(f"Could not open this file as a PDF. {exc}") from exc
    if document.needs_pass and not document.authenticate(password or ""):
        document.close()
        raise JobError("This PDF is locked. Enter its password and try again.")
    if document.page_count < 1:
        document.close()
        raise JobError("This PDF has no pages.")
    return document


def _resolve_tesseract(explicit: str) -> str:
    raw = explicit.strip().strip('"')
    if raw:
        found = find_tesseract(raw)
        if not found:
            raise JobError(
                "Tesseract was not found at that path. Click Detect, or install Tesseract and choose tesseract.exe."
            )
        return found
    found = find_tesseract(None)
    if not found:
        raise JobError("Tesseract OCR is not installed. Open Check setup and follow the install steps.")
    return found


def _validate_language(language: str, tesseract_cmd: str, tessdata_prefix: str) -> str:
    code = re.sub(r"\s+", "", language or "")
    if not re.fullmatch(r"[A-Za-z0-9_+]+", code):
        raise JobError("Language should look like eng, urd, or urd+eng.")
    installed = set(installed_languages(tesseract_cmd, tessdata_prefix))
    missing = [part for part in code.split("+") if part and part not in installed]
    if missing:
        have = ", ".join(sorted(installed)) or "none"
        raise JobError(
            f"Tesseract does not have language data for {', '.join(missing)}. "
            f"Installed now: {have}. For Urdu, click Add Urdu, then start again."
        )
    return code


def _output_paths(config: JobConfig) -> tuple[Path, Path, Path]:
    if config.output_dir.exists() and not config.output_dir.is_dir():
        raise JobError("The output path is a file. Choose a folder.")
    root = config.output_dir
    if config.nest_pdf_folder:
        root = root / safe_folder_name(config.pdf_path.stem)
    images = root / "images"
    texts = root / "text"
    images.mkdir(parents=True, exist_ok=True)
    texts.mkdir(parents=True, exist_ok=True)
    return root, images, texts


def _render_page(page, dpi: int, grayscale: bool):
    """Return a Pillow image and the DPI actually used."""
    import pymupdf
    from PIL import Image

    rect = page.rect
    if rect.width <= 0 or rect.height <= 0:
        raise RuntimeError("This page has no visible size.")
    zoom = dpi / 72.0
    pixels = rect.width * zoom * rect.height * zoom
    cap = 40_000_000
    if pixels > cap:
        zoom *= (cap / pixels) ** 0.5
    matrix = pymupdf.Matrix(zoom, zoom)
    colorspace = pymupdf.csGRAY if grayscale else pymupdf.csRGB
    pixmap = page.get_pixmap(matrix=matrix, colorspace=colorspace, alpha=False)
    try:
        if pixmap.n == 1:
            mode = "L"
        elif pixmap.n == 3:
            mode = "RGB"
        else:
            raise RuntimeError(f"Unexpected page image (channels={pixmap.n}).")
        # Copy so the pixmap buffer can be freed before OCR starts.
        image = Image.frombytes(mode, (pixmap.width, pixmap.height), pixmap.samples).copy()
    finally:
        pixmap = None
    return image, max(72, int(round(zoom * 72)))


def _save_jpeg(image, dest: Path, quality: int) -> None:
    partial = dest.with_name(dest.name + ".part")
    try:
        image.save(partial, "JPEG", quality=quality)
        partial.replace(dest)
    except Exception:
        partial.unlink(missing_ok=True)
        raise


def _ocr_image(image, language: str, psm: int, autocontrast: bool) -> str:
    import pytesseract
    from PIL import ImageOps

    source = image
    enhanced = None
    try:
        if autocontrast:
            enhanced = ImageOps.autocontrast(image.convert("L"))
            source = enhanced
        config = f"--psm {psm} -c preserve_interword_spaces=1"
        text = pytesseract.image_to_string(source, lang=language, config=config, timeout=300) or ""
    except pytesseract.TesseractNotFoundError as exc:
        raise JobError("Tesseract is not available. Open Check setup and install it.") from exc
    finally:
        if enhanced is not None:
            enhanced.close()
    if not isinstance(text, str):
        text = str(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if text and not text.endswith("\n"):
        text += "\n"
    return text


def _write_text(dest: Path, text: str) -> None:
    partial = dest.with_name(dest.name + ".part")
    body = text if text.endswith("\n") else (text + "\n" if text else "\n")
    try:
        # BOM so Windows Notepad detects Urdu and other non-English text.
        partial.write_text(body, encoding="utf-8-sig")
        partial.replace(dest)
    except Exception:
        partial.unlink(missing_ok=True)
        raise


def _char_count(path: Path) -> int:
    try:
        return len(path.read_text(encoding="utf-8-sig").strip())
    except OSError:
        return 0


def _file_ready(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _write_sidecars(
    root: Path,
    images: Path,
    texts: Path,
    *,
    width: int,
    start: int,
    end: int,
    this_run: dict[int, PageResult],
    config: JobConfig,
    pdf_pages: int,
    cancelled: bool,
    elapsed: float,
) -> None:
    combined_parts: list[str] = []
    rows: list[list[object]] = []
    for number in range(start, end + 1):
        name = f"page_{number:0{width}d}"
        image_path = images / f"{name}.jpg"
        text_path = texts / f"{name}.txt"
        result = this_run.get(number)
        if result is not None:
            state = result.state if not result.detail else f"{result.state}: {result.detail}"
            characters = result.characters
        elif _file_ready(text_path):
            state = "on disk"
            characters = _char_count(text_path)
        else:
            state = "not reached" if cancelled else "missing"
            characters = 0
        rows.append([number, str(image_path), str(text_path), characters, state])
        if text_path.is_file():
            body = text_path.read_text(encoding="utf-8-sig").rstrip()
            combined_parts.append(f"===== {name} =====\n\n{body}\n")

    index_path = root / "index.csv"
    with index_path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(["page", "image", "text", "characters", "state"])
        writer.writerows(rows)

    (root / "combined.txt").write_text("\n".join(combined_parts), encoding="utf-8-sig")
    manifest = {
        "pdf": str(config.pdf_path),
        "pdf_pages": pdf_pages,
        "range": [start, end],
        "dpi": config.dpi,
        "jpeg_quality": config.jpeg_quality,
        "language": config.language,
        "psm": config.psm,
        "grayscale": config.grayscale,
        "autocontrast": config.autocontrast,
        "cancelled": cancelled,
        "elapsed_seconds": round(elapsed, 1),
    }
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def process_pdf(
    config: JobConfig,
    *,
    on_log: LogFn,
    on_status: StatusFn,
    on_progress: ProgressFn,
    on_output: OutputFn,
    should_cancel: CancelFn,
    wait_if_paused: PauseFn,
) -> JobSummary:
    if not 72 <= int(config.dpi) <= 600:
        raise JobError("DPI must be between 72 and 600.")
    if not 40 <= int(config.jpeg_quality) <= 95:
        raise JobError("JPEG quality must be between 40 and 95.")
    if not 0 <= int(config.psm) <= 13:
        raise JobError("Choose a valid Tesseract reading mode.")
    if not config.pdf_path.is_file():
        raise JobError("Choose a PDF file that exists.")

    tesseract_cmd = _resolve_tesseract(config.tesseract_cmd)
    if not config.tessdata_prefix:
        config.tessdata_prefix = resolve_tessdata_prefix(tesseract_cmd, "")
    if config.tessdata_prefix:
        os.environ["TESSDATA_PREFIX"] = config.tessdata_prefix
    language = _validate_language(config.language, tesseract_cmd, config.tessdata_prefix)

    import pytesseract

    pytesseract.pytesseract.tesseract_cmd = tesseract_cmd

    document = _open_pdf(config.pdf_path, config.password)
    started = time.perf_counter()
    try:
        pdf_pages = int(document.page_count)
        start = int(config.page_start or 1)
        end = pdf_pages if config.page_end is None else int(config.page_end)
        end = min(end, pdf_pages)
        if start < 1 or start > pdf_pages or end < start:
            raise JobError(f"Page range {start}–{end} does not fit this PDF ({pdf_pages} pages).")

        root, images, texts = _output_paths(config)
        on_output(root)
        width = max(3, len(str(pdf_pages)))
        span = end - start + 1
        page_word = "page" if pdf_pages == 1 else "pages"
        on_log(f"PDF: {config.pdf_path.name} ({pdf_pages} {page_word})")
        on_log(f"Output: {root}")
        on_log(
            f"Settings: {config.dpi} DPI, JPEG {config.jpeg_quality}, language {language}, "
            f"pages {start}–{end}"
        )
        if config.skip_existing:
            on_log("Finished pages are skipped. Turn that off to redo them after a DPI or language change.")
        on_progress(0)

        this_run: dict[int, PageResult] = {}
        written = skipped = failed = 0
        cancelled = False
        worked = 0
        work_started = started

        for number in range(start, end + 1):
            wait_if_paused()
            if should_cancel():
                cancelled = True
                on_log("Stopped. Pages already written were kept.")
                break

            name = f"page_{number:0{width}d}"
            image_path = images / f"{name}.jpg"
            text_path = texts / f"{name}.txt"
            image_ready = config.skip_existing and _file_ready(image_path)
            text_ready = config.skip_existing and _file_ready(text_path)
            done_in_range = number - start
            on_progress(done_in_range / span)

            eta_text = ""
            if worked >= 1:
                elapsed_work = time.perf_counter() - work_started
                remaining = end - number + 1
                eta_text = f"  ·  about {format_duration(elapsed_work / worked * remaining)} left"
            on_status(f"Processing page {number} of {pdf_pages}...{eta_text}")

            if image_ready and text_ready:
                characters = _char_count(text_path)
                this_run[number] = PageResult(number, "skipped", characters)
                skipped += 1
                on_log(f"Page {number}: skipped (already done)")
                on_progress((done_in_range + 1) / span)
                continue

            if worked == 0:
                work_started = time.perf_counter()

            image = None
            try:
                if image_ready:
                    from PIL import Image

                    image = Image.open(image_path)
                    image.load()
                else:
                    image, actual_dpi = _render_page(document[number - 1], int(config.dpi), config.grayscale)
                    if actual_dpi < int(config.dpi) - 1:
                        on_log(
                            f"Page {number}: page is very large, so it was rendered at {actual_dpi} DPI "
                            f"instead of {config.dpi}."
                        )
                    _save_jpeg(image, image_path, int(config.jpeg_quality))

                text = _ocr_image(image, language, int(config.psm), config.autocontrast)
                _write_text(text_path, text if text.strip() else "\n")
                characters = len(text.strip())
                this_run[number] = PageResult(number, "written", characters)
                written += 1
                size_kb = image_path.stat().st_size / 1024
                if characters == 0:
                    on_log(
                        f"Page {number}: no text found. Saved {name}.jpg ({size_kb:.0f} KB) and an empty text file. "
                        "If this page has words, turn off Skip finished pages and try 400 DPI or another language."
                    )
                elif image_ready:
                    on_log(f"Page {number}: image already saved, wrote text/{name}.txt ({characters} characters)")
                else:
                    on_log(
                        f"Page {number}: saved images/{name}.jpg ({size_kb:.0f} KB) "
                        f"and text/{name}.txt ({characters} characters)"
                    )
            except JobError:
                raise
            except MemoryError:
                raise
            except Exception as exc:
                detail = " ".join(str(exc).split())
                this_run[number] = PageResult(number, "failed", 0, detail)
                failed += 1
                on_log(f"Page {number}: failed — {detail}")
            finally:
                if image is not None:
                    try:
                        image.close()
                    except Exception:
                        pass
                    image = None

            worked += 1
            on_progress((done_in_range + 1) / span)

        elapsed = time.perf_counter() - started
        if config.write_sidecars:
            _write_sidecars(
                root,
                images,
                texts,
                width=width,
                start=start,
                end=end,
                this_run=this_run,
                config=config,
                pdf_pages=pdf_pages,
                cancelled=cancelled,
                elapsed=elapsed,
            )
        if cancelled:
            on_log(
                f"Stopped after {format_duration(elapsed)}. "
                f"Wrote {written}, skipped {skipped}, failed {failed}."
            )
        else:
            on_log(
                f"Finished in {format_duration(elapsed)}. "
                f"Wrote {written}, skipped {skipped}, failed {failed}."
            )
            on_log(f"Output: {root}")
        on_progress(1 if not cancelled else (len(this_run) / span if span else 0))
        return JobSummary(
            output_root=root,
            pdf_pages=pdf_pages,
            range_start=start,
            range_end=end,
            written=written,
            skipped=skipped,
            failed=failed,
            cancelled=cancelled,
            elapsed_seconds=elapsed,
            results=list(this_run.values()),
        )
    finally:
        document.close()


def _download_traineddata(lang: str) -> bytes:
    url = f"https://github.com/tesseract-ocr/tessdata/raw/main/{lang}.traineddata"
    request = urllib.request.Request(url, headers={"User-Agent": "PDFPageOCR"})
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            data = response.read()
    except Exception as exc:
        raise JobError(f"Could not download the {lang} language file. {exc}") from exc
    if len(data) < 500_000:
        raise JobError("The language file download was incomplete. Check the internet connection and try again.")
    return data


def _prefix_that_sees(tesseract_cmd: str, required: set[str], candidates: list[str]) -> str | None:
    for prefix in candidates:
        try:
            languages = set(installed_languages(tesseract_cmd, prefix))
        except JobError:
            continue
        if required <= languages:
            return prefix
    return None


def install_urdu(tesseract_cmd: str) -> tuple[str, str]:
    """Download Urdu language data.

    Returns (message, tessdata_prefix). An empty prefix means the normal Tesseract folder is enough.
    """
    command = _resolve_tesseract(tesseract_cmd)
    data_dir = tessdata_dir(command)
    if data_dir is None:
        raise JobError("Could not find Tesseract's tessdata folder. Install Tesseract first (Check setup).")

    try:
        if "urd" in set(installed_languages(command, "")):
            return "Urdu is already installed in Tesseract.", ""
        current_prefix = os.environ.get("TESSDATA_PREFIX", "")
        if current_prefix and "urd" in set(installed_languages(command, current_prefix)):
            return "Urdu is already installed.", current_prefix
    except JobError:
        pass

    payload = _download_traineddata("urd")
    system_file = data_dir / "urd.traineddata"
    try:
        system_file.write_bytes(payload)
    except PermissionError:
        system_file = None
    else:
        if "urd" in set(installed_languages(command, "")):
            return f"Installed Urdu language data in {data_dir}.", ""

    user_root = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "PDFPageOCR"
    user_tessdata = user_root / "tessdata"
    user_tessdata.mkdir(parents=True, exist_ok=True)
    for item in data_dir.glob("*.traineddata"):
        target = user_tessdata / item.name
        if item.name == "urd.traineddata":
            continue
        try:
            if (not target.exists()) or target.stat().st_size != item.stat().st_size:
                shutil.copy2(item, target)
        except OSError:
            continue
    (user_tessdata / "urd.traineddata").write_bytes(payload)

    # Different Tesseract builds expect the prefix to be the tessdata folder or its parent.
    prefix = _prefix_that_sees(
        command,
        {"urd", "eng"},
        [str(user_tessdata), str(user_root)],
    )
    if not prefix:
        raise JobError(
            "Urdu was downloaded but Tesseract still cannot see it. "
            f"Copy urd.traineddata into {data_dir} (this may need administrator approval)."
        )
    return f"Installed Urdu language data in {user_tessdata}.", prefix


def run_self_test() -> int:
    """Render a two-page PDF and, when Tesseract is installed, read it back."""
    import tempfile

    import pymupdf
    from PIL import Image

    root = Path(tempfile.mkdtemp(prefix="pdfocr_"))
    pdf_path = root / "class 3.pdf"
    document = pymupdf.open()
    try:
        for line in (
            "Alpha page one. The quick brown fox.",
            "Beta page two. Textbook 12345.",
        ):
            page = document.new_page(width=595, height=842)
            page.insert_text((72, 160), line, fontsize=28, fontname="helv")
        document.save(pdf_path)
    finally:
        document.close()

    logs: list[str] = []

    def collect(message: str) -> None:
        logs.append(message)
        print(message)

    output = root / "My Book"
    config = JobConfig(
        pdf_path=pdf_path,
        output_dir=output,
        dpi=150,
        jpeg_quality=80,
        language="eng",
        grayscale=True,
        autocontrast=False,
        skip_existing=False,
        psm=6,
        nest_pdf_folder=True,
        write_sidecars=True,
        page_start=1,
        page_end=None,
    )
    tesseract_cmd = find_tesseract(None)
    if tesseract_cmd:
        config.tesseract_cmd = tesseract_cmd

    print(f"Self-test folder: {root}")
    if not tesseract_cmd:
        # Still prove page rendering when OCR is not installed yet.
        document = pymupdf.open(pdf_path)
        try:
            image, _dpi = _render_page(document[0], 120, True)
            dest = root / "page_probe.jpg"
            _save_jpeg(image, dest, 80)
            image.close()
        finally:
            document.close()
        with Image.open(dest) as probe:
            probe.load()
            if probe.size[0] < 100:
                print("SELF-TEST FAILED: probe image is too small")
                return 1
        print("Images render. Tesseract is not installed, so OCR was not run.")
        print("SELF-TEST PARTIAL")
        return 2

    summary = process_pdf(
        config,
        on_log=collect,
        on_status=collect,
        on_progress=lambda _value: None,
        on_output=lambda _path: None,
        should_cancel=lambda: False,
        wait_if_paused=lambda: None,
    )
    image_files = sorted((summary.output_root / "images").glob("page_*.jpg"))
    text_files = sorted((summary.output_root / "text").glob("page_*.txt"))
    if len(image_files) != 2 or len(text_files) != 2:
        print(f"SELF-TEST FAILED: expected 2 images and 2 text files, got {len(image_files)} and {len(text_files)}")
        return 1
    with Image.open(image_files[0]) as first:
        first.load()
    body = text_files[0].read_text(encoding="utf-8-sig")
    folded = body.casefold()
    if not any(token in folded for token in ("alpha", "quick", "fox")):
        print("SELF-TEST FAILED: OCR text did not contain the sample sentence")
        print(body)
        return 1

    config.skip_existing = True
    second = process_pdf(
        config,
        on_log=collect,
        on_status=collect,
        on_progress=lambda _value: None,
        on_output=lambda _path: None,
        should_cancel=lambda: False,
        wait_if_paused=lambda: None,
    )
    if second.skipped != 2:
        print(f"SELF-TEST FAILED: resume should skip 2 pages, skipped {second.skipped}")
        return 1

    cancel_output = root / "cancel"
    cancel_config = JobConfig(
        pdf_path=pdf_path,
        output_dir=cancel_output,
        dpi=120,
        jpeg_quality=70,
        language="eng",
        tesseract_cmd=tesseract_cmd,
        grayscale=True,
        autocontrast=False,
        skip_existing=False,
        psm=6,
        nest_pdf_folder=True,
    )
    cancelled = process_pdf(
        cancel_config,
        on_log=collect,
        on_status=collect,
        on_progress=lambda _value: None,
        on_output=lambda _path: None,
        should_cancel=lambda: True,
        wait_if_paused=lambda: None,
    )
    if not cancelled.cancelled or cancelled.written != 0:
        print("SELF-TEST FAILED: cancel should stop before writing pages")
        return 1

    print("SELF-TEST OK")
    shutil.rmtree(root, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(run_self_test())
