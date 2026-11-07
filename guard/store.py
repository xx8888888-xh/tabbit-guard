"""本地落盘：事件日志（JSONL）、当日汇总、运行状态。全部本地，不联网。"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

ANSWER_LABELS = {"yes": "是", "no": "还没有"}


def local_date(ts: float | None = None) -> str:
    """本地日期。验收脚本可用 TABBIT_GUARD_FAKE_DATE 把“今天”钉住，避免跨零点抖动。"""
    fake = os.environ.get("TABBIT_GUARD_FAKE_DATE")
    if fake:
        return fake
    return time.strftime("%Y-%m-%d", time.localtime(ts if ts is not None else time.time()))


def human_duration(seconds: float) -> str:
    """把秒数写成中文时长，例如 “1 小时 08 分”“23 分钟”“不足 1 分钟”。"""
    s = int(round(max(0.0, seconds)))
    if s < 60:
        return "不足 1 分钟" if s > 0 else "0 分钟"
    h, rem = divmod(s, 3600)
    m, _ = divmod(rem, 60)
    if h:
        return f"{h} 小时 {m:02d} 分"
    return f"{m} 分钟"


def mmss(seconds: float) -> str:
    s = int(round(max(0.0, seconds)))
    return f"{s // 60:02d}:{s % 60:02d}"


@dataclass
class Summary:
    date: str
    watched_sec: float = 0.0
    interrupts: int = 0
    extends: int = 0
    extend_min: int = 0
    study_count: int = 0
    sessions: int = 0
    answers: list[dict] = field(default_factory=list)
    first_ts: float | None = None
    last_ts: float | None = None

    @property
    def watched_text(self) -> str:
        return human_duration(self.watched_sec)

    def to_dict(self) -> dict:
        d = {
            "date": self.date,
            "watched_seconds": round(self.watched_sec, 1),
            "watched_text": self.watched_text,
            "interrupts": self.interrupts,
            "extends": self.extends,
            "extend_minutes": self.extend_min,
            "study_count": self.study_count,
            "sessions": self.sessions,
            "answers": self.answers,
        }
        return d


class Store:
    def __init__(self, data_dir: Path) -> None:
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.dir / "events.jsonl"
        self.state_path = self.dir / "state.json"
        self.config_path = self.dir / "config.json"

    # -------------------------------------------------------------- events
    def log(self, event_type: str, ts: float | None = None, **fields) -> dict:
        now = time.time() if ts is None else float(ts)
        evt = {
            "ts": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
            "epoch": now,
            "date": local_date(now),
            "type": event_type,
        }
        evt.update(fields)
        with self.events_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(evt, ensure_ascii=False) + "\n")
        return evt

    def read_events(self, date: str | None = None, limit: int | None = None) -> list[dict]:
        if not self.events_path.exists():
            return []
        out: list[dict] = []
        with self.events_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if date is None or evt.get("date") == date:
                    out.append(evt)
        return out[-limit:] if limit else out

    def summary(self, date: str | None = None) -> Summary:
        date = date or local_date()
        s = Summary(date=date)
        for evt in self.read_events(date):
            t = evt.get("type")
            if t == "watch":
                s.watched_sec += float(evt.get("seconds", 0))
            elif t == "interrupt":
                s.interrupts += 1
            elif t == "extend":
                s.extends += 1
                s.extend_min += int(evt.get("minutes", 0))
            elif t == "study":
                s.study_count += 1
            elif t == "session_start":
                s.sessions += 1
            elif t == "answer":
                s.answers.append(
                    {
                        "time": evt.get("ts"),
                        "question_id": evt.get("question_id"),
                        "question": evt.get("question"),
                        "answer": evt.get("answer"),
                        "answer_label": ANSWER_LABELS.get(evt.get("answer", ""), evt.get("answer")),
                    }
                )
            ts = evt.get("epoch")
            if isinstance(ts, (int, float)):
                s.first_ts = ts if s.first_ts is None else min(s.first_ts, ts)
                s.last_ts = ts if s.last_ts is None else max(s.last_ts, ts)
        return s

    # ---------------------------------------------------------------- quiz
    @property
    def quiz_dir(self) -> Path:
        d = self.dir / "quiz"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def quiz_path(self, date: str | None = None) -> Path:
        return self.quiz_dir / f"{date or local_date()}.jsonl"

    def record_quiz(self, record: dict) -> Path:
        """三问答案按天一个 JSONL：时间、答案、当天累计观看时长、当天第几次打断。"""
        day = str(record.get("date") or local_date())
        now = time.time()
        rec = {
            "ts": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
            "tsMs": int(now * 1000),
            "date": day,
        }
        rec.update(record)
        rec["date"] = day
        path = self.quiz_dir / f"{day}.jsonl"
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return path

    def read_quiz(self, date: str | None = None) -> list[dict]:
        """读取当天的三问记录；强杀可能留下半截行，坏行跳过、不抛异常。"""
        path = self.quiz_dir / f"{date or local_date()}.jsonl"
        if not path.exists():
            return []
        out: list[dict] = []
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
        return out

    # --------------------------------------------------------------- state
    def save_state(self, blob: dict) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(blob, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def load_state(self) -> dict:
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def reset_all(self) -> None:
        for p in (self.events_path, self.state_path):
            try:
                p.unlink()
            except FileNotFoundError:
                pass

    def reset_today(self) -> None:
        """仅清除今天的事件（保留历史），用于验收/调试。"""
        if not self.events_path.exists():
            return
        today = local_date()
        kept = [e for e in self.read_events() if e.get("date") != today]
        with self.events_path.open("w", encoding="utf-8") as f:
            for e in kept:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")


def last_days_summary(store: Store, days: int = 7) -> list[tuple[str, Summary]]:
    out = []
    today = datetime.now()
    for i in range(days):
        d = (today - timedelta(days=i)).strftime("%Y-%m-%d")
        out.append((d, store.summary(d)))
    return out
