"""Export the verified web book as two tagged PDFs."""

import hashlib
import json
import shutil
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import sync_playwright
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, TextStringObject


ROOT = Path(__file__).resolve().parents[1]
BOOK_URL = "https://resonance-null.github.io/ai-ontology/"
READERS = {"en": "en/index.html", "uk": "index.html"}
ASSETS = ["style.css", "serif.ttf", "serif-bold.ttf", "serif-italic.ttf"]
DIGEST = ROOT / "docs/tagged-pdf-edition.json"
PRINT_VIEW = """
({language, bookUrl}) => {
    const cover = document.querySelector(".cover-copy");
    const article = document.querySelector("#reading > article");
    const nav = document.querySelector("#contents nav");
    const credits = document.querySelector(".site-footer");
    if (!cover || !article || !nav || !credits) throw new Error("Missing book sections");

    cover.querySelector(".actions").remove();
    cover.className = "print-cover";
    cover.querySelector(".title-dot")?.setAttribute("aria-hidden", "true");
    article.querySelector(".book-end a")?.remove();

    const front = document.createElement("section");
    front.className = "print-front";
    credits.className = "print-credits";
    const heading = document.createElement("h2");
    heading.textContent = language === "uk" ? "Зміст" : "Contents";
    const list = document.createElement("ol");
    for (const link of nav.querySelectorAll("a[href]")) {
        const row = document.createElement("li");
        link.querySelector("span")?.remove();
        row.append(link);
        list.append(row);
    }
    if (list.children.length !== article.querySelectorAll("section.part").length) {
        throw new Error("Reader contents do not match the book parts");
    }
    front.append(credits, heading, list);

    const main = document.createElement("main");
    main.append(cover, front, article);
    document.body.replaceChildren(main);
    document.body.classList.remove("dark");
    for (const header of article.querySelectorAll("thead th")) header.scope = "col";
    for (const link of main.querySelectorAll("a[href]")) {
        const href = link.getAttribute("href");
        if (!href.startsWith("#")) link.href = new URL(href, bookUrl).href;
    }
    const titles = [...main.querySelectorAll("h1, h2, h3, h4, h5, h6")].map(node =>
        node.id === "book-title"
            ? (language === "uk" ? "Онтологія AI" : "AI Ontology")
            : node.textContent.trim()
    );
    return {
        titles,
        parts: [...article.querySelectorAll("section.part > h2")].map(node => node.textContent)
    };
}
"""

PRINT_STYLE = """
@page {
  size: A5;
  margin: 15mm 14mm 17mm;
  @bottom-right { content: counter(page); color: #60635f; font: 8pt Book, serif; }
}
@media print {
  body { background: white; }
  .print-cover { break-after: page; padding-top: 21mm; border-top: 1.5pt solid #ae632d; }
  .print-cover h1 { font: 42pt/1.03 Book, Georgia, serif; margin: 14mm 0 5mm; }
  .print-cover .subtitle { font-size: 19pt; }
  .print-cover .cover-deck { font: 11pt/1.55 Book, Georgia, serif; }
  .print-front { font: 10pt/1.48 Book, Georgia, serif; }
  .print-front li { margin-bottom: 2mm; }
  .print-credits { display: grid; gap: 2mm; margin-bottom: 6mm; }
  article { font: 10.25pt/1.56 Book, Georgia, serif; overflow-wrap: anywhere; }
  article h2, .print-front h2 { font: 21pt/1.2 Book, Georgia, serif; margin: 0 0 4mm; }
  article h3 { font: 14pt/1.25 Book, Georgia, serif; margin: 6mm 0 3mm; }
  article h4, article h5, article h6 { font: 12pt/1.3 Book, Georgia, serif; }
  article h2, article h3, article h4, article h5, article h6 { break-after: avoid; }
  article p { margin-bottom: 2.8mm; widows: 3; orphans: 3; }
  .part { padding: 0; margin: 0; border: 0; }
  .part-label { break-after: avoid; margin-bottom: 2mm; }
  article table { font-size: 8pt; line-height: 1.35; margin: 4mm 0; }
  article th, article td { padding: 2mm; }
  article tr { break-inside: avoid; }
  article pre { padding: 2.5mm; font-size: 8pt; line-height: 1.4; }
  article blockquote { margin: 4mm 0; padding-left: 3mm; }
  article a { color: #7a411f; }
  .book-end { break-before: avoid; padding-bottom: 0; }
  .book-end>p:not(.eyebrow) { font-size: 11pt; }
}
"""


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def outline_titles(items):
    for item in items:
        if isinstance(item, list):
            yield from outline_titles(item)
        else:
            yield item.title


def outline_nodes(entry):
    while entry is not None:
        node = entry.get_object()
        yield node
        yield from outline_nodes(node.get("/First"))
        entry = node.get("/Next")


def restore_bookmark_spacing(path, titles, author):
    # Chromium can concatenate words in a heading wrapped across print lines.
    # Keep the exported destinations and bind each label back to its HTML heading.
    writer = PdfWriter(clone_from=path)
    nodes = outline_nodes(writer.root_object["/Outlines"]["/First"])
    for node, title in zip(nodes, titles, strict=True):
        if "".join(str(node["/Title"]).split()) != "".join(title.split()):
            raise ValueError(f"{path.name}: exported bookmark differs from {title!r}")
        node[NameObject("/Title")] = TextStringObject(title)
    writer.add_metadata({"/Author": author})
    temporary = path.with_suffix(".tmp")
    writer.write(temporary)
    temporary.replace(path)


def verify_pdf(path, language, headings):
    reader = PdfReader(path)
    if not reader.root_object["/MarkInfo"]["/Marked"]:
        raise ValueError(f"{path.name}: PDF is not tagged")
    if str(reader.root_object["/Lang"]) != language or "/StructTreeRoot" not in reader.root_object:
        raise ValueError(f"{path.name}: missing language or structure")
    outline = set(outline_titles(reader.outline))
    if missing := set(headings) - outline:
        raise ValueError(f"{path.name}: missing part bookmarks {sorted(missing)}")
    contents_pages = [reader.get_destination_page_number(destination)
                      for destination in reader.named_destinations.values()]
    if len(set(contents_pages)) != len(headings) or any(n < 1 for n in contents_pages):
        raise ValueError(f"{path.name}: contents does not link to every book part")
    return len(reader.pages)


def main():
    renderer = shutil.which("chromium") or shutil.which("google-chrome")
    handler = partial(QuietHandler, directory=ROOT / "docs")
    edition = json.loads((ROOT / "edition.json").read_text())
    manifest = {
        "schema": "ai-ontology-tagged-pdf/1",
        "edition": edition["version"],
        "inputs": {
            path: sha256(ROOT / path)
            for path in ["edition.json", "scripts/build_tagged_pdfs.py",
                         *["docs/assets/" + n for n in ASSETS]]
        },
        "editions": {},
    }
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server, sync_playwright() as pw:
        Thread(target=server.serve_forever, daemon=True).start()
        origin = f"http://127.0.0.1:{server.server_port}/"
        browser = pw.chromium.launch(executable_path=renderer)
        manifest["chromium"] = browser.version
        try:
            for language, reader in READERS.items():
                page = browser.new_page()
                page.route("**/*", lambda route: route.continue_()
                           if route.request.url.startswith(origin) else route.abort())
                page.goto(origin + reader)
                headings = page.evaluate(PRINT_VIEW, {
                    "language": language,
                    "bookUrl": BOOK_URL + ("en/" if language == "en" else ""),
                })
                page.add_style_tag(content=PRINT_STYLE)
                page.evaluate("document.fonts.ready")
                output = f"docs/downloads/ai-ontology-book-01-{language}-tagged.pdf"
                pdf_path = ROOT / output
                page.pdf(path=pdf_path, tagged=True, outline=True, print_background=True,
                         prefer_css_page_size=True)
                restore_bookmark_spacing(pdf_path, headings["titles"], edition["author"])
                pages = verify_pdf(pdf_path, language, headings["parts"])
                manifest["editions"][language] = {
                    "reader": "docs/" + reader,
                    "reader_sha256": sha256(ROOT / "docs" / reader),
                    "pdf": output,
                    "pdf_sha256": sha256(pdf_path),
                    "pages": pages,
                    "parts": len(headings["parts"]),
                }
                page.close()
                print(f"{language}: {pages} pages, {len(headings['parts'])} part bookmarks")
        finally:
            browser.close()
            server.shutdown()
    DIGEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
