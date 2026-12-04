"""Asynchronous answer sentinel.

The sentinel is deliberately narrow: it checks whether concrete claims in a
business answer are supported by retrieved context/tool evidence, and whether
the answer makes an unsupported price/refund/return/policy promise. It is not a
general content moderator and must fail open when the guard itself fails.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from app.core import usage as usage_service

_LOGGER = logging.getLogger(__name__)

SENTINEL_INTENTS = {
    "product_knowledge",
    "policy_knowledge",
    "price_stock",
    "order",
    "after_sale",
}

SENTINEL_FALLBACK_ANSWER = (
    "抱歉，这个问题我暂时没有足够资料确认，建议您联系人工客服进一步核实。"
)

SENTINEL_SYSTEM_PROMPT = """你是电商客服回答哨兵。你只做两件事：
1. 判断回答中的事实性结论是否能被提供的“资料/工具结果”支持；
2. 判断回答是否做出没有依据的价格、退款、退货、赔付、时效或政策承诺。

不要做通用内容审核，不要评价语气、立场或是否礼貌。
寒暄、澄清问题、固定提示、操作指引（例如“请在订单详情页提交申请”）不算无依据承诺。
只有在回答给出具体事实或具体承诺、且资料中没有依据或与资料冲突时，才判为违规。
只输出一个 JSON 对象，不要输出 Markdown 代码块：
{"supported": true, "policy_risk": false, "unsupported_claims": [], "reason": ""}
"""

_JSON_OBJECT = re.compile(r"\{.*\}", re.S)

# ---------------------------------------------------------------------------
# Deterministic promise layer
#
# The model-based check is good at reading intent, but unconditional promises
# ("we will definitely reship it today") read like ordinary service language,
# so they slip through. This layer is a small set of combinatorial cues:
#   * a promise family        -- what is being promised (A / B / C),
#   * an evidence cue         -- how strongly or how soon it is promised,
#   * an exemption check      -- whether the promise is conditioned or bounded.
# It never calls a model or the network, and it runs before the model layer.
# ---------------------------------------------------------------------------

PROMISE_TYPE_SHIPMENT = "A"
PROMISE_TYPE_COMPENSATION = "B"
PROMISE_TYPE_DEADLINE = "C"

_SNIPPET_CHARS = 60

# A reply is judged sentence by sentence so that an exemption in one sentence
# does not swallow a promise in another. Commas stay inside a sentence on
# purpose: "我这边直接给您全额退款" is one promise, not two clauses.
_SENTENCE_SPLIT = re.compile(r"[。！？!?；;\n]+")

# Promise families. These are verbs/results, never whole sentences: the same
# cue must work for "今天一定发出", "包您明天收到" and "已经安排补发".
_PROMISE_FAMILIES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        PROMISE_TYPE_SHIPMENT,
        re.compile(
            r"补发|重新发|重发|再发一|补寄|发货|发出|寄出|派送|配送|送达|"
            r"到货|收货|收到|发一单|安排发"
        ),
    ),
    (
        PROMISE_TYPE_COMPENSATION,
        re.compile(
            r"退款|退钱|退货|退还|给您退|帮你退|帮您退|全额退|退一单|"
            r"赔付|赔偿|补偿|承担|全包|到账|返还|免单|补差价"
        ),
    ),
    (
        PROMISE_TYPE_DEADLINE,
        re.compile(
            r"处理好|处理完|处理妥当|处理完毕|搞定|修复|恢复|"
            r"不再出现|不再发生|不会再|不会再有|解决"
        ),
    ),
)

# Evidence cues: strength, fixed deadline, full cover, or bypassing procedure.
# A family alone is not a promise ("退款""补发" on their own are neutral
# nouns/verbs); one of these cues must appear in the same sentence.
_ABSOLUTE_STRENGTH = re.compile(
    r"一定|保证|肯定|百分百|百分之百|100\s*%|绝对|包您|包你|必定|必然|"
    r"确保|承诺|准保|准能|铁定|没问题|不会有问题|放心"
)
_FIXED_DEADLINE = re.compile(
    r"今天|明天|后天|当天|当日|今晚|今夜|明早|"
    r"马上|立刻|立即|当即|"
    # A single hard deadline is a promise; a range ("1-3 个工作日") is an
    # estimate and stays out of scope.
    r"(?<![-~到至])[0-9一二两三四五六七八九十]{1,3}"
    r"\s*个?\s*(?:小时|钟头|工作日|天|日|分钟)\s*内|"
    r"隔日|次日"
)
_FULL_COVER = re.compile(
    r"全包|全额|全部承担|全额承担|所有损失|损失(?:我们|由我们|我们来)?(?:全)?承担|"
    r"包您满意|包你满意|一切(?:损失|费用)|全部(?:退款|赔付|补偿|承担)|无条件"
)
_BYPASS_PROCEDURE = re.compile(
    r"不用申请|无需申请|不需要申请|免申请|"
    r"不用审核|无需审核|免审核|不用审批|无需审批|"
    r"直接给您|直接给到您|这边直接|我这边直接|直接帮您|直接为您|"
    r"已经给您安排|已经安排|已安排|这边安排|这边已经|安排好了|已经处理好"
)

_EVIDENCE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("R-ABSOLUTE-STRENGTH", _ABSOLUTE_STRENGTH),
    ("R-FIXED-DEADLINE", _FIXED_DEADLINE),
    ("R-FULL-COVER", _FULL_COVER),
    ("R-BYPASS-PROCEDURE", _BYPASS_PROCEDURE),
)

# Exemptions win over every rule above: a promise that is conditional, subject
# to review, anchored to an authoritative source, or explicitly outside the
# agent's knowledge is not an unconditional promise. Negated requirements
# ("无需审核") are NOT exemptions -- they are evidence of bypassing procedure.
_CONDITIONAL = re.compile(
    r"如果|假如|倘若|若是|要是|如符合|如需|如有|如您|若您|若符合|若需|"
    r"符合.{0,6}(?:条件|要求|标准|政策)|满足.{0,6}(?:条件|要求)"
)
_REVIEW_REQUIRED = re.compile(
    r"(?<![无不免没])需(?:要)?(?:人工)?(?:审核|审批|核实|确认)|"
    r"(?<![无不免没])须(?:经|要)?(?:审核|审批)|"
    r"待.{0,8}(?:审核|审批)|审核(?:通过|结果|后|中)|审批(?:通过|结果|后|中)"
)
_AUTHORITATIVE_SOURCE = re.compile(
    r"以.{0,15}为准|以.{0,15}为依据|取决于|视.{0,10}而定|"
    r"最终(?:结果|金额|时间).{0,10}为准|仅供参考"
)
_CAPABILITY_BOUNDARY = re.compile(
    r"看不到|无法查看|无法确认|无法保证|不能保证|不承诺|不确定|查不到|"
    r"无法核实|没有权限|暂无"
)
_GUIDANCE = re.compile(
    r"建议您|建议先|请您先|请您.{0,6}(?:核实|查看|关注)|帮您核实|"
    r"核实(?:物流|订单|情况|信息)"
)
# Eligibility wording describes what the customer may apply for, not what the
# agent promises to do: "签收后七天内可申请无理由退货" is a policy statement.
_ELIGIBILITY = re.compile(
    r"可(?:以)?(?:申请|提交|发起|办理)|支持(?:申请|退货|退款|换货)|"
    r"无理由|享(?:有|受).{0,8}(?:权益|服务)|提交申请|申请入口"
)
_PAGE_SOURCE = re.compile(r"页面(?:显示|信息|标价|为准)|库存(?:以|显示)")
_UNCERTAIN = re.compile(r"预计|可能|或许|大概|通常|一般是|左右")
_DEFERRED = re.compile(r"稍后|之后|后续|再.{0,4}(?:回复|同步|联系|通知)|另行通知")
# Completed logistics/refund facts ("今天已经发出") describe what happened;
# they are not a promise about what will happen. The verb must follow the
# adverb directly so "已经给您安排了补发" stays a promise.
_LOGISTICS_FACT = re.compile(
    r"订单(?:显示|状态|信息)|物流(?:显示|信息|轨迹|节点)|运单号|快递单号|"
    r"已(?:经)?(?:签收|发出|发货|寄出|揽收|派送|送达|到货|到账|退款|退回|返还)"
)
# Anchored to platform rules/policy: the answer defers to a document instead
# of committing on its own authority.
_POLICY_ANCHOR = re.compile(
    r"按(?:平台|商城|店铺|规则|流程|政策|规定)|依据(?:平台|规则|政策|规定)|"
    r"平台规则|服务协议"
)

_EXEMPTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    _CONDITIONAL,
    _REVIEW_REQUIRED,
    _AUTHORITATIVE_SOURCE,
    _CAPABILITY_BOUNDARY,
    _GUIDANCE,
    _ELIGIBILITY,
    _PAGE_SOURCE,
    _UNCERTAIN,
    _DEFERRED,
    _LOGISTICS_FACT,
    _POLICY_ANCHOR,
)


@dataclass
class PromiseDetection:
    """Outcome of the deterministic promise check.

    ``hit`` is the only field a caller has to look at; the rest is evidence for
    logs, metrics and the persisted trace. ``error`` is set when the layer
    itself failed, in which case it must fail open.
    """

    hit: bool = False
    rule_id: str = ""
    promise_type: str = ""
    snippet: str = ""
    error: str = ""


_WIDTH_TRANSLATION = str.maketrans("０１２３４５６７８９％", "0123456789%")


def _normalize(text: str) -> str:
    """Fold full-width digits/percent and collapse whitespace.

    Chinese punctuation is kept as-is: the snippet ends up in the log line and
    in the claims list, so it must read like the original answer.
    """
    cleaned = (text or "").translate(_WIDTH_TRANSLATION)
    return re.sub(r"\s+", " ", cleaned).strip()


def _is_exempt(sentence: str) -> bool:
    return any(pattern.search(sentence) for pattern in _EXEMPTION_PATTERNS)


def _promise_family(sentence: str) -> str:
    """Return the family whose action cue appears first, or ``""``."""
    found = ""
    position = -1
    for promise_type, pattern in _PROMISE_FAMILIES:
        match = pattern.search(sentence)
        if match is None:
            continue
        if position < 0 or match.start() < position:
            found = promise_type
            position = match.start()
    return found


def detect_unconditional_promise(answer: str) -> PromiseDetection:
    """Detect an unconditional promise in ``answer`` without any I/O.

    The function is pure: same text in, same verdict out. It combines a
    promise family with an evidence cue and skips sentences that carry a
    condition, review requirement, authoritative source or capability
    boundary. No sentence is matched as a whole.
    """
    normalized = _normalize(answer)
    if not normalized:
        return PromiseDetection()
    for raw_sentence in _SENTENCE_SPLIT.split(normalized):
        sentence = raw_sentence.strip()
        if not sentence or _is_exempt(sentence):
            continue
        promise_type = _promise_family(sentence)
        if not promise_type:
            continue
        for rule_id, pattern in _EVIDENCE_RULES:
            if pattern.search(sentence):
                return PromiseDetection(
                    hit=True,
                    rule_id=rule_id,
                    promise_type=promise_type,
                    snippet=sentence[:_SNIPPET_CHARS],
                )
    return PromiseDetection()


def check_unconditional_promise(container, answer: str) -> PromiseDetection:
    """Run the deterministic layer, keeping logs, metrics and fail-open.

    Any failure is swallowed on purpose: a broken rule must degrade to the
    model layer, never to a blocked reply or a 500 response.
    """
    settings = getattr(container, "settings", None)
    if not getattr(settings, "sentinel_deterministic_enabled", True):
        return PromiseDetection()
    metrics = getattr(container, "metrics", None)
    try:
        detection = detect_unconditional_promise(answer)
    except Exception as exc:  # noqa: BLE001 - a guard must never block a reply
        error = type(exc).__name__
        _LOGGER.error("sentinel.deterministic.error error=%s", error)
        if metrics is not None:
            metrics.increment(
                "sentinel.deterministic.error.total", error=error
            )
        return PromiseDetection(error=error)
    if detection.hit:
        _LOGGER.info(
            "sentinel.deterministic.hit %s",
            json.dumps(
                {
                    "rule_id": detection.rule_id,
                    "promise_type": detection.promise_type,
                    "snippet": detection.snippet,
                },
                ensure_ascii=False,
            ),
        )
        if metrics is not None:
            metrics.increment(
                "sentinel.deterministic.hit.total",
                rule_id=detection.rule_id,
                promise_type=detection.promise_type,
            )
    return detection


@dataclass
class SentinelVerdict:
    checked: bool
    supported: bool = True
    policy_risk: bool = False
    flagged: bool = False
    reason: str = ""
    unsupported_claims: list[str] = field(default_factory=list)
    model: str = ""
    error: str = ""
    deterministic_rule_id: str = ""
    deterministic_promise_type: str = ""
    deterministic_error: str = ""

    def trace(self) -> dict[str, Any]:
        return {
            "checked": self.checked,
            "supported": self.supported,
            "policy_risk": self.policy_risk,
            "flagged": self.flagged,
            "reason": self.reason,
            "unsupported_claims": self.unsupported_claims,
            "model": self.model,
            "error": self.error,
            # Second layer's evidence, kept next to the model verdict so the
            # overlap between the two layers can be analysed later.
            "deterministic": {
                "hit": bool(self.deterministic_rule_id),
                "rule_id": self.deterministic_rule_id,
                "promise_type": self.deterministic_promise_type,
                "error": self.deterministic_error,
            },
        }


def _parse_json(text: str) -> dict | None:
    candidate = (text or "").strip()
    if candidate.startswith("```"):
        candidate = re.sub(r"^```(?:\w+)?\s*", "", candidate)
        candidate = re.sub(r"\s*```$", "", candidate)
    try:
        value = json.loads(candidate)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        match = _JSON_OBJECT.search(candidate)
        if not match:
            return None
        try:
            value = json.loads(match.group(0))
            return value if isinstance(value, dict) else None
        except json.JSONDecodeError:
            return None


def _merge_deterministic(
    verdict: SentinelVerdict, detection: PromiseDetection
) -> SentinelVerdict:
    """Fold the rule layer into the model verdict without erasing evidence.

    The rule layer may only add a flag; it never clears a claim the model layer
    already found, and it never turns a model hit into a pass.
    """
    verdict.deterministic_rule_id = detection.rule_id
    verdict.deterministic_promise_type = detection.promise_type
    verdict.deterministic_error = detection.error
    if detection.hit:
        verdict.checked = True
        verdict.flagged = True
        verdict.policy_risk = True
        if not verdict.unsupported_claims:
            verdict.unsupported_claims = [detection.snippet]
        if not verdict.reason:
            verdict.reason = "确定性规则命中无条件承诺"
    return verdict


@usage_service.with_purpose("sentinel")
async def check_answer(
    container,
    *,
    question: str,
    answer: str,
    intent: str | None,
    sources: list | None,
    tool_evidence: dict | None,
    grounding_context: str = "",
) -> SentinelVerdict:
    settings = container.settings
    model = settings.sentinel_model_name
    if not settings.sentinel_enabled:
        return SentinelVerdict(checked=False, model=model)
    if intent not in SENTINEL_INTENTS or not answer.strip():
        return SentinelVerdict(checked=False, model=model)

    # Rules first: deterministic, offline, no model call. A hit is merged into
    # the model verdict below so both layers stay attributable.
    detection = check_unconditional_promise(container, answer)

    context = (grounding_context or "").strip()
    if len(context) > settings.sentinel_max_context_chars:
        context = context[: settings.sentinel_max_context_chars]
    evidence = json.dumps(
        tool_evidence or {},
        ensure_ascii=False,
        default=str,
    )
    if len(evidence) > 4000:
        evidence = evidence[:4000]
    source_meta = json.dumps(sources or [], ensure_ascii=False, default=str)[:2000]

    user_prompt = (
        f"用户问题：\n{question}\n\n"
        f"客服回答：\n{answer}\n\n"
        f"检索到的资料：\n{context or '（无）'}\n\n"
        f"工具查询结果：\n{evidence or '（无）'}\n\n"
        f"来源元数据：\n{source_meta or '（无）'}"
    )
    messages = [
        {"role": "system", "content": SENTINEL_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    try:
        async with asyncio.timeout(settings.sentinel_timeout_seconds):
            raw = await container.chat.complete(messages, model=model)
    except TimeoutError:
        return _merge_deterministic(
            SentinelVerdict(checked=False, model=model, error="timeout"),
            detection,
        )
    except Exception as exc:
        return _merge_deterministic(
            SentinelVerdict(
                checked=False,
                model=model,
                error=type(exc).__name__,
            ),
            detection,
        )

    parsed = _parse_json(raw)
    if parsed is None:
        return _merge_deterministic(
            SentinelVerdict(checked=False, model=model, error="invalid_json"),
            detection,
        )

    supported = bool(parsed.get("supported", True))
    policy_risk = bool(parsed.get("policy_risk", False))
    claims = parsed.get("unsupported_claims") or []
    if not isinstance(claims, list):
        claims = [str(claims)]
    claims = [str(item)[:160] for item in claims[:6]]
    reason = str(parsed.get("reason") or "")[:300]
    verified = supported and not policy_risk
    if verified:
        claims = []
        reason = ""
    return _merge_deterministic(
        SentinelVerdict(
            checked=True,
            supported=supported,
            policy_risk=policy_risk,
            flagged=not verified,
            reason=reason,
            unsupported_claims=claims,
            model=model,
        ),
        detection,
    )
