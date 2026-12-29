# Internship Buddy

A Python Telegram bot for Indian college students and freshers looking for jobs and internships.

## Project setup

1. Create and activate the virtual environment:

   ```powershell
   py -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

2. Install dependencies:

   ```powershell
   python -m pip install -r requirements.txt
   ```

3. Copy `.env.example` to `.env` and add your own `TELEGRAM_BOT_TOKEN`, either an `OPENAI_API_KEY` or an `OPENROUTER_API_KEY`, plus `ADZUNA_APP_ID` and `ADZUNA_APP_KEY`. OpenRouter keys are detected automatically and use `OPENROUTER_MODEL` (`openrouter/free` by default); OpenAI uses `OPENAI_MODEL` (`gpt-5.3-codex` by default).

The bot loads settings from `.env`; the file is excluded from Git. Start Telegram mode with `python app.py`.

## Deploy on Render

This project includes a `render.yaml` Blueprint for a continuously running background worker. The worker polls Telegram and runs the scheduled job searches. A 1 GB persistent disk stores the SQLite database at `/var/data/job_memory.sqlite3`.

1. Push this project to a GitHub or GitLab repository.
2. In Render, create a new Blueprint and select that repository.
3. Set `TELEGRAM_BOT_TOKEN`, one of `OPENAI_API_KEY` or `OPENROUTER_API_KEY`, and `ADZUNA_APP_ID` plus `ADZUNA_APP_KEY` as prompted by Render.
4. Deploy the `internship-buddy` worker. Render's paid Starter worker and persistent disk are required for continuous operation and durable SQLite storage.

The `.env` file and local SQLite database files are excluded from Git. Set credentials in Render's environment variables instead.

On `/start`, upload a text-based PDF or DOCX resume, then choose Remote, Hybrid, or Both and Internship,
Full-time, or Both. The bot stores extracted resume text in its local SQLite database; it does not keep the
uploaded file. Use `/update_profile` to replace the resume and answer the preferences again. Image-only
scanned PDFs are not supported because they need OCR.

## Daily jobs and saved-job reminders

- At 7:00 AM Asia/Kolkata, the bot runs the job search once for each completed user profile. It skips job IDs already sent to that user and adds a Save button to each result.
- Scheduled searches cache Adzuna results by keyword, city, job type, and work mode across users. Each user receives up to six unique matches for their saved role preference, newest first. Manual searches use four keywords per selected job type, so choosing Both can use up to eight of the 25 pending-activation test calls. The agent is limited to one search tool call per Telegram request.
- Job results are limited to postings marked fresher, entry-level, junior, trainee, intern, or up to one year of experience; postings that state a two-year-or-more requirement are excluded.
- Job searches include only advertisements posted in the last 30 days using Adzuna's `max_days_old` search parameter.
- Two days after a user saves a job, the bot asks `Apply chesara?` with `Yes, applied` and `Not yet` buttons. The selected answer is stored in SQLite.
- Each daily run and reminder check writes status lines to the terminal.

Run the full local simulation without Telegram or API calls:

```powershell
python app.py --test-mode
```

Test mode uses a fake clock, fake Telegram transport, fake Codex response, sample jobs, and a temporary SQLite database. It jumps to 7:00 AM, sends sample jobs to two demo users, advances two days, sends a follow-up, and stores a sample answer.
