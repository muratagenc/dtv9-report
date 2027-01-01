"""paper/paper.md -> paper/paper.html -> paper/paper.pdf (headless Chrome). Stdlib only, small Markdown subset."""
import html, re, shutil, subprocess
from pathlib import Path

P = Path(__file__).resolve().parent.parent / "paper"
CSS = ("body{font-family:Georgia,serif;max-width:780px;margin:32px auto;line-height:1.45;color:#111;padding:0 14px;"
       "font-size:14px}h1{font-size:1.45em;text-align:center}h2{font-size:1.2em;margin-top:1.4em}h3{font-size:1.05em}"
       "table{border-collapse:collapse;margin:10px 0;font-size:.86em}td,th{border:1px solid #999;padding:3px 6px;"
       "vertical-align:top}th{background:#eee}code{font-size:.9em}.authors{text-align:center;font-style:italic}")


def inl(s):
    s = html.escape(s, quote=False)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
    return re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', s)


def convert(md):
    out, para, lst, tbl = [], [], [], []

    def flush():
        if para:
            out.append("<p>" + inl(" ".join(para)) + "</p>"); para.clear()
        if lst:
            out.append("<ul>" + "".join(f"<li>{inl(x)}</li>" for x in lst) + "</ul>"); lst.clear()
        if tbl:
            rows = [r for r in tbl if not re.fullmatch(r"\|[\s:|-]+\|", r)]
            cells = [[c.strip() for c in r.strip("|").split("|")] for r in rows]
            h = "<tr>" + "".join(f"<th>{inl(c)}</th>" for c in cells[0]) + "</tr>"
            b = "".join("<tr>" + "".join(f"<td>{inl(c)}</td>" for c in r) + "</tr>" for r in cells[1:])
            out.append(f"<table>{h}{b}</table>"); tbl.clear()
    for line in md.splitlines():
        s = line.rstrip()
        if s.startswith("<p class="):
            flush(); out.append(s); continue
        m = re.match(r"(#{1,3}) (.*)", s)
        if m:
            flush(); n = len(m.group(1)); out.append(f"<h{n}>{inl(m.group(2))}</h{n}>"); continue
        if s.startswith("|"):
            if para or lst: flush()
            tbl.append(s); continue
        if tbl: flush()
        if s.startswith("- "):
            if para: flush()
            lst.append(s[2:]); continue
        if lst and s.startswith("  ") and s.strip():
            lst[-1] += " " + s.strip(); continue
        if not s.strip():
            flush(); continue
        if lst: flush()
        para.append(s.strip())
    flush()
    return "\n".join(out)


md = (P / "paper.md").read_text()
title = re.search(r"^# (.*)", md, re.M).group(1)
(P / "paper.html").write_text(f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{html.escape(title)}</title>"
                              f"<style>{CSS}</style></head><body>{convert(md)}</body></html>")
chrome = next((c for c in ("google-chrome", "chromium", "chromium-browser", "google-chrome-stable") if shutil.which(c)), None)
if chrome:
    subprocess.run([chrome, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                    f"--print-to-pdf={P / 'paper.pdf'}", (P / "paper.html").as_uri()], check=True,
                   capture_output=True, timeout=120)
print("html ok;", "pdf ok" if (P / "paper.pdf").exists() else "no pdf")
