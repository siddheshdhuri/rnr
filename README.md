# rnr

## MVP backend

The API accepts Telegram webhook updates only after validating
`TELEGRAM_WEBHOOK_SECRET`. It stores each update in PostgreSQL under a unique
`(provider, provider_event_id)` constraint and enqueues it in the `rnr` Redis
queue. Telegram retries are deduplicated; queue or database outages return a
retryable `503`. The worker resolves Telegram identities and creates the
initial profile/link rows. It replies to `/start`, `/help`, and other messages
through a PostgreSQL outbox, retrying failed Telegram sends. A completed
strength workout can be sent in one message, or users can `/startworkout` and
log sets as they train; `/endworkout` shows the complete review before saving,
and `/cancelworkout` discards an active session. Sets are extracted by the
DigitalOcean Agent endpoint; nothing is persisted as a workout until the final
confirmation. The private-chat `/workouts`
command shows recent confirmed sessions and their set details. The private-chat
`/summary` command reports workouts and sets for the last seven UTC calendar days,
compares them with the preceding seven days, and includes a text chart of workouts
per day, exercise-level set/rep/weight ranges, and conservative upper/lower body
set totals. Unrecognized exercise names are listed as unclassified.
Use `/routines` in a private chat to browse, start, or delete reusable workout
routines. Create one with, for example,
`/newroutine Upper body | Bench press: 3 x 8 @ 60 kg; Row: 3 x 10 @ 40 kg`.
Use `bodyweight` instead of a weight where appropriate; kg and lb are supported.
Alternatively, select Save routine in `/workouts` and name the selected confirmed
workout with `/saveroutine <name>` within 30 minutes. `/cancelroutine` cancels
that selection. Routines are limited to eight distinct exercises and 30 sets.

Starting a routine creates an independent live-session copy. Select an exercise,
then record its next set as planned, skip it, or log actual values using
`/set 8 100kg` (or a natural-language message). Extra sets are allowed.
To correct a completed set of the selected exercise, use `/editset 1 8 90kg`
(set number, reps, weight). `/session` reopens the current routine view. Only
completed sets appear in the final `/endworkout` preview, which still requires
confirmation. Session edits do not change the saved routine. Live sessions
expire after eight hours of inactivity; deleting a routine does not delete a
running copy or past workouts.

Standalone cardio is separate from strength sessions and does not change
workout-frequency counts. In a private chat, `/cardio treadmill 20 min 2 km`
creates a preview; confirm it before saving. Activity names can contain spaces,
and distance is optional, in `km` or `mi`. Durations are whole minutes from 1
to 1440; distance can be 0 to 10000 with up to three decimal places. An omitted
distance is not zero. No calories are estimated.

`/cardios` lists entries and IDs; `/cardios 2` shows the next page. Use
`/editcardio ID treadmill 25 min 3 km` to preview a full replacement, or use
the list's Delete button and confirm deletion. Canceling a preview changes
nothing; previews expire after 30 minutes. By default the saved time is shown
and explicitly marked as such, not assumed to be the activity time. To provide
an activity time, append `@YYYY-MM-DDTHH:MM`, for example
`/cardio walk 30 min @2026-03-08T09:30`. Times use the profile timezone,
must not be in the future, and require an offset when local time is ambiguous.
Edits preserve an existing activity time unless another time or `@saved` is
specified; `@saved` clears it and shows the original save time instead.

Fasting is an optional time log, not medical guidance. In a private chat,
`/startfast` starts a fast and `/endfast` completes it. Optionally, use
`/startfast 16` to start with a personal 16-hour goal, or `/fastgoal 16` to set
or change the active fast's goal. Goals use whole hours from 1 to 168; this
range is an input limit, not a recommendation. `/fastgoal clear` removes the
goal. There is no default, and the goal is stored only until the fast ends or
is deleted. Only one fast can be active at a time. `/fasts` lists the active
fast and recent completed fasts, with deletion requiring confirmation;
`/fasts 2` shows older entries.
To correct a time, copy the ID from `/fasts` and use
`/editfast ID YYYY-MM-DDTHH:MM` for an active fast or
`/editfast ID YYYY-MM-DDTHH:MM YYYY-MM-DDTHH:MM` for a completed fast.
Times are interpreted in the profile timezone (UTC if unset). Ambiguous
daylight-saving times must include the local UTC offset, for example
`2026-11-01T01:30-04:00` in America/New_York; nonexistent local times are
rejected. Times cannot be in the future, and an end cannot precede a start.
The tracker does not infer when eating occurred or claim to measure metabolic
stages from elapsed time. Fasting may not be suitable for everyone; consider
speaking to a clinician before fasting.

`/meal <food and amount>` requests approximate calories and macros from the configured LLM
adapter, then presents a Confirm/Cancel preview before saving. Ambiguous portions
ask for clarification; users can correct a pending preview with another `/meal`
command. Nutrition drafts are separate from workout drafts and expire after 30
minutes. Fiber is included in estimates. The private-chat `/nutrition` command
shows the user's local calendar day's meal list and estimated calorie, macro,
and fiber totals. Users can set an IANA timezone in a private chat with
`/timezone Europe/London`; `/timezone` reports the current setting. Users who
have not set one use UTC by default. Local day boundaries are converted to UTC
for database queries, including daylight-saving transitions, and meal times are
shown in the configured timezone.
The private-chat `/meals` command lists confirmed meals 10 at a time with
Older/Newer buttons. `/meals YYYY-MM-DD` filters by a local calendar date;
meals without a consumption time use their saved time. Edit and Delete actions
remain available on each page. Editing creates a temporary estimate preview and
does not change the saved meal until confirmation; the original logged time is
preserved. Deleting requires a second confirmation.
To reuse a confirmed meal, choose its Save button in `/meals`, then name the
copy with `/savemeal <name>` within 30 minutes. Names are unique per user
(case-insensitive); `/cancelsavemeal` cancels the selection. `/reusable` lists
named copies with Log and Delete buttons and pagination. Logging one uses its
stored estimates without an LLM request and shows a preview to confirm or
cancel. Copies are independent of later edits or deletion of the original meal;
deleting a copy does not delete logged meals. A confirmed meal needs a
description and calorie, protein, carbohydrate, and fat estimates to be saved
as a reusable copy; fiber may be unrecorded.
With photo analysis configured, send a meal photo in a private chat. The
worker sends it to DigitalOcean serverless inference, shows a tentative food
identification, and asks the user to confirm the food and provide portions and
preparation using `/photo <details>`. It asks again if details remain unclear,
then shows an approximate estimate with an ingredient, portion, and preparation
review. Send `/meal <correction>` to change the ingredients, amounts, or
preparation and recalculate; review the new estimate before confirming. Nothing
is logged until confirmation. `/cancelphoto` abandons the clarification. Photo requests expire
after 30 minutes. Images are held in memory during processing, not saved by
RNR; the temporary description, caption, and clarification answers are stored
in PostgreSQL and removed on expiry or completion. Ingredient review details are
also kept in the temporary meal draft until confirmation, cancellation, or
expiry. The confirmed meal description retains the ingredient details.
Telegram update metadata,
including captions and file IDs, remains in inbound events. DigitalOcean and
Telegram may retain data under their own policies.
The private-chat `/nutritionweek` command shows the last seven local calendar
days, including today, with a text calorie chart and average daily calories,
macros, and fiber. Averages use only days with logged meals and compare complete
nutrient estimates with the current daily targets, if set. Missing estimates are
marked incomplete; unlogged days are not treated as zero intake. Historical
meals without a consumption time are excluded from these daily totals.
`/nutritiontrends` compares four local Monday-Sunday weeks, including the
current partial week. Each week shows nutrient totals and averages per logged
day; days without meals are not treated as zero. Missing nutrient estimates are
marked incomplete, and progress compares complete estimates with current daily
goals, not historical goals. Meals without a consumption time are excluded.
Optional `/setgoals` guides adults through age, equation sex marker, height,
weight, weekly training sessions, average steps, and primary goal; it shows a
proposal and saves nothing until the user confirms. The calculation uses
Mifflin-St Jeor with a broad activity multiplier (the higher of the steps and
training bands, 1.20-1.65), a 10% calorie reduction for fat loss, maintenance
for recomp/endurance, or a 10% surplus for muscle gain. Protein is estimated at
2.0 g/kg for fat loss and 1.8 g/kg otherwise; fat uses 25% of calories except
30% for recomp, with carbohydrates filling the remaining calories. Fiber
starting points are 35/30/30/25 g for fat loss/recomp/muscle gain/endurance.
These are rough starting estimates, not medical advice; endurance heavy-day
fueling is not modeled. Demographic answers are stored temporarily in the
pending wizard and removed after confirmation, cancellation, or 24-hour
expiration cleanup; saved goals contain only the selected goal and target
amounts. `/cancelgoals` abandons setup without replacing saved targets, and
`/cleargoals` removes saved targets.

### Local configuration

Copy `.env.example` to `.env` and replace its placeholders with newly rotated
credentials. `.env` is ignored by Git. PostgreSQL uses `sslmode=verify-full`
and the CA path from `DATABASE_SSLROOTCERT`; Valkey must use a `rediss://` URL.
For local development, replace the example hosts with the **Public network**
hostnames shown in each DigitalOcean database's Connection Details. Add your
current public IP as a trusted source on both clusters, using a single-IP
`/32` rule. Do not open the database firewall to `0.0.0.0/0`. Public hostnames
are for local development; App Platform should use the private VPC hostnames.
Prefer a separate development database and Valkey cluster/instance so local
tests cannot modify production data or consume production queue jobs.

Download the PostgreSQL cluster CA certificate from the DigitalOcean
database's **Overview > Connection Details > Download CA certificate** and
save it as `certs/do-ca.crt`. That certificate is public CA material, not a
password; because App Platform builds from GitHub, include this public
certificate in the repository so the Dockerfile can copy it to
`/app/certs/do-ca.crt`. URL-encode reserved characters in rotated passwords.
Do not substitute the example path `/path/to/ca-certificate.crt`.

Apply database migrations and run each process separately:

```sh
alembic upgrade head
uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8080}"
python -m app.worker
```

The worker sets RQ's `worker_ttl` to 240 seconds so its blocking dequeue stays
below the five-minute Redis connection cutoff observed on App Platform. Redis
connections also use a 30-second health check to keep RQ's Pub/Sub connection
active while the worker is idle.

`/health/live` checks that the web process responds. `/health/ready` checks
PostgreSQL and Redis. `/health/metrics` reports queue depth, worker counts,
inbound deduplications, and failed outbox count. Set `TELEGRAM_BOT_TOKEN` as an
encrypted runtime secret on the worker. Set `LLM_AGENT_ENDPOINT` to the
DigitalOcean Agent endpoint and `LLM_API_KEY` to its Agent Access Key; keep the
key encrypted on the worker. The LLM extracts completed strength-training sets
and approximate meal nutrition. Workout and meal data are saved only after
confirmation; corrections replace the preview and invalidate its old buttons.
Drafts expire after 30 minutes. `/workouts` displays recent confirmed sessions
with Edit/Delete actions. Edits use a correction and confirmation preview;
deletion requires a second confirmation. For optional photo analysis, configure
`VISION_API_KEY` with a DigitalOcean **model access key** and `VISION_MODEL`
with an available vision-capable serverless model ID. These are separate from
the existing agent endpoint and its key; keep `VISION_API_KEY` encrypted.
Photo analysis incurs separate inference costs. Cardio remains subsequent MVP work.

### Telegram Mini App

A read-only Mini App in `webapp/` shows today's meals and progress against the
current targets, a selectable seven-day calorie and macro trend, and paginated
earlier meals. The trend includes today and six preceding local calendar days;
unlogged days, recorded zeroes, and missing or incomplete nutrient estimates
are shown separately. Meals without a recorded
consumption time appear in the history with their saved time marked; they are
not included in today's totals. The app also shows paginated confirmed workout
history with exercise and set details. Dates use the user's configured timezone (UTC if unset); exercise
order is alphabetical because the original exercise order is not stored. Workout
dates use the saved time when a start time is unavailable. The API serves the
built files at `/app/`. `/api/nutrition/day`, `/api/nutrition/trends`,
`/api/nutrition/history` and
`/api/workouts` authenticate each request by verifying the signature on
Telegram's `initData` (valid for 24 hours) for the bot identified
by `TELEGRAM_BOT_ID`. The bot token is not needed. Users must already have
messaged an RNR bot backed by the same database; the app never creates profiles.

The Workouts screen also charts the heaviest recorded set per session for a
selected exercise. Names are grouped case- and whitespace-insensitively; kg and
lb are converted to kg for comparison. Sets with missing, unsupported or invalid
weights or units are excluded and counted. When weights tie, the set with more
recorded reps is selected. Points are evenly spaced by session, not by elapsed
time, and selecting a point shows its reps and original recorded weight.
`/api/exercises` and `/api/exercises/progress` use the same authentication.
Workout frequency shows saved sessions for the current local Monday–Sunday week
and the three preceding weeks. The current week is marked as in progress through
today; a zero means no sessions were saved. It uses the start time, or the saved
time when no start time is recorded. `/api/workouts/frequency` is authenticated
in the same way. Selecting a week shows total sets, distinct named exercises,
active days, sets per active day, and the share of sets by exercise. An active
day has at least one saved session, even if it has no sets. Exercise names are
grouped case- and whitespace-insensitively; sets without a name appear as
"Exercise not recorded" and are not counted as a distinct named exercise. Weeks
without active days show no average rather than zero.

The Fasting screen shows the active fast's elapsed time in a ring. If a
personal goal is set in chat, the ring fills toward it and stays full after
the goal is reached; the timer continues until the fast is ended in chat.
An icon and illustrative label reflect time ranges used in some fasting apps.
These ranges are not validated predictors of metabolism, ketosis, or
autophagy and are not measurements or recommendations. At 36 hours or more
the screen does not assign a label.
Changes made in chat appear when the Mini App is reopened or becomes visible.
The screen also shows paginated completed fasts. Its six-calendar-month
calendar colors each day by the duration of the longest completed fast ending
that day in the user's timezone; active fasts are
excluded. The date range starts the day after the corresponding date six months
earlier (clamped to the last day of shorter months). A recorded zero-length
fast is distinguished from a day without a completed fast. The colors describe
duration, not health, and invalid records are flagged rather than included.
It is read-only; use the chat commands to start, end, correct, or delete
fasts. `/api/fasting` and `/api/fasting/calendar` use the same authentication
and disable caching.
The Cardio screen shows paginated standalone activities and distinguishes an
unrecorded distance from zero. `/api/cardio` is authenticated and not cached;
use the chat to add, edit or delete entries.
Migration `0013_fasting_active` adds a unique index for active fasts. If an
existing database contains multiple active fasts for a user, resolve those
records before applying the migration; it does not discard or alter them.
Migration `0014_fasting_goal` adds the optional active-fast goal. Apply it
before deploying the updated API and worker.
Migration `0015_cardio_activities` adds cardio activities and preview drafts.
Apply it before deploying the updated API and worker.

### Isolated local bot-write testing

The read-only test-bot setup below can share a database, but **do not** connect
a test-bot worker to production PostgreSQL or Valkey: workers share the queue
and outbox. For local cardio testing, start Docker Desktop and run from the
repository root:

```sh
docker compose --env-file /dev/null -p rnr-cardio-test -f compose.cardio-test.yaml up -d
```

The containers bind only to localhost; their database password is a public,
test-only placeholder. The PostgreSQL volume persists across container restarts.
Create a separate local directory, for example `~/.rnr-cardio-test`, and copy
`cardio-test.env.example` into it as `.env`. Fill in **only the test bot's**
ID, token and a test webhook secret; keep that file private and out of Git.
Never copy the production `.env` or use production URLs in this directory.

Set `RNR_REPO` to the absolute repository path, then run the following from the
separate test directory. `env -i` prevents inherited production variables from
overriding its test-only `.env`:

```sh
export RNR_REPO=/absolute/path/to/rnr
cd "$HOME/.rnr-cardio-test"
env -i HOME="$HOME" PATH=/usr/bin:/bin PYTHONPATH="$RNR_REPO" \
  "$RNR_REPO/.venv/bin/python" -c 'import os; from alembic import command; from alembic.config import Config; p = os.environ["PYTHONPATH"]; c = Config(p + "/almbic.ini"); c.set_main_option("script_location", p + "/migrations"); command.upgrade(c, "head")'
env -i HOME="$HOME" PATH=/usr/bin:/bin PYTHONPATH="$RNR_REPO" \
  "$RNR_REPO/.venv/bin/uvicorn" app.main:app --host 127.0.0.1 --port 8080
```

In another terminal, with the same `RNR_REPO` and test directory, run:

```sh
env -i HOME="$HOME" PATH=/usr/bin:/bin PYTHONPATH="$RNR_REPO" \
  "$RNR_REPO/.venv/bin/python" -m app.worker
```

Build the Mini App first, expose the local API over HTTPS, and configure only
the **test bot's** webhook and menu button to use that URL. Use the same
test-only webhook secret in the API and Telegram webhook registration. The
test bot needs a fresh `/start` profile in the test database. Stop the tunnel
when finished. To stop the containers without deleting the test database, run
from the repository root:

```sh
docker compose --env-file /dev/null -p rnr-cardio-test -f compose.cardio-test.yaml down
```

To try it with a separate test bot:

1. Create the bot with @BotFather and set `TELEGRAM_BOT_ID` in `.env` to the
   number before the colon in its token.
2. Build the frontend (Node 22.12 or later) and start the API. Redis and the
   worker are not needed to view the app.

   ```sh
   pip install -r requirements.txt
   (cd webapp && npm ci && npm run build)
   uvicorn app.main:app --port 8080
   ```

3. Expose the port over HTTPS, for example
   `cloudflared tunnel --url http://localhost:8080`. This makes the whole local
   API reachable from the internet, so stop the tunnel when finished.
4. In @BotFather, send `/setmenubutton`, choose the test bot, and enter
   `https://<tunnel-host>/app/`.

Data comes from the database in `DATABASE_URL`. Your Telegram user ID is the
same for every bot, so the test bot shows whatever that database holds for you.

In production, set `TELEGRAM_BOT_ID` on the App Platform `api` component to the
production bot's ID, then point its menu button at
`https://<app-name>.ondigitalocean.app/app/`. Without it, `/api` returns `503`.

### DigitalOcean App Platform

`app.yaml` defines separate API `services` and `workers` components and points
to `siddheshdhuri/rnr` on `main`. Set `DATABASE_URL` and `REDIS_URL` as
encrypted secrets on both components. Set `TELEGRAM_WEBHOOK_SECRET` as an
encrypted API secret and `TELEGRAM_BOT_TOKEN` as an encrypted worker secret.
Set `LLM_AGENT_ENDPOINT` as a worker runtime variable and `LLM_API_KEY` as an
encrypted worker secret.
For meal photos, set `VISION_API_KEY` as an encrypted worker secret and set
`VISION_MODEL` to an available vision-capable DigitalOcean serverless model ID.
Use the private connection strings and configure database trusted sources/VPC
access for the app components. The app region is `lon` (DigitalOcean LON1).
Outbox delivery retries with increasing delays and marks messages failed after
eight unsuccessful attempts. Delivery is at-least-once; if Telegram accepts a
message but the response is lost, a retry can send a duplicate.

Workout confirmation/edit drafts, nutrition confirmation drafts, fiber
tracking, live workout sessions, nutrition goals, and photo clarification require Alembic revisions
`0003_workout_edit_drafts`, `0004_nutrition_drafts`, `0005_nutrition_fiber`,
`0006_live_workout_sessions`, `0007_nutrition_goals`,
`0008_nutrition_log_edits`, `0009_nutrition_photo_setup`,
`0010_nutrition_ingredients`, `0011_reusable_meals`, and
`0012_workout_routines`. Run
`alembic upgrade head` against the production database before deploying worker
code that uses these draft tables.

The current App Platform spec supports always-on `workers` and scheduled `jobs`
(`kind: SCHEDULED` with a cron expression and time zone). The Sunday job is
intentionally not included until its behavior is implemented.

### Telegram webhook setup

The webhook runs in the public `api` web component at
`https://<app-name>.ondigitalocean.app/webhooks/telegram`; the `worker`
component consumes the queued events and does not receive Telegram webhooks
directly. Generate your own random secret (Telegram does not issue one):

```sh
openssl rand -hex 32
```

Set that same value as the encrypted `TELEGRAM_WEBHOOK_SECRET` on the App
Platform `api` component and pass it as `secret_token` when calling Telegram's
`setWebhook` Bot API method. Telegram then sends it in the
`X-Telegram-Bot-Api-Secret-Token` header, which the API verifies. The bot token
is a different credential; use it only to call `setWebhook` and store it as a
secret, never in source control.
