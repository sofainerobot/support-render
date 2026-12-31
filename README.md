# SUPPORT BOT @helply_support_bot — Render build

Same bot as ~/workspace/support-bot (OUSIM-style menu, FAQ, tickets,
AI answers Groq+Adaption race <5s, owner forward + reply/ban/info/
resolved buttons, 5-min inactivity auto-end), adapted for Render:
secrets from env vars only, health endpoint on $PORT, self keep-awake
ping every 30s (RENDER_EXTERNAL_URL). Without SUPPORT_BOT_TOKEN it
serves health only and does NOT poll (safe first deploy, no conflict
with the VM copy).

## Env vars (enter in Render dashboard ONLY, never in chat)
- SUPPORT_BOT_TOKEN — @helply_support_bot token from BotFather
- GROQ_API_KEY — Groq API key
- ADAPTION_API_KEY — Adaption Labs API key
- DATABASE_URL — optional free Postgres URL (state persistence)

## Switch-over (avoid token conflict: one poller only)
1. Create Render Web Service from this repo (free, Docker) in the
   sofainerobot@gmail.com account; deploy WITHOUT env vars first.
2. Enter GROQ_API_KEY + ADAPTION_API_KEY (+ DATABASE_URL if any).
3. Enter SUPPORT_BOT_TOKEN and deploy — at the same moment stop the
   VM copy (support-bot + support-bot-guard units) so only Render polls.
4. Verify: Render logs show "bot: helply_support_bot", send /start,
   FAQ tap, contact message -> AI answer + case number, owner forward.

Note: bot-status answers for other bots are honest "cannot verify"
from Render (no VM/systemd access); Q-MIN points defaults are the
2026-12-31 verified values (15/+1/+3/2), overridable via
QMIN_START_POINTS / QMIN_DAILY_POINTS / QMIN_REFERRAL_POINTS /
QMIN_QUESTION_COST env vars.
