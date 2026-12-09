# PDF Page OCR

A free desktop app that turns each page of a PDF into a JPEG and a text file. Rendering and OCR run on this computer. There is no account and no per-page fee.

## Open it

Double-click `run.bat`.

The first launch creates a local Python environment and installs the Python packages. Leave Tesseract OCR as the only extra install.

## One-time Tesseract install

Windows:

```bat
winget install -e --id UB-Mannheim.TesseractOCR
```

In that installer, open Additional language data and tick the languages you need. Then start the app and click **Detect**.

macOS: `brew install tesseract`

Linux: `sudo apt install tesseract-ocr`

For Urdu textbooks, click **Add Urdu** in the app, or tick Urdu during the Tesseract install. The language code is `urd`. Urdu and English together is `urd+eng`.

Printed Nastaliq, used in many Punjab textbooks, is difficult for Tesseract. Use 300 or 400 DPI and proofread the text files.

## What it does

1. You choose a PDF and an output folder.
2. Each page is saved as a JPEG (150, 200, 300, or 400 DPI).
3. Tesseract reads that image.
4. The text is saved as its own file: `page_001.txt`, `page_002.txt`, and so on.

Output layout:

```text
Your folder/
  Book name/
    images/page_001.jpg
    text/page_001.txt
    combined.txt
    index.csv
    manifest.json
```

The window stays responsive on long books because the work runs in the background. The status line shows the current page, for example `Processing page 42 of 500...`. Pause and Cancel take effect after the current page. Finished pages stay on disk. Start the same PDF again and finished pages are skipped, so a stopped job can resume.

Turn off **Skip finished pages** if you change the DPI or the language and want those pages redone.

## If a page has no text

Raise the resolution to 300 or 400, confirm the language, and run that page range again with **Skip finished pages** turned off. Blank pages in a book are saved as empty text files so the page numbers still line up.
