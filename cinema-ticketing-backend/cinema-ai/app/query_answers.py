"""Render movie and screening facts consistently, without model reinterpretation."""

from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.query_semantics import GENERAL_POLICY_WORDS, movie_fields
from app.ticket_price import valid_ticket_prices
from app.time_normalization import TIME_FILTERS


def valid_release_result(rows: list[dict[str, Any]], entities: dict[str, Any]) -> bool:
    """Check real release dates, including labelled soft-constraint alternatives."""
    start, end = entities.get("release_date_from"), entities.get("release_date_to")
    if not start:
        return True
    for row in rows:
        raw_date = row.get("release_date")
        if raw_date in (None, ""):
            matches = False
        else:
            try:
                released = date.fromisoformat(str(raw_date))
                matches = start <= released.isoformat() <= end
            except (TypeError, ValueError):
                return False
        if entities.get("release_date_preferred"):
            if type(row.get("matches_release_window")) is not bool or row["matches_release_window"] != matches:
                return False
        elif not matches:
            return False
    return True


def _valid_screening_time(start: datetime, entities: dict[str, Any]) -> bool:
    if start.tzinfo is not None:
        start = start.astimezone(timezone(timedelta(hours=8)))
    day = start.date().isoformat()
    if entities.get("screening_date") and day != entities["screening_date"]:
        return False
    if entities.get("screening_date_from") and not entities["screening_date_from"] <= day <= entities["screening_date_to"]:
        return False
    hour_from, hour_to = entities.get("screening_hour_from"), entities.get("screening_hour_to")
    return hour_from is None or hour_from <= start.hour < hour_to


def recommendation_answer(data: list[dict[str, Any]], entities: dict[str, Any]) -> str:
    """Show the chosen release interval and explicitly label relaxed preferences."""
    if not valid_ticket_prices(data, entities):
        return "当前返回的场次价格信息无法确认满足预算，请稍后重试。"
    temporal = entities.get("temporal", {})
    if temporal.get("bookable_window_issue", "none") != "none":
        return "指定日期属于历史范围或已全部过去，无法用于当前可购票推荐，请提供今天或之后的观影日期。"
    if temporal.get("bookable_only"):
        for row in data:
            for slot in row.get("screenings", []):
                try:
                    start_time = datetime.fromisoformat(str(slot["start_time"]))
                except (KeyError, TypeError, ValueError):
                    return "当前场次时间信息无法确认，请稍后重试。"
                if start_time.tzinfo is not None:
                    start_time = start_time.astimezone(timezone(timedelta(hours=8)))
                if not _valid_screening_time(start_time, entities) or start_time.date().isoformat() < temporal.get("reference_date", ""):
                    return "当前返回的场次时间与查询范围不一致，暂时无法确认推荐结果。"
    start, end = entities.get("release_date_from"), entities.get("release_date_to")
    lines = []
    time_note = bookable_time_note(entities)
    if time_note:
        lines.append(time_note)
    maximum = entities.get("max_ticket_price")
    if maximum is not None:
        comparison = "不超过" if entities.get("price_upper_inclusive", True) else "低于"
        lines.append(f"按可购票场次票面价格筛选：每张{comparison}{maximum}元，优惠及最终实付金额以支付页面为准。")
        if entities.get("preference"):
            lines.append(f"题材或偏好：{entities['preference']}。")
        if not entities.get("screening_date_from") and not entities.get("screening_date"):
            lines.append("观影范围：当前可购票的今天及之后场次（北京时间）。")
    if start:
        lines.append(f"按上映日期筛选：{start} 至 {end}（北京时间，含起止日）。")
        if entities.get("release_date_preferred"):
            lines[-1] = f"优先推荐上映日期在 {start} 至 {end} 的影片（北京时间，含起止日）。"
    windows = entities.get("temporal", {}).get("windows", [])
    if any(window.get("assumed_target") for window in windows if window.get("target") == "release"):
        lines.append("我先按上述上映日期范围为你推荐；如果你想按观影日期查询，可以直接告诉我。")
    if any(window.get("status") == "ambiguous" for window in windows):
        lines.append("你未限定具体时间范围，先按上映日期由近到远推荐。")
    viewing = bool(entities.get("screening_date_from") or entities.get("screening_date") or entities.get("screening_hour_from") is not None)
    if viewing:
        viewing_start = entities.get("screening_date_from") or entities.get("screening_date")
        viewing_end = entities.get("screening_date_to") or viewing_start
        label = "实际可购票日期" if temporal.get("bookable_only") else "观影日期"
        period = f"{label}：{viewing_start} 至 {viewing_end}（北京时间，含起止日）" if viewing_start else "观影范围：今天及之后（北京时间）"
        if temporal.get("bookable_only"):
            period += "，仅查询当前时刻之后尚未开始的场次"
        if entities.get("screening_hour_from") is not None:
            period += f"，每天 {entities['screening_hour_from']:02d}:00 至 {entities['screening_hour_to']:02d}:00（不含结束时刻）"
        lines.append(period + "。")
    if not data:
        if maximum is not None:
            lines.append("没有查到同时满足上述预算及其他条件的可购票场次。可以提高预算或调整日期，当前未放宽筛选条件。")
        elif viewing:
            detail = "同时满足上映日期条件且有可购票场次的影片" if start else "有可购票场次的影片"
            lines.append(f"没有查到符合上述条件的{detail}。可以调整题材或观影日期；未查到可购票场次不代表没有排期。")
        elif start:
            lines.append("没有查到符合上述上映日期和题材条件的影片。可以调整题材或扩大上映日期范围。")
        else:
            lines.append("没有查到符合题材或偏好的影片，可以换一个题材或补充其他偏好。")
        return "\n".join(lines)
    if viewing or maximum is not None:
        lines.append("以下影片具有符合条件的当前可订购场次：")
    for row in data:
        alternative = ""
        if entities.get("release_date_preferred") and row.get("matches_release_window") is False:
            alternative = "｜超出优先日期范围，作为补充推荐" if row.get("release_date") else "｜上映日期未收录，无法确认是否符合时间偏好"
        lines.append(f"• {row['title']}｜{row.get('genre', '')}｜上映日期：{row.get('release_date') or '暂未收录'}{alternative}")
        for slot in row.get("screenings", [])[:3]:
            lines.append(f"  场次 {slot['id']}｜{slot['start_time']}｜{slot['cinema_name']} {slot['hall_name']}｜¥{slot['price']}")
    return "\n".join(lines)


def bookable_time_note(entities: dict[str, Any]) -> str:
    """Explain assumptions and the difference between requested and actionable dates."""
    temporal = entities.get("temporal", {})
    if not temporal.get("bookable_only"):
        return ""
    notes = []
    effective_start = temporal.get("effective_screening_date_from")
    for window in temporal.get("windows", []):
        if window.get("target") != "screening":
            continue
        if window.get("assumed_direction"):
            notes.append(f"购票推荐中的“{window.get('expression', '近期')}”按今天起的未来范围理解。")
        start, end = window.get("date_from"), window.get("date_to")
        if start and effective_start and start < effective_start:
            notes.append(f"指定观影日期为 {start} 至 {end}，实际只查询该范围内剩余可购票场次，不扩大日期范围。")
    return "\n".join(dict.fromkeys(notes))


def valid_movie_result(data: Any, entities: dict[str, Any]) -> bool:
    """Reject version drift and missing schedule evidence instead of relabeling catalogue rows."""
    scope = entities.get("movie_scope", "catalog")
    if isinstance(data, list):
        return scope == "catalog" and not any(entities.get(key) is not None for key in TIME_FILTERS) and all(isinstance(row, dict) and "title" in row for row in data)
    required = {
        "movie_scope",
        "screening_date",
        "from_date",
        "time_zone",
        "items",
        "showing_only",
        "total",
        "page",
        "page_size",
        "has_more",
    }
    if not isinstance(data, dict) or not required.issubset(data) or data["movie_scope"] != scope:
        return False
    if data["time_zone"] != "Asia/Shanghai" or data["showing_only"] != entities.get("showing_only", False):
        return False
    if data["page"] != entities.get("page", 1) or type(data["total"]) is not int or data["total"] < 0:
        return False
    rows = data["items"]
    for key in TIME_FILTERS:
        if entities.get(key) is not None and data.get(key) != entities[key]:
            return False
    if not isinstance(rows, list) or len(rows) > data["total"]:
        return False
    requested_day = entities.get("screening_date")
    if data["screening_date"] != (requested_day or ""):
        return False
    try:
        date.fromisoformat(data["from_date"])
    except (ValueError, TypeError):
        return False
    seen = set()
    if not all(isinstance(row, dict) for row in rows) or not valid_release_result(rows, entities):
        return False
    for row in rows:
        if not isinstance(row, dict) or "title" not in row or type(row.get("id")) is not int or row["id"] in seen:
            return False
        seen.add(row["id"])
        if scope != "scheduled":
            continue
        if type(row.get("screening_count")) is not int or row["screening_count"] <= 0:
            return False
        slots = row.get("screenings")
        if not isinstance(slots, list) or (not slots and not row.get("screenings_truncated")):
            return False
        for slot in slots:
            if not isinstance(slot, dict) or not {"id", "start_time", "cinema_name", "hall_name", "price"}.issubset(
                slot
            ):
                return False
            if not isinstance(slot["start_time"], str):
                return False
            day = slot["start_time"][:10]
            try:
                start = datetime.fromisoformat(slot["start_time"])
            except ValueError:
                return False
            if not _valid_screening_time(start, entities) or (not requested_day and not entities.get("screening_date_from") and day < data["from_date"]):
                return False
    return True


def valid_screening_result(data: Any, entities: dict[str, Any]) -> bool:
    """Check real screening rows and keep an explicitly requested date intact."""
    if not isinstance(data, list):
        return False
    for row in data:
        if not isinstance(row, dict) or not {"id", "title", "start_time", "cinema_name", "hall_name", "price"}.issubset(
            row
        ):
            return False
        try:
            start = datetime.fromisoformat(row["start_time"])
        except (ValueError, TypeError):
            return False
        if not _valid_screening_time(start, entities):
            return False
    return True


def movie_details(movie: dict[str, Any]) -> list[str]:
    """Retain available catalogue facts without generating missing credits or descriptions."""
    return [
        f"  {label}：{movie[field]}"
        for field, label in (
            ("director", "导演"),
            ("actors", "主演"),
            ("description", "简介"),
            ("release_date", "上映日期"),
        )
        if movie.get(field)
    ]


def movie_answer(data: Any, question: str = "") -> str:
    """Keep showing state separate from the proof and scope of actual cinema schedules."""
    if isinstance(data, list):
        if not data:
            return "没有找到符合条件的影片资料。"
        lines = ["影片资料："]
        for movie in data:
            lines.append(f"• {movie['title']}｜{movie.get('genre', '')}｜{movie.get('duration', '未知')} 分钟")
            lines.extend(movie_details(movie))
        if len(data) == 20:
            lines.append("当前返回最多 20 部影片，可补充片名或类型缩小范围。")
        return "\n".join(lines)
    scope = data["movie_scope"]
    day = data["screening_date"] or data["from_date"]
    if scope == "scheduled":
        period = f"{day}（北京时间）" if data["screening_date"] else f"自 {day} 起（北京时间，今天及之后）"
        kind = "上映且有有效排期的电影" if data["showing_only"] else "有有效排期的电影"
    elif scope == "showing":
        period, kind = f"截至 {day}（北京时间）", "上映中的电影"
    else:
        period, kind = "", "影片资料"
    if data.get("screening_date_from"):
        period = f"{data['screening_date_from']} 至 {data['screening_date_to']}（北京时间，含起止日）"
    if data.get("release_date_from"):
        period += f"上映日期 {data['release_date_from']} 至 {data['release_date_to']}："
    if data.get("screening_hour_from") is not None:
        period += f"，每天 {data['screening_hour_from']:02d}:00 至 {data['screening_hour_to']:02d}:00（不含结束时刻）"
    rows, total = data["items"], data["total"]
    if not rows:
        return (
            f"{period}没有符合条件的{kind}。"
            if not total
            else f"第 {data['page']} 页为空，共有 {total} 部符合条件的电影。"
        )
    lines = [f"{period}{kind}共 {total} 部；第 {data['page']} 页展示 {len(rows)} 部："]
    for movie in rows:
        lines.append(
            f"• {movie['title']}"
            + (
                f"｜{movie['screening_count']} 个场次"
                if scope == "scheduled"
                else f"｜{movie.get('genre', '')}｜{movie.get('duration', '未知')} 分钟"
            )
        )
        if data.get("release_date_from") or movie_fields(question) or any(word in question for word in ("资料", "介绍")):
            lines.extend(movie_details(movie))
        if scope == "scheduled" and any(word in question for word in ("片长", "时长")) and movie.get("duration"):
            lines.append(f"  片长：{movie['duration']} 分钟")
        for slot in movie.get("screenings", []):
            lines.append(
                f"  场次 {slot['id']}｜{slot['start_time']}｜{slot['cinema_name']} {slot['hall_name']}｜¥{slot['price']}"
            )
        if movie.get("screenings_truncated"):
            lines.append("  场次摘要未全部展示，可按片名进一步查询场次。")
    if data["has_more"]:
        lines.append("还有其他影片，可继续查询下一页。")
    return "\n".join(lines)


def policy_answer(data: dict[str, Any]) -> str:
    """Render live refund authority and non-refund knowledge without mixing their scope."""
    policy = data.get("policy", {})
    sections = [f"当前退票规则（版本 {policy.get('version', '未知')}）：\n{policy.get('policy', '')}"]
    cutoff = policy.get("cutoff_minutes")
    if type(cutoff) is int and cutoff >= 0:
        sections.append(f"实时退票截止参数：开场前 {cutoff} 分钟；具体订单资格以订单查询为准。")
    # Refund passages can be stale; only the live policy is authoritative for refunds.
    contexts = [
        text for text in data.get("answer_context", [])
        if isinstance(text, str) and text.strip()
        and not any(word in text for word in ("退票", "退款", "退钱", "退费", "退订"))
        and not any(word in text for word in GENERAL_POLICY_WORDS)
    ]
    if contexts:
        sections.append("检索到的票务说明：\n" + "\n".join(contexts))
    return "\n\n".join(sections)


def screening_answer(data: list[dict[str, Any]], entities: dict[str, Any]) -> str:
    """An empty bookable list must never be described as an empty schedule."""
    day = entities.get("screening_date")
    scope = entities.get("screening_scope", "bookable")
    period = f"{day}（北京时间）" if day else "（北京时间）"
    kind = "当前可订购场次" if scope == "bookable" else "有效排期场次"
    if scope == "scheduled" and not day:
        period = "今天及之后（北京时间）"
    if entities.get("screening_date_from"):
        period = f"{entities['screening_date_from']} 至 {entities['screening_date_to']}（北京时间，含起止日）"
    if entities.get("screening_hour_from") is not None:
        period += f"，每天 {entities['screening_hour_from']:02d}:00 至 {entities['screening_hour_to']:02d}:00（不含结束时刻）"
    if entities.get("candidate_titles") and entities.get("movie_query"):
        period = f"《{entities['movie_query']}》\n" + period
    if not data:
        return f"{period}没有符合条件的{kind}。"
    rows = data[:12]
    lines = [f"{period}{kind}："]
    lines.extend(
        f"• 场次 {row['id']}｜{row['title']}｜{row['start_time']}｜{row['cinema_name']} "
        f"{row['hall_name']}｜¥{row['price']}"
        for row in rows
    )
    if len(data) > len(rows):
        lines.append("场次较多，当前展示前 12 个，可补充影片或影院缩小范围。")
    if len(data) == 50:
        lines.append("本次查询达到 50 个场次上限，结果可能未全部返回。")
    return "\n".join(lines)
