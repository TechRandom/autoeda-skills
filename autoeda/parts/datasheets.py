"""Fetch datasheets by LCSC number and turn them into agent-readable files.

JLC's own datasheet links need a logged-in session. LCSC's public datasheet page embeds a
direct link to datasheet.lcsc.com, so we read that page and follow the link.

Output per part, under data/datasheets/<LCSC>/:
  <LCSC>.pdf     the original
  <LCSC>.md      markdown text (pymupdf4llm), for search and quoting
  page-NN.png    page renders, so the model can read pinout drawings and graphs
"""

from __future__ import annotations

import re
import urllib.request
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "datasheets"
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/126.0 Safari/537.36",   # makers' sites turn away anything that is not a browser
       "Accept": "application/pdf,text/html;q=0.9,*/*;q=0.8", "Accept-Language": "en-US,en;q=0.8"}
_PDF_LINK = re.compile(r"https://datasheet\.lcsc\.com/datasheet/pdf/[0-9a-f]+\.pdf\?productCode=(C\d+)")


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def fetch(lcsc: str, out_dir: Path = DATA_DIR, url: str | None = None) -> Path:
    """Download the datasheet PDF for an LCSC part number. Returns the PDF path.

    `url` is the manufacturer's own PDF, for the parts whose LCSC page carries no link (it is saved
    under the LCSC number all the same, with the address in `source.txt` beside it)."""
    lcsc = lcsc.upper()
    folder = out_dir / lcsc
    pdf = folder / f"{lcsc}.pdf"
    if pdf.exists() and pdf.read_bytes()[:5] == b"%PDF-":
        return pdf
    if url:
        links = [url]
    else:
        page = _get(f"https://www.lcsc.com/datasheet/lcsc_datasheet_{lcsc}.pdf").decode("utf-8", "replace")
        links = [m.group(0) for m in _PDF_LINK.finditer(page) if m.group(1) == lcsc]
    if not links:
        raise LookupError(f"no datasheet link found on the LCSC page for {lcsc}; "
                          f"give the manufacturer's PDF with --url")
    data = _get(links[0])
    if data[:5] != b"%PDF-":
        raise ValueError(f"{lcsc}: download is not a PDF")
    folder.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(data)
    if url:
        (folder / "source.txt").write_text(url + "\n", encoding="utf-8")
    return pdf


def digest(pdf: Path, *, dpi: int = 110, max_pages: int = 40) -> dict:
    """Write markdown and page images next to the PDF. Returns their paths."""
    import pymupdf
    import pymupdf4llm

    md_path = pdf.with_suffix(".md")
    if not md_path.exists():
        md_path.write_text(pymupdf4llm.to_markdown(str(pdf)), encoding="utf-8")
    pages = []
    with pymupdf.open(pdf) as doc:
        for i, page in enumerate(doc):
            if i >= max_pages:
                break
            png = pdf.parent / f"page-{i + 1:02d}.png"
            if not png.exists():
                page.get_pixmap(dpi=dpi).save(png)
            pages.append(png)
    return {"pdf": pdf, "markdown": md_path, "pages": pages}


def find_pages(pdf: Path, *patterns: str) -> list[int]:
    """1-based page numbers whose text matches any regex pattern (case-insensitive)."""
    import pymupdf

    rx = [re.compile(p, re.I) for p in patterns]
    hits = []
    with pymupdf.open(pdf) as doc:
        for i, page in enumerate(doc):
            text = page.get_text()
            if any(r.search(text) for r in rx):
                hits.append(i + 1)
    return hits


if __name__ == "__main__":
    import sys

    args = sys.argv[1:]
    url = None
    if "--url" in args:   # one part, from the manufacturer's own PDF
        k = args.index("--url")
        url = args[k + 1]
        del args[k:k + 2]
    for part in args:
        p = fetch(part, url=url)
        d = digest(p)
        pins = find_pages(p, r"pin\s*(configuration|assignment|description|no)", r"polarity|cathode")
        print(f"{part}: {len(d['pages'])} pages, markdown {d['markdown'].stat().st_size} B, pin pages {pins}")
