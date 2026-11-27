# circle!krillion

A daily trivia game for the osu! community. Three open-ended questions a day, one attempt, and the rarer your answer compared with everyone else's, the more it scores. Unofficial fan project, **not affiliated with ppy / osu!**.

Stack: Django 5 · server-rendered pages + small vanilla JS · SQLite locally / Postgres in production · WhiteNoise · gunicorn · Dockerfile for Cloud Run.

## Run it locally (no osu! credentials needed)

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # DEBUG=1 and DEV_LOGIN=1 are on by default
python manage.py migrate
python manage.py seed_demo      # a few demo days of questions
python manage.py runserver
```

Open http://localhost:8000, click **Sign in**, then **Developer sign-in (local only)** to become a fake player (tick "admin" to get `/admin/`). Dev sign-in does not exist when `DEBUG` is off.

```bash
python manage.py test           # full suite
```

## Real osu! sign-in

1. On osu! go to *Settings → OAuth → New OAuth Application*.
2. Callback URL: `<SITE_URL>/auth/callback/` (e.g. `http://localhost:8000/auth/callback/`).
3. Put the id/secret in `.env` as `OSU_CLIENT_ID` / `OSU_CLIENT_SECRET`. The secret is only ever read server-side; the app requests the `identify` scope only and discards the token right after reading your profile.
4. Make yourself admin: add your osu! user id to `ADMIN_OSU_IDS`, or run `python manage.py make_admin <id or username>` after signing in once.


## Questions and review (Staff)

`/staff/` is a review queue: **Approve**, **Deny** or **Edit** each question, plus **New question**. Each question has an *answer pool* (`Answer | alias, alias`, one per line). Nobody sets rarities by hand. Approved questions with at least 3 answers are dropped into upcoming days automatically (3 per day). Player suggestions arrive in the same queue.

`python manage.py seed_questions` adds 50 ready-made questions (with big pools) as **pending**; add `--expand` to grow pools with the AI. `import_questions pack.json` is still there for bulk packs.

Only the owner (osu! id `9632648`, "soft kitten"; override with `OWNER_OSU_IDS`) sees **Team** to add or remove moderators.

## How scoring works

- Players never see their score while playing. Each answer is snapped to the closest answer in the pool; anything too far-fetched is rejected (up to `MAX_REJECTS` tries while the 45 s clock keeps running (it holds still while an answer is being checked)).
- When the day ends (12 am Eastern = 9 pm Pacific, set by `GAME_TIME_ZONE`) it is **settled** (`game/settlement.py`): answers are counted across all players, rarity tiers are worked out from how common each answer was, and an LLM pass (Groq via `LLM_*`) may nudge a tier by one step (falls back to plain rules without a key). Tiers and points: `game/tiers.py` (Miss 0 · Osu Chud 10 · Average Player 30 · Mechanically Gifted 60 · Genetics Abuser 85 · Gay 100). Max 300/day.
- Players then step through a question-by-question reveal on `/results/` (the avatar climbs for each question).
- Settling starts on its own at that moment (a once-a-minute check inside the server, plus the first visit afterwards), and can also be triggered explicitly: `python manage.py settle_day [--date YYYY-MM-DD] [--force] [--no-llm]`, or a scheduler hitting `/internal/settle/` with `Authorization: Bearer <SETTLE_TOKEN>` (set `SETTLE_TOKEN` in the environment).
- Matching (`game/matching.py`): case, accents, punctuation and spaces are ignored; aliases match; typos and near-misses snap to the closest answer; ties or weak matches are rejected.
- Timer: the server stamps `served_at` when a question is started and only accepts answers up to 45 s + 1.5 s network grace. Answers lock with a compare-and-set update, so replays and double submits are rejected.
- Leaderboards count settled days. Players can hide themselves in account settings.
## Deploy (Cloud Run example)

Needs Postgres (e.g. Cloud SQL) and these env vars: `SECRET_KEY`, `SITE_URL` (https), `DATABASE_URL`, `OSU_CLIENT_ID`, `OSU_CLIENT_SECRET`, `ADMIN_OSU_IDS`, plus optionally `ADMIN_URL`, `CONTACT_EMAIL`, `JURISDICTION`, `EFFECTIVE_DATE`. Keep the secrets in Secret Manager.

```bash
gcloud run deploy osu-krillion --source . --region <region> \
  --set-env-vars SITE_URL=https://your.domain,... --set-secrets SECRET_KEY=...,OSU_CLIENT_SECRET=...
```

`entrypoint.sh` runs migrations and `createcachetable` on start. The DB-backed cache is what makes rate limits shared across instances (for strict limits at scale use Redis). `TRUSTED_PROXY_COUNT` defaults to 1 (Cloud Run); raise it if you add a load balancer in front, or the per-IP limits will see the wrong address.

## Legal pages: read before launch

Privacy, Terms and Cookie pages are **plain-language templates for a small hobby site, not legal advice**. Fill the three highlighted placeholders (`CONTACT_EMAIL`, `JURISDICTION`, `EFFECTIVE_DATE` env vars; until set they show as yellow `[BRACKETED]` markers), then check: the USD $50 liability cap in the Terms, the "about 30 days" host log retention in the Privacy Policy (match your host's real setting), and that they describe your actual hosting provider.

## Font

Exo 2 (SIL OFL) is bundled and self-hosted as the free stand-in. **Torus** is licensed, so it isn't included: if you hold a licence, put the files in `static/fonts/`, copy `static/css/torus.css.example` to `torus.css`, and set `USE_TORUS=1`. Flags use the bundled Twemoji Country Flags font (CC-BY 4.0, credited in the footer). No Google Fonts or other third-party requests are made, other than avatars from `a.ppy.sh`.

## Security notes

CSRF on all POSTs · secure/HttpOnly/SameSite session cookies · HTTPS redirect + HSTS in production · strict CSP (no inline JS/CSS) · OAuth `state` check, open-redirect guard, profile fields validated · accepted answers and tiers never sent to the client before it answers · rate limits per user and per IP on game, login, suggestion, export and delete endpoints · no analytics or tracking (so the cookie notice is informational; if you add analytics later it must be opt-in).

Not included (ideas for later): an OG preview image for share links, email/Discord notifications, per-day question-quality stats in the admin.
