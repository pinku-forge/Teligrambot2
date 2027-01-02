"""Small text helpers for conversation context (no Telegram imports, so they are easy to test)."""
import re

_DATE_Q = re.compile(
    r"\b(aaj kya (hai|din)|aaj (ki|ka|kya)? ?(date|tar[ie]kh|din|day)|(kya|what('s| is)?( the)?) (date|time|day)|"
    r"today'?s (date|day)|time kya|date kya|kitne baje)\b|आज क्या (है|दिन)|तारीख",
    re.IGNORECASE,
)

GROUP_NOTE = (
    " This is a group chat. Each user message starts with the speaker's name. Answer the latest speaker, never mix "
    "up who said what, keep it short, and do not prefix your reply with a name."
)


def asks_date_or_time(text: str) -> bool:
    return len(text) < 60 and bool(_DATE_Q.search(text))


def script_note(text: str) -> str:
    if re.search(r"[\u0900-\u097F]", text):
        return " The latest message is in Devanagari: reply in Hindi in Devanagari."
    if re.search(r"[A-Za-z]", text):
        return " The latest message uses Latin letters: reply in Latin letters (English or Hinglish), never Devanagari."
    return ""


def _one_line(value: str, limit: int) -> str:
    return " ".join((value or "").split())[:limit]


def label(text: str, speaker: str, reply_name: str = "", reply_text: str = "") -> str:
    """'Asha (replying to Ravi: "..."): message'. Names are cut short and kept on one line."""
    quoted = _one_line(reply_text, 300)
    reply = f' (replying to {_one_line(reply_name, 30) or "someone"}: "{quoted}")' if quoted else ""
    return f"{_one_line(speaker, 30) or 'Member'}{reply}: {text}"
