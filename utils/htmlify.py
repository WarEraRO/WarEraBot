#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Transformă un raport text (.txt) într-un HTML compatibil cu formatul WarEra.

Botul folosește `convert` pentru articolele guvernului (cogs/tasks/gov_rankings.py), postate ca .html.
Pe lângă regulile de text, `convert` înțelege câteva marcaje pe care botul le scrie cu funcțiile de mai jos,
niciodată de mână: `image(url)` (un rând „![](url)” → <img>), `RULE` (un rând „---” → <hr>), `bold(text)` (un rând
„**text**” → paragraf îngroșat), `numbered(text)` (un rând „#. text” → element al unei liste numerotate <ol>) și
`badge(culoare, text)` (în interiorul unui rând, „[[green|text]]” → <mark> colorat).
Utilizare din linia de comandă:
    python utils/htmlify.py ro2026-11-08.txt
    python utils/htmlify.py ro2026-11-08.txt -o raport-generat.html
"""

from pathlib import Path
import argparse
import html
import json
import re

LOGO_URL = "https://i.imgur.com/RAALj4G.png"
TITLE = "Raport săptămânal România"

URL_RE = re.compile(r"https?://[^\s<>]+")
SECTION_RE = re.compile(r"^\W*\S.*$")

# marcajele scrise de image(), RULE, bold(), numbered() și badge()
RULE = "---"
NUMBERED = "#. "
IMAGE_RE = re.compile(r"!\[\]\((https?://[^\s()<>]+)\)")
# culorile de fundal ale insignelor, ca în articolele guvernului din 2026-12-14 (roșu: decizia utilizatorului, 2026-12-16)
BADGE_COLORS = {"green": "#1f7a3a", "gray": "#55585f", "red": "#b3261e"}
BADGE_RE = re.compile(r"\[\[(green|gray|red)\|([^\[\]|]+?)\]\]")


def image(url: str) -> str:
    """Rândul care devine imaginea `url` (un <img> simplu, ca bannerele articolelor guvernului)."""
    return f"![]({url})"


def bold(text: str) -> str:
    """Rândul care devine paragraful îngroșat `text` (fără să depindă de „:” de la final)."""
    return f"**{text}**"


def numbered(text: str) -> str:
    """Rândul care devine un element al unei liste numerotate (<ol>): browserul și editorul scriu poziția."""
    return f"{NUMBERED}{text}"


def badge(color: str, text: str) -> str:
    """Marcajul unei insigne colorate (<mark>) cu `text`, în interiorul unui rând; `color` e o cheie din BADGE_COLORS."""
    if color not in BADGE_COLORS:
        raise ValueError(f"unknown badge color {color!r}")
    return f"[[{color}|{text}]]"


def _badge_html(match: re.Match) -> str:
    color, text = match.groups()
    return (
        f'<mark data-color="{color}" style="background:{BADGE_COLORS[color]};color:#fff;'
        f'padding:0 4px;border-radius:3px">{text}</mark>'
    )


def warera_element(url: str) -> str:
    """Generează elementul special folosit de WarEra pentru profiluri și MU-uri."""
    match = re.fullmatch(r"https://app\.warera\.io/(user|mu)/([A-Za-z0-9]+)", url.rstrip(".,;"))
    if not match:
        return f'<a href="{html.escape(url, quote=True)}">{html.escape(url)}</a>'

    kind, item_id = match.groups()
    data_key = "userId" if kind == "user" else "muId"
    data = {data_key: item_id, "fullMatch": url.rstrip(".,;")}
    encoded_data = html.escape(json.dumps(data, ensure_ascii=False, separators=(",", ":")), quote=True)
    original = html.escape(url.rstrip(".,;"), quote=True)
    return (
        f'<span data-content-link="" data-content-type="{kind}" '
        f'data-content-data="{encoded_data}" data-original-text="{original}"></span>'
    )


def inline(text: str) -> str:
    """Păstrează URL-urile originale, escapează caracterele HTML și transformă insignele badge() în <mark>."""
    return BADGE_RE.sub(_badge_html, html.escape(text, quote=False))


def is_section_heading(line: str) -> bool:
    """Spune dacă `line` e titlul unei secțiuni: scurt (sub 65 de caractere), fără „-” și fără literă/cifră la început."""
    # În raportul sursă, secțiunile principale încep cu un emoji.
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("-") and len(stripped) < 65 and (
        stripped[0] not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    )


def convert(text: str, title: bool = True, logo: bool = True) -> str:
    """Întoarce documentul HTML al raportului `text`, între două logo-uri când `logo` e adevărat.

    Cu `title`, primul rând nevid devine titlul (h2), după avertismentele „[ATENȚIE…”; avertismentele rămân mereu
    paragrafe. Marcajele image(), RULE și bold() devin <img>, <hr> și paragrafe îngroșate, rândurile numbered()
    elemente de listă numerotată (<ol>), iar insignele badge() <mark>; rândurile scurte care nu încep cu literă sau
    cifră devin secțiuni (hr + h2), „- Level …” subtitluri (h3), celelalte rânduri „- ” elemente de listă cu buline
    (<ul>), iar restul paragrafe. Rândurile consecutive de același fel formează o singură listă; o listă de alt fel
    o închide pe cea dinainte. Articolele guvernului trec title=False și logo=False: își scriu singure bannerul de sus
    și imaginea de final.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    output = [
        "<!DOCTYPE html>",
        '<html lang="ro">',
        "<head>",
        '<meta charset="utf-8">',
        f"<title>{html.escape(TITLE)}</title>",
        "</head>",
        "<body>",
    ]
    if logo:
        output.append(f'<p><img src="{LOGO_URL}" alt="România"></p>')

    # eticheta listei deschise („ul” sau „ol”), None când nu e niciuna
    list_tag = None
    title_done = not title

    def close_list():
        nonlocal list_tag
        if list_tag:
            output.append(f"</{list_tag}>")
            list_tag = None

    def list_item(tag: str, content: str):
        nonlocal list_tag
        if list_tag != tag:
            close_list()
            output.append(f"<{tag}>")
            list_tag = tag
        output.append(f"<li>{inline(content)}</li>")

    for raw in lines:
        line = raw.strip()

        if not line:
            close_list()
            continue

        # Avertismentele botului („[ATENȚIE, ștergeți înainte de publicare: …]”) stau deasupra titlului și rămân
        # paragrafe, ca titlul să nu ajungă secțiune după ștergerea lor (și ca unul scurt să nu pară secțiune).
        if line.startswith("[ATENȚIE"):
            close_list()
            output.append(f"<p>{inline(line)}</p>")
            continue

        # Marcajele botului, verificate înaintea regulilor de text („---” sau „**…**” ar părea altceva).
        image_match = IMAGE_RE.fullmatch(line)
        if image_match:
            close_list()
            output.append(f'<img src="{html.escape(image_match.group(1), quote=True)}">')
            continue
        if line == RULE:
            close_list()
            output.append("<hr>")
            continue
        if len(line) > 4 and line.startswith("**") and line.endswith("**"):
            close_list()
            output.append(f"<p><strong>{inline(line[2:-2])}</strong></p>")
            continue
        if line.startswith(NUMBERED):
            list_item("ol", line[len(NUMBERED):])
            continue

        # Primul rând este titlul raportului.
        if not title_done:
            close_list()
            output.append(f"<h2>{inline(line)}</h2>")
            title_done = True
            continue

        # Secțiuni principale: Damage, Donații, Top Unități etc.
        if is_section_heading(line):
            close_list()
            output.append(f"<hr><h2>{inline(line)}</h2>")
            continue

        # Categorii precum „Level 6-15 [Wannabes]”.
        if line.startswith("- Level "):
            close_list()
            category = line[2:].rstrip(":")
            output.append(f"<h3>{inline(category)}</h3>")
            continue

        # Liste cu jucători / unități.
        if line.startswith("- "):
            list_item("ul", line[2:])
            continue

        close_list()

        # Rânduri descriptive sau subtitluri explicative.
        if line.endswith(":"):
            output.append(f"<p><strong>{inline(line)}</strong></p>")
        elif line.startswith("Top ") or line.startswith("Unitățile "):
            output.append(f"<p><strong>{inline(line)}</strong></p>")
        elif line.startswith("Cu apreciere,"):
            # semnătura botului are guvernul pe același rând ("Cu apreciere, Guvernul României 🇷🇴"); nu-l dublăm
            signer = line[len("Cu apreciere,"):].strip() or "Guvernul României 🇷🇴"
            output.append(f"<p>Cu apreciere,<br>{inline(signer)}</p>")
        else:
            output.append(f"<p>{inline(line)}</p>")

    close_list()

    if logo:
        output.extend(["<hr>", f'<p><img src="{LOGO_URL}" alt="România"></p>'])
    output.extend(["</body>", "</html>"])
    return "\n".join(output) + "\n"


def main():
    """Convertește fișierul .txt dat în linia de comandă și scrie HTML-ul lângă el (sau în --output)."""
    parser = argparse.ArgumentParser(description="Transformă un fișier TXT într-un raport HTML.")
    parser.add_argument("input", help="Fișierul .txt sursă")
    parser.add_argument("-o", "--output", help="Fișierul HTML rezultat")
    args = parser.parse_args()

    source = Path(args.input)
    destination = Path(args.output) if args.output else source.with_suffix(".html")

    content = source.read_text(encoding="utf-8-sig")
    destination.write_text(convert(content), encoding="utf-8")
    print(f"HTML generat cu succes: {destination.resolve()}")


if __name__ == "__main__":
    main()