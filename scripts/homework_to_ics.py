#!/usr/bin/env python3
"""Turn the teacher's homework deck into homework.ics (and homework.json).

    python3 scripts/homework_to_ics.py deck-bbox.html homework.ics [homework.json]
    python3 scripts/homework_to_ics.py deck.txt homework.ics [homework.json]
    python3 scripts/homework_to_ics.py --from-json homework.json homework.ics

The first form is the normal one. The deck is a weekly grid: a "Week of
<date>" title, MONDAY..FRIDAY headers with dates across the top, and text
boxes placed under each day's column. The plain-text export loses the
columns, so the Routine exports the PDF and runs

    python3 scripts/pdf_layout.py deck.pdf deck-bbox.html

(the same shape as poppler's `pdftotext -bbox-layout`), which keeps every
word's position. The grid parser (parse_bbox) then:

  * skips slides whose headers carry no dates (the blank template);
  * takes each text box below the headers and assigns it to the day whose
    header is nearest horizontally;
  * treats a box's first line as the subject when it is a single short
    label ("Writing", "Math") and the rest as the assignment text;
  * gives an unlabelled box the subject of the labelled box above it in
    the same column (all-caps banners like "PICTURE DAY" stay unlabelled);
  * splits a box into separate assignments at grade labels ("4th:", "5th:")
    and, when GRADE is set, keeps only that grade's line plus unlabelled ones.

The second form runs the older line-based parser (parse_assignments), kept
for decks that are plain lists rather than grids. The third form skips
parsing: something else (a Claude Routine reading the deck) has already
produced the assignment list as JSON, and this only validates it and writes
the calendar.

Rules of the line-based parser:

  * slides are separated by a form feed (what fetch_deck.py emits);
  * a line that is a date, "Week of <date>", or a weekday name sets the
    current due date for the lines that follow;
  * every other non-empty line under a date is one assignment;
  * "Subject: text" splits off the subject; "due <date>" inside a line
    overrides the due date;
  * years are inferred so the date lands closest to today, which keeps a
    school year that spans two calendar years working.
"""
import datetime as dt
import hashlib
import json
import re
import sys
import unicodedata
import xml.etree.ElementTree as ET

DECK_URL = "https://docs.google.com/presentation/d/1381vHftL6aBWDcsJ-fN1iB8jrZOLwMlsVW9mPdq-Lpw/edit"
TIMEZONE = "America/New_York"          # only labels the calendar; events are all-day
CAL_NAME = "Homework"
SUMMARY_PREFIX = "HW"
PAST_DAYS, FUTURE_DAYS = 14, 220        # window of events kept in the file
GRADE = "4th"                           # keep only this grade's lines; None keeps all
# The separator is usually a colon, but the teacher sometimes drops it
# ("5th The note "D" songs").
GRADE_RE = re.compile(r"^(?P<grade>\d(?:st|nd|rd|th))(?:\s*[:\-\u2013]\s*|\s+)(?P<text>.*)$", re.I)
# An inline note for one grade inside a shared line: "(5th: Choose 4)".
INLINE_GRADE_RE = re.compile(r"\s*\((?P<grade>\d(?:st|nd|rd|th))\s*[:\-\u2013][^)]*\)", re.I)
DAY_HEADER_RE = re.compile(r"^(?P<wd>mon|tues|wednes|thurs|fri)day\b\.?\s*(?P<rest>.*)$", re.I)

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], 1)}
MONTHS.update({m[:3]: i for m, i in list(MONTHS.items())})
MONTHS["sept"] = 9
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

MONTH_RE = r"(?P<mon>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
DATE_RE = re.compile(
    rf"(?:{MONTH_RE}\s+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s*(?P<year>\d{{4}}))?)"
    r"|(?:(?P<m>\d{1,2})/(?P<d>\d{1,2})(?:/(?P<y>\d{2,4}))?)",
    re.I,
)
WEEKDAY_RE = re.compile(r"^\s*(?P<wd>mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*\.?\b", re.I)
WEEK_OF_RE = re.compile(r"\bweek\s+of\b", re.I)
DUE_RE = re.compile(r"\bdue\b[:\s]*(?:on\s+)?(?P<rest>.+)$", re.I)
SUBJECT_RE = re.compile(r"^(?P<subject>[A-Za-z][A-Za-z .&/]{1,24}?)\s*[:\-\u2013\u2014]\s+(?P<text>\S.*)$")
BULLET_RE = re.compile(r"^[\s\u2022\u25cb\u25aa\u25a0\u2023\u2043\-\*\u00b7>]+")
# "Upcoming", "Specials Schedule", "Reminders": a short Title Case label with
# no digits or punctuation is a section heading, not an assignment.
HEADING_RE = re.compile(r"^(?:[A-Z][a-z]+\s?){1,3}$")


def infer_year(month, day, today):
    """Pick the year that puts month/day closest to today."""
    best = None
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            cand = dt.date(year, month, day)
        except ValueError:
            continue
        if best is None or abs((cand - today).days) < abs((best - today).days):
            best = cand
    return best


def parse_date(text, today):
    m = DATE_RE.search(text)
    if not m:
        return None
    if m.group("mon"):
        key = m.group("mon").lower().rstrip(".")
        month = 9 if key.startswith("sep") else MONTHS[key[:3]]
        day = int(m.group("day"))
        year = int(m.group("year")) if m.group("year") else None
    else:
        month, day = int(m.group("m")), int(m.group("d"))
        year = m.group("y")
        year = (int(year) + 2000 if year and len(year) == 2 else int(year)) if year else None
    if year:
        try:
            return dt.date(year, month, day)
        except ValueError:
            return None
    return infer_year(month, day, today)


def parse_weekday(text):
    m = WEEKDAY_RE.match(text)
    if not m:
        return None
    key = m.group("wd").lower()[:3]
    for i, name in enumerate(WEEKDAYS):
        if name.startswith(key):
            return i
    return None


def split_slides(text):
    if "\f" in text:
        return [s for s in text.split("\f")]
    return re.split(r"\n{3,}", text)


def parse_assignments(text, today=None):
    today = today or dt.date.today()
    assignments = []
    for slide in split_slides(text):
        week_monday = None
        current = None
        for raw in slide.splitlines():
            line = BULLET_RE.sub("", raw).strip()
            if not line:
                continue

            date_in_line = parse_date(line, today)
            weekday = parse_weekday(line)
            heading_only = date_in_line and len(DATE_RE.sub("", WEEK_OF_RE.sub("", line)).strip(" ,:-\u2013")) <= 12

            if WEEK_OF_RE.search(line) and date_in_line:
                week_monday = date_in_line - dt.timedelta(days=date_in_line.weekday())
                current = None
                continue
            if weekday is not None and (heading_only or len(line) <= 14):
                if date_in_line:
                    current = date_in_line
                    week_monday = week_monday or current - dt.timedelta(days=current.weekday())
                else:
                    base = week_monday or (today - dt.timedelta(days=today.weekday()))
                    current = base + dt.timedelta(days=weekday)
                continue
            if heading_only:
                current = date_in_line
                continue
            if HEADING_RE.match(line):
                current = None
                continue

            due = current
            dm = DUE_RE.search(line)
            if dm:
                override = parse_date(dm.group("rest"), today)
                wd = parse_weekday(dm.group("rest"))
                if override:
                    due = override
                elif wd is not None:
                    base = week_monday or (today - dt.timedelta(days=today.weekday()))
                    due = base + dt.timedelta(days=wd)
            if due is None:
                continue

            subject = None
            sm = SUBJECT_RE.match(line)
            body = line
            if sm and not parse_weekday(sm.group("subject")):
                subject, body = sm.group("subject").strip(), sm.group("text").strip()
            assignments.append({"due": due.isoformat(), "subject": subject, "text": body})

    lo, hi = today - dt.timedelta(days=PAST_DAYS), today + dt.timedelta(days=FUTURE_DAYS)
    seen, kept = set(), []
    for a in assignments:
        key = (a["due"], a["subject"], a["text"].lower())
        if key in seen or not (lo <= dt.date.fromisoformat(a["due"]) <= hi):
            continue
        seen.add(key)
        kept.append(a)
    kept.sort(key=lambda a: (a["due"], a["subject"] or "", a["text"]))
    return kept


# --------------------------------------------------------- grid parser ---

DAY_WORD_RE = re.compile(r"^(?P<wd>mon|tues|wednes|thurs|fri)day[.,:]?$", re.I)
PLACEHOLDER_RE = re.compile(r"^[/\-_:]+$")
# A second subject label inside one box ("Spelling / 4th: ... / Vocab /
# 5th: ...") starts a new item. Only known subjects count, so a wrapped
# word like "Packet" before "5th:" stays with the line above.
SUBJECTS = {"math", "writing", "vocab", "spelling", "reading", "thematics",
            "science", "social studies", "literature circle"}


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _bbox_pages(xml_text):
    """Yield pages as lists of blocks: (x0, y0, x1, y1, lines), where each
    line is a list of (word, x0, x1) so headers can be located by position."""
    root = ET.fromstring(xml_text)
    for page in root.iter():
        if _local(page.tag) != "page":
            continue
        blocks = []
        for block in page.iter():
            if _local(block.tag) != "block":
                continue
            lines = []
            for line in block.iter():
                if _local(line.tag) != "line":
                    continue
                words = [((w.text or "").strip(), float(w.get("xMin")), float(w.get("xMax")))
                         for w in line.iter() if _local(w.tag) == "word"]
                words = [w for w in words if w[0]]
                if words:
                    lines.append(words)
            if lines:
                blocks.append((float(block.get("xMin")), float(block.get("yMin")),
                               float(block.get("xMax")), float(block.get("yMax")), lines))
        yield blocks


def _line_text(words):
    # NFKC folds PDF ligatures (U+FB01 "ﬁ", U+FB02 "ﬂ") back to plain letters.
    return unicodedata.normalize("NFKC", " ".join(w[0] for w in words))


def _day_headers(words, today):
    """Find MONDAY 9/28 style headers in a line; several may share one line
    when a PDF tool merges the header row. Returns [(x_center, date, weekday)]."""
    found, i = [], 0
    while i < len(words):
        text, x0, x1 = words[i]
        m = DAY_WORD_RE.match(text)
        if not m:
            # Headers start the line and run contiguously. A day word after
            # other text ("5th: Taco Tuesday") is part of an assignment.
            break
        weekday = parse_weekday(text)
        date = None
        if i + 1 < len(words) and not DAY_WORD_RE.match(words[i + 1][0]):
            nxt = words[i + 1]
            date = parse_date(nxt[0], today)
            if date or PLACEHOLDER_RE.match(nxt[0]):
                x1 = nxt[2]
                i += 1
        found.append(((x0 + x1) / 2, date, weekday))
        i += 1
    return found


def _split_block(lines):
    """One text box -> [(subject, text, grade)], splitting at grade labels."""
    subject = None
    # An all-caps first line ("INDIGENOUS / PEOPLE'S DAY") is a banner that
    # wrapped, not a subject label like "Writing".
    if (len(lines) > 1 and len(lines[0].split()) <= 2 and not lines[0].endswith(":")
            and not GRADE_RE.match(lines[0]) and not lines[0].isupper()):
        subject, lines = lines[0].rstrip(":"), lines[1:]
    items = []
    for i, line in enumerate(lines):
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if items and line.rstrip(":").lower() in SUBJECTS and GRADE_RE.match(nxt):
            subject = line.rstrip(":")
            continue
        gm = GRADE_RE.match(line)
        if gm:
            items.append([subject, gm.group("text").strip(), gm.group("grade").lower()])
        elif items:
            items[-1][1] = (items[-1][1] + " " + line).strip()
        else:
            items.append([subject, line, None])
    return [tuple(i) for i in items if i[1]]


def parse_bbox(xml_text, today=None):
    today = today or dt.date.today()
    found = []
    for blocks in _bbox_pages(xml_text):
        week_monday, headers, boxes = None, [], []
        for x0, y0, x1, y1, lines in blocks:
            content = []
            for words in lines:
                text = _line_text(words)
                if WEEK_OF_RE.search(text):
                    d = parse_date(text, today)
                    if d:
                        week_monday = d - dt.timedelta(days=d.weekday())
                    continue
                # A day header inside a box that already has text ("Questions
                # DUE / TUESDAY 11/17") is part of that box, not a column.
                hs = [] if content else _day_headers(words, today)
                if hs:
                    headers.extend((xc, date, wd, y0, y1) for xc, date, wd in hs)
                    continue
                content.append(text)
            if content:
                boxes.append(((x0 + x1) / 2, y0, y1, content))

        columns = []
        for xc, date, wd, hy0, hy1 in headers:
            if week_monday is not None and wd is not None and (
                    date is None or date.weekday() != wd):
                # Fill a blank header, or fix a typo like "THURSDAY 12/2"
                # in the week of 11/30: the weekday and "Week of" agree.
                date = week_monday + dt.timedelta(days=wd)
            if date is not None:
                columns.append((xc, date, hy0))
        if not columns:
            continue   # blank template slide, or a layout we do not understand
        header_top = min(c[2] for c in columns)

        last_subject = {}   # due date -> subject of the latest labelled box above
        for xc, y0, y1, content in sorted(boxes, key=lambda b: b[1]):
            if y1 < header_top:
                continue   # something above the day headers, like a title
            due = min(columns, key=lambda c: abs(c[0] - xc))[1]
            for subject, text, grade in _split_block(content):
                # An unlabelled box under a labelled one in the same column
                # ("The Mural" under "Writing / HHM Appositives") belongs to
                # that subject. All-caps banners like PICTURE DAY stand alone.
                if subject:
                    last_subject[due] = subject
                elif not text.isupper():
                    subject = last_subject.get(due)
                if GRADE and grade and grade != GRADE.lower():
                    continue
                if GRADE:
                    # Drop another grade's inline note from a shared line.
                    text = INLINE_GRADE_RE.sub(
                        lambda m: m.group(0) if m.group("grade").lower() == GRADE.lower() else "",
                        text).strip()
                    if not text:
                        continue
                if not GRADE and grade:
                    text = f"{grade}: {text}"
                item_due = due
                dm = DUE_RE.search(text)
                if dm and parse_date(dm.group("rest"), today):
                    item_due = parse_date(dm.group("rest"), today)
                found.append({"due": item_due.isoformat(), "subject": subject, "text": text})

    lo, hi = today - dt.timedelta(days=PAST_DAYS), today + dt.timedelta(days=FUTURE_DAYS)
    seen, kept = set(), []
    for a in found:
        key = (a["due"], a["subject"], a["text"].lower())
        if key in seen or not (lo <= dt.date.fromisoformat(a["due"]) <= hi):
            continue
        seen.add(key)
        kept.append(a)
    kept.sort(key=lambda a: (a["due"], a["subject"] or "", a["text"]))
    return kept


# ---------------------------------------------------------------- ICS ---

def ics_escape(s):
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def fold(line):
    out, enc = [], line.encode("utf-8")
    while len(enc) > 75:
        cut = 75
        while cut > 0 and (enc[cut] & 0xC0) == 0x80:
            cut -= 1
        out.append(enc[:cut].decode("utf-8"))
        enc = b" " + enc[cut:]
    out.append(enc.decode("utf-8"))
    return "\r\n".join(out)


def to_ics(assignments, now=None):
    # DTSTAMP is required, but a wall-clock value would change the file on
    # every run and make the workflow commit noise. Derive it from the
    # content instead so the file only changes when the homework does.
    del now
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//reading-board//homework//EN",
        "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
        f"X-WR-CALNAME:{CAL_NAME}", f"X-WR-TIMEZONE:{TIMEZONE}",
    ]
    for a in assignments:
        due = dt.date.fromisoformat(a["due"])
        uid = hashlib.sha1(f"{a['due']}|{a['subject']}|{a['text']}".encode()).hexdigest()[:20]
        stamp = f"{due:%Y%m%d}T000000Z"
        summary = f"{SUMMARY_PREFIX}: " + (f"{a['subject']}: " if a["subject"] else "") + a["text"]
        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}@reading-board",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{due:%Y%m%d}",
            f"DTEND;VALUE=DATE:{due + dt.timedelta(days=1):%Y%m%d}",
            f"SUMMARY:{ics_escape(summary)}",
            f"DESCRIPTION:{ics_escape(a['text'] + chr(10) + DECK_URL)}",
            f"URL:{DECK_URL}",
            "CATEGORIES:Homework",
            "TRANSP:TRANSPARENT",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(l) for l in lines) + "\r\n"


def load_json(path, today=None):
    """Validate a hand-made assignment list: [{due, subject?, text}]."""
    today = today or dt.date.today()
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    if isinstance(raw, dict):
        raw = raw.get("assignments")   # a wrapped list is accepted too
    if not isinstance(raw, list):
        raise SystemExit("homework JSON must be a list of {due, subject, text}")
    out = []
    for i, a in enumerate(raw):
        try:
            due = dt.date.fromisoformat(str(a["due"]))
            text = str(a["text"]).strip()
        except (KeyError, TypeError, ValueError) as e:
            raise SystemExit(f"entry {i} is malformed ({e}): {a!r}")
        if not text:
            raise SystemExit(f"entry {i} has empty text: {a!r}")
        subject = (a.get("subject") or None) and str(a["subject"]).strip()
        out.append({"due": due.isoformat(), "subject": subject or None, "text": text})
    lo, hi = today - dt.timedelta(days=PAST_DAYS), today + dt.timedelta(days=FUTURE_DAYS)
    out = [a for a in out if lo <= dt.date.fromisoformat(a["due"]) <= hi]
    out.sort(key=lambda a: (a["due"], a["subject"] or "", a["text"]))
    return out


def main(argv):
    if len(argv) >= 4 and argv[1] == "--from-json":
        assignments = load_json(argv[2])
        argv = [argv[0], argv[2], argv[3]]
    elif len(argv) >= 3:
        with open(argv[1], encoding="utf-8") as f:
            raw = f.read()
        assignments = parse_bbox(raw) if argv[1].endswith((".html", ".xml")) else parse_assignments(raw)
    else:
        raise SystemExit(__doc__)
    if not assignments:
        raise SystemExit("No assignments parsed from the deck; leaving the old calendar in place.")
    with open(argv[2], "w", encoding="utf-8", newline="") as f:
        f.write(to_ics(assignments))
    if len(argv) > 3:
        with open(argv[3], "w", encoding="utf-8") as f:
            json.dump(assignments, f, indent=2)
    print(f"{len(assignments)} assignments, {assignments[0]['due']} .. {assignments[-1]['due']}")
    for a in assignments:
        print(f"  {a['due']}  {(a['subject'] + ': ') if a['subject'] else ''}{a['text']}")


if __name__ == "__main__":
    main(sys.argv)
