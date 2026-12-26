"""Turn PostgreSQL jsonlog output into a replayable workload.

Required server settings for a capture:
    log_destination = 'jsonlog', logging_collector = on, log_min_duration_statement = 0
"""
import gzip
import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

import pglast
from pglast.parser import ParseError, fingerprint, scan

MESSAGE = re.compile(r"^duration: ([\d.]+) ms  (?:statement|execute [^:]*): (.*)$", re.S)
PARAMETER = re.compile(r"\$(\d+) = (NULL|'(?:[^']|'')*')")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# International form anywhere, or a literal that is exactly ten digits. Looser patterns corrupt timestamps.
PHONE = re.compile(r"\+\d[\d ()-]{8,}\d|(?<=^')\d{10}(?='$)")
SKIP = ("copy ", "listen ", "unlisten ", "notify ", "deallocate ", "discard ", "vacuum", "analyze")
MAX_EVENTS = 200_000


@dataclass
class Workload:
    events: list[dict] = field(default_factory=list)
    fingerprints: list[dict] = field(default_factory=list)
    stats: dict = field(default_factory=dict)

    def packed(self) -> bytes:
        return gzip.compress("\n".join(json.dumps(e) for e in self.events).encode())


def bind(sql: str, detail: str | None) -> str:
    """Replace $n with the logged literal. Uses the scanner so '$1' inside a string is left alone."""
    values = {int(n): v for n, v in PARAMETER.findall(detail or "")}
    if not values:
        return sql
    out, last = [], 0
    for token in scan(sql):
        if token.name == "PARAM":
            number = int(sql[token.start + 1 : token.end + 1])
            if number not in values:
                raise ValueError(f"no value logged for ${number}")
            # The space stops "LIMIT$1" from joining with the literal.
            out += [sql[last : token.start], " ", values[number]]
            last = token.end + 1
    return "".join(out) + sql[last:]


def pseudonymise(sql: str) -> str:
    """Replace emails and phone numbers inside string literals. Equal inputs stay equal."""
    out, last = [], 0
    for token in scan(sql):
        if token.name == "SCONST":
            text = sql[token.start : token.end + 1]
            text = EMAIL.sub(lambda m: f"user{_digest(m[0].lower())}@example.invalid", text)
            text = PHONE.sub(lambda m: str(int(_digest(m[0]), 16)).zfill(10)[:10], text)
            out += [sql[last : token.start], text]
            last = token.end + 1
    return "".join(out) + sql[last:]


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:10]


def parse_jsonlog(lines: Iterable[str], database: str | None = None, redact: bool = True) -> Workload:
    rows, skipped = [], {"unparsed": 0, "unsupported": 0, "other": 0}
    for line in lines:
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
            match = MESSAGE.match(entry.get("message", ""))
            if not match or (database and entry.get("dbname") != database):
                skipped["other"] += 1
                continue
            sql = match[2].strip()
            if sql.lower().startswith(SKIP):
                skipped["unsupported"] += 1
                continue
            sql = bind(sql, entry.get("detail"))
            mark = fingerprint(sql)
            if redact:
                sql = pseudonymise(sql)
            # The log line is written when a statement ends; replay needs when it began.
            stamp = datetime.strptime(entry["timestamp"].rsplit(" ", 1)[0], "%Y-%m-%d %H:%M:%S.%f")
            rows.append((stamp.timestamp() * 1000 - float(match[1]), entry["session_id"], sql, mark,
                         float(match[1])))
        except (ParseError, ValueError, KeyError, AttributeError):
            skipped["unparsed"] += 1
        if len(rows) > MAX_EVENTS:
            raise ValueError(f"workload has more than {MAX_EVENTS} statements; capture a shorter period")
    return build(rows, skipped)


def build(rows: list[tuple], skipped: dict | None = None) -> Workload:
    """rows: (start_ms, session, sql, fingerprint, duration_ms)"""
    if not rows:
        raise ValueError("no replayable statements found in the log")
    rows.sort(key=lambda r: r[0])
    origin, index, out = rows[0][0], {}, Workload()
    for start, session, sql, mark, duration in rows:
        if mark not in index:
            index[mark] = len(index)
            out.fingerprints.append({"id": index[mark], "sql": normalise(sql), "count": 0, "total_ms": 0.0})
        info = out.fingerprints[index[mark]]
        info["count"] += 1
        info["total_ms"] = round(info["total_ms"] + duration, 3)
        out.events.append({"s": str(session), "t": round(start - origin, 3), "q": sql, "f": index[mark]})
    span = max(out.events[-1]["t"] / 1000, 0.001)
    out.stats = {"events": len(rows), "sessions": len({r[1] for r in rows}), "seconds": round(span, 2),
                 "per_second": round(len(rows) / span, 1), "skipped": skipped or {}}
    return out


def normalise(sql: str) -> str:
    """Literal-free text, safe to show and to send to a model."""
    return re.sub(r"\s+", " ", pglast.parser.normalize(sql)).strip()
