"""SQLite-backed per-user memory and onboarding for a job matching bot.

This module is intentionally framework independent. A chat adapter can call
``start`` when it receives ``/start``, show the resume prompt, pass extracted
resume text to ``save_resume``, then pass preference replies to ``answer``.
Choice prompts expose button labels in the returned ``choices`` field.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional


@dataclass(frozen=True)
class Prompt:
    key: str
    text: str
    choices: tuple[str, ...] = ()
    complete: bool = False


class JobMemory:
    """Persistent memory for many users, separated by their external user ID."""

    QUESTIONS = (
        ("work_mode", "Which work setup do you prefer?", ("Remote", "Hybrid", "Both")),
        ("job_type_pref", "Which role type are you looking for?", ("Internship", "Full-time", "Both")),
    )

    def __init__(
        self,
        database: str | Path = "job_memory.sqlite3",
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.database = str(database)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        Path(self.database).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(
                """
                PRAGMA journal_mode = WAL;
                PRAGMA foreign_keys = ON;
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    skills TEXT,
                    resume_text TEXT,
                    city TEXT,
                    remote_ok INTEGER CHECK (remote_ok IN (0, 1)),
                    job_type TEXT CHECK (job_type IN ('Internship', 'Full-time')),
                    work_mode TEXT,
                    job_type_pref TEXT,
                    onboarding_step INTEGER NOT NULL DEFAULT 0,
                    onboarding_complete INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sent_jobs (
                    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                    job_id TEXT NOT NULL,
                    sent_at TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (user_id, job_id)
                );
                CREATE TABLE IF NOT EXISTS saved_jobs (
                    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                    job_id TEXT NOT NULL,
                    saved_at TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    followup_sent_at TEXT,
                    applied_answer TEXT CHECK (applied_answer IN ('Yes, applied', 'Not yet')),
                    answered_at TEXT,
                    PRIMARY KEY (user_id, job_id)
                );
                CREATE TABLE IF NOT EXISTS preferences (
                    preference_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                    preference TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS preferences_by_user ON preferences(user_id, created_at);
                """
            )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(saved_jobs)")}
            user_columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
            for name in ("resume_text", "work_mode", "job_type_pref"):
                if name not in user_columns:
                    conn.execute(f"ALTER TABLE users ADD COLUMN {name} TEXT")
            for name, definition in (
                ("title", "TEXT NOT NULL DEFAULT ''"),
            ):
                sent_columns = {row["name"] for row in conn.execute("PRAGMA table_info(sent_jobs)")}
                if name not in sent_columns:
                    conn.execute(f"ALTER TABLE sent_jobs ADD COLUMN {name} {definition}")
            for name, definition in (
                ("title", "TEXT NOT NULL DEFAULT ''"),
                ("followup_sent_at", "TEXT"),
                ("applied_answer", "TEXT"),
                ("answered_at", "TEXT"),
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE saved_jobs ADD COLUMN {name} {definition}")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.database, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _now(self) -> str:
        value = self.clock()
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat(timespec="seconds")

    def start(self, user_id: str | int) -> Prompt:
        """Start or resume onboarding and return exactly the next question."""
        uid = str(user_id)
        now = self._now()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO users (user_id, created_at, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET updated_at=excluded.updated_at",
                (uid, now, now),
            )
            row = conn.execute("SELECT onboarding_step, onboarding_complete FROM users WHERE user_id=?", (uid,)).fetchone()
        if row["onboarding_complete"]:
            return Prompt("complete", "Your profile is already set up. Tell me if you want to add a new job preference.", complete=True)
        if row["onboarding_step"] == 0:
            return Prompt("resume", "Please upload your resume as a PDF or DOCX file so I can read your skills and experience.")
        return self._prompt(row["onboarding_step"])

    def restart_onboarding(self, user_id: str | int) -> Prompt:
        """Clear the profile and begin onboarding again with a resume upload."""
        uid = str(user_id)
        now = self._now()
        with self._connect() as conn:
            self._ensure_user(conn, uid)
            conn.execute(
                "UPDATE users SET skills=NULL, resume_text=NULL, city=NULL, remote_ok=NULL, "
                "job_type=NULL, work_mode=NULL, job_type_pref=NULL, onboarding_step=0, "
                "onboarding_complete=0, updated_at=? WHERE user_id=?",
                (now, uid),
            )
        return Prompt("resume", "Please upload your resume as a PDF or DOCX file so I can read your skills and experience.")

    def save_resume(self, user_id: str | int, text: str) -> Prompt:
        """Save extracted resume text and advance to work preference questions."""
        uid, content = str(user_id), text.strip()[:30000]
        if not content:
            raise ValueError("I couldn't find readable text in that resume. Please upload a text-based PDF or DOCX file.")
        with self._connect() as conn:
            row = conn.execute("SELECT onboarding_step, onboarding_complete FROM users WHERE user_id=?", (uid,)).fetchone()
            if row is None:
                raise KeyError("User has not started onboarding; call start first")
            if row["onboarding_complete"] or row["onboarding_step"] != 0:
                return self.start(uid)
            conn.execute(
                "UPDATE users SET resume_text=?, onboarding_step=1, updated_at=? WHERE user_id=?",
                (content, self._now(), uid),
            )
        return self._prompt(1)

    @classmethod
    def _prompt(cls, step: int) -> Prompt:
        question_index = step - 1
        if question_index >= len(cls.QUESTIONS):
            return Prompt("complete", "Thanks, your profile is ready.", complete=True)
        key, text, choices = cls.QUESTIONS[question_index]
        return Prompt(key, text, choices)

    def answer(self, user_id: str | int, value: str) -> Prompt:
        """Save the current onboarding answer and return the next prompt.

        Choice answers are validated case-insensitively. Invalid input leaves
        the step unchanged and returns the same prompt.
        """
        uid = str(user_id)
        raw = value.strip()
        if not raw:
            raise ValueError("Answer cannot be empty")
        with self._connect() as conn:
            row = conn.execute("SELECT onboarding_step, onboarding_complete FROM users WHERE user_id=?", (uid,)).fetchone()
            if row is None:
                raise KeyError("User has not started onboarding; call start first")
            if row["onboarding_complete"]:
                return Prompt("complete", "Your profile is already set up. Tell me if you want to add a new job preference.", complete=True)
            step = row["onboarding_step"]
            question_index = step - 1
            if question_index < 0 or question_index >= len(self.QUESTIONS):
                return Prompt("resume", "Please upload your resume as a PDF or DOCX file.")
            key, _text, choices = self.QUESTIONS[question_index]
            if choices:
                match = next((choice for choice in choices if choice.casefold() == raw.casefold()), None)
                if match is None:
                    return self._prompt(step)
                raw = match
            next_step = step + 1
            column_value: object = raw
            conn.execute(
                f"UPDATE users SET {key}=?, onboarding_step=?, onboarding_complete=?, updated_at=? WHERE user_id=?",
                (column_value, next_step, int(next_step == len(self.QUESTIONS) + 1), self._now(), uid),
            )
        return self._prompt(next_step)

    def add_preference(self, user_id: str | int, preference: str) -> None:
        """Remember a new free-text preference the user mentions later."""
        uid, text = str(user_id), preference.strip()
        if not text:
            raise ValueError("Preference cannot be empty")
        with self._connect() as conn:
            self._ensure_user(conn, uid)
            conn.execute("INSERT INTO preferences(user_id, preference, created_at) VALUES (?, ?, ?)", (uid, text, self._now()))

    def record_sent(self, user_id: str | int, job_id: str | int, title: str = "") -> None:
        uid, jid = str(user_id), str(job_id)
        with self._connect() as conn:
            self._ensure_user(conn, uid)
            conn.execute(
                "INSERT OR IGNORE INTO sent_jobs(user_id, job_id, sent_at, title) VALUES (?, ?, ?, ?)",
                (uid, jid, self._now(), title),
            )

    def save_job(self, user_id: str | int, job_id: str | int, title: str = "") -> str:
        """Record a Save tap and return its UTC timestamp; repeated taps retain the original date."""
        uid, jid = str(user_id), str(job_id)
        with self._connect() as conn:
            self._ensure_user(conn, uid)
            conn.execute(
                "INSERT OR IGNORE INTO saved_jobs(user_id, job_id, saved_at, title) VALUES (?, ?, ?, ?)",
                (uid, jid, self._now(), title),
            )
            return conn.execute("SELECT saved_at FROM saved_jobs WHERE user_id=? AND job_id=?", (uid, jid)).fetchone()[0]

    def list_user_ids(self, *, completed_only: bool = True) -> list[str]:
        where = " WHERE onboarding_complete=1" if completed_only else ""
        with self._connect() as conn:
            return [row[0] for row in conn.execute("SELECT user_id FROM users" + where + " ORDER BY user_id")]

    def sent_job_ids(self, user_id: str | int) -> set[str]:
        with self._connect() as conn:
            return {
                row[0]
                for row in conn.execute("SELECT job_id FROM sent_jobs WHERE user_id=?", (str(user_id),))
            }

    def due_saved_jobs(self, now: datetime | None = None) -> list[dict]:
        current = now or self.clock()
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        cutoff = current.astimezone(timezone.utc).timestamp() - 2 * 24 * 60 * 60
        cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT user_id, job_id, title, saved_at FROM saved_jobs "
                "WHERE applied_answer IS NULL AND followup_sent_at IS NULL AND saved_at<=? "
                "ORDER BY saved_at, user_id",
                (cutoff_iso,),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_followup_sent(self, user_id: str | int, job_id: str | int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE saved_jobs SET followup_sent_at=? WHERE user_id=? AND job_id=? AND followup_sent_at IS NULL",
                (self._now(), str(user_id), str(job_id)),
            )

    def answer_application(self, user_id: str | int, job_id: str | int, answer: str) -> bool:
        if answer not in {"Yes, applied", "Not yet"}:
            raise ValueError("Unknown application answer")
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE saved_jobs SET applied_answer=?, answered_at=? WHERE user_id=? AND job_id=?",
                (answer, self._now(), str(user_id), str(job_id)),
            )
            return cursor.rowcount > 0

    def snapshot(self, user_id: str | int) -> Optional[dict]:
        """Return a user's profile and all remembered job/preference data."""
        uid = str(user_id)
        with self._connect() as conn:
            user = conn.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
            if user is None:
                return None
            sent = conn.execute("SELECT job_id, sent_at, title FROM sent_jobs WHERE user_id=? ORDER BY sent_at", (uid,)).fetchall()
            saved = conn.execute(
                "SELECT job_id, saved_at, title, followup_sent_at, applied_answer, answered_at "
                "FROM saved_jobs WHERE user_id=? ORDER BY saved_at",
                (uid,),
            ).fetchall()
            prefs = conn.execute("SELECT preference, created_at FROM preferences WHERE user_id=? ORDER BY preference_id", (uid,)).fetchall()
        profile = dict(user)
        if profile["remote_ok"] is not None:
            profile["remote_ok"] = bool(profile["remote_ok"])
        return {
            "profile": profile,
            "sent_jobs": [dict(row) for row in sent],
            "saved_jobs": [dict(row) for row in saved],
            "preferences": [dict(row) for row in prefs],
        }

    def _ensure_user(self, conn: sqlite3.Connection, uid: str) -> None:
        now = self._now()
        conn.execute("INSERT OR IGNORE INTO users(user_id, created_at, updated_at) VALUES (?, ?, ?)", (uid, now, now))
