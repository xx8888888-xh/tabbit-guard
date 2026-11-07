"""今日汇总纯逻辑单测：只读 quiz/<date>.jsonl，坏数据不能影响统计。"""
from __future__ import annotations

from guard.dayview import build_dayview, one_line
from guard.store import Store

DATE = "2026-11-07"


def _store(tmp_path) -> Store:
    return Store(tmp_path / "data")


def test_empty_day_has_friendly_text(tmp_path):
    view = build_dayview(_store(tmp_path), DATE)
    assert view.date == DATE
    assert view.has_data is False
    assert view.watched_sec == 0
    assert view.watched_text == "0 分钟"
    assert view.interrupts == view.extends == view.quizzes == 0
    assert view.answer_dist == {
        "q1": {"yes": 0, "no": 0},
        "q2": {"yes": 0, "no": 0},
        "q3": {"yes": 0, "no": 0},
    }
    assert view.verdicts == {"good": 0, "soft": 0}
    assert view.last_extend is None and view.last_quiz is None and view.last_ts is None
    assert one_line(view) == "今天还没有记录"


def test_aggregate_quiz_interrupt_and_extend(tmp_path):
    st = _store(tmp_path)
    # 旧格式三问记录（没有 record 字段）
    st.record_quiz({
        "date": DATE, "q1": True, "q2": True, "q3": False, "verdict": "good", "source": "web",
        "today_watched_seconds": 3600, "today_interrupt_index": 3,
    })
    st.record_quiz({"date": DATE, "record": "interrupt", "index": 1, "today_watched_seconds": 1800})
    st.record_quiz({"date": DATE, "record": "interrupt", "index": 2, "today_watched_seconds": 2400})
    st.record_quiz({"date": DATE, "record": "extend", "minutes": 3, "extend_kind": "custom",
                    "today_watched_seconds": 3000})
    st.record_quiz({"date": DATE, "record": "extend", "minutes": 5, "extend_kind": "custom",
                    "today_watched_seconds": 4500})

    view = build_dayview(st, DATE)
    assert view.watched_sec == 4500
    assert view.watched_text == "1 小时 15 分"
    assert view.interrupts == 2          # 有打断记录时取最大 index，而不是三问里的 3
    assert view.extends == 2
    assert view.extend_min == 8
    assert view.quizzes == 1
    assert view.answer_dist["q1"] == {"yes": 1, "no": 0}
    assert view.answer_dist["q2"] == {"yes": 1, "no": 0}
    assert view.answer_dist["q3"] == {"yes": 0, "no": 1}
    assert view.verdicts == {"good": 1, "soft": 0}
    assert view.last_extend is not None
    assert view.last_extend["minutes"] == 5
    assert view.last_extend["extend_kind"] == "custom"
    assert len(view.last_extend["time"]) == 8
    assert view.last_quiz is not None
    assert view.last_quiz["verdict"] == "good"
    assert view.last_ts is not None
    assert view.has_data is True


def test_half_written_line_is_skipped(tmp_path):
    st = _store(tmp_path)
    st.record_quiz({"date": DATE, "q1": False, "q2": True, "q3": False, "verdict": "soft",
                    "today_watched_seconds": 600})
    with st.quiz_path(DATE).open("a", encoding="utf-8") as f:
        f.write('{"q1": tru')             # 强杀留下的半截行

    view = build_dayview(st, DATE)
    assert view.quizzes == 1
    assert view.watched_sec == 600
    assert view.verdicts == {"good": 0, "soft": 1}
    assert view.last_quiz is not None
    assert view.last_quiz["verdict"] == "soft"   # 仍是完整的那条
    assert view.has_data is True


def test_old_quiz_interrupt_index_fallback(tmp_path):
    st = _store(tmp_path)
    st.record_quiz({"date": DATE, "q1": True, "q2": False, "q3": True,
                    "today_watched_seconds": 300, "today_interrupt_index": 4})

    view = build_dayview(st, DATE)
    assert view.interrupts == 4           # 没有打断记录时回落三问里的 today_interrupt_index
    assert view.verdicts == {"good": 0, "soft": 1}   # 缺 verdict 时按三问推断
    assert view.last_quiz is not None
    assert view.last_quiz["verdict"] == "soft"


def test_one_line_contains_key_numbers(tmp_path):
    st = _store(tmp_path)
    st.record_quiz({"date": DATE, "q1": True, "q2": True, "q3": False,
                    "today_watched_seconds": 4080})
    st.record_quiz({"date": DATE, "record": "interrupt", "index": 3})
    st.record_quiz({"date": DATE, "record": "extend", "minutes": 2})

    view = build_dayview(st, DATE)
    line = one_line(view)
    assert "1 小时 08 分" in line
    assert "打断 3 次" in line
    assert "延长 1 次" in line
    assert "三问 1 次" in line
