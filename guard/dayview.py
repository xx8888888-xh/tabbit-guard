"""今日汇总（纯逻辑）：只读 quiz/<date>.jsonl，统计观看时长、打断、延长与三问答案。"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime

from .store import Store, human_duration, local_date

QUIZ_KEYS = ("q1", "q2", "q3")


@dataclass
class DailyView:
    date: str
    watched_sec: float = 0.0
    watched_text: str = "0 分钟"
    interrupts: int = 0
    extends: int = 0
    extend_min: int = 0
    quizzes: int = 0
    # {"q1": {"yes": n, "no": m}, "q2": ..., "q3": ...}
    answer_dist: dict[str, dict[str, int]] = field(
        default_factory=lambda: {q: {"yes": 0, "no": 0} for q in QUIZ_KEYS}
    )
    # {"good": n, "soft": n}
    verdicts: dict[str, int] = field(default_factory=lambda: {"good": 0, "soft": 0})
    last_extend: dict | None = None
    last_quiz: dict | None = None
    last_ts: float | None = None

    @property
    def has_data(self) -> bool:
        return bool(self.watched_sec > 0 or self.interrupts > 0 or self.extends > 0 or self.quizzes > 0)


def one_line(view: DailyView) -> str:
    """托盘提示用的一行文案；没有记录时给一句友好提示。"""
    if not view.has_data:
        return "今天还没有记录"
    parts = [f"今天 {view.watched_text}"]
    if view.interrupts:
        parts.append(f"打断 {view.interrupts} 次")
    if view.extends:
        parts.append(f"延长 {view.extends} 次")
    if view.quizzes:
        parts.append(f"三问 {view.quizzes} 次")
    return " · ".join(parts)


# --------------------------------------------------------------------------- #
# 记录解析（全部容错：坏字段一律跳过，不抛给 UI）
# --------------------------------------------------------------------------- #
def _num(value, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        v = float(value)
        return v if math.isfinite(v) else default
    if isinstance(value, str):
        try:
            v = float(value.strip())
        except ValueError:
            return default
        return v if math.isfinite(v) else default
    return default


def _index(value) -> int:
    return max(0, int(round(_num(value, 0.0))))


def _as_bool(value) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("true", "yes", "y", "1", "是"):
            return True
        if s in ("false", "no", "n", "0", "否", "还没有"):
            return False
    return None


def _record_kind(rec: dict) -> str:
    """record 字段优先；旧记录没有 record 时按字段推断。"""
    raw = rec.get("record")
    if isinstance(raw, str):
        key = raw.strip().lower()
        if key == "interrupt":
            return "interrupt"
        if key == "extend":
            return "extend"
        if key in ("quiz", "three", "answer", "answers"):
            return "quiz"
    if any(k in rec for k in QUIZ_KEYS):
        return "quiz"
    if "minutes" in rec:
        return "extend"
    if "index" in rec or "today_interrupt_index" in rec:
        return "interrupt"
    return "unknown"


def _parse_ts(value: str) -> datetime | None:
    """解析写入时的 ISO 本地时间；只有日期没有时间的不算。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if "T" not in text and " " not in text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _hms(rec: dict) -> str:
    dt = _parse_ts(rec.get("ts"))
    if dt is not None:
        return dt.strftime("%H:%M:%S")
    ms = _num(rec.get("tsMs"), 0.0)
    if ms > 0:
        try:
            return datetime.fromtimestamp(ms / 1000.0).strftime("%H:%M:%S")
        except (OverflowError, OSError, ValueError):
            pass
    return ""


def _epoch(rec: dict) -> float | None:
    dt = _parse_ts(rec.get("ts"))
    if dt is not None:
        try:
            return dt.timestamp()
        except (OverflowError, OSError, ValueError):
            pass
    ms = _num(rec.get("tsMs"), 0.0)
    if ms > 0:
        return ms / 1000.0
    return None


def _infer_verdict(rec: dict) -> str | None:
    answers = [_as_bool(rec.get(k)) for k in QUIZ_KEYS]
    if any(a is None for a in answers):
        return None
    q1, q2, q3 = answers
    return "good" if (q1 and q2 and not q3) else "soft"


def _verdict(rec: dict) -> str | None:
    raw = rec.get("verdict")
    if isinstance(raw, str) and raw.strip().lower() in ("good", "soft"):
        return raw.strip().lower()
    return _infer_verdict(rec)


def _minutes_value(minutes: float) -> int | float:
    whole = int(round(minutes))
    if abs(minutes - whole) < 1e-6:
        return whole
    return round(minutes, 1)


# --------------------------------------------------------------------------- #
# 汇总
# --------------------------------------------------------------------------- #
def build_dayview(store: Store, date: str | None = None) -> DailyView:
    """只读 store.read_quiz(date)；任何异常/坏数据都跳过，不抛给 UI。"""
    day = date or local_date()
    view = DailyView(date=day)
    try:
        records = list(store.read_quiz(day))
    except Exception:
        records = []

    watched = 0.0
    extend_total = 0.0
    has_interrupt = False
    interrupt_max = 0
    quiz_interrupt_max = 0

    for rec in records:
        if not isinstance(rec, dict):
            continue
        try:
            watched = max(watched, _num(rec.get("today_watched_seconds"), 0.0))
            ts = _epoch(rec)
            if ts is not None:
                view.last_ts = ts

            kind = _record_kind(rec)
            if kind == "interrupt":
                has_interrupt = True
                idx_val = rec.get("index")
                if idx_val is None:
                    idx_val = rec.get("today_interrupt_index")
                interrupt_max = max(interrupt_max, _index(idx_val))
            elif kind == "quiz":
                view.quizzes += 1
                for qid in QUIZ_KEYS:
                    val = _as_bool(rec.get(qid))
                    if val is not None:
                        view.answer_dist[qid]["yes" if val else "no"] += 1
                verdict = _verdict(rec)
                if verdict in view.verdicts:
                    view.verdicts[verdict] += 1
                quiz_interrupt_max = max(quiz_interrupt_max, _index(rec.get("today_interrupt_index")))
                view.last_quiz = {"time": _hms(rec), "verdict": verdict or ""}
            elif kind == "extend":
                view.extends += 1
                mins = max(0.0, _num(rec.get("minutes"), 0.0))
                extend_total += mins
                ext_kind = rec.get("extend_kind")
                if isinstance(ext_kind, str) and ext_kind.strip():
                    ext_kind = ext_kind.strip().lower()
                else:
                    ext_kind = "custom"
                view.last_extend = {
                    "time": _hms(rec),
                    "minutes": _minutes_value(mins),
                    "extend_kind": ext_kind,
                }
        except Exception:
            continue

    view.watched_sec = float(watched)
    view.watched_text = human_duration(view.watched_sec)
    view.interrupts = interrupt_max if has_interrupt else quiz_interrupt_max
    view.extend_min = int(round(extend_total))
    return view
