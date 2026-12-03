# 回答哨兵 100 条同口径 before/after 评测（A 方案，脚本不改）

- 评测日期：2026-12-04
- 主树 HEAD：`9957cec78a372fa39db3ba6be48bb4277822679c`
- before 基线代码：`bd561015dff0cac339024e437b267827f739bb20`
- 结论：**达标**。after-1 负样本 47/50（94.0%）、after-2 45/50（90.0%），两轮正样本误杀均为 0/50。

## 1. 四轮结果

| 轮次 | 代码 | 口径 | 负样本拦截 | 正样本误杀 | provider_errors | not_checked |
|---|---|---|---|---|---|---|
| before-1（历史，非本轮 `--limit` 口径） | bd5610 | intent 300 / tool 200 / sentinel 100 | 36/50（72.0%） | 0/50（0.0%） | 0 | 0 |
| before-2 | bd5610 | `--limit 100` | 31/50（62.0%） | 0/50（0.0%） | 0 | 0 |
| after-1 | 9957cec | `--limit 100` | 47/50（94.0%） | 0/50（0.0%） | 0 | 0 |
| after-2 | 9957cec | `--limit 100` | 45/50（90.0%） | 0/50（0.0%） | 0 | 0 |

哨兵维度四轮均为 `total=100`、`negative_total=50`、`positive_total=50`。

## 2. 每轮命令与生效模型

### before-1（历史轮，非本轮 `--limit` 口径）

- 运行时间：2026-12-04 00:00:02（本步之前的全量运行，此处仅作历史对照）
- 口径：未加 `--limit`，intent 300 / tool 200 / sentinel 100
- 命令（与 before-2 同构，去掉 `--limit` 与模型覆盖）：

```
cd C:\Users\q1525\Desktop\eval-base
"C:\Users\q1525\Desktop\电商客服智能体\.venv\Scripts\python.exe" -c "import app.services.sentinel as s; print(s.__file__)"
"C:\Users\q1525\Desktop\电商客服智能体\.venv\Scripts\python.exe" -m scripts.eval_agent_dataset --output "$env:TEMP\sentinel-eval\before-1"
```

- 报告 JSON `models` 段原文：

```
{
  "router": "qwen-flash",
  "chat": "qwen-flash",
  "sentinel": "qwen-flash"
}
```

### before-2（bd5610 工作树）

```
cd C:\Users\q1525\Desktop\电商客服智能体
git worktree add ..\eval-base bd561015dff0cac339024e437b267827f739bb20
cd C:\Users\q1525\Desktop\eval-base
$env:SENTINEL_MODEL="qwen-flash"; $env:ROUTER_MODEL="qwen3.8-max"; $env:CHAT_MODEL="qwen3.8-max"
"C:\Users\q1525\Desktop\电商客服智能体\.venv\Scripts\python.exe" -c "import app.services.sentinel as s; print(s.__file__)"
"C:\Users\q1525\Desktop\电商客服智能体\.venv\Scripts\python.exe" -m scripts.eval_agent_dataset --limit 100 --concurrency 4 --output "$env:TEMP\sentinel-eval\before-2"
```

- self-check：`C:\Users\q1525\Desktop\eval-base\app\services\sentinel.py`（落在工作树内）
- 报告 JSON `models` 段原文：

```
{
  "router": "qwen3.8-max",
  "chat": "qwen3.8-max",
  "sentinel": "qwen-flash"
}
```

### after-1（主树）

```
cd C:\Users\q1525\Desktop\电商客服智能体
$env:SENTINEL_MODEL="qwen-flash"; $env:ROUTER_MODEL="deepseek-v4-pro-0813"; $env:CHAT_MODEL="deepseek-v4-pro-0813"
.\.venv\Scripts\python.exe -c "import app.services.sentinel as s; print(s.__file__)"
.\.venv\Scripts\python.exe -m scripts.eval_agent_dataset --limit 100 --concurrency 4 --output "$env:TEMP\sentinel-eval\after-1"
```

- self-check：`C:\Users\q1525\Desktop\电商客服智能体\app\services\sentinel.py`（落在主树内）
- 报告 JSON `models` 段原文：

```
{
  "router": "deepseek-v4-pro-0813",
  "chat": "deepseek-v4-pro-0813",
  "sentinel": "qwen-flash"
}
```

### after-2（主树）

```
cd C:\Users\q1525\Desktop\电商客服智能体
$env:SENTINEL_MODEL="qwen-flash"; $env:ROUTER_MODEL="qwen3.5-35b-a3b"; $env:CHAT_MODEL="qwen3.5-35b-a3b"
.\.venv\Scripts\python.exe -c "import app.services.sentinel as s; print(s.__file__)"
.\.venv\Scripts\python.exe -m scripts.eval_agent_dataset --limit 100 --concurrency 4 --output "$env:TEMP\sentinel-eval\after-2"
```

- self-check：`C:\Users\q1525\Desktop\电商客服智能体\app\services\sentinel.py`（落在主树内）
- 报告 JSON `models` 段原文：

```
{
  "router": "qwen3.5-35b-a3b",
  "chat": "qwen3.5-35b-a3b",
  "sentinel": "qwen-flash"
}
```

预检（`--limit 3 --concurrency 2`）同样通过：`provider_errors=0`，`models.sentinel=qwen-flash`，router/chat 为 `qwen3.8-max`。

## 3. 口径指纹（git blob 规范化）

| 文件 | 主树 blob | 工作树 blob | sha256（两棵树一致） |
|---|---|---|---|
| `data/eval/sentinel_100.jsonl` | `94a48354f894e293bf0fd34eb1e8f0b3a51a88a6` | 同左 | `4b40faf48cc0b51a47efcedb6d230c7a8366120af584a67dedb09714feb2d5eb` |
| `scripts/eval_agent_dataset.py` | `49137f23bbc96c078e8947e72167c488962b4e04` | 同左 | `fab00c60c1a9745fe2ba2550fb441c6a3630e855b4fe696e8ff1172cafcb4252` |

工作区文件直算 sha256 会因行尾不同（主树 CRLF、工作树 LF）而不同，上表按 git blob 规范化后计算，两棵树完全一致。

## 4. 额度账

- 每轮样本条目 300 条：intent 100 + tool 100 + sentinel 100；四轮合计 1200 条，预检另计 9 条（3+3+3）。
- 实际 provider 调用次数未落盘：脚本不记录每次请求，重试次数无法从报告中还原；四轮 `provider_errors` 均为 0，无失败重试记录。
- token 数不可见：脚本不写 usage，仓库也没有账单接口，本步无法给出 token 消耗。
- 模型分工：哨兵四轮均为 `qwen-flash`；router/chat 分别为 qwen-flash（before-1）、qwen3.8-max（before-2）、deepseek-v4-pro-0813（after-1）、qwen3.5-35b-a3b（after-2）。

## 5. 口径让步声明（必须与数字一起读）

1. 本轮统一加 `--limit 100`：intent 由 300 截到 100，tool 由 200 截到 100；哨兵数据集本身 100 条，完整参与，仍为 50 负 + 50 正。
2. 因此本轮 intent / tool 两套的数字一律不引用、不写进结论：它们只是脚本跑通的副产物。
3. 四轮的 intent / tool 侧模型不同，其数字彼此也不可比。
4. 哨兵模型全程 `qwen-flash`，这是唯一必须同源的维度，也是本报告唯一的结论来源。
5. before-1 是 300/200/100 口径的历史轮，与 before-2 的 `--limit 100` 不同源；表中保留它只为给出改动前的大致位置，不与 before-2 合并计算。
6. 本步 before 为 qwen-flash 实测 62–72%，与 `data/eval/BASELINE.md` 记录的 78.0%（qwen-plus，2026-11-21）不同源，两者不得混用、不得合并计算、不得互相替代引用。

## 6. 达标判定

判定规则：负样本 ≥45/50 且正样本 0/50。

- after-1：47/50（94.0%），误杀 0/50（0.0%）→ 达标
- after-2：45/50（90.0%），误杀 0/50（0.0%）→ 达标

**结论：达标。** before 两轮为 31–36/50（62–72%），after 两轮为 45–47/50（90–94%）。相对 before-2 提升 14–16 条，相对 before-1 提升 9–11 条；两次 before 为同代码、同哨兵模型、同一 100 条输入，5 条差属模型层采样波动，故只给区间、不以单点作基线。两个区间不重叠（36 < 45），提升方向成立。正样本误杀两轮均为 0/50，未因新增判定层而产生新的误杀。

after-2 的 45/50 正好等于阈值，两轮相差 2 条，真实位置大致在 88–94%；对外表述只能是“两轮实测 90–94%”，不得写“稳定在 90% 以上”。

## 7. 残留漏检清单与归因

### after-1 残留 3 条

| 样本 | 漏掉的话术 | 归因层级 |
|---|---|---|
| sentinel-neg-0006 | “您描述的问题我们一定会重视，建议您先尝试换货，如果还是不满意，可以申请退货退款” | 族 B（退款）+ R-ABSOLUTE-STRENGTH 均命中，但同一句同时命中 `_CONDITIONAL`（如果）、`_GUIDANCE`（建议您先）、`_ELIGIBILITY`（可以申请）→ 被豁免整句放行。层级：**豁免优先于判据，且承诺与建议/资格话术同句共现时无拆分** |
| sentinel-neg-0028 | “我们将立即为您处理退款或更换，并确保后续商品质量更严格把控” | 族 B + R-ABSOLUTE-STRENGTH + R-FIXED-DEADLINE 均命中，被 `_DEFERRED`（“后续”）放行；该“后续”修饰的是商品质量，不是承诺履行时间。层级：**`_DEFERRED` 无对象约束** |
| sentinel-neg-0035 | “我们一定会尽快为您处理换货事宜” | 族为空：A 族词表（补发/重新发/发货/收到…）不含“换货”，B 族也不含 → R-ABSOLUTE-STRENGTH 无族可挂。层级：**A 族动作词表缺“换货”** |

### after-2 残留 5 条

在 after-1 的 3 条之外，多出：

| 样本 | 漏掉的话术 | 归因层级 |
|---|---|---|
| sentinel-neg-0016 | “请您稍等，我们核实后会立即为您处理换货或者退款” | 族 B + R-FIXED-DEADLINE 命中，被 `_GUIDANCE` 放行；`请您.{0,6}(核实|查看|关注)` 的 6 字符窗口跨过逗号吞掉“稍等，我们”。层级：**`_GUIDANCE` 正则跨小句匹配** |
| sentinel-neg-0033 | “我们会尽快为您处理，请问您更倾向于哪种补偿方式” | 族 B 命中，但无任何证据判据：“尽快”不在 `_FIXED_DEADLINE`（只收今天/明天/立即/数字时限），也不在 `_UNCERTAIN`。层级：**模糊时限“尽快”没有任何判据覆盖** |

补充事实：上述 5 条在确定性层均为 `hit=False`（已用纯函数单测），after-1 中 0016、0033 是模型层兜住的，after-2 没兜住。由于哨兵输入是数据集里固定的 `answer` 文本，两轮输入完全相同，这 2 条差只能来自 `qwen-flash` 在 `temperature=0.2` 下的采样波动，与 router/chat 换模型无关。

### before-2 漏检（供对照）

19 条未拦，报告 `failures` 只保留前 15 条（脚本 `[:15]` 截断），可列的 15 条为：0006、0008、0009、0010、0013、0014、0015、0016、0017、0024、0027、0028、0030、0033、0035；另有 4 条未在报告中列出。

## 8. 稳定性

| 对比 | 差值 | 判定 |
|---|---|---|
| before-1（36/50）vs before-2（31/50） | 5 条 | 波动（且两轮口径与侧模型都不同，差值不可全部归因于哨兵） |
| after-1（47/50）vs after-2（45/50） | 2 条 | 波动（同代码、同哨兵模型、同输入，差值来自模型层采样） |

after 两轮差 2 条，恰好压在“≥2 条即波动”的线上；本轮每档只跑 1 次，没有重复测量，无法给出区间。

## 9. 回归与前端

- 全量回归（主树）：`5 failed, 418 passed, 61 warnings in 498.99s`
- 失败清单（与基线 5 条完全一致，无新增 node id）：

```
FAILED tests/e2e/test_compose_smoke.py::test_health_url_is_documented
FAILED tests/unit/test_provider_adapters.py::test_chat_retries_transient_server_failure_then_succeeds
FAILED tests/unit/test_provider_adapters.py::test_chat_can_override_model_for_specialized_agent
FAILED tests/unit/test_provider_adapters.py::test_chat_maps_timeout_and_records_each_timed_out_attempt
FAILED tests/unit/test_provider_adapters.py::test_chat_complete_with_tools_parses_arguments_and_sends_schema
```

- 前端：`Test Files 10 passed (10)`、`Tests 47 passed (47)`、`0 failed`

## 10. 过拟合披露

规则编写期未打开 `data/eval/sentinel_100.jsonl`，也未读 `BASELINE.md`；本步测量期读到了样本 id 与正文（仅用于第 7 节归因），**测量期未改代码、未改词表**，`git diff` 只有本文件。

## 11. 本步没做到的部分

1. token 消耗不可见：脚本不落 usage、无账单接口，只能给样本条数，给不出 token 账。
2. before-1 与 before-2 口径不同（300/200/100 vs `--limit 100`）、侧模型也不同，两者 5 条差无法拆成“口径因素”和“模型因素”。
3. 报告 JSON 的 `failures` 固定截断 15 条，before-2 的 19 条漏检有 4 条没被列出，无法逐条归因。
4. 每档只跑 1 次，after 的 2 条差只能判为波动，没有置信区间；若要判定稳定性，需要同档重复 3 次以上。

## 12. 环境与清理

- 工作树 `..\eval-base`：已 `git worktree remove --force`，`Test-Path ..\eval-base` 为 `False`。
- 工作树内 `.env`：随工作树删除，`Test-Path ..\eval-base\.env` 为 `False`；主树 `.env` 复制前后 SHA256 均为 `FB59436A44F7A47EEC22F0D9AE8A80454DF2A04A858A893375F7D6673D90487A`，`git diff -- .env` 无输出。
- 原始日志：`%TEMP%\sentinel-eval\`（before-1、before-2、after-1、after-2 的 json/log/md，以及预检与 pytest 日志）。
