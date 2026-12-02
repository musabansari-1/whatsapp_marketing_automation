"""Spotting a business's WhatsApp auto-reply, so the assistant does not argue with it.

Many clinics run WhatsApp Business with a greeting message that answers every incoming
message. When a campaign reaches one, the greeting comes back, the assistant answers
it, the greeting answers that, and the two talk to each other until someone notices:
Life Herba, 7 Nov 2026, "Try For Walk" sent the same greeting 40 times in 12 minutes
and got 40 replies.

A person rarely sends the same text three times in half an hour, and never sends eight
messages in ten minutes to a bot that is answering each one. Either pattern hands the
chat to the team instead of answering.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime, timedelta

#: The same text this many times (the current message included) inside the window.
REPEAT_THRESHOLD = 3
REPEAT_WINDOW = timedelta(minutes=30)

#: This many inbound messages (the current one included) inside the window, whatever
#: they say. Catches auto-replies that rotate between a few texts.
BURST_THRESHOLD = 8
BURST_WINDOW = timedelta(minutes=10)

#: How long the assistant stays quiet once a loop is spotted. The team is told, and can
#: resume it from the dashboard sooner.
PAUSE = timedelta(hours=24)

_SPACE = re.compile(r"\s+")


def _normalise(text: str) -> str:
    return _SPACE.sub(" ", text).strip().casefold()


def looks_like_auto_reply(
    current: str,
    earlier: Iterable[tuple[datetime, str | None]],
    *,
    now: datetime,
) -> bool:
    """Whether the current inbound message is part of an automated reply loop.

    `earlier` is the conversation's previous inbound messages as (received at, body),
    not including the current one. Anything older than the longer window is ignored.
    """
    target = _normalise(current or "")
    repeats = 1
    burst = 1
    for received_at, body in earlier:
        age = now - received_at
        if age <= BURST_WINDOW:
            burst += 1
        if target and age <= REPEAT_WINDOW and _normalise(body or "") == target:
            repeats += 1
    return repeats >= REPEAT_THRESHOLD or burst >= BURST_THRESHOLD


# ---------------------------------------------------------------- greeting and away messages

# A WhatsApp Business greeting or away message: the business's phone answering the
# campaign, not a person. On 2 December 2026 the wellness centre campaign got dozens
# ("Thank you for contacting Mishra Ayurvedic…", "Welcome to *Nirvaanam Pain Care
# Centre*", "We're unavailable right now…") and the assistant pitched each one.
#
# Phrases a person replying to a campaign does not write. Matched anywhere.
_ALWAYS_AUTOMATED = re.compile(
    r"thanks? (you )?for contacting"
    r"|we(?:'|’)?re (?:currently )?(?:unavailable|not here|away|closed)"
    r"|we are (?:currently )?(?:unavailable|not available|away|closed)"
    r"|(?:will|we'll|we’ll) (?:respond|reply|get back to you) as soon as"
    r"|this is an automated (?:message|reply|response)"
    r"|auto[- ]?(?:matic )?reply"
    r"|out of (?:the )?office"
    r"|outside (?:our )?(?:business|working|office) hours"
    r"|\btype [1-9]\b.{0,40}\bfor\b",
    re.IGNORECASE,
)
# Openings a person might write too, so they count only as the first message right
# after a campaign arrived, which is exactly when a greeting message fires.
_GREETING_OPENING = re.compile(
    r"^\W*(?:[\"“]?\s*)?(?:hari om,?\s*|namaste,?\s*|hello,?\s*|hi,?\s*)?"
    r"(?:welcome\W*(?:to|the)\b|greetings from\b|thank you for (?:your message|reaching out|"
    r"messaging|writing to)|thanks for (?:your message|reaching out|messaging))",
    re.IGNORECASE,
)
_TEAM_WILL_ANSWER = re.compile(
    r"(?:our|the) team will (?:get back|be with you|connect|call|contact|respond|reply)"
    r"|will (?:shortly )?connect (?:with )?you|response shortly|get back to you shortly",
    re.IGNORECASE,
)

#: A greeting message comes back within seconds; an away message within minutes.
GREETING_WINDOW = timedelta(minutes=15)


def looks_like_business_greeting(text: str, *, first_reply_to_campaign: bool) -> bool:
    """Whether an inbound message is a business's automatic greeting or away message.

    `first_reply_to_campaign` means a campaign reached the lead within
    `GREETING_WINDOW` and the assistant has not answered anything since. A business
    often sends two automatic messages at once (greeting, then away), so it is not
    limited to the very first inbound message. Short replies (button taps, "yes",
    "interested") are never treated as automated.
    """
    body = (text or "").strip()
    if len(body) < 20:
        return False
    if _ALWAYS_AUTOMATED.search(body):
        return True
    if not first_reply_to_campaign:
        return False
    return bool(_GREETING_OPENING.search(body) or _TEAM_WILL_ANSWER.search(body))
