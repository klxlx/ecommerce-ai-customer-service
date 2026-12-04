# 一次真实计费会话的用量与成本核对

2026-12-04 在本机开发库（`cs_db`）跑了一轮真实对话，模型全部是真实调用，用来验证「采集 → 落表 → 聚合」整条链路，而不是只看测试断言。

## 口径

- 模型：router / answer / sentinel 均为 `qwen-flash`；embedding 为 `text-embedding-v4`；rerank 为 `gte-rerank-v2`。
- 单价：`USAGE_MODEL_PRICES={"qwen-flash":[150,1500]}`，即输入 0.15 元/百万 token、输出 1.5 元/百万 token（阿里云百炼公开价，抓取日期 2026-12-04），`USAGE_PRICE_VERSION=2026-12`。
- 只给 qwen-flash 配了价，embedding 与 rerank 没有单价，按设计计入 `unpriced_calls`、成本留空，不按 0 补齐。

## 原始输出

```text
prices = {'qwen-flash': (150, 1500)} version = 2026-12
chat_model = qwen-flash router = qwen-flash sentinel = qwen-flash
conversation_id = 100
answer = 亲，您好～大部分商品支持7天无理由退货，具体以商品详情页展示的“7天无理由退货”标签为准。…
trace_records = 6
trace_totals = {'input': 11356, 'output': 233, 'calls': 6}
persisted_rows = 6
row: embedding_query text-embedding-v4 in= 10 out= 0 missing= False unit= None None cost_micros= None version= 2026-12
row: router qwen-flash in= 1115 out= 25 missing= False unit= 150 1500 cost_micros= 205 version= 2026-12
row: embedding_query text-embedding-v4 in= 10 out= 0 missing= False unit= None None cost_micros= None version= 2026-12
row: rerank gte-rerank-v2 in= 3340 out= 0 missing= False unit= None None cost_micros= None version= 2026-12
row: answer qwen-flash in= 3417 out= 69 missing= False unit= 150 1500 cost_micros= 617 version= 2026-12
row: sentinel qwen-flash in= 3464 out= 139 missing= False unit= 150 1500 cost_micros= 729 version= 2026-12
total_cost_micros = 1551
```

聚合接口 / 仓储层返回：

```json
[
  {
    "conversation_id": 100,
    "calls": 6,
    "input_tokens": 11356,
    "output_tokens": 233,
    "cost_micros": 1551,
    "missing_calls": 0,
    "unpriced_calls": 3
  }
]
```

```json
[
  {
    "date": "2026-12-04",
    "calls": 6,
    "input_tokens": 11356,
    "output_tokens": 233,
    "cost_micros": 1551,
    "missing_calls": 0,
    "unpriced_calls": 3
  }
]
```

## 怎么读

- 6 次模型调用、11356 输入 / 233 输出，落表 6 行，与 trace 一一对应；合计 **1551 微元（0.001551 元）**。
- 1551 只覆盖已定价的 3 次 qwen-flash 调用（router 205 + answer 617 + sentinel 729）；embedding 两次与 rerank 一次没有单价，因此 `unpriced_calls=3`，成本被显式标成不完整，而不是悄悄算成 0。
- 要统计全量成本，还需要补 `text-embedding-v4` 与 `gte-rerank-v2` 的单价；这两类走的是另一套计费表，不能直接沿用 token 单价。
- 该会话保留在开发库，可用 `GET /api/admin/usage/conversations?conversation_id=100` 复核。

## 一次对话多少钱

以 2026-12-04 这次真实计费会话为例：**6 次模型调用、11356 输入 token、233 输出 token、1551 微元，约 0.0016 元**。

这 1551 微元只覆盖已定价的 router、answer、sentinel 三次 `qwen-flash` 调用；两次 embedding 与一次 rerank 未定价，因此 `unpriced_calls=3`。**embedding 与 rerank 未定价，这是已定价部分的成本，不是全量。**

## 复现

用 `app.bootstrap.build_container(get_settings())` 构建真实 provider，再对一条新建会话调用 `app.services.chat.run_chat(...)`，然后查 `model_usage_records` 或聚合接口即可。脚本是一次性核对用的，没有入库；测试里对应的断言在 `tests/integration/test_model_usage.py`，但那组用 Fake provider，不产生真实花费。
