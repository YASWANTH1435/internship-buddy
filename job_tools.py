"""Model-callable tools for public job search and user job preferences.

Job discovery uses Adzuna's documented India search API only. Set
ADZUNA_APP_ID and ADZUNA_APP_KEY from https://developer.adzuna.com before
calling ``search_jobs``. No job-board pages are scraped.
"""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any

from dotenv import dotenv_values

from job_memory import JobMemory


TOOLS = [
    {
        "name": "search_jobs",
        "description": "Search public Adzuna India job listings across related keywords for the requested job type, merge duplicate apply URLs, and return up to six newest eligible jobs with apply links. Call this only once for each user request because it performs multiple API searches.",
        "input_schema": {
            "type": "object",
            "properties": {
                "skills": {"type": "string", "description": "Skills or job keywords, e.g. Python, data analyst."},
                "city": {"type": "string", "description": "Indian city, or Remote / India for remote searches."},
                "job_type": {"type": "string", "enum": ["Internship", "Full-time", "Any"]},
                "work_mode": {"type": "string", "enum": ["Remote", "Hybrid", "Both"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 6},
                "user_id": {"type": "string", "description": "Optional user ID; returned job IDs are recorded as sent in SQLite."},
            },
            "required": ["skills", "city", "job_type", "work_mode"],
        },
    },
    {
        "name": "read_job_page",
        "description": "Fetch one public job URL supplied by the user and return readable page text. Does not sign in or follow links.",
        "input_schema": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "The user's HTTP or HTTPS job link."}},
            "required": ["url"],
        },
    },
    {
        "name": "save_preference",
        "description": "Save a new job-search preference the user has stated, so future searches can use it.",
        "input_schema": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string"},
                "preference": {"type": "string", "description": "The preference in the user's own words."},
            },
            "required": ["user_id", "preference"],
        },
    },
]


def adzuna_jobs(
    what: str,
    where: str,
    job_type: str,
    work_mode: str,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Fetch one Adzuna keyword query and return normalized job records."""
    settings = dotenv_values(Path(__file__).with_name(".env"))
    app_id = os.getenv("ADZUNA_APP_ID") or str(settings.get("ADZUNA_APP_ID") or "")
    app_key = os.getenv("ADZUNA_APP_KEY") or str(settings.get("ADZUNA_APP_KEY") or "")
    if not app_id or not app_key:
        raise RuntimeError("Adzuna API credentials are not configured. Set ADZUNA_APP_ID and ADZUNA_APP_KEY.")
    limit = max(1, min(int(limit), 20))
    query_parts = [what.strip()]
    if work_mode != "Both":
        query_parts.append(work_mode.casefold())
    params = {
        "app_id": app_id,
        "app_key": app_key,
        "what": " ".join(part for part in query_parts if part),
        "where": where.strip() or "India",
        "results_per_page": str(limit),
        "sort_by": "date",
        "sort_dir": "down",
        "max_days_old": "30",
        "content-type": "application/json",
    }
    if job_type == "Full-time":
        params["full_time"] = "1"
    url = "https://api.adzuna.com/v1/api/jobs/in/search/1?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "JobSearchAssistant/1.0"})
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.loads(response.read(4_000_000).decode("utf-8"))
    results = payload.get("results", [])
    jobs = []
    filtered_out = 0
    for item in results:
        job_id = str(item.get("id", ""))
        apply_url = str(item.get("redirect_url", ""))
        if not job_id or not apply_url:
            continue
        job = {
            "id": job_id,
            "title": item.get("title", ""),
            "company": (item.get("company") or {}).get("display_name", ""),
            "location": (item.get("location") or {}).get("display_name", ""),
            "description": item.get("description", ""),
            "created": item.get("created", ""),
            "url": apply_url,
            "source": "Adzuna",
        }
        if not _is_entry_level_job(job, job_type):
            filtered_out += 1
            continue
        jobs.append(job)
    print(
        f"Adzuna search query={what!r} where={params['where']!r} job_type={job_type} "
        f"work_mode={work_mode} raw={len(results)} entry_level={len(jobs)} filtered_out={filtered_out}",
        flush=True,
    )
    return jobs


def _is_entry_level_job(job: dict[str, Any], job_type: str) -> bool:
    """Keep roles explicitly suitable for candidates with no more than one year."""
    title = str(job.get("title") or "")
    text = f"{title} {job.get('description') or ''}".casefold()
    if re.search(
        r"\b(?:at least|minimum(?: of)?|more than)\s*[2-9]\s*(?:years?|yrs?)\b|"
        r"\b(?:[2-9]|\d{2,})\s*(?:\+|(?:to|[-–])\s*\d{1,2}|or more)?\s*(?:years?|yrs?)\b",
        text,
    ):
        return False
    explicit_entry_level = re.search(
        r"\b(?:0\s*(?:-|to)\s*1\s*(?:years?|yrs?)|up to 1\s*(?:years?|yrs?)|"
        r"fresher|freshers|entry[- ]level|no (?:prior )?experience|recent graduate|junior|trainee)\b",
        text,
    )
    internship_title = job_type in {"Internship", "Any", "Both"} and re.search(r"\b(?:intern|internship)\b", title, re.IGNORECASE)
    return bool(explicit_entry_level or internship_title)


def job_posted_timestamp(job: dict[str, Any]) -> float:
    """Return an Adzuna posting timestamp for newest-first ordering."""
    value = str(job.get("created") or "")
    try:
        created = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return created.timestamp()
    except (ValueError, OverflowError):
        return 0.0


def search_jobs(
    skills: str,
    city: str,
    job_type: str,
    work_mode: str = "Both",
    limit: int = 10,
    user_id: str | None = None,
    *,
    memory: JobMemory | None = None,
    record_sent: bool = True,
) -> dict[str, Any]:
    """Search related keywords, deduplicate jobs, and optionally record them."""
    if job_type not in {"Internship", "Full-time", "Any", "Both"}:
        return {"error": "job_type must be Internship, Full-time, Both, or Any."}
    if work_mode not in {"Remote", "Hybrid", "Both"}:
        return {"error": "work_mode must be Remote, Hybrid, or Both."}
    limit = max(1, min(int(limit), 6))
    skill_terms = []
    for term in re.split(r"[,;/|\n]+", skills):
        cleaned = re.sub(r"\s+", " ", term).strip(" \t:-")
        if cleaned and cleaned.casefold() not in {value.casefold() for value in skill_terms}:
            skill_terms.append(cleaned)
        if len(skill_terms) == 2:
            break
    if not skill_terms:
        skill_terms = ["Python"]
    internship_queries = [f"{term} intern" for term in skill_terms] + ["AI intern", "machine learning intern"]
    full_time_queries = [
        f"{term} engineer" if any(word in term.casefold() for word in ("machine learning", "ai", "data")) else f"{term} developer"
        for term in skill_terms
    ] + ["AI developer", "machine learning engineer"]
    internship_queries = list(dict.fromkeys(query.casefold() for query in internship_queries))
    full_time_queries = list(dict.fromkeys(query.casefold() for query in full_time_queries))
    if job_type == "Internship":
        queries = internship_queries
    elif job_type == "Full-time":
        queries = full_time_queries
    else:
        queries = internship_queries + full_time_queries
    try:
        candidates = [job for query in queries for job in adzuna_jobs(query, city, job_type, work_mode)]
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, RuntimeError) as exc:
        return {"error": f"Job search request failed: {exc}"}
    prior_ids = memory.sent_job_ids(user_id) if memory is not None and user_id else set()
    seen_ids, seen_urls = set(prior_ids), set()
    jobs = []
    for job in candidates:
        memory_id = f"adzuna:{job['id']}"
        if memory_id in seen_ids or job["url"] in seen_urls:
            continue
        seen_ids.add(memory_id)
        seen_urls.add(job["url"])
        jobs.append(job)
    jobs.sort(key=job_posted_timestamp, reverse=True)
    jobs = jobs[:limit]
    if record_sent and user_id:
        job_memory = memory or JobMemory()
        for job in jobs:
            job_memory.record_sent(user_id, f"adzuna:{job['id']}", job["title"])
    return {"source": "Adzuna", "country": "India", "count": len(jobs), "jobs": jobs}


class _TextExtractor(HTMLParser):
    """Collect visible text and skip script/style/template contents."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.casefold() in {"script", "style", "noscript", "svg", "template"}:
            self.skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() in {"script", "style", "noscript", "svg", "template"} and self.skip_depth:
            self.skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self.skip_depth:
            text = re.sub(r"\s+", " ", data).strip()
            if text:
                self.parts.append(text)


def _public_http_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Provide a public HTTP or HTTPS URL without embedded credentials.")
    host = parsed.hostname.rstrip(".").casefold()
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        raise ValueError("Local network URLs cannot be opened.")
    try:
        addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            addresses = {ipaddress.ip_address(info[4][0]) for info in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)}
        except OSError as exc:
            raise ValueError("The host could not be resolved.") from exc
    if any(not address.is_global for address in addresses):
        raise ValueError("Only public internet URLs can be opened.")
    return urllib.parse.urlunsplit(parsed)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> urllib.request.Request:
        _public_http_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def read_job_page(url: str) -> dict[str, Any]:
    """Read visible text from one public page, with size, timeout, and SSRF limits."""
    try:
        safe_url = _public_http_url(url)
        opener = urllib.request.build_opener(_SafeRedirect())
        request = urllib.request.Request(safe_url, headers={"User-Agent": "JobSearchAssistant/1.0", "Accept": "text/html,application/xhtml+xml,text/plain"})
        with opener.open(request, timeout=12) as response:
            content_type = response.headers.get_content_type()
            if content_type not in {"text/html", "application/xhtml+xml", "text/plain"}:
                return {"url": response.geturl(), "error": f"Unsupported page type: {content_type}"}
            body = response.read(1_000_001)
            if len(body) > 1_000_000:
                return {"url": response.geturl(), "error": "Page is larger than the 1 MB reading limit."}
            text = body.decode(response.headers.get_content_charset() or "utf-8", errors="replace")
            if content_type != "text/plain":
                parser = _TextExtractor()
                parser.feed(text)
                text = "\n".join(parser.parts)
            return {"url": response.geturl(), "text": text[:30000]}
    except (ValueError, urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"url": url, "error": str(exc)}


def save_preference(user_id: str, preference: str, *, memory: JobMemory | None = None) -> dict[str, Any]:
    """Save one newly stated preference to the shared SQLite memory database."""
    try:
        (memory or JobMemory()).add_preference(user_id, preference)
    except (ValueError, TypeError) as exc:
        return {"saved": False, "error": str(exc)}
    return {"saved": True, "user_id": str(user_id), "preference": preference.strip()}
