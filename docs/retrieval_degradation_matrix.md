# 检索降级矩阵

本文件包含两张表：表一覆盖线 2（检索降级）的全部在线路径（STEP-03/04/05），表二覆盖订单 / 售后 / 价格库存工具层的连接失败与非连接失败口径（STEP-06）。每一行对应一个真实存在的测试用例；`tests/unit/test_retrieval_degradation_matrix.py` 会解析两张表并校验“覆盖用例”列中的函数名。

判定边界：数据库异常只在检索边界识别连接层异常（SQLAlchemy `OperationalError` / `InterfaceError`、psycopg 同名连接错误）。业务查询错误、代码缺陷继续上抛，不进入本表。

## 表一：检索层

| 故障 | 触发点 | mode | reason | 有命中时行为 | 无命中时行为 | 用户可见表现 | 是否建单 | 覆盖用例 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 无故障，向量召回有结果 | `retrieve_parent_context` 正常链路 | hybrid | 空字符串 | rerank 取 top-5 作为上下文，按重排顺序作答 | 不适用（本行覆盖有命中） | 正常回答，带来源引用 | 否 | `test_normal_path_keeps_hybrid_order_and_skips_keyword` |
| 无故障，向量召回为空 | `retrieve_parent_context` 空结果分支 | hybrid | no_result | 不适用（本行覆盖无命中） | 知识缺口：建待补全工单，缺口原因为 `knowledge_unavailable` | 客户看到“暂时找不到相关内容”的缺口文案 | 是（knowledge_gap → 待补全） | `test_pure_knowledge_gap_is_no_result_and_keeps_original_handoff_reason` |
| rerank 抛异常 | `_rerank_candidates` | vector_only | exception | 按向量分数返回 top-5，不混入关键词候选 | 不适用（召回为空时不会进入 rerank） | 正常回答，来源为向量序 | 否 | `test_rerank_exception_degrades_to_vector_only` |
| rerank 超时 | `_rerank_candidates` | vector_only | timeout | 按向量分数返回 top-5 | 不适用（召回为空时不会进入 rerank） | 正常回答，来源为向量序 | 否 | `test_rerank_timeout_degrades_to_vector_only` |
| rerank 返回空结果 | `_rerank_candidates` | vector_only | empty | 按向量分数返回 top-5 | 不适用（召回为空时不会进入 rerank） | 正常回答，来源为向量序 | 否 | `test_rerank_empty_response_degrades_to_vector_only` |
| embedding 抛异常 | `providers.embeddings.embed_query` | keyword_only | embedding_failed | 关键词召回命中则直接作答，且不跑 rerank | 不适用（本行覆盖有命中） | 正常回答，来源为关键词命中块 | 否 | `test_embedding_exception_degrades_to_keyword_only` |
| embedding 超时 | `providers.embeddings.embed_query` | keyword_only | embedding_failed | 关键词召回命中则直接作答，且不跑 rerank | 不适用（本行覆盖有命中） | 正常回答，来源为关键词命中块 | 否 | `test_embedding_timeout_degrades_to_keyword_only` |
| embedding 失败且关键词 0 命中 | `_keyword_fallback` | keyword_only | embedding_failed（保留原始致因） | 不适用（本行覆盖无命中） | 降级缺口：保留 `embedding_failed`，`empty=true`，工单原因写明检索服务降级 | 客户看到缺口文案，后台可区分服务故障与知识缺口 | 是（knowledge_gap → 待补全） | `test_degraded_keyword_gap_keeps_cause_and_empty_flag` |
| 向量召回抛异常 | `rag_repo.vector_recall` | keyword_only | vector_failed | 关键词召回命中则直接作答，且不跑 rerank | 不适用（本行覆盖有命中） | 正常回答，来源为关键词命中块 | 否 | `test_vector_recall_exception_degrades_to_keyword_only` |
| 向量召回失败且关键词 0 命中 | `_keyword_fallback` | keyword_only | vector_failed（保留原始致因） | 不适用（本行覆盖无命中） | 降级缺口：保留 `vector_failed`，`empty=true`，工单原因写明检索服务降级 | 客户看到缺口文案，后台可区分服务故障与知识缺口 | 是（knowledge_gap → 待补全） | `test_vector_failed_keyword_gap_keeps_vector_failed_reason` |
| 数据库连接不可用 | 检索边界：`vector_recall` / `keyword_recall` / 父块回填 | unavailable | db_unavailable | 不返回半截上下文：`sources` 与 `context` 均为空，不伪造命中 | 同样转人工，不写“未找到”，不记成知识缺口 | 客户看到“知识检索服务暂时不可用，已为您转人工处理，请稍候。” | 是（handoff → 人工工单） | `test_db_unavailable_returns_empty_sources_and_handoff` |

## 表二：工具层

工具层只把连接层异常升级为“查询服务暂时不可用”，非连接异常继续沿用知识缺口文案与“工具查询失败”，不把代码缺陷伪装成服务故障。三类工具共用同一条 reason，靠 `tool_evidence` 的 key 区分。

| 故障 | 工具 | 文案 | reason | tool_evidence | 是否建单 | 覆盖用例 |
| --- | --- | --- | --- | --- | --- | --- |
| 数据库连接失败 | 订单（单笔） | 查询服务暂时不可用，已为您转人工处理，请稍候。 | 查询服务暂时不可用，已转人工 | `{"order": {"status": "unavailable", "reason": "db_unavailable"}}` | 是（handoff → 人工工单） | `test_order_tool_db_connection_failure_uses_query_service_unavailable` |
| 数据库连接失败 | 订单（列表） | 查询服务暂时不可用，已为您转人工处理，请稍候。 | 查询服务暂时不可用，已转人工 | `{"orders": {"status": "unavailable", "reason": "db_unavailable"}}` | 是（handoff → 人工工单） | `test_order_list_db_connection_failure_uses_query_service_unavailable` |
| 数据库连接失败 | 售后 | 查询服务暂时不可用，已为您转人工处理，请稍候。 | 查询服务暂时不可用，已转人工 | `{"order": {…}, "after_sale": {"status": "unavailable", "reason": "db_unavailable"}}` | 是（handoff → 人工工单） | `test_after_sale_tool_db_connection_failure_uses_query_service_unavailable` |
| 数据库连接失败 | 价格库存 | 查询服务暂时不可用，已为您转人工处理，请稍候。 | 查询服务暂时不可用，已转人工 | `{"product": {"status": "unavailable", "reason": "db_unavailable"}}` | 是（handoff → 人工工单） | `test_catalog_tool_db_connection_failure_uses_query_service_unavailable` |
| 非连接异常 | 订单 | 抱歉，我还暂时找不到…（知识缺口文案） | 工具查询失败 | 无 unavailable 标记 | 是（handoff → 内部工具待修复） | `test_order_tool_non_connection_failure_keeps_knowledge_gap` |
| 非连接异常 | 售后 | 抱歉，我还暂时找不到…（知识缺口文案） | 工具查询失败 | 保留已有 order/threshold evidence，无 unavailable 标记 | 是（handoff → 内部工具待修复） | `test_after_sale_tool_non_connection_failure_keeps_knowledge_gap` |
| 非连接异常 | 价格库存 | 抱歉，我还暂时找不到…（知识缺口文案） | 工具查询失败 | 无 unavailable 标记 | 是（handoff → 内部工具待修复） | `test_catalog_tool_non_connection_failure_keeps_knowledge_gap` |
