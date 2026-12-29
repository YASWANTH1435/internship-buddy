"""Shared daily job and saved-job reminder orchestration."""

from __future__ import annotations

import inspect
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from job_memory import JobMemory


INDIA_TZ = ZoneInfo("Asia/Kolkata")
Agent = Callable[[str], Any | Awaitable[Any]]
DailySender = Callable[[str, str, list[dict[str, Any]]], Any | Awaitable[Any]]
FollowupSender = Callable[[dict[str, Any]], Any | Awaitable[Any]]


async def _call(function: Callable, *args: Any) -> Any:
    result = function(*args)
    return await result if inspect.isawaitable(result) else result


async def run_daily_batch(
    memory: JobMemory,
    agent: Agent,
    send_daily: DailySender,
    *,
    user_ids: list[str] | None = None,
    now: datetime | None = None,
) -> None:
    """Run once for each completed profile, sending and recording each user's jobs."""
    current = now or datetime.now(INDIA_TZ)
    stamp = current.astimezone(INDIA_TZ).isoformat(timespec="seconds")
    ids = user_ids if user_ids is not None else memory.list_user_ids(completed_only=True)
    print(f"Daily job run started at {stamp}; users={len(ids)}", flush=True)
    for uid in ids:
        try:
            text, proposed_jobs = await _call(agent, str(uid))
            sent_before = memory.sent_job_ids(uid)
            fresh_jobs: list[dict[str, Any]] = []
            seen_ids = set(sent_before)
            for job in proposed_jobs:
                job_id = str(job.get("id", ""))
                memory_id = f"adzuna:{job_id}"
                if not job_id or memory_id in seen_ids:
                    continue
                seen_ids.add(memory_id)
                fresh_jobs.append(job)
                if len(fresh_jobs) == 6:
                    break
            await _call(send_daily, str(uid), text, fresh_jobs)
            for job in fresh_jobs:
                memory.record_sent(uid, f"adzuna:{job['id']}", job.get("title", ""))
            print(f"Daily job run user={uid} status=ok jobs={len(fresh_jobs)}", flush=True)
        except Exception as exc:
            print(f"Daily job run user={uid} status=error error={exc}", flush=True)
    print(f"Daily job run finished at {stamp}", flush=True)


async def run_due_followups(
    memory: JobMemory,
    send_followup: FollowupSender,
    *,
    now: datetime | None = None,
) -> int:
    """Send the two-day saved-job question and mark each reminder after delivery."""
    current = now or datetime.now(INDIA_TZ)
    due = memory.due_saved_jobs(current)
    print(
        f"Saved-job follow-up check at {current.astimezone(INDIA_TZ).isoformat(timespec='seconds')}; due={len(due)}",
        flush=True,
    )
    for saved in due:
        try:
            await _call(send_followup, saved)
            memory.mark_followup_sent(saved["user_id"], saved["job_id"])
            print(
                f"Saved-job follow-up user={saved['user_id']} job={saved['job_id']} status=sent",
                flush=True,
            )
        except Exception as exc:
            print(
                f"Saved-job follow-up user={saved['user_id']} job={saved['job_id']} status=error error={exc}",
                flush=True,
            )
    print("Saved-job follow-up check finished", flush=True)
    return len(due)
