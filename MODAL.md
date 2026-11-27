# Running the pipeline on Modal

Everything (all three channels: Shorts, long videos, daily images, comment replies) runs in the Modal app
`ai-news-pipeline` (`modal_app.py`). GitHub Actions, cron-job.org and GitHub release hosting are no longer used.

## 1. Add the API keys (once)

Modal dashboard → Secrets → **ai-news** → Edit. Delete `PLACEHOLDER` and add each key you use:

| Key | Where to get it |
|---|---|
| `ZERNIO_API_KEY` | Zernio workspace 1 (main channel) → API keys |
| `ZERNIO_TWO_API_KEY` | Zernio workspace 2 (AI for Kids, AI for Normal People) → API keys |
| `BUFFER_API_KEY` | Buffer → API (LinkedIn, TikTok of the main channel) |
| `SUPABASE_URL`, `SUPABASE_SECRET_KEY` | Supabase project → Settings → API |
| `GEMMINI_API` | Google AI Studio → API key (free tier) |
| `GROQ_API` | console.groq.com → API keys (free tier) |
| `REPLICATE_API_KEY` | replicate.com → Account → API tokens |
| `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`, `YOUTUBE_REFRESH_TOKEN` | main channel, see step 2 |
| `YOUTUBE_CLIENT_ID_KIDS`, `YOUTUBE_CLIENT_SECRET_KIDS`, `YOUTUBE_REFRESH_TOKEN_KIDS` | AI for Kids, step 2 |
| `YOUTUBE_CLIENT_ID_EVERYDAY`, `YOUTUBE_CLIENT_SECRET_EVERYDAY`, `YOUTUBE_REFRESH_TOKEN_EVERYDAY` | AI for Normal People, step 2 |
| `ANTHROPIC_API_KEY` | optional (only with API credit) |

`GITHUB_TOKEN` is not needed: GitHub's public API is used without a login (lower rate, cached).

## 2. YouTube logins (the old tokens were stored only in GitHub)

The client id and secret are in `client_secret.json` (`installed.client_id`, `installed.client_secret`). For each
channel, run and pick that channel on Google's screen; the refresh token is printed once, paste it into the secret:

```
python tools/youtube_auth.py client_secret.json --print
python tools/youtube_auth.py client_secret.json --channel kids --print
python tools/youtube_auth.py client_secret.json --channel everyday --print
```

## 3. Deploy

```
modal deploy modal_app.py
```

The schedules start right away (UTC): engage every 30 min, collect hourly, research every 4 h, produce at
05/08/11/14/17:05, analyze at 06:30.

Run one stage now: `modal run modal_app.py::stage --name zernio` (read-only account and model check).
