#!/usr/bin/env python3
from __future__ import annotations

import re
import subprocess
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "work_muqaatil_inspect"
WORK.mkdir(parents=True, exist_ok=True)

URLS = [
    f"https://wikiquran.nyc3.digitaloceanspaces.com/attachments/documents/BOOK_14591_{i}.doc"
    for i in range(1, 6)
]

texts = []
report = []
for i, url in enumerate(URLS, 1):
    doc = WORK / f"part_{i}.doc"
    if not doc.exists() or doc.stat().st_size < 1000:
        print(f"Downloading {url}")
        urllib.request.urlretrieve(url, doc)
    report.append(f"part {i} bytes={doc.stat().st_size}")
    subprocess.run([
        "soffice", "--headless", "--convert-to", "txt:Text", "--outdir", str(WORK), str(doc)
    ], check=True)
    txt = WORK / f"part_{i}.txt"
    raw = txt.read_bytes()
    decoded = None
    for enc in ("utf-8-sig", "utf-8", "utf-16", "windows-1256"):
        try:
            decoded = raw.decode(enc)
            break
        except UnicodeDecodeError:
            pass
    if decoded is None:
        decoded = raw.decode("utf-8", errors="replace")
    texts.append(decoded)
    report.append(f"part {i} chars={len(decoded)} lines={len(decoded.splitlines())}")

full = "\n\n".join(texts)
# Keep representative lines showing section/verse markers and text order.
lines = full.splitlines()
marker_lines = []
for n, line in enumerate(lines, 1):
    normalized = re.sub(r"\s+", " ", line).strip()
    if any(k in normalized for k in ("سورة ", "الآيات", "الايات", "آية", "اية")):
        marker_lines.append(f"{n}: {normalized}")
    if len(marker_lines) >= 500:
        break

out = ROOT / "generated" / "muqaatil_source_diagnostic.txt"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(
    "\n".join(report)
    + "\n\n=== FIRST 30000 CHARS ===\n"
    + full[:30000]
    + "\n\n=== FIRST 500 MARKER LINES ===\n"
    + "\n".join(marker_lines),
    encoding="utf-8",
)
print(out)
