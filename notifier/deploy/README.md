# Running the notifier

The notifier is a separate process from the Streamlit dashboard. It shares the repo and
the virtualenv, and nothing else — no database, no imports. The dashboard can be down,
mid-deploy, or uninstalled and the alerts keep arriving.

## One-time Telegram setup

1. Message [@BotFather](https://t.me/BotFather), send `/newbot`, follow the prompts, and
   copy the token it prints into `TELEGRAM_BOT_TOKEN`.
2. Message [@userinfobot](https://t.me/userinfobot) and copy the `Id` it replies with
   into `TELEGRAM_CHAT_ID`.
3. **Send your bot any message.** Telegram will not let a bot open a conversation, so
   until you do, every send fails with `chat not found`.

Check it:

    .venv/bin/python -m notifier --once

Exit 0 and a `data/notifier_state.json` listing both games means it is working. A
`chat not found` error means step 3 was skipped.

## Continuous deployment

The service runs on the stepaniuk.me VPS, in the `apps` stack of the infra repository
[`YevheniiStepaniuk/ys-bedrock`](https://github.com/YevheniiStepaniuk/ys-bedrock). How it
runs there, its settings, rollbacks and troubleshooting: `docs/fpl.md` in that repository.

Two workflows. `ci.yml` runs the tests on every push and pull request. `deploy.yml` runs
on pushes to master that touch `notifier/**`, `tests/**` or `pyproject.toml`: it tests,
publishes the image to GHCR as `:main` and `:sha-<7>`, then starts ys-bedrock's **Deploy
infra** for the `apps` stack and waits for it, so a failed deploy fails the run.

Nothing deploys without the `INFRA_DEPLOY_TOKEN` secret — the deploy job says so and
exits green, which is what makes the first image publish safe.

### Repository secrets

| Secret | What it is |
|---|---|
| `INFRA_DEPLOY_TOKEN` | fine-grained PAT, resource owner `YevheniiStepaniuk`, repository access **only `ys-bedrock`**, permission **Actions: Read and write**, with an expiry date |

`GITHUB_TOKEN` covers the GHCR push, so that is the only secret. There are no registry or
SSH credentials to hold: the VPS pulls a public image, and the deploy is a workflow
dispatch rather than a shell over SSH.

### What is deliberately *not* a GitHub secret

The bot token, chat id, OpenRouter key, league ids and the roster. Those live in
`/opt/ys-infra/.env.fpl` on the VPS and never pass through CI. GitHub needs enough to
publish an image and ask for a deploy; it has no business holding the token the bot
actually speaks with, nor the mini-league's real names.

### First deploy

`cutover.sh` in this directory does the move from a local Docker deployment in the order
that keeps Telegram happy — two pollers on one token get `409 Conflict`, and the state
file has to travel between stopping one and starting the other:

    notifier/deploy/cutover.sh --check    # preflight only, changes nothing
    notifier/deploy/cutover.sh

It writes `.env.fpl` on the server from this repository's own `.env`, pulls the image,
stops the local container, copies the state file into the `fpl-notifier-state` volume,
pauses while you merge the ys-bedrock PR, then shows the logs. `VPS=` and `INFRA_DIR=`
override `deploy@ys-vps` and `/opt/ys-infra`.

Skipping the state copy is survivable: the first tick re-sends whatever alert is still
inside its window and greets the chat again. Nothing is lost, it is just noisy.

## systemd

Copy `fpl-notifier.service` to `/etc/systemd/system/`, replace every `CHANGEME`, then:

    sudo systemctl daemon-reload
    sudo systemctl enable --now fpl-notifier
    journalctl -u fpl-notifier -f

**If your checkout path contains a space** — this project's default one does, twice —
keep the double quotes already present on `ExecStart` and `ReadWritePaths`. systemd
splits both of those on whitespace, so an unquoted path fails to start the service and
silently drops the write permission `data/` needs. `systemd-analyze verify
fpl-notifier.service` catches the first problem before you enable anything; the second
shows up only as a permission error at the first save. Cloning to a path without spaces
avoids the question entirely and is the easier route if you have the choice.

## Docker

The image carries `httpx` and nothing else — that is the notifier's only third-party
import, so the dashboard's streamlit/pandas/anthropic stack stays out of it. 220MB,
running as uid 10001 with a read-only root filesystem and all capabilities dropped.

    docker compose --env-file .env -f notifier/deploy/docker-compose.yml up -d --build
    docker compose --env-file .env -f notifier/deploy/docker-compose.yml logs -f

`--env-file .env` is required, not decoration. Compose resolves `.env` relative to the
compose file's own directory, so without it Compose looks for `notifier/deploy/.env` and
finds nothing. The `${...:?}` guards then abort the run naming the missing variable,
which is the failure you want rather than a notifier that starts and never sends — but
it looks like a missing token when it is really a missing flag.

Check it first, which needs no compose file:

    docker build -f notifier/deploy/Dockerfile -t fpl-notifier .
    docker run --rm -v fpl-notifier-state:/data \
      -e TELEGRAM_BOT_TOKEN=... -e TELEGRAM_CHAT_ID=... fpl-notifier --once

Two things about it worth knowing.

The compose file names the three variables it needs individually instead of using
`env_file: .env`. That file also holds `ANTHROPIC_API_KEY` and `OPENROUTER_API_KEY` for
the dashboard, and there is no reason to put either inside a container that talks only to
Telegram and the two Premier League APIs. Compose still reads `.env` for the `${...}`
values, so nothing changes about where you keep them.

The state volume is a *named* volume, deliberately. The container runs unprivileged, so a
bind mount would arrive owned by your host user and the first save would fail with
`EACCES` — which this service survives by design, logging and carrying on, meaning you
would not notice until a restart re-sent an alert. If you do want a bind mount, `chown`
the directory to uid 10001 first.

## macOS launchd

systemd is not available. Run it under a `launchd` agent with `KeepAlive`, or in a
terminal multiplexer if the machine is a desktop that stays awake. Note that a sleeping
Mac sends nothing — the design assumes an always-on host.

## The /nextdeadline, /blame and /explainlast commands

Anyone in the chat can send `/nextdeadline` to get the next deadline on demand, with the
real time remaining. Asking does **not** consume the scheduled reminder — that still
arrives at its proper time.

`/explainlast` shows the last joke sent to that chat and the numbers it was based on. It
knows nothing about messages sent before `messages.db` existed.

`/blame @someone` jokes about that manager's squad. A name works too, if it fits one
person as the league spells it; with no argument it is about whoever sent it. If nobody
matches, the bot stays silent and logs `/blame ignored`. Each one is a paid model call, so
it needs the AI settings, stops after 20 AI lines in an hour, and outside
`TELEGRAM_CHAT_ID` answers only people in `NOTIFIER_ROSTER`.

All three work whether or not they are registered with Telegram, but registering puts them
in the autocomplete and the bot's menu so people can find them. That is a one-off call
against the bot, not part of the service, so it does not happen on deploy:

    docker run --rm --env-file .env --entrypoint python fpl-notifier -c "
    import os, httpx
    t = os.environ['TELEGRAM_BOT_TOKEN']
    httpx.post(f'https://api.telegram.org/bot{t}/setMyCommands',
               json={'commands': [{'command': 'nextdeadline',
                                   'description': 'Show the next FPL or Draft deadline'},
                                  {'command': 'blame',
                                   'description': 'Put a squad on trial: /blame @someone'},
                                  {'command': 'explainlast',
                                   'description': 'Show the numbers behind the last joke'}]})"

One thing to know about delivery. A bot in a group normally only receives messages that
are commands or mention it — Telegram calls this privacy mode, and it is on by default.
If it has been turned off for this bot via BotFather, the bot receives every message in
the group instead. Either way `/nextdeadline` arrives, and non-command messages are
parsed and discarded without being logged or stored; but it is worth knowing which mode
your bot is in if the group has people in it. Check with `getMe` and read
`can_read_all_group_messages`: true means privacy mode is off.

## What it sends

Four messages per gameweek, at 24 hours and 2 hours before each of the gameweek deadline
and the Draft waiver deadline. See the spec's timetable:
`docs/superpowers/specs/2026-08-22-deadline-notifier-design.md`.

## Troubleshooting

| Symptom | Cause |
|---|---|
| Refuses to start, names a variable | That variable is unset or blank in `.env`. |
| `chat not found` | You have not messaged the bot yet. |
| Nothing arrives, logs are quiet | Normal between alerts. `cat data/notifier_state.json` to see the cached deadlines and the keys already handled. |
| An alert never arrived | Its key is in `sent` — either it was delivered, or it was retired because the process was down until after the moment passed. |
| Alerts stopped after an edit | `.venv/bin/pytest tests/notifier -q`. The isolation test catches an accidental `app/` import. |
| Under Docker: nothing in the volume | The container could not write `/data`. Named volume, or `chown` the bind mount to uid 10001. |
