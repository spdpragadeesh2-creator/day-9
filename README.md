# Daily Weather and News Mailer

Automated Python script that sends a formatted daily e-mail with live Coimbatore weather (via Open-Meteo), air quality, a 3-day outlook, next 12 hours forecast, and the top 2 international + top 2 Indian news headlines (via NewsAPI with public RSS fallback and optional Groq summaries).

## Project Structure

| File | Purpose |
|---|---|
| `weather.py` | Main automation script (Python standard library only, unattended execution) |
| `.github/workflows/weather.yml` | GitHub Actions workflow running daily at 07:00 AM IST |
| `.env.example` | Template for local testing; copy to `.env` and fill in values |
| `.gitignore` | Excludes `.env`, generated previews, and Python cache files from Git |
| `requirements.txt` | Dependency manifest for CI (`weather.py` uses Python stdlib only) |

## Local Installation & Setup

1. **Prerequisites**: Python 3.12 (or Python 3.9+ with `zoneinfo`).
2. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```
3. **Configure environment variables**:
   Copy `.env.example` to `.env` and fill in your values (never commit `.env`):
   ```bash
   cp .env.example .env
   ```

| Variable | Required | Description |
|---|---|---|
| `NEWS_API_KEY` | Recommended | NewsAPI key from https://newsapi.org (falls back to RSS if omitted) |
| `GROQ_API_KEY` | Optional | Groq API key for 1-2 sentence neutral news summaries |
| `GMAIL_ADDRESS` | Yes (to send) | Sender Gmail address |
| `GMAIL_APP_PASSWORD` | Yes (to send) | 16-character Google App Password (requires 2-Step Verification) |
| `RECEIVER_EMAIL` | Yes (to send) | Recipient e-mail address (or comma-separated list) |

4. **Test locally**:
   ```bash
   python weather.py --dry-run   # Generates weather_preview.html without sending email
   python weather.py             # Fetches data and sends the email via Gmail SMTP
   ```

## GitHub Actions Configuration

1. Open your GitHub repository **Settings > Secrets and variables > Actions**.
2. Add the repository secrets listed above (`NEWS_API_KEY`, `GROQ_API_KEY`, `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`, `RECEIVER_EMAIL`).
3. To run manually at any time, go to **Actions > Daily Weather and News Mail > Run workflow**.

## Scheduling Instructions

GitHub Actions `schedule` cron expressions always use **UTC** (`IST = UTC + 5:30`).

- Current schedule: `30 1 * * *` -> **01:30 UTC = 07:00 AM IST** every day.
- To change the time, subtract 5 hours 30 minutes from your desired IST time and update `.github/workflows/weather.yml`.
- Note: GitHub Actions scheduled workflows may start a few minutes late during peak UTC hours, and GitHub automatically disables scheduled workflows on repositories with no commit activity for 60 days.

## NewsAPI Plan Limitations

- **Free Developer Plan**: Limited to 100 requests/day and top headlines/articles with up to a 24-hour delay on some endpoints; intended for non-commercial / personal use.
- **Regional coverage**: Some country filters (such as `country=in`) can occasionally return `0` articles on NewsAPI's free tier. When that happens, `weather.py` automatically falls back to public RSS feeds (`The Hindu`, `Times of India`, `NDTV` for India; `BBC News`, `The Guardian`, `Al Jazeera` for international) so every daily e-mail still includes headlines.

## Location Customization

Default location is **Coimbatore, Tamil Nadu, India** (`11.0168, 76.9558`, `Asia/Kolkata`). Override via environment variables `LATITUDE`, `LONGITUDE`, `LOCATION_NAME`, and `TIMEZONE` or edit the defaults at the top of `weather.py`.
