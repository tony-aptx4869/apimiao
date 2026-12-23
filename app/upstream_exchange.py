"""完整记录每次源 API 请求与响应。

完整交换写入按 UTC 日期分片的 JSONL 文件，SQLite 只存可查询的元数据与
文件偏移。密钥类 header 与 query 参数值脱敏后落盘，二进制内容用 base64。
"""
import base64
import fcntl
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from config import UPSTREAM_EXCHANGE_DIR

RETENTION_DAYS = 60
SECRET_HEADER = re.compile(r"(authorization|x-api-key|api[-_]?key|token|cookie|secret|password|x-auth)", re.I)
SECRET_QUERY = re.compile(r"(key|token|secret|password|sig|signature|auth)", re.I)
_PRUNED_DAY = ""


def _mask(value):
    text = str(value)
    if len(text) <= 8:
        return "***"
    return text[:4] + "****" + text[-4:]


def redact_headers(headers):
    if not headers:
        return {}
    return {
        str(k): (_mask(v) if SECRET_HEADER.search(str(k)) else str(v))
        for k, v in dict(headers).items()
    }


def redact_url(url):
    parts = urlsplit(str(url or ""))
    if not parts.query:
        return str(url or "")
    query = [
        (k, _mask(v) if SECRET_QUERY.search(k) else v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, safe="*"), parts.fragment))


def _encode_body(body):
    if body is None:
        return "", "text"
    if isinstance(body, bytes):
        try:
            return body.decode("utf-8"), "text"
        except UnicodeDecodeError:
            return base64.b64encode(body).decode("ascii"), "base64"
    return str(body), "text"


def _index(conn, created_at, source, user_id, api_id, origin_id, method, url, status,
           success, duration_ms, error, file_name, file_offset):
    conn.execute(
        "INSERT INTO upstream_exchanges "
        "(id, created_at, source, user_id, api_id, origin_id, method, url, status, success, "
        "duration_ms, error, file_name, file_offset) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (str(uuid.uuid4()), created_at, source, user_id or "", api_id or "", origin_id or "",
         method, url, status, 1 if success else 0, duration_ms, error or "", file_name, file_offset),
    )
    conn.commit()


def _prune(conn, today):
    """删除超过 RETENTION_DAYS 天的分片文件与索引行，每天最多执行一次。"""
    global _PRUNED_DAY
    if _PRUNED_DAY == today:
        return
    _PRUNED_DAY = today
    cutoff = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")
    directory = Path(UPSTREAM_EXCHANGE_DIR)
    if directory.exists():
        for path in directory.glob("*.jsonl"):
            if path.stem < cutoff:
                path.unlink(missing_ok=True)
    conn.execute("DELETE FROM upstream_exchanges WHERE created_at < ?", (cutoff + "T00:00:00Z",))
    conn.commit()


def record_exchange(source, *, user_id="", api_id="", origin_id="", method="", url="",
                    request_headers=None, request_body=None, status=0,
                    response_headers=None, response_body=None, duration_ms=0, error="",
                    attempt=1, conn=None):
    """写一条完整源 API 交换记录。失败仅静默返回，不影响主请求链路。"""
    try:
        now = datetime.now(timezone.utc)
        created_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        file_name = f"{now.strftime('%Y-%m-%d')}.jsonl"
        directory = Path(UPSTREAM_EXCHANGE_DIR)
        directory.mkdir(parents=True, exist_ok=True)
        req_body, req_enc = _encode_body(request_body)
        resp_body, resp_enc = _encode_body(response_body)
        safe_url = redact_url(url)
        record = {
            "created_at": created_at,
            "source": source,
            "user_id": user_id or "",
            "api_id": api_id or "",
            "origin_id": origin_id or "",
            "attempt": attempt,
            "method": method,
            "url": safe_url,
            "request_headers": redact_headers(request_headers),
            "request_body": req_body,
            "request_body_encoding": req_enc,
            "response_status": status,
            "response_headers": redact_headers(response_headers),
            "response_body": resp_body,
            "response_body_encoding": resp_enc,
            "duration_ms": duration_ms,
            "error": error or "",
        }
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        path = directory / file_name
        with path.open("a", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                offset = handle.tell()
                handle.write(line)
                handle.flush()
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        if conn is None:
            from .db import get_db
            conn = get_db()
        _prune(conn, now.strftime("%Y-%m-%d"))
        success = 200 <= status < 400
        _index(conn, created_at, source, user_id, api_id, origin_id, method, safe_url,
               status, success, duration_ms, error, file_name, offset)
    except Exception:
        pass
