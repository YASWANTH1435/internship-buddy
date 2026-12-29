"""Telegram entry point and local fake-transport simulation for Internship Buddy."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import sys
import tempfile
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from docx import Document
from pypdf import PdfReader
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from brain import handle_message
from job_memory import JobMemory, Prompt
from job_tools import adzuna_jobs, job_posted_timestamp
from scheduled import INDIA_TZ, run_daily_batch, run_due_followups


logger = logging.getLogger(__name__)


def _project_settings() -> dict[str, str]:
    values = dotenv_values(Path(__file__).with_name(".env"))
    settings = {key: str(value) for key, value in values.items() if value is not None}
    settings.update({key: value for key, value in os.environ.items() if value})
    return settings


def _prompt_text(prompt: Prompt) -> str:
    if prompt.choices:
        return prompt.text + "\n\nChoose: " + " / ".join(prompt.choices)
    return prompt.text


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    memory: JobMemory = context.application.bot_data["memory"]
    prompt = memory.start(uid)
    await update.effective_message.reply_text(_prompt_text(prompt))


async def update_profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    memory: JobMemory = context.application.bot_data["memory"]
    prompt = memory.restart_onboarding(uid)
    await update.effective_message.reply_text(_prompt_text(prompt))


def _extract_resume(data: bytes, suffix: str) -> str:
    if suffix == ".pdf":
        reader = PdfReader(io.BytesIO(data))
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    if suffix == ".docx":
        document = Document(io.BytesIO(data))
        parts = [paragraph.text for paragraph in document.paragraphs]
        parts.extend(cell.text for table in document.tables for row in table.rows for cell in row.cells)
        return "\n".join(parts)
    raise ValueError("Please upload your resume as a PDF or DOCX file.")


async def on_resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    document = message.document
    uid = update.effective_user.id
    memory: JobMemory = context.application.bot_data["memory"]
    snapshot = memory.snapshot(uid)
    if not snapshot:
        prompt = memory.start(uid)
        snapshot = memory.snapshot(uid)
    if snapshot["profile"]["onboarding_complete"] or snapshot["profile"]["onboarding_step"] != 0:
        await message.reply_text("Your resume is only needed during setup. Use /update_profile to upload a new one.")
        return
    suffix = Path(document.file_name or "").suffix.casefold()
    if suffix not in {".pdf", ".docx"}:
        await message.reply_text("Please upload a PDF or DOCX resume.")
        return
    if document.file_size and document.file_size > 5 * 1024 * 1024:
        await message.reply_text("That file is over 5 MB. Please upload a smaller resume file.")
        return
    try:
        telegram_file = await context.bot.get_file(document.file_id)
        content = bytes(await telegram_file.download_as_bytearray())
        resume_text = await asyncio.to_thread(_extract_resume, content, suffix)
        prompt = memory.save_resume(uid, resume_text)
    except (ValueError, KeyError) as exc:
        await message.reply_text(str(exc))
        return
    except Exception:
        await message.reply_text("I couldn't read that resume. Please try a text-based PDF or DOCX file.")
        return
    await message.reply_text("I scanned the resume text. " + _prompt_text(prompt))


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    message = update.effective_message.text or ""
    memory: JobMemory = context.application.bot_data["memory"]
    snapshot = memory.snapshot(uid)
    if not snapshot:
        prompt = memory.start(uid)
        await update.effective_message.reply_text(_prompt_text(prompt))
        return
    profile = snapshot["profile"]
    if not profile["onboarding_complete"]:
        try:
            prompt = memory.answer(uid, message)
        except ValueError as exc:
            await update.effective_message.reply_text(str(exc))
            return
        await update.effective_message.reply_text(_prompt_text(prompt))
        return
    try:
        answer = await asyncio.to_thread(handle_message, uid, message, memory=memory)
    except Exception:
        logger.exception("Chat request failed for Telegram user %s", uid)
        await update.effective_message.reply_text(
            "I couldn't complete that request right now. Please check the bot terminal for the error and try again."
        )
        return
    await update.effective_message.reply_text(answer[:4096])


async def save_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    job_id = query.data.removeprefix("save|")
    memory: JobMemory = context.application.bot_data["memory"]
    snapshot = memory.snapshot(uid) or {}
    title = next(
        (
            job.get("title", "")
            for job in snapshot.get("sent_jobs", [])
            if job.get("job_id") == f"adzuna:{job_id}"
        ),
        "",
    )
    memory.save_job(uid, f"adzuna:{job_id}", title)
    await query.edit_message_reply_markup(reply_markup=None)
    await query.message.reply_text(f"Saved: {title or 'this job'}")


async def application_answer_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    _prefix, answer_code, job_id = query.data.split("|", 2)
    answer = "Yes, applied" if answer_code == "yes" else "Not yet"
    memory: JobMemory = context.application.bot_data["memory"]
    updated = memory.answer_application(uid, job_id, answer)
    await query.edit_message_text(
        "Thanks, I saved your answer." if updated else "I couldn't find that saved job."
    )


async def _daily_agent(
    user_id: str,
    memory: JobMemory,
    *,
    client: Any | None = None,
    tool_executor: Any | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    jobs: list[dict[str, Any]] = []

    def collect(result: dict[str, Any]) -> None:
        jobs.extend(result.get("jobs", []))

    prompt = (
        "Find up to 5 new jobs for me today using my saved profile. Search for no more than 5, "
        "skip any jobs previously sent to me, and give each result's exact title, company, apply URL, "
        "and one short reason it matches my skills. If no new jobs are found, say that clearly."
    )
    answer = await asyncio.to_thread(
        handle_message,
        user_id,
        prompt,
        memory=memory,
        max_search_limit=5,
        record_search_results=False,
        on_search_results=collect,
        client=client,
        tool_executor=tool_executor,
    )
    return answer, jobs


def _daily_search_specs(profile: dict[str, Any]) -> list[tuple[str, str, str, str]]:
    resume_text = " ".join(str(profile.get(key) or "") for key in ("skills", "resume_text")).casefold()
    role_patterns = (
        ("python", r"\bpython\b"),
        ("machine learning", r"machine[ -]learning|\bml\b"),
        ("ai", r"\bai\b|artificial intelligence|genai|\bllm\b"),
        ("data analyst", r"data science|data analyst|data analytics|\bsql\b"),
        ("java", r"\bjava\b"),
        ("web developer", r"javascript|\breact\b|\bhtml\b|\bcss\b"),
    )
    keywords = [name for name, pattern in role_patterns if re.search(pattern, resume_text)][:3]
    if not keywords:
        keywords = ["software developer"]

    preference = str(profile.get("job_type_pref") or profile.get("job_type") or "Both")
    if preference == "Internship":
        job_types = ("Internship",)
    elif preference == "Full-time":
        job_types = ("Full-time",)
    else:
        job_types = ("Internship", "Full-time")
    work_mode = str(profile.get("work_mode") or "Both")
    resume_location = str(profile.get("city") or "")
    if not resume_location:
        for city in (
            "Bangalore", "Bengaluru", "Hyderabad", "Chennai", "Mumbai", "Delhi",
            "Pune", "Kolkata", "Gurugram", "Gurgaon", "Noida", "Ahmedabad", "Jaipur", "Kochi",
        ):
            if re.search(rf"\b{re.escape(city)}\b", resume_text, re.IGNORECASE):
                resume_location = "Bangalore" if city == "Bengaluru" else city
                break
    city = resume_location or "India"

    specs = []
    for job_type in job_types:
        for keyword in keywords:
            if job_type == "Internship":
                query = f"{keyword} intern"
            elif keyword == "machine learning":
                query = "machine learning engineer"
            elif keyword == "data analyst":
                query = "data analyst"
            elif keyword == "web developer":
                query = "web developer"
            else:
                query = f"{keyword} developer"
            specs.append((query, city, job_type, work_mode))
    return specs


async def _send_daily(context: ContextTypes.DEFAULT_TYPE, uid: str, text: str, jobs: list[dict[str, Any]]) -> None:
    rows = [
        [InlineKeyboardButton(f"Save: {job.get('title', 'job')[:32]}", callback_data=f"save|{job['id']}")]
        for job in jobs
        if job.get("id") and len(f"save|{job['id']}") <= 64
    ]
    await context.bot.send_message(
        chat_id=int(uid),
        text=(text or "I couldn't find any new jobs today.")[:4096],
        reply_markup=InlineKeyboardMarkup(rows) if rows else None,
    )


async def daily_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    memory: JobMemory = context.application.bot_data["memory"]
    now = datetime.now(INDIA_TZ)
    stamp = now.isoformat(timespec="seconds")
    user_specs: dict[str, list[tuple[str, str, str, str]]] = {}
    all_specs: dict[tuple[str, str, str, str], None] = {}
    for uid in memory.list_user_ids(completed_only=True):
        snapshot = memory.snapshot(uid) or {}
        profile = snapshot.get("profile") or {}
        specs = _daily_search_specs(profile)
        user_specs[uid] = specs
        for spec in specs:
            all_specs[spec] = None

    print(f"Daily cached job run started at {stamp}; users={len(user_specs)} unique_searches={len(all_specs)}", flush=True)
    cache: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    cache_errors: dict[tuple[str, str, str, str], str] = {}
    for spec in all_specs:
        try:
            cache[spec] = await asyncio.to_thread(adzuna_jobs, *spec)
        except Exception as exc:
            cache[spec] = []
            cache_errors[spec] = str(exc)
            print(f"Daily Adzuna search failed query={spec[0]!r} error={exc}", flush=True)

    for uid, specs in user_specs.items():
        sent_before = memory.sent_job_ids(uid)
        seen_ids = set(sent_before)
        seen_urls: set[str] = set()
        picked: list[dict[str, Any]] = []
        for spec in specs:
            for job in cache.get(spec, []):
                memory_id = f"adzuna:{job['id']}"
                if memory_id in seen_ids or job["url"] in seen_urls:
                    continue
                seen_ids.add(memory_id)
                seen_urls.add(job["url"])
                picked.append(job)
        picked.sort(key=job_posted_timestamp, reverse=True)
        picked = picked[:6]
        user_errors = [cache_errors[spec] for spec in specs if spec in cache_errors]
        if picked:
            text = "\n\n".join(
                f"{index}. {job['title']} — {job['company']} ({job['location']})\n{job['url']}"
                for index, job in enumerate(picked, start=1)
            )
            if user_errors:
                text += "\n\nSome of today's keyword searches could not be completed."
        elif user_errors:
            text = "I couldn't complete today's job search because Adzuna was unavailable. Please check the bot terminal and try again later."
        else:
            text = "I couldn't find any new jobs matching your saved resume and preferences today."
        try:
            await _send_daily(context, uid, text, picked)
            for job in picked:
                memory.record_sent(uid, f"adzuna:{job['id']}", job.get("title", ""))
            print(f"Daily cached job run user={uid} status=ok jobs={len(picked)}", flush=True)
        except Exception as exc:
            print(f"Daily cached job run user={uid} status=error error={exc}", flush=True)
    print(f"Daily cached job run finished at {stamp}", flush=True)


async def saved_job_followups(context: ContextTypes.DEFAULT_TYPE) -> None:
    memory: JobMemory = context.application.bot_data["memory"]

    async def sender(saved: dict[str, Any]) -> None:
        title = saved.get("title") or "this job"
        keyboard = InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("Yes, applied", callback_data=f"answer|yes|{saved['job_id']}"),
                InlineKeyboardButton("Not yet", callback_data=f"answer|no|{saved['job_id']}"),
            ]]
        )
        await context.bot.send_message(
            chat_id=int(saved["user_id"]),
            text=f"Apply chesara?\n{title}",
            reply_markup=keyboard,
        )

    await run_due_followups(memory, sender)


def create_application(memory: JobMemory | None = None) -> Application:
    token = _project_settings().get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing from the project's .env file.")
    app = Application.builder().token(token).build()
    database = _project_settings().get("JOB_MEMORY_DB", "job_memory.sqlite3")
    app.bot_data["memory"] = memory or JobMemory(database)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("update_profile", update_profile))
    app.add_handler(CallbackQueryHandler(save_callback, pattern=r"^save\|"))
    app.add_handler(CallbackQueryHandler(application_answer_callback, pattern=r"^answer\|"))
    app.add_handler(MessageHandler(filters.Document.ALL, on_resume))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.job_queue.run_daily(daily_job, time=time(7, 0, tzinfo=INDIA_TZ), name="daily-jobs-india")
    app.job_queue.run_repeating(saved_job_followups, interval=60, first=5, name="saved-job-followups")
    return app


class FakeClock:
    def __init__(self, current: datetime) -> None:
        self.current = current.astimezone(INDIA_TZ)

    def now(self) -> datetime:
        return self.current

    def jump_to_7_am(self) -> None:
        target = self.current.replace(hour=7, minute=0, second=0, microsecond=0)
        if target <= self.current:
            target += timedelta(days=1)
        self.current = target

    def advance(self, delta: timedelta) -> None:
        self.current += delta


class FakeCodex:
    """Fake Responses API client and tool executor for an offline agent-loop run."""

    SAMPLE_JOBS = [
        {"id": "demo-101", "title": "Python Intern", "company": "Sample Labs", "url": "https://example.com/jobs/101"},
        {"id": "demo-102", "title": "Data Analyst Intern", "company": "Example Analytics", "url": "https://example.com/jobs/102"},
        {"id": "demo-103", "title": "Backend Developer Trainee", "company": "Demo Tech", "url": "https://example.com/jobs/103"},
        {"id": "demo-104", "title": "QA Intern", "company": "Practice Systems", "url": "https://example.com/jobs/104"},
        {"id": "demo-105", "title": "Junior Automation Engineer", "company": "MockWorks", "url": "https://example.com/jobs/105"},
    ]

    def __init__(self) -> None:
        self.responses = self
        self.calls = 0

    def create(self, **_kwargs: Any) -> Any:
        self.calls += 1
        if self.calls % 2 == 1:
            return FakeResponse(
                output=[
                    FakeFunctionCall(
                        name="search_jobs",
                        arguments='{"skills":"Python, SQL","city":"Hyderabad","job_type":"Internship","remote_ok":true,"limit":5}',
                        call_id=f"fake-call-{self.calls}",
                    )
                ]
            )
        text = "Today's sample matches from the fake tool:\n" + "\n".join(
            f"{i}. {job['title']} | {job['company']} | {job['url']} | Matches the saved skills profile."
            for i, job in enumerate(self.SAMPLE_JOBS, 1)
        )
        return FakeResponse(output=[], output_text=text)

    def execute_tool(
        self,
        name: str,
        _arguments: dict[str, Any],
        user_id: str,
        _memory: JobMemory,
    ) -> dict[str, Any]:
        print(f"Fake Codex tool call for user={user_id}: {name}", flush=True)
        if name != "search_jobs":
            return {"error": f"Unsupported fake tool: {name}"}
        return {
            "source": "Fake sample jobs",
            "count": len(self.SAMPLE_JOBS),
            "jobs": [dict(job) for job in self.SAMPLE_JOBS],
        }


class FakeFunctionCall:
    def __init__(self, *, name: str, arguments: str, call_id: str) -> None:
        self.type = "function_call"
        self.name = name
        self.arguments = arguments
        self.call_id = call_id

    def model_dump(self) -> dict[str, str]:
        return {
            "type": self.type,
            "name": self.name,
            "arguments": self.arguments,
            "call_id": self.call_id,
        }


class FakeResponse:
    def __init__(self, *, output: list[Any], output_text: str = "") -> None:
        self.output = output
        self.output_text = output_text


class FakeTelegram:
    def __init__(self) -> None:
        self.daily_messages: list[tuple[str, str, list[dict[str, Any]]]] = []
        self.followups: list[dict[str, Any]] = []

    async def send_daily(self, uid: str, text: str, jobs: list[dict[str, Any]]) -> None:
        self.daily_messages.append((uid, text, jobs))
        print(f"Fake Telegram daily message -> user={uid}; jobs={len(jobs)}", flush=True)

    async def send_followup(self, saved: dict[str, Any]) -> None:
        self.followups.append(saved)
        print(
            f"Fake Telegram follow-up -> user={saved['user_id']}: Apply chesara? [Yes, applied] [Not yet]",
            flush=True,
        )


async def run_test_mode() -> None:
    with tempfile.TemporaryDirectory(prefix="internship-buddy-") as temp_dir:
        clock = FakeClock(datetime(2026, 12, 25, 6, 59, tzinfo=INDIA_TZ))
        memory = JobMemory(Path(temp_dir) / "demo.sqlite3", clock=clock.now)
        for uid in ("demo-user-1", "demo-user-2"):
            memory.start(uid)
            for value in ("Python, SQL, communication", "Hyderabad", "Yes", "Internship"):
                memory.answer(uid, value)

        fake_codex = FakeCodex()
        fake_telegram = FakeTelegram()
        clock.jump_to_7_am()
        print(f"Fake clock jumped to {clock.now().isoformat()}", flush=True)

        async def fake_agent(uid: str):
            return await _daily_agent(
                uid,
                memory,
                client=fake_codex,
                tool_executor=fake_codex.execute_tool,
            )

        await run_daily_batch(
            memory,
            fake_agent,
            fake_telegram.send_daily,
            now=clock.now(),
        )

        first_uid, _text, first_jobs = fake_telegram.daily_messages[0]
        memory.save_job(first_uid, f"adzuna:{first_jobs[0]['id']}", first_jobs[0]["title"])
        clock.advance(timedelta(days=2))
        await run_due_followups(memory, fake_telegram.send_followup, now=clock.now())
        memory.answer_application(first_uid, f"adzuna:{first_jobs[0]['id']}", "Not yet")
        saved = memory.snapshot(first_uid)["saved_jobs"][0]
        print(f"Fake answer stored: {saved['applied_answer']}", flush=True)


def main() -> None:
    if "--test-mode" in sys.argv:
        asyncio.run(run_test_mode())
        return
    create_application().run_polling()


if __name__ == "__main__":
    main()
