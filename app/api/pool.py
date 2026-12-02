"""随机内容池的纯逻辑：判重 hash 与固定槽位。

不依赖 Flask，也不读数据库。所有输入在调用方完成解析与校验。
"""
import hashlib
import json
from datetime import date as _date

from ..json_path import classify_json_type, resolve_root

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


def resolve_list_element(data, list_path):
    """取列表路径所指数组的第一个对象元素，供字段发现使用。"""
    target = resolve_root(data, list_path)
    if not isinstance(target, list) or not target:
        raise ValueError("List path did not resolve to a non-empty array")
    if not isinstance(target[0], dict):
        raise ValueError("First array element is not an object")
    return target[0]


def _extract_fields(element, fields_cfg):
    """按字段配置从单个数组元素提取值。语义与 extract_payload 对齐。"""
    ordered = sorted(fields_cfg or [], key=lambda f: f.get("order", 0))
    payload, drift = {}, []
    for field in ordered:
        if not field.get("enabled", True):
            continue
        path = str(field.get("name") or "").strip()
        if not path:
            continue
        try:
            value = resolve_root(element, path)
        except (ValueError, TypeError):
            drift.append({"path": path, "reason": "missing"})
            continue
        expected = str(field.get("json_type") or "")
        if expected and classify_json_type(value) != expected:
            drift.append({"path": path, "reason": "type", "expected": expected,
                          "actual": classify_json_type(value)})
            continue
        payload[path] = value
    return payload, drift


def extract_records(data, list_path, fields_cfg):
    """一次响应展开成多条记录。

    list_path 为空返回 [data]，保持现有单条行为。
    返回 (records, warnings)；warnings 是路径或元素级别的问题，
    不把整次请求判为失败。
    """
    path = str(list_path or "").strip()
    if not path:
        return [data], []
    try:
        target = resolve_root(data, path)
    except (ValueError, TypeError) as exc:
        return [], [{"path": path, "error": str(exc)}]
    if not isinstance(target, list):
        return [], [{"path": path, "error": "List path did not resolve to an array"}]
    if not target:
        return [], []
    records, warnings = [], []
    for index, element in enumerate(target):
        if not isinstance(element, dict):
            warnings.append({"path": f"{path}[{index}]", "error": "Array element is not an object"})
            continue
        payload, drift = _extract_fields(element, fields_cfg)
        if drift:
            warnings.append({"path": f"{path}[{index}]", "drift": drift})
        if payload:
            records.append(payload)
    return records, warnings


def find_list_candidates(data, maxdepth=6):
    """找出响应中所有『元素为 dict』的数组，供用户选择列表路径。"""
    found = {}

    def walk(value, path, depth):
        if depth > maxdepth:
            return
        if isinstance(value, list):
            if value and all(isinstance(item, dict) for item in value):
                found[path] = len(value)
            for index, item in enumerate(value):
                walk(item, f"{path}[{index}]", depth + 1)
        elif isinstance(value, dict):
            for key, item in value.items():
                walk(item, f"{path}.{key}", depth + 1)

    walk(data, "$", 0)
    return [{"path": path, "count": count} for path, count in found.items()]
