"""In-memory logging for SQL statements executed by the ParkWise app."""

from collections import deque
from datetime import datetime
import re
import threading
import time

from flask import has_request_context, request

MAX_LOG_ENTRIES = 500

_lock = threading.RLock()
_logs = deque(maxlen=MAX_LOG_ENTRIES)
_sequence = 0
_stats = {
    "total": 0,
    "select": 0,
    "insert": 0,
    "update": 0,
    "delete": 0,
    "other": 0,
    "success": 0,
    "failed": 0,
}

_LEADING_COMMENT_RE = re.compile(r"^\s*(?:(?:/\*.*?\*/)|(?:--[^\n]*))\s*", re.DOTALL)
_SQL_LITERAL_RE = re.compile(r"'(?:''|\\.|[^'])*'|\"(?:\"\"|\\.|[^\"])*\"")
_SQL_NUMBER_RE = re.compile(r"(?<![\w`])[-+]?\d+(?:\.\d+)?(?![\w])")
_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_LONG_DIGITS_RE = re.compile(r"\b\d{6,}\b")


def detect_query_type(sql):
    """Classify a statement for the monitor's operation counters."""
    statement = str(sql or "")
    while True:
        cleaned = _LEADING_COMMENT_RE.sub("", statement, count=1)
        if cleaned == statement:
            break
        statement = cleaned
    match = re.match(r"\s*([A-Za-z]+)", statement)
    if not match:
        return "OTHER"
    command = match.group(1).upper()
    if command in {"SELECT", "SHOW", "DESCRIBE", "EXPLAIN", "WITH"}:
        return "SELECT"
    if command in {"INSERT", "REPLACE"}:
        return "INSERT"
    if command == "UPDATE":
        return "UPDATE"
    if command == "DELETE":
        return "DELETE"
    return "OTHER"


def _safe_sql(sql):
    """Keep SQL structure while discarding inline values and bound parameters."""
    statement = str(sql or "")
    statement = _SQL_LITERAL_RE.sub("'[REDACTED]'", statement)
    statement = _SQL_NUMBER_RE.sub("?", statement)
    statement = re.sub(r"\s+", " ", statement).strip()
    return statement[:2000]


def _safe_error(error):
    """Return useful error context without retaining duplicate values or credentials."""
    message = str(getattr(error, "msg", "") or "")
    message = _SQL_LITERAL_RE.sub("'[REDACTED]'", message)
    message = _EMAIL_RE.sub("[REDACTED]", message)
    message = _LONG_DIGITS_RE.sub("[REDACTED]", message)
    message = re.sub(r"\s+", " ", message).strip()[:300]

    details = [type(error).__name__]
    errno = getattr(error, "errno", None)
    sqlstate = getattr(error, "sqlstate", None)
    if errno is not None:
        details.append(str(errno))
    if sqlstate:
        details.append(str(sqlstate))
    result = " (".join([details[0], "/".join(details[1:]) + ")"]) if len(details) > 1 else details[0]
    return f"{result}: {message}" if message else result


def _operation_name():
    if has_request_context():
        return f"{request.method} {request.path}"
    return "System / CLI"


def _record(sql, duration_ms, status, error=None, rows_affected=None):
    global _sequence
    query_type = detect_query_type(sql)
    now = datetime.now().astimezone()
    with _lock:
        _sequence += 1
        entry = {
            "id": _sequence,
            "query_type": query_type,
            "sql": _safe_sql(sql),
            "duration_ms": round(float(duration_ms), 2),
            "timestamp": now.isoformat(timespec="milliseconds"),
            "status": status,
            "error": _safe_error(error) if error is not None else None,
            "rows_affected": rows_affected,
            "operation": _operation_name(),
        }
        _logs.appendleft(entry)
        _stats["total"] += 1
        _stats[query_type.lower()] += 1
        _stats["success" if status == "SUCCESS" else "failed"] += 1
        return entry


def get_logs(query_type="all", status="all", search="", limit=150):
    query_type = str(query_type or "all").upper()
    status = str(status or "all").upper()
    search = str(search or "").strip().lower()[:120]
    try:
        limit = max(1, min(int(limit), MAX_LOG_ENTRIES))
    except (TypeError, ValueError):
        limit = 150

    with _lock:
        logs = list(_logs)
        stats = dict(_stats)

    filtered = []
    for entry in logs:
        if query_type != "ALL" and entry["query_type"] != query_type:
            continue
        if status != "ALL" and entry["status"] != status:
            continue
        searchable = f"{entry['sql']} {entry['operation']} {entry['error'] or ''}".lower()
        if search and search not in searchable:
            continue
        filtered.append(dict(entry))
        if len(filtered) >= limit:
            break
    return filtered, stats


def clear_logs():
    global _sequence
    with _lock:
        _logs.clear()
        _sequence = 0
        for key in _stats:
            _stats[key] = 0


class LoggedCursor:
    """Proxy cursor that records each execute call once and then re-raises errors."""

    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, operation, params=None, *args, **kwargs):
        start = time.perf_counter()
        try:
            if params is None and not args and not kwargs:
                result = self._cursor.execute(operation)
            else:
                result = self._cursor.execute(operation, params, *args, **kwargs)
        except Exception as error:
            _record(operation, (time.perf_counter() - start) * 1000, "FAILED", error)
            raise
        rowcount = getattr(self._cursor, "rowcount", None)
        if rowcount is not None and rowcount < 0:
            rowcount = None
        _record(operation, (time.perf_counter() - start) * 1000, "SUCCESS", rows_affected=rowcount)
        return result

    def executemany(self, operation, seq_params):
        start = time.perf_counter()
        try:
            result = self._cursor.executemany(operation, seq_params)
        except Exception as error:
            _record(operation, (time.perf_counter() - start) * 1000, "FAILED", error)
            raise
        rowcount = getattr(self._cursor, "rowcount", None)
        if rowcount is not None and rowcount < 0:
            rowcount = None
        _record(operation, (time.perf_counter() - start) * 1000, "SUCCESS", rows_affected=rowcount)
        return result

    def __getattr__(self, name):
        return getattr(self._cursor, name)


def wrap_cursor(cursor):
    return LoggedCursor(cursor)
