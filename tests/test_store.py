"""落盘与日汇总单测。"""
from __future__ import annotations

import time

from guard.store import Store, human_duration, local_date, mmss


def test_duration_text():
    assert human_duration(0) == "0 分钟"
    assert human_duration(30) == "不足 1 分钟"
    assert human_duration(59) == "不足 1 分钟"
    assert human_duration(60) == "1 分钟"
    assert human_duration(23 * 60) == "23 分钟"
    assert human_duration(3600 + 8 * 60) == "1 小时 08 分"
    assert mmss(299) == "04:59"
    assert mmss(0) == "00:00"


def test_summary_aggregates(tmp_path):
    st = Store(tmp_path)
    st.log("session_start")
    st.log("watch", seconds=600.5)
    st.log("watch", seconds=299.5)
    st.log("interrupt")
    st.log("extend", minutes=3, kind="custom")
    st.log("interrupt")
    st.log("extend", minutes=5, kind="grace")
    st.log("study")
    st.log("answer", question_id="q1", question="我是否已经完成今天的所有任务？", answer="yes")
    s = st.summary()
    assert s.watched_sec == 900.0
    assert s.watched_text == "15 分钟"
    assert s.interrupts == 2
    assert s.extends == 2
    assert s.extend_min == 8
    assert s.sessions == 1
    assert s.study_count == 1
    assert s.answers[0]["answer_label"] == "是"


def test_summary_filters_by_date(tmp_path):
    st = Store(tmp_path)
    yesterday = time.time() - 86400
    st.log("watch", ts=yesterday, seconds=1200)
    st.log("interrupt", ts=yesterday)
    st.log("watch", seconds=600)
    today = st.summary()
    assert today.watched_sec == 600
    assert today.interrupts == 0
    y = st.summary(local_date(yesterday))
    assert y.watched_sec == 1200 and y.interrupts == 1


def test_reset_today_keeps_history(tmp_path):
    st = Store(tmp_path)
    st.log("watch", ts=time.time() - 86400, seconds=300)
    st.log("watch", seconds=300)
    st.reset_today()
    assert st.summary().watched_sec == 0
    assert len(st.read_events()) == 1


def test_state_roundtrip(tmp_path):
    st = Store(tmp_path)
    st.save_state({"saved_epoch": time.time(), "machine": {"phase": "counting"}})
    assert st.load_state()["machine"]["phase"] == "counting"


def test_corrupt_events_are_skipped(tmp_path):
    st = Store(tmp_path)
    st.log("watch", seconds=100)
    with st.events_path.open("a", encoding="utf-8") as f:
        f.write("{broken json\n")
    assert st.summary().watched_sec == 100


def test_quiz_record_per_day_jsonl(tmp_path):
    st = Store(tmp_path)
    path = st.record_quiz({
        "q1": True, "q2": True, "q3": False, "verdict": "good", "source": "web",
        "watched_seconds": 1200, "today_watched_seconds": 3600, "today_interrupt_index": 2,
        "ts_client": "2026-11-06T21:00:00+08:00", "tsMs_client": 1790000000000,
    })
    assert path.name == f"{local_date()}.jsonl"
    assert path.parent == st.dir / "quiz"
    recs = st.read_quiz()
    assert len(recs) == 1
    rec = recs[0]
    assert rec["q1"] is True and rec["q3"] is False
    assert rec["today_interrupt_index"] == 2
    assert rec["today_watched_seconds"] == 3600
    assert rec["tsMs_client"] == 1790000000000
    assert rec["ts"] and rec["tsMs"]


def test_quiz_half_written_line_is_tolerated(tmp_path):
    """强杀可能留下半截行：读的时候跳过坏行，不能让下次启动崩掉。"""
    st = Store(tmp_path)
    st.record_quiz({"q1": True, "q2": True, "q3": False})
    with st.quiz_path().open("a", encoding="utf-8") as f:
        f.write('{"q1": true, "q2": tr')     # 半截
    assert len(st.read_quiz()) == 1
    with st.quiz_path().open("a", encoding="utf-8") as f:
        f.write("\n")                        # 空行
    assert len(st.read_quiz()) == 1


def test_quiz_keeps_history_across_days(tmp_path):
    st = Store(tmp_path)
    st.record_quiz({"date": "2026-11-05", "q1": False, "q2": False, "q3": True})
    st.record_quiz({"q1": True, "q2": True, "q3": False})
    assert len(st.read_quiz("2026-11-05")) == 1
    assert len(st.read_quiz()) == 1
