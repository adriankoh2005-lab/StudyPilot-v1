# StudyPilot AI

StudyPilot AI is a Django web app that helps university students generate and manage weekly study schedules based on:
- Subject difficulty
- Assignment/exam deadlines
- Available study hours
- Weekly availability preferences

## Features
- User register/login/logout
- Subject and deadline input
- Preferred study start time selection
- Per-day study period selection (enable day + start/end time)
- AI-like weekly schedule generation
- Break insertion between study blocks
- Burnout warning detection
- Editable schedule + task completion tracking
- Manual task creation and notes
- History page with week-by-week records
- Progress page with completion and hours trends
- Notifications center for deadline reminders
- Smart rescheduling for missed tasks
- Focus timer with auto-logging into task actual duration
- Focus timer logs record used/total minutes (e.g., 18/25)
- Timetable regeneration lock until current week plan is deleted
- Busy period input (date + start/end time) that shifts study blocks without reducing total study hours
- Optional AI Assist mode for study recommendations (OpenAI/Anthropic/Gemini with fallback)
- Adaptive auto-tune that adjusts subject allocation using recent planned-vs-actual performance
- CSV export for full study history
- PDF export for weekly timetable
- ICS calendar export for weekly timetable
- Private calendar feed URL (Google/Outlook subscription) + ICS busy-time import
- Timetable version snapshots with one-click undo for latest change
- Dashboard with Chart.js analytics

## Tech Stack
- Python
- Django
- SQLite
- HTML/CSS/JavaScript
- Bootstrap
- Chart.js

## Run Locally
1. Open terminal in project folder:
   `C:\Users\USER\Documents\ai_study_planner`
2. Install dependencies:
   `python -m pip install django`
3. (Optional, for PDF export) install ReportLab:
   `python -m pip install reportlab`
4. Apply migrations:
   `python manage.py migrate`
5. Run server:
   `python manage.py runserver`
6. Open:
   `http://127.0.0.1:8000/`

## Useful Commands
- Run tests: `python manage.py test`
- Create admin user: `python manage.py createsuperuser`

## Optional AI Assist Setup
Set one or more API keys in your environment:
- `OPENAI_API_KEY` (optional model override: `OPENAI_MODEL`)
- `ANTHROPIC_API_KEY` (optional model override: `ANTHROPIC_MODEL`)
- `GEMINI_API_KEY` (optional model override: `GEMINI_MODEL`)

If no key is available or provider fails, the app automatically falls back to rule-based recommendations.

## Deployment Environment Variables
For production, set:
- `DJANGO_DEBUG=0`
- `DJANGO_SECRET_KEY=<long-random-secret>`
- `DJANGO_ALLOWED_HOSTS=<comma-separated-hosts>`

Optional hardening overrides:
- `DJANGO_SECURE_HSTS_SECONDS=31536000`
- `DJANGO_SECURE_SSL_REDIRECT=1`
