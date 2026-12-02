"""Knowledge-base button scripts, sent word for word.

A campaign KB gives each quick-reply button one paragraph that opens with a header:

    <template> — reply to the "<Button>" button. Template <template>, button <Button>,
    send exactly this message:
    <the script, on the following lines>

When a customer taps a button, the platform sends that script as it is, with no model
in between. On 2 December 2026 a "Visit Social Media" tap on wellness_centers_new_2nd_dec
got a registration pitch, and then "we don't publish social media links", although the
KB script held both links: the model was only told about the script, so it could
rewrite it, and the upload had turned the template name into "wellnesscentersnew2nddec",
which no longer matched the exact name the retrieval query used.

So names are compared with everything but letters and digits removed, and labels
case-insensitively.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

# `wellness_centers_new_2nd_dec — reply to the "Visit Social Media" button`. The dash
# may be an em dash, en dash or hyphen, the quotes straight or curly, and markdown may
# have left backslashes or asterisks in the name.
_HEADER = re.compile(
    r"(?P<name>[A-Za-z0-9_\\*\-]+)\s*(?:—|–|-{1,2})\s*reply to the\s*[\"“”']"
    r"(?P<label>[^\"“”'\n]{1,80})[\"“”']\s*button",
    re.IGNORECASE,
)
_BLANK_LINE = re.compile(r"\n\s*\n")

# Taps carry the button's label; anything longer is a question, not a tap.
MAX_LABEL_CHARS = 40


@dataclass(frozen=True)
class ButtonScript:
    template_key: str
    label_key: str
    text: str
    chunk_id: str


def name_key(template_name: str) -> str:
    """`wellness_centers_new_2nd_dec` and `wellnesscentersnew2nddec` are the same."""
    return re.sub(r"[^a-z0-9]", "", template_name.lower())


def label_key(label: str) -> str:
    return " ".join(label.casefold().split())


def scripts_in(content: str, chunk_id: str) -> list[ButtonScript]:
    """Every button script a chunk holds whole.

    A script runs from the line after its header to the next header, a blank line, or
    the end of the chunk. A header with nothing on the lines after it (one cut off at
    the end of a chunk) yields no script.
    """
    found: list[ButtonScript] = []
    headers = list(_HEADER.finditer(content))
    for index, match in enumerate(headers):
        line_end = content.find("\n", match.end())
        if line_end == -1:
            continue
        stop = headers[index + 1].start() if index + 1 < len(headers) else len(content)
        blank = _BLANK_LINE.search(content, line_end + 1, stop)
        if blank is not None:
            stop = blank.start()
        text = content[line_end + 1 : stop].strip()
        if not text:
            continue
        found.append(
            ButtonScript(
                template_key=name_key(match.group("name")),
                label_key=label_key(match.group("label")),
                text=text,
                chunk_id=chunk_id,
            )
        )
    return found


def find_script(
    chunks: Iterable[tuple[str, str]], *, template_name: str, label: str
) -> ButtonScript | None:
    """The script for this template's button, from (chunk_id, content) pairs.

    Overlapping chunks can each hold the same script, one of them cut short, so the
    longest copy wins.
    """
    if not label.strip() or len(label.strip()) > MAX_LABEL_CHARS:
        return None
    wanted_name = name_key(template_name)
    wanted_label = label_key(label)
    if not wanted_name:
        return None
    best: ButtonScript | None = None
    for chunk_id, content in chunks:
        for script in scripts_in(content, chunk_id):
            if script.template_key != wanted_name or script.label_key != wanted_label:
                continue
            if best is None or len(script.text) > len(best.text):
                best = script
    return best
