"""Understand cinema questions before dispatching a fixed, read-only business tool."""

import asyncio
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, ConfigDict, Field

from app.glm_router import classify, eligible
from app.intent_routing import preliminary_route, slot_summary
from app.query_semantics import movie_fields, policy_kind, query_domains
from app.ticket_price import PRICE_FIELDS, price_followup, ticket_budget
from app.time_normalization import (
    EXPRESSION,
    TIME_FILTERS,
    TemporalContext,
    apply_time_filters,
    is_query_refinement,
    is_time_followup,
    references_recommendations,
    resolve_query_times,
    temporal_clarification,
    temporal_summary,
    time_target_choice,
)
from app.versions import load_prompt

Intent = Literal["chat", "movies", "screenings", "seats", "order", "refund", "policy", "recommend", "unsupported"]
ORDER_PATTERN = re.compile(r"(?<![A-Za-z0-9])[Oo][A-Za-z0-9]{5,63}(?![A-Za-z0-9])")
SCREENING_PATTERN = re.compile(
    r"(?:场次\s*(?:编号|ID|id|号)?\s*[:：#]?\s*"
    r"|(?<![0-9共前有])(?=[1-9][0-9]{0,18}\s*(?:这(?:一)?场|号场|场次)))"
    r"([1-9][0-9]{0,18})(?![0-9])(?:\s*(?:这(?:一)?场|号场|场次))?"
)
logger = logging.getLogger("uvicorn.error")
BEIJING_TIME = timezone(timedelta(hours=8))
GREETINGS = {"你好", "您好", "你好呀", "你好啊", "嗨", "hello", "hi", "在吗", "你是谁", "你能做什么", "能干什么"}
SYNONYMS = {
    "退钱": "退票",
    "退订": "退票",
    "退款": "退票",
    "排片": "排期",
    "放映时间": "场次时间",
    "开映": "开场",
    "影票": "电影票",
    "票价": "场次价格",
    "动画": "动漫",
    "搞笑": "喜剧",
    "吓人": "恐怖",
}


class QuestionPlan(BaseModel):
    """Validated model extraction, containing no identity or SQL fields."""

    model_config = ConfigDict(extra="forbid")
    intent: Intent
    normalized_question: str = Field(min_length=1, max_length=1000)
    confidence: float = Field(ge=0, le=1)
    movie_query: str = Field(default="", max_length=120)
    cinema_query: str = Field(default="", max_length=120)
    screening_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    release_date_from: str | None = None
    release_date_to: str | None = None
    screening_date_from: str | None = None
    screening_date_to: str | None = None
    screening_hour_from: int | None = None
    screening_hour_to: int | None = None
    release_date_preferred: bool = False
    temporal: TemporalContext = Field(default_factory=TemporalContext)
    screening_id: int | None = Field(default=None, gt=0)
    order_no: str = Field(default="", max_length=64)
    order_nos: list[str] = Field(default_factory=list, max_length=20)
    preference: str = Field(default="", max_length=120)
    movie_scope: Literal["catalog", "showing", "scheduled"] = "catalog"
    screening_scope: Literal["scheduled", "bookable"] = "bookable"
    showing_only: bool = False
    page: int = Field(default=1, ge=1, le=10000)
    requested_intents: list[Literal["movies", "screenings", "seats", "order", "refund", "policy", "recommend"]] = Field(
        default_factory=list, max_length=8
    )
    policy_kind: Literal["none", "ticket_policy", "general_policy", "mixed"] = "none"
    candidate_titles: list[str] = Field(default_factory=list, max_length=5)
    max_ticket_price: str | None = Field(default=None, pattern=r"^\d+\.\d{2}$")
    price_upper_inclusive: bool = True


def beijing_today() -> date:
    """Resolve one business date independently of the operating system timezone."""
    return datetime.now(BEIJING_TIME).date()


def explicit_date(question: str, today: date) -> str | None:
    """Keep explicit dates even when invalid, so validation asks instead of broadening a query."""
    text = re.sub(r"《[^》]+》", "", question)
    match = re.search(r"(?<!\d)(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)", text)
    if match:
        return f"{int(match[1]):04d}-{int(match[2]):02d}-{int(match[3]):02d}"
    match = re.search(r"(\d{1,2})月(\d{1,2})(?:日|号)?", text)
    if match:
        return f"{today.year:04d}-{int(match[1]):02d}-{int(match[2]):02d}"
    for word, offset in (("后天", 2), ("明天", 1), ("今天", 0), ("今日", 0)):
        if word in text:
            return (today + timedelta(days=offset)).isoformat()
    match = re.search(r"(下周|本周|这周|周|下星期|本星期|星期)([一二三四五六日天])", text)
    if match:
        weekday = "一二三四五六日".index(match[2].replace("天", "日"))
        offset = weekday - today.weekday()
        if match[1].startswith("下"):
            offset += 7
        elif not match[1].startswith(("本", "这")):
            offset %= 7
        return (today + timedelta(days=offset)).isoformat()
    return None


def listing_kind(question: str) -> tuple[str, str, str, bool]:
    """Distinguish film state, actual scheduled films, and bookable screening details."""
    text = re.sub(r"《[^》]+》", "", question)
    scheduled = any(word in text for word in ("排期", "排片", "排上了", "排啥场", "排了啥场", "排场", "放啥片", "放映的电影", "放映哪些电影", "放映安排"))
    showing = any(word in text for word in ("上映", "热映", "还在放", "正在放"))
    detail = any(word in text for word in ("场次", "几点", "开场", "放映时间", "场次时间", "票价", "多少钱", "什么时候放"))
    detail = detail or bool(re.search(r"排(?:了)?[啥哪]场|排场|几号场|安排.*影院|电影院.*放[啥哪].*片", text))
    if movie_fields(question) and not re.search(r"场次|排期|排场|票价|安排.*影院", text):
        detail = False
    booking = any(word in text for word in ("有票", "买票", "购票", "订票", "订购"))
    if booking:
        return "screenings", "catalog", "bookable", showing
    if scheduled and not detail:
        return "movies", "scheduled", "scheduled", showing
    if detail and not any(word in text for word in ("上映时间", "上映日期", "什么时候上映")):
        return "screenings", "catalog", "scheduled", showing
    if showing and not any(
        word in text for word in ("上映时间", "上映日期", "什么时候上映", "导演", "主演", "简介", "片长")
    ):
        return "movies", "showing", "bookable", False
    return "movies", "catalog", "bookable", False


def general_listing(question: str) -> bool:
    """Recognize unfiltered lists that need no model extraction or invented search keywords."""
    text = question
    if "《" in text:
        return False
    text = EXPRESSION.sub("", text)
    text = re.sub(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}月\d{1,2}(?:日|号)?|第\d+页", "", text)
    text = re.sub(r"(?:下周|本周|这周|周|下星期|本星期|星期)[一二三四五六日天]", "", text)
    words = (
        "今天",
        "今日",
        "明天",
        "后天",
        "电影",
        "影片",
        "场次",
        "正在",
        "目前",
        "当前",
        "上映",
        "热映",
        "排期",
        "排片",
        "放映",
        "安排",
        "有哪些",
        "有什么",
        "哪些",
        "多少",
        "清单",
        "列表",
        "可以",
        "可订购",
        "订购",
        "可购票",
        "购票",
        "买票",
        "还有票",
        "有票",
        "现在",
        "查询",
        "查看",
        "帮我",
        "请",
        "在",
        "中",
        "的",
        "且",
        "有",
        "呢",
    )
    for word in sorted(words, key=len, reverse=True):
        text = text.replace(word, "")
    return not text.strip(" ?？!！。,:：、，")


def normalize_question(question: str) -> str:
    """Normalize whitespace and common domain synonyms without altering identifiers."""
    text = re.sub(r"\s+", " ", question).strip()
    parts = re.split(r"(《[^》]+》)", text)
    for index in range(0, len(parts), 2):
        for original, canonical in SYNONYMS.items():
            parts[index] = parts[index].replace(original, canonical)
    return "".join(parts)[:1000]


def rule_plan(question: str, history: list[dict[str, str]], today: date | None = None) -> QuestionPlan:
    """Provide a conservative fallback if structured model extraction is unavailable."""
    normalized = normalize_question(question)
    today = today or beijing_today()
    intent, movie_scope, screening_scope, showing_only = listing_kind(question)
    greeting = question.strip().lower().rstrip("！!。.?？~～ ")
    if greeting in GREETINGS:
        return QuestionPlan(intent="chat", normalized_question=normalized, confidence=1)
    request_text = re.sub(r"《[^》]+》", "", normalized)
    order_match = ORDER_PATTERN.search(request_text)
    if order_match or any(word in request_text for word in ("订单", "出票", "支付状态", "我的票", "购票记录")):
        intent = "refund" if any(word in request_text for word in ("退票", "能退", "可退", "退不", "还给退", "退回来")) else "order"
    elif any(word in request_text for word in ("退票", "退改", "退不", "还给退", "退回来")):
        intent = (
            "policy" if any(word in request_text for word in ("规则", "多久", "提前", "须知", "条件")) else "refund"
        )
    elif any(word in request_text for word in ("座位", "选座", "座位图", "空座", "空位", "还有座")) or re.search(r"(?:还剩|还空|空着|剩下).{0,5}(?:座|位)", request_text):
        intent = "seats"
    elif any(word in request_text for word in ("规则", "须知", "优惠", "会员")):
        intent = "policy"
    elif any(word in request_text for word in ("推荐", "喜欢", "适合")) and not re.search(r"推荐.{0,4}座位|座位.{0,4}推荐", request_text):
        intent = "recommend"
        movie_scope = "catalog"
    elif intent == "screenings" or movie_scope != "catalog":
        pass
    elif any(word in request_text for word in ("电影", "影片", "导演", "主演", "片长", "上映")) or "《" in question:
        intent = "movies"
    else:
        intent = "unsupported"
    title = re.search(r"《([^》]+)》", question)
    screening_match = SCREENING_PATTERN.search(question)
    plan = QuestionPlan(
        intent=intent,
        normalized_question=normalized,
        confidence=0.8 if intent != "unsupported" else 0.4,
        order_no=order_match.group() if order_match else "",
        order_nos=list(dict.fromkeys(match.group() for match in ORDER_PATTERN.finditer(request_text))),
        movie_query=title.group(1) if title else "",
        screening_date=explicit_date(question, today),
        screening_id=int(screening_match.group(1)) if screening_match else None,
        preference=next((genre for genre in ("悬疑", "犯罪", "惊悚", "动作", "剧情", "动漫", "喜剧", "恐怖", "科幻", "爱情") if genre in normalized), ""),
        movie_scope=movie_scope,
        screening_scope=screening_scope,
        showing_only=showing_only,
        page=min(10000, max(1, int(match[1]))) if (match := re.search(r"第\s*(\d+)\s*页", question)) else 1,
    )
    if (
        plan.intent in ("movies", "screenings")
        and plan.preference
        and not plan.movie_query
        and not movie_fields(question)
        and not query_domains(question)
        and re.search(r"有哪部|有哪些|有什么|哪部|找.*片", request_text)
    ):
        plan.intent, plan.movie_scope = "recommend", "catalog"
    prior = None
    target_choice = time_target_choice(question, history)
    temporal_reply = is_time_followup(question)
    refinement = is_query_refinement(question) or price_followup(question)
    screening_reply = SCREENING_PATTERN.fullmatch(question.strip())
    page_reply = bool(re.fullmatch(r"第\s*\d+\s*页[？?]?", question.strip()))
    order_slot_reply = bool(
        plan.order_no
        and history
        and history[-1].get("role") == "assistant"
        and re.search(r"(?:提供|补充|给我).{0,30}(?:订单号|单号)", history[-1].get("content", ""))
        and not re.search(r"状态|金额|多少钱|支付|场次|座位|导演|片长|规则|优惠|会员|另外|重新", prose_without_orders := ORDER_PATTERN.sub("", question))
        and len(query_domains(prose_without_orders)) <= 1
    )
    if (
        history
        and (not general_listing(question) or page_reply or refinement or target_choice)
        and (
            any(word in question for word in ("那", "呢", "这部", "刚才", "这个订单"))
            or ORDER_PATTERN.fullmatch(question.strip())
            or screening_reply
            or temporal_reply
            or refinement
            or target_choice
            or order_slot_reply
            or "下一页" in question
            or re.fullmatch(r"第\s*\d+\s*页[？?]?", question.strip())
        )
    ):
        previous_index = next(
            (index for index in range(len(history) - 1, -1, -1) if history[index].get("role") == "user"), -1
        )
        previous = history[previous_index]["content"] if previous_index >= 0 else ""
        if previous:
            prior = rule_plan(previous, history[:previous_index], today)
            if plan.intent == "unsupported" or ORDER_PATTERN.fullmatch(question.strip()) or order_slot_reply or target_choice:
                plan.intent = prior.intent if prior.intent != "unsupported" else plan.intent
                plan.movie_scope = prior.movie_scope
                plan.screening_scope = prior.screening_scope
                plan.showing_only = prior.showing_only
                plan.screening_date = plan.screening_date or prior.screening_date
            if screening_reply and prior.intent == "seats":
                plan.intent = "seats"
            plan.movie_query = plan.movie_query or prior.movie_query
            plan.cinema_query = plan.cinema_query or prior.cinema_query
            plan.order_no = plan.order_no or prior.order_no
            plan.order_nos = plan.order_nos or prior.order_nos
            plan.preference = plan.preference or prior.preference
            plan.screening_id = plan.screening_id or prior.screening_id
            if "下一页" in question:
                plan.page = min(10000, prior.page + 1)
            plan.confidence = 0.75 if plan.intent != "unsupported" else 0.4
            plan.normalized_question = f"{normalized}（承接问题：{prior.normalized_question[:400]}）"[:1000]
    pending = history[-1].get("content", "") if history and history[-1].get("role") == "assistant" else ""
    maximum, inclusive, price_changed = ticket_budget(question)
    if not price_changed and prior is not None:
        maximum, inclusive = prior.max_ticket_price, prior.price_upper_inclusive
    plan.max_ticket_price, plan.price_upper_inclusive = maximum, inclusive
    if maximum is not None or (price_changed and prior is not None and prior.intent == "recommend"):
        if plan.intent not in ("order", "refund", "policy", "seats"):
            plan.intent, plan.movie_scope, plan.screening_scope = "recommend", "catalog", "bookable"
            plan.confidence = max(plan.confidence, 0.95)
        if prior is not None and not plan.preference:
            plan.preference = prior.preference
    temporal = resolve_query_times(
        question, plan.intent, today, prior=prior.temporal if prior else None,
        pending=pending, choice=target_choice,
        default_target="screening" if maximum is not None else "unspecified",
        bookable_only=plan.intent == "recommend" or (plan.intent == "screenings" and plan.screening_scope == "bookable"),
    )
    if prior is not None and price_followup(question) and not temporal.windows:
        temporal = prior.temporal.model_copy(deep=True)
    if prior is not None and target_choice:
        if plan.intent == "movies":
            plan.movie_scope = "catalog"
            if plan.preference and not plan.movie_query:
                plan.intent = "recommend"
            elif target_choice == "screening":
                plan.intent = "screenings"
        plan.screening_scope = "bookable" if re.search(r"有票|买票|购票|订购|能看|后者|第二", question) else "scheduled"
        if target_choice == "screening" and plan.screening_scope == "scheduled":
            plan.intent, plan.movie_scope = "movies", "scheduled"
    if references_recommendations(question):
        plan.candidate_titles = list(dict.fromkeys(re.findall(r"^• ([^\n｜]{1,120})｜[^\n]*｜上映日期：", pending, re.MULTILINE)))[:5]
        plan.intent = "screenings" if plan.candidate_titles else "unsupported"
        plan.screening_scope = "bookable" if re.search(r"有票|买票|购票|能看", question) else "scheduled"
    apply_time_filters(plan, temporal)
    if plan.intent == "movies" and plan.movie_scope == "catalog" and plan.screening_hour_from is not None and not movie_fields(question):
        plan.movie_scope = "scheduled"
    if plan.release_date_from and not plan.screening_date_from and not plan.screening_date and plan.movie_scope == "showing" and not re.search(r"上映中|正在上映|热映", question):
        plan.movie_scope = "catalog"
    return plan


async def understand(model: ChatOpenAI | None, question: str, history: list[dict[str, str]], *, classifier_model: Any = None) -> dict[str, Any]:
    """Extract intent/entities, resolve follow-up context, then validate required slots."""
    source = "rules"
    today = beijing_today()
    rules = rule_plan(question, history, today)
    layer, preflight_reason = preliminary_route(rules, question, history, unfiltered=general_listing(question))
    if layer:
        source = "small_model" if layer == "l1" else "rules"
    plan = rules.model_copy()
    l1_status, l1_duration_ms, l1_attempted = "not_attempted", 0, False
    fixed_lookup = rules.intent == "screenings" or (
        rules.intent == "movies"
        and (
            rules.movie_scope != "catalog"
            or any(
                word in question for word in ("导演", "主演", "演员", "简介", "资料", "片长", "上映日期", "上映时间")
            )
        )
    )
    if classifier_model is not None and not layer and not (fixed_lookup and general_listing(question)) and eligible(question, history, rules, preflight_reason):
        l1_attempted = True
        candidate, l1_status, elapsed = await classify(classifier_model, question, rules)
        l1_duration_ms = int(elapsed)
        if candidate is not None:
            plan, layer, source, preflight_reason = candidate, "l1", "small_model", "glm_high_confidence"
    if model and not layer and plan.intent != "chat" and not (fixed_lookup and general_listing(question)):
        schema = QuestionPlan.model_json_schema()
        for field in (*TIME_FILTERS, *PRICE_FIELDS, "release_date_preferred", "temporal", "candidate_titles"):
            schema["properties"].pop(field, None)
        schema.get("$defs", {}).pop("TemporalContext", None)
        schema.get("$defs", {}).pop("TimeWindow", None)
        prompt = load_prompt("understanding").replace("{{TODAY}}", today.isoformat()).replace("{{SCHEMA}}", json.dumps(schema, ensure_ascii=False))
        try:
            async with asyncio.timeout(15):
                response = await model.bind(
                    response_format={"type": "json_object"},
                    max_tokens=1000,
                    timeout=15,
                    extra_body={"enable_thinking": False},
                ).ainvoke(
                    [
                        SystemMessage(content=prompt),
                        HumanMessage(
                            content=json.dumps({"question": question, "history": history[-10:]}, ensure_ascii=False)
                        ),
                    ]
                )
            plan = QuestionPlan.model_validate_json(str(response.content))
            source = "model"
        except ValueError:
            logger.warning("Intent extraction failed: invalid structured output")
            source = "invalid_model_output"
        except Exception as exc:
            logger.warning("Intent extraction unavailable: %s", type(exc).__name__)
            # A safe rule fallback can still return verified business data when the model is unavailable.
            source = "model_unavailable"
    # Explicit business meaning and dates are constraints, never suggestions for the model.
    if fixed_lookup:
        plan.intent = rules.intent
        plan.movie_scope = rules.movie_scope
        plan.screening_scope = rules.screening_scope
        plan.showing_only = rules.showing_only
        plan.normalized_question = rules.normalized_question
        plan.confidence = max(plan.confidence, rules.confidence)
        plan.page = rules.page
        if not rules.screening_date:
            plan.screening_date = None
    plan.screening_date = rules.screening_date
    if rules.movie_query:
        plan.movie_query = rules.movie_query
    if (
        (rules.intent == "seats" and (rules.screening_id or rules.movie_query or rules.screening_date))
        or (rules.intent == "recommend" and "推荐" in question)
        or (rules.intent == "policy" and any(word in question for word in ("规则", "须知", "条件")))
        or time_target_choice(question, history)
    ):
        plan.intent = rules.intent
        plan.confidence = max(plan.confidence, rules.confidence)
    time_followup = bool(history) and (is_query_refinement(question) or price_followup(question))
    if time_followup:
        plan.intent, plan.movie_scope, plan.screening_scope = rules.intent, rules.movie_scope, rules.screening_scope
        plan.preference = rules.preference
    plan.candidate_titles = rules.candidate_titles
    plan.max_ticket_price = rules.max_ticket_price
    plan.price_upper_inclusive = rules.price_upper_inclusive
    if rules.max_ticket_price is not None or ticket_budget(question)[2]:
        plan.intent, plan.movie_scope, plan.screening_scope = rules.intent, rules.movie_scope, rules.screening_scope
        plan.preference = rules.preference
        plan.confidence = max(plan.confidence, rules.confidence)
        plan.requested_intents = [item for item in plan.requested_intents if item not in ("movies", "screenings")]
    if plan.candidate_titles:
        plan.requested_intents = ["screenings"]
    if general_listing(question) and plan.max_ticket_price is None and not time_followup and not time_target_choice(question, history) and not re.fullmatch(r"第\s*\d+\s*页[？?]?", question.strip()):
        plan.movie_query = ""
        plan.cinema_query = ""
        plan.preference = ""
    if re.search(r"(?:所有|全部)(?:的)?(?:电影|影片)", re.sub(r"《[^》]+》", "", question)):
        plan.movie_query = ""
    user_text = (
        "\n".join(message.get("content", "") for message in history if message.get("role") == "user") + "\n" + question
    )
    for field in ("movie_query", "cinema_query"):
        keyword = getattr(plan, field).strip()
        if keyword and (
            keyword not in user_text
            or keyword in {"今天", "明天", "后天", "上映", "电影", "影片", "排期", "场次"}
            or keyword in {question, normalize_question(question)}
        ):
            setattr(plan, field, "")
    if fixed_lookup and plan.preference and plan.preference not in normalize_question(user_text):
        plan.preference = rules.preference
    if plan.intent == "recommend" and rules.preference:
        # Explicit genre is a separate slot; a model may not replace it with a date phrase.
        plan.preference = rules.preference
        if plan.movie_query == rules.preference and not rules.movie_query:
            plan.movie_query = ""
    # Identifiers are extracted from user text, independently of model completeness.
    plan.order_nos = rules.order_nos
    if plan.order_nos:
        plan.order_no = plan.order_nos[0]
        plan.intent = rules.intent
        plan.confidence = max(plan.confidence, rules.confidence)
    if plan.order_no and plan.order_no.lower() not in user_text.lower():
        plan.order_no = ""
    if plan.order_no and not ORDER_PATTERN.fullmatch(plan.order_no):
        plan.order_no = ""
    if plan.screening_id not in {int(match.group(1)) for match in SCREENING_PATTERN.finditer(user_text)}:
        plan.screening_id = None
    # Resolve temporal meaning after the final intent; contextual choices remain user constraints.
    if time_followup or time_target_choice(question, history) or plan.intent == rules.intent:
        temporal = rules.temporal.model_copy(deep=True)
    elif plan.intent in ("recommend", "movies", "screenings", "seats"):
        temporal = resolve_query_times(
            question, plan.intent, today,
            default_target="screening" if plan.max_ticket_price is not None else "unspecified",
            bookable_only=plan.intent == "recommend" or (plan.intent == "screenings" and plan.screening_scope == "bookable"),
        )
    else:
        temporal = TemporalContext(reference_date=today.isoformat())
    apply_time_filters(plan, temporal)
    if plan.intent == "recommend" and "screenings" not in query_domains(question):
        plan.requested_intents = [intent for intent in plan.requested_intents if intent != "screenings"]
    invalid_date = ""
    if plan.screening_date:
        try:
            datetime.strptime(plan.screening_date, "%Y-%m-%d")
        except ValueError:
            invalid_date = plan.screening_date
            plan.screening_date = None
            plan.confidence = 0
    clarification = ""
    if invalid_date:
        clarification = f"日期 {invalid_date} 不存在，请提供有效日期，例如 2026-10-10。"
    elif plan.intent in ("order", "refund") and not plan.order_no:
        clarification = "请提供要查询的订单号，我会查询你本人订单的状态或退票资格。"
    elif plan.intent == "seats" and not plan.screening_id:
        clarification = "请提供要查询的场次编号，例如：查询场次 12 的座位。也可以先查询影片场次。"
    elif plan.intent == "unsupported" or plan.confidence < 0.65:
        clarification = (
            "你想查询影片资料、场次票价、本人订单，还是退票规则？请补充具体问题。购票或退款操作请在业务页面完成。"
        )
    elif (
        (plan.intent == "screenings" or plan.movie_scope == "scheduled")
        and not plan.screening_date
        and not plan.screening_date_from
        and re.search(r"本周|下周|这周|本月|下个月|周末|最近|过几天|\d+[月号日]", re.sub(r"《[^》]+》", "", question))
    ):
        clarification = "请补充具体场次日期，例如 2026-09-30，以便准确查询。"
    if preflight_reason == "unsupported_transaction":
        clarification = "当前助手只提供查询，不能直接下单或支付，请前往购票页面完成操作。"
    elif preflight_reason == "policy_source_unavailable":
        clarification = "目前尚未接入会员、优惠或积分数据，无法确认相关权益；请前往影院业务页面查询。可以查询当前退票规则。"
    elif preflight_reason == "missing_date":
        clarification = "请补充具体场次日期，以便准确查询，例如本周六的日期。"
    elif preflight_reason == "missing_recommendation_context":
        clarification = "你指哪几部电影？请提供片名，或先让我推荐影片，再查询这些影片的场次。"
    elif preflight_reason == "invalid_ticket_budget":
        clarification = "请提供有效的单张票价预算，使用非负金额且最多保留两位小数，例如15元以内。"
    elif preflight_reason == "unsupported_ticket_budget":
        clarification = "目前支持按单张票价上限筛选，请用数字说明每张最高多少钱，例如15元以内。价格区间或多人总预算暂时无法直接筛选。"
    if plan.intent == "seats" and not plan.screening_id and plan.confidence >= 0.65 and (
        plan.movie_query or plan.cinema_query or plan.screening_date
    ) and not invalid_date and preflight_reason != "missing_date":
        clarification = ""
    time_question = temporal_clarification(plan.temporal, plan.intent, plan.preference, plan.movie_query)
    if time_question and preflight_reason not in ("invalid_ticket_budget", "unsupported_ticket_budget"):
        clarification = time_question
    if plan.intent == "policy" or policy_kind(question) != "ticket_policy":
        plan.policy_kind = policy_kind(question)
    result = {
        "intent": plan.intent,
        "normalized_question": plan.normalized_question,
        "confidence": plan.confidence,
        "intent_source": source,
        "entities": plan.model_dump(exclude={"intent", "normalized_question", "confidence", "requested_intents"}),
        "requested_intents": plan.requested_intents,
        "clarification": clarification,
    }
    result["understanding_layer"] = layer or ("llm" if source == "model" else "fallback")
    result["preflight_reason"] = preflight_reason if layer else "none"
    if time_question and any(window.target == "unspecified" and window.status != "invalid" for window in plan.temporal.windows):
        result["preflight_reason"] = "ambiguous_time_target"
    result["slot_summary"] = slot_summary(result, result["preflight_reason"])
    result.update(l1_status=l1_status, l1_duration_ms=l1_duration_ms, l1_attempted=l1_attempted)
    result["temporal_summary"] = temporal_summary(plan.temporal)
    return result
