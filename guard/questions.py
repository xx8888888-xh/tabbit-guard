"""关闭程序前的三个问题（纯逻辑，可单测）。"""
from __future__ import annotations

from dataclasses import dataclass

ANSWER_VALUES = ("yes", "no")
ANSWER_LABELS = {"yes": "是", "no": "还没有"}


@dataclass(frozen=True)
class Question:
    id: str
    text: str
    short: str


QUESTIONS: tuple[Question, ...] = (
    Question("q1", "我是否已经完成今天的所有任务？", "今天的任务完成了吗"),
    Question("q2", "我是否已经为今天做了足够有价值的事？", "今天有足够有价值的产出吗"),
    Question("q3", "我现在的心情是否需要观看视频？", "此刻真的需要看视频吗"),
)


def quiz_good(q1: bool, q2: bool, q3: bool) -> bool:
    """「是、是、否」= 今天可以安心收工；其余组合页面会劝“再给我 5 分钟”。"""
    return bool(q1) and bool(q2) and not bool(q3)


class QuitGate:
    """三个问题必须全部作答才允许退出；未答完则一直阻断。"""

    def __init__(self, questions: tuple[Question, ...] = QUESTIONS) -> None:
        self.questions = questions
        self.answers: dict[str, str] = {}

    def answer(self, qid: str, value: str) -> None:
        if qid not in {q.id for q in self.questions}:
            raise KeyError(f"未知问题：{qid}")
        if value not in ANSWER_VALUES:
            raise ValueError(f"非法答案：{value}")
        self.answers[qid] = value

    def reset(self) -> None:
        self.answers.clear()

    def missing(self) -> list[Question]:
        return [q for q in self.questions if q.id not in self.answers]

    @property
    def is_complete(self) -> bool:
        return len(self.answers) == len(self.questions)

    def can_quit(self) -> tuple[bool, str]:
        if self.is_complete:
            return True, "三个问题已全部作答"
        n = len(self.answers)
        return False, f"还有 {len(self.questions) - n} 个问题未作答（已答 {n}/{len(self.questions)}），不能退出"

    def records(self) -> list[dict]:
        """按问题顺序输出落盘记录。"""
        return [
            {"question_id": q.id, "question": q.text, "answer": self.answers[q.id], "answer_label": ANSWER_LABELS[self.answers[q.id]]}
            for q in self.questions
            if q.id in self.answers
        ]
