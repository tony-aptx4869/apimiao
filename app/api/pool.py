"""随机内容池的纯逻辑：判重 hash 与固定槽位。

不依赖 Flask，也不读数据库。所有输入在调用方完成解析与校验。
"""
import hashlib
import json
from datetime import date as _date

POOL_SLOT_CAPACITY = 10000


def content_hash(payload, fields):
    """按指定字段计算规范化 SHA-256。fields 为空时用全部字段。

    payload 是 dict；fields 是字段名列表。缺失字段按空字符串处理，
    这样同一条内容无论上游多返回还是少返回无关字段，hash 都稳定。
    """
    if not isinstance(payload, dict):
        return ""
    keys = list(fields) if fields else sorted(payload.keys())
    normalized = {str(k): payload.get(k, "") for k in keys}
    raw = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def slot_for_date(date_text, capacity=POOL_SLOT_CAPACITY):
    """把 YYYY-MM-DD 映射到固定槽位号（1..capacity）。

    与池内条目数无关。增删条目不改变其他日期的映射。
    """
    parsed = _date.fromisoformat(date_text)
    base = _date(2026, 12, 1)
    return (parsed.toordinal() - base.toordinal()) % capacity + 1
