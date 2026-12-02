# POOL 模式支持上游数组展开 — 研究方案

## 问题

当前 `extract_payload`（`app/api/trans_origin.py:277`）把字段配置解析成标量值，一次请求产出**一个** `payload` dict，`commit_batch` 把它存成**一行** `data_rows`。

用户样例中 `result.list` 含 10 个诗词对象。无论把它配置成一个 `array` 字段，还是用字段发现拍平成终端路径，结果都是 10 条内容挤在一行。POOL 的判重、槽位、按日期取一条全部按「一行 = 一条内容」设计，因此必须先把数组展开成多行。

## 目标

- 一次上游响应中的数组，展开成 N 个独立 payload，各存一行。
- 适配不同上游结构：`result.list`、`data`、`$`（顶层数组）、任意嵌套路径。
- 不改变现有 SNAPSHOT 行为。
- 不破坏已经上线的 POOL 判重与槽位逻辑。

## 现状事实

| 事实 | 位置 |
| --- | --- |
| `extract_payload` 对每个配置字段调用 `resolve_root(data, path)`，产出单个值 | `app/api/trans_origin.py:277-308` |
| `resolve_root` 支持点路径、引号键、数字索引，不支持通配符 `*` | `app/json_path.py:path_tokens` |
| 无字段配置时 `iter_terminal_paths` 拍平全部终端值，数组元素变成 `result.list[0].content` 这样的键 | `app/json_path.py:iter_terminal_paths` |
| `collect_batch` 每次成功请求只 append 一个 `{"combo", "data"}` | `app/api/trans_origin.py:365-372` |
| `commit_batch` 对每个 payload 算一次 `content_hash`、分配一个 slot、插一行 | `app/api/trans_origin.py:451-475` |
| Data Sheet 字段表存 `key / json_type / enabled / ordinal`，`key` 是路径字符串 | `app/db.py` sheet_fields |

## 方案比较（已原型验证）

| 方案 | 做法 | 实测结果 | 判断 |
| --- | --- | --- | --- |
| A 用户指定列表路径 | 表单填 `result.list`，对该数组每个元素按字段提取 | 5 种结构全部精确命中，路径写错即报错 | **采用** |
| B 自动探测第一个对象数组 | 递归找含 dict 的数组 | 用户样例与 5 种变体全命中；但响应含 `logs` 等无关数组且排在前面时会选错，混合类型数组会漏 | 仅作兜底，且多候选时报错 |
| C 通配符字段路径 `result.list[*].content` | 扩展 `resolve_root` 支持 `*` | 现有解析器不支持，实现成本最高，字段配置会变得冗长 | 放弃 |

多候选实测：

```
用户样例     -> {'$.result.list': 1}
含 logs     -> {'$.logs': 1, '$.result.list': 1}   # 必须要求显式指定
嵌套双数组   -> {'$.result.list': 1, '$.result.meta': 1}
```

## 数据形态

在 `data_sheets` 上加一列：

```
data_sheets.list_path TEXT NOT NULL DEFAULT ''
```

- 空字符串：不展开，保持现有行为。
- POOL 模式且填了路径：每次响应先解析出数组，再逐元素提取字段。
- SNAPSHOT 模式暂不启用展开，避免影响现有油价等快照逻辑。

字段配置语义保持不变，但**路径相对于数组元素**。用户样例配置：

```
list_path = result.list
字段 = content (string), source (string), author (string)
判重字段 = content
```

产出 10 个 payload：

```
{"content":"一朝春去红颜老...","source":"葬花吟","author":"曹雪芹"}
{"content":"九州生气恃风雷...","source":"己亥杂诗·其二百二十","author":"龚自珍"}
...
```

每个 payload 独立算 hash、独立分配 slot、独立插一行。判重字段 `content` 只比较诗句本身。

## 处理流程

```
collect_batch 每次成功响应
  → extract_records(body, list_path, fields_cfg)
      → list_path 为空: 返回 [单个 payload]（现有行为）
      → list_path 非空: resolve_root(data, list_path) 取数组
          → 非数组或空数组: 返回 []，记 warning
          → 每个元素按 fields_cfg 提取字段，产出 N 个 payload
  → payloads.extend(N 个记录)
commit_batch 逐行判重入库（逻辑不变）
```

`extract_records` 是新的纯函数，放在 `app/api/pool.py`，与 `content_hash`、`slot_for_date` 同层。它只接收已解析的 dict 和字段配置，不碰 Flask、不碰 DB。

### 自动探测兜底

`list_path` 留空且 POOL 模式时，不自动展开。原因：自动探测在多数组响应里有歧义，静默选错比要求填路径更糟。

提供一个独立的「探测」按钮（复用 `discover-fields` 或新增接口），返回候选路径列表：

```
{"ok":true,"candidates":[{"path":"result.list","count":10,"preview":"..."}]}
```

用户从候选里选一个填入 `list_path`。候选数为 1 时可自动填充，多于 1 时让用户选。这样零歧义，且仍然零手写路径。

## 边界情况

| 情况 | 处理 |
| --- | --- |
| `list_path` 解析失败 | 该次请求记 warning，不产出行，不判为失败 |
| 解析结果不是数组 | 同上 |
| 数组为空 | 不产出行，正常返回 |
| 数组元素不是 dict | 跳过该元素，记 warning |
| 某字段在元素中缺失 | 按现有 `extract_payload` 行为记 drift，该字段不进 payload |
| 元素字段类型与配置不符 | 同上 |
| 一次响应展开 10 条，判重后 3 条新增 | `inserted=3 duplicates=7`，slot 连续分配 |
| 展开后超过 `POOL_SLOT_CAPACITY` | 后续条目跳过，计入 duplicates |

## 前端改动

`data_sheets_form.html`：

- POOL 模式下显示「列表路径」输入框 `#listPath`，提示「如 `result.list`，留空表示不展开；可用字段发现探测」。
- 字段发现按钮在 POOL 模式下返回候选路径列表，供选择。

`static/js/data_sheets_form.js`：

- payload 增加 `list_path`。
- 候选路径选择后填入 `#listPath`。

## 回归

新增 `scripts/check_pool_list.py`，覆盖：

1. 用户样例 10 条 → 10 行、10 个不同 slot。
2. 重复采集同一批 → `inserted=0 duplicates=10`。
3. `data` 顶层数组、`$` 根数组、深层嵌套三种结构。
4. 多数组响应 + 显式路径 → 只展开指定路径。
5. `list_path` 错误 → warning 且无数据行。
6. 数组元素缺字段 → 该字段不进 payload，其余字段正常。
7. SNAPSHOT 模式设置 `list_path` 也不展开。

现有 9 套回归必须全绿，尤其 `check_precheck_flow` 与 `check_pool`。

## 实施顺序

1. Schema：`data_sheets.list_path` 列 + 幂等迁移。验证旧库升级。
2. 纯函数：`extract_records` + `find_list_candidates`，放 `app/api/pool.py`。用用户样例与 5 种变体做单测。
3. 采集链路：`collect_batch` 改用 `extract_records`，`commit_batch` 不变。验证 10 条展开与判重。
4. 字段发现接口返回候选路径。
5. 前端表单。
6. 回归脚本与 9 套全绿。

## 实现状态

已实现。改动：

- `app/db.py`：`data_sheets.list_path` 列 + 幂等迁移。
- `app/api/pool.py`：`extract_records`、`find_list_candidates` 纯函数。
- `app/api/trans_origin.py`：`collect_batch` 在 POOL + `list_path` 非空时展开数组。
- `app/data_sheets/service.py`、`routes.py`：list_path 读写与候选探测接口。
- `templates/data_sheets_form.html`、`static/js/data_sheets_form.js`：路径输入与候选选择。
- `scripts/check_pool_list.py`：14 个用例。

验证：10 套回归全绿；用户样例 3 条展开成 3 行、3 个连续 slot、字段正确；旧库升级补列成功；表单三个新元素渲染正常。

## 原则选择说明

Model the Domain 让 `list_path` 成为 sheet 上的显式字段，一次响应产出多条 payload 是数据形态变化，不是采集逻辑里加分支。Boundary Discipline 把数组展开和候选探测做成纯函数，HTTP 与 DB 都不进入这一层。Make Operations Idempotent 让展开后的每条 payload 仍走原来的 hash 判重，重复采集收敛到同一批行。Experience First 让我否决纯自动探测：静默选错数组比多让用户点一次更糟。
