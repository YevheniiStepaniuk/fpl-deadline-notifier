#!/usr/bin/env bash
#
# Moves the notifier from this Mac to the VPS, in the order that keeps Telegram happy.
# Run it from the repository root:  notifier/deploy/cutover.sh
# Preflight only, changes nothing:  notifier/deploy/cutover.sh --check
#
# The order is the whole point. Two processes polling one bot token get 409 Conflict from
# Telegram, and the state file is the only record of which alerts have already gone out --
# so the Mac container stops before the VPS one starts, and the state travels in between.
#
# Idempotent enough to re-run: every step checks whether it has already been done.
set -euo pipefail

VPS=${VPS:-deploy@ys-vps}
INFRA_DIR=${INFRA_DIR:-/opt/ys-infra}
LOCAL_CONTAINER=fpl-notifier
LOCAL_VOLUME=${LOCAL_VOLUME:-deploy_notifier-state}
REMOTE_VOLUME=fpl-notifier-state
IMAGE=ghcr.io/yevheniistepaniuk/fpl-deadline-notifier:main
# Overridable because a git worktree has no .env of its own -- it is gitignored, so it only
# exists in the main checkout.
ENV_FILE=${ENV_FILE:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/.env}

# Everything identifying -- tokens, the OpenRouter key, mates' handles and names -- goes in
# .env.fpl on the server. ys-bedrock is a public repository, so none of it can live in the
# compose file. The first two are required; the rest are skipped when unset.
REQUIRED=(TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID)
OPTIONAL=(OPENROUTER_API_KEY NOTIFIER_BANTER_MODEL NOTIFIER_FPL_LEAGUE_ID NOTIFIER_DRAFT_LEAGUE_ID
          NOTIFIER_ROSTER NOTIFIER_BANTER_ALIASES NOTIFIER_BANTER NOTIFIER_BANTER_AI)

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
ask() { read -rp "$1 [y/N] " a; [[ $a == [yY] ]]; }

value_of() {  # first match wins; value is taken verbatim, spaces and all
  sed -n "s/^$1=//p" "$ENV_FILE" | head -1
}

preflight() {
  say "Preflight"
  [[ -r $ENV_FILE ]] || { echo "no readable $ENV_FILE" >&2; exit 1; }
  for key in "${REQUIRED[@]}"; do
    [[ -n $(value_of "$key") ]] || { echo "$key is missing from $ENV_FILE" >&2; exit 1; }
  done
  ssh -o BatchMode=yes "$VPS" "test -d $INFRA_DIR" ||
    { echo "cannot ssh to $VPS, or $INFRA_DIR is not there" >&2; exit 1; }
  echo "  ssh $VPS           ok"
  echo "  $ENV_FILE          ok ($(( ${#REQUIRED[@]} + $(for k in "${OPTIONAL[@]}"; do [[ -n $(value_of "$k") ]] && echo x; done | wc -l) )) keys to copy)"
  # A dead daemon reports every container and volume as absent, which would quietly skip
  # the state copy and start the VPS fresh.
  docker info >/dev/null 2>&1 ||
    { echo "the Docker daemon is not running -- start Docker Desktop, or the state file cannot be copied" >&2; exit 1; }
  if docker container inspect "$LOCAL_CONTAINER" >/dev/null 2>&1; then
    echo "  local container    $(docker container inspect -f '{{.State.Status}}' "$LOCAL_CONTAINER")"
  else
    echo "  local container    absent (already retired?)"
  fi
  docker volume inspect "$LOCAL_VOLUME" >/dev/null 2>&1 &&
    echo "  local state volume ok" || echo "  local state volume absent -- the VPS will start fresh"
}

preflight
[[ ${1:-} == --check ]] && { echo; echo "Preflight only. Nothing changed."; exit 0; }

say "1/6  Write $INFRA_DIR/.env.fpl on the VPS"
{
  # `if`, not `&&`: an unset last key would leave the loop at status 1, and `pipefail`
  # would then abort the whole cutover after this one step.
  for key in "${REQUIRED[@]}" "${OPTIONAL[@]}"; do
    v=$(value_of "$key")
    if [[ -n $v ]]; then printf '%s=%s\n' "$key" "$v"; fi
  done
# chown because this may run as root while the stack's other secret files, and the
# compose runs that read them, belong to the deploy user.
} | ssh "$VPS" "umask 077 && cat > $INFRA_DIR/.env.fpl && chown --reference=$INFRA_DIR $INFRA_DIR/.env.fpl 2>/dev/null; wc -l < $INFRA_DIR/.env.fpl | xargs -I{} echo '  {} keys written'"

say "2/6  Pull the image on the VPS"
ssh "$VPS" "docker pull -q $IMAGE"

say "3/6  Stop the Mac notifier"
echo "From here nothing polls Telegram. Updates queue for 24h; an alert whose moment"
echo "passes while nothing runs is retired silently and never sent."
if docker container inspect "$LOCAL_CONTAINER" >/dev/null 2>&1 &&
   [[ $(docker container inspect -f '{{.State.Running}}' "$LOCAL_CONTAINER") == true ]]; then
  ask "Stop $LOCAL_CONTAINER now?" || { echo "Stopped here. Re-run when ready."; exit 0; }
  docker stop "$LOCAL_CONTAINER"
else
  echo "  not running, nothing to stop"
fi

say "4/6  Copy the state file to the VPS"
# Without this the new container re-sends every alert still inside its window and re-greets
# the chat. The remote volume is created by this same command if the stack has not run yet.
if docker volume inspect "$LOCAL_VOLUME" >/dev/null 2>&1; then
  docker run --rm -v "$LOCAL_VOLUME:/d" alpine cat /d/notifier_state.json |
    ssh "$VPS" "docker run --rm -i -v $REMOTE_VOLUME:/d alpine sh -c 'cat > /d/notifier_state.json && chown -R 10001:10001 /d && wc -c < /d/notifier_state.json | xargs -I{} echo \"  {} bytes on the VPS\"'"
  # chown because this container writes as root, while the notifier image runs as uid 10001
  # and rewrites this file on every tick. Without it the service starts and then cannot save.
else
  echo "  no local volume, skipped"
fi

say "5/6  Deploy"
echo "Merge the ys-bedrock PR that adds fpl-notifier, or deploy by hand:"
echo "  gh workflow run deploy-infra.yml -R YevheniiStepaniuk/ys-bedrock -f stacks=apps"
ask "Deployed, and the container is up?" || { echo "Stopped here. Re-run after deploying."; exit 0; }

say "6/6  Verify"
ssh "$VPS" "docker ps --filter name=fpl-notifier --format '  {{.Status}}  {{.Image}}' &&
            docker logs --tail 30 fpl-notifier 2>&1 | grep -E 'Conflict|sent |retiring|ERROR' || echo '  no sends, no conflicts, no errors'"
echo
echo "Send /nextdeadline in the chat: the reply should carry a banter line."
echo
echo "Then retire the Mac copy for good -- a stopped container still holds the token, and"
echo "Docker Desktop's Start button would make it a second poller:"
echo "  docker rm -f $LOCAL_CONTAINER"
echo
echo "Finally turn on automatic deploys:"
echo "  gh secret set INFRA_DEPLOY_TOKEN -R YevheniiStepaniuk/fpl-deadline-notifier"
