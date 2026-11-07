"""关闭前三问：必须全部答完才允许退出。"""
from __future__ import annotations

import itertools

import pytest

from guard.questions import QUESTIONS, QuitGate, quiz_good


def test_three_questions_exact_text():
    assert [q.text for q in QUESTIONS] == [
        "我是否已经完成今天的所有任务？",
        "我是否已经为今天做了足够有价值的事？",
        "我现在的心情是否需要观看视频？",
    ]


def test_cannot_quit_without_answers():
    gate = QuitGate()
    ok, why = gate.can_quit()
    assert ok is False
    assert "3 个问题未作答" in why


def test_partial_answers_still_blocked():
    gate = QuitGate()
    gate.answer("q1", "yes")
    gate.answer("q2", "no")
    ok, _ = gate.can_quit()
    assert ok is False
    assert len(gate.missing()) == 1


def test_all_answered_allows_quit():
    gate = QuitGate()
    for q in QUESTIONS:
        gate.answer(q.id, "yes")
    ok, why = gate.can_quit()
    assert ok is True
    assert "全部作答" in why


def test_invalid_answer_rejected():
    gate = QuitGate()
    with pytest.raises(ValueError):
        gate.answer("q1", "maybe")
    with pytest.raises(KeyError):
        gate.answer("q9", "yes")


def test_records_ordered_and_labeled():
    gate = QuitGate()
    gate.answer("q2", "no")
    gate.answer("q1", "yes")
    recs = gate.records()
    assert [r["question_id"] for r in recs] == ["q1", "q2"]
    assert recs[1]["answer_label"] == "还没有"


def test_reset():
    gate = QuitGate()
    for q in QUESTIONS:
        gate.answer(q.id, "no")
    gate.reset()
    assert gate.is_complete is False


def test_quiz_verdict_truth_table():
    """只有「是、是、否」算好；其余组合都走“再给我 5 分钟”劝阻分支。"""
    good = [c for c in itertools.product([False, True], repeat=3) if quiz_good(*c)]
    assert good == [(True, True, False)]
    assert quiz_good(True, True, True) is False   # 还想看 → 劝阻
    assert quiz_good(False, True, False) is False  # 任务没做完 → 劝阻
