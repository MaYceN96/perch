#!/usr/bin/env bash
# Perch one-command deploy onto your own Fly Sprite (Sprites 2). Needs: flyctl >= 0.5.34 (for exec), curl, jq, and SPRITES_TOKEN (org token).
# Before running: create the two connectors in the Fly dashboard (see README §3) and grant them label $SPRITE_LABEL.
set -euo pipefail
cd "$(dirname "$0")"
WITH_EMAIL=""; WITH_PATROL=""; WITH_BROWSER=""
for a in "$@"; do case "$a" in --email) WITH_EMAIL=1;; --patrol) WITH_PATROL=1;; --browser) WITH_BROWSER=1;; *) echo "unknown option $a (use --email, --patrol, --browser)"; exit 2;; esac; done
[ -f .env ] && set -a && . ./.env && set +a
: "${FLY_ORG:?set FLY_ORG}" "${SPRITE_NAME:=perch}" "${SPRITE_LABEL:=perch}" "${TG_CONNECTOR:=tg-bot}" \
  "${OPENROUTER_CONNECTOR:=openrouter}" "${OWNER_TG_ID:?set OWNER_TG_ID}" "${MODEL:=anthropic/claude-haiku-5.5}" "${CONTEXT_WINDOW:=270000}"
: "${SPRITES_TOKEN:?set SPRITES_TOKEN (org token, stays in your shell)}"
export SPRITE_TOKEN="$SPRITES_TOKEN"
API=https://api.sprites.dev/v1; V="Sprites-Api-Version: 2026-12-01"; AUTH="Authorization: Bearer ${SPRITES_TOKEN:-}"
S=(fly sprites -o "$FLY_ORG")
X() { "${S[@]}" exec -s "$SPRITE_NAME" -- bash -lc "$1" </dev/null; }   # </dev/null: never let exec eat our stdin
step() { printf '\n== %s\n' "$*"; }

step "1/8 Sprite"
code=$(curl -s -o /dev/null -w '%{http_code}' "$API/sprites/$SPRITE_NAME" -H "$AUTH" -H "$V")
if [ "$code" = 404 ]; then
  curl -fsS -o /dev/null -X POST "$API/sprites" -H "$AUTH" -H "$V" -H 'Content-Type: application/json' \
    -d "{\"name\":\"$SPRITE_NAME\",\"labels\":[\"$SPRITE_LABEL\"]}" && echo "created $SPRITE_NAME"
else echo "exists ($code)"; fi

step "2/8 upload code"
# create target dirs as the sprite user first; uploads into missing dirs would be created root-owned
X 'mkdir -p /home/sprite/app/bin /home/sprite/app/client /home/sprite/app/tests'
for f in sprite/*.py sprite/*.json sprite/*.md bin/perch-admin client/* tests/*.py; do
  case "$f" in sprite/*) d="/home/sprite/app/${f#sprite/}";; tests/*) d="/home/sprite/app/tests/${f#tests/}";; *) d="/home/sprite/app/$f";; esac
  "${S[@]}" exec -s "$SPRITE_NAME" --file "$f:$d" -- true </dev/null; done

step "3/8 install"
X 'cd /home/sprite/app && uv venv -q --python 3.12 venv && VIRTUAL_ENV=venv uv pip install -q "nanobot-ai==0.5.1" "python-telegram-bot[webhooks]==22.8" "mcp>=1.2,<2" cryptography \
   && mkdir -p ~/.local/bin ~/data/push ~/data/memory ~/.nanobot/workspace/memory && install -m 755 bin/perch-admin ~/.local/bin/perch-admin'

step "4/8 connectors (gateway URLs, no keys)"
TG_GW=$(X "sprite-env connectors find $TG_CONNECTOR" | jq -r '.connector.gateway_base_url')
OR_GW=$(X "sprite-env connectors find $OPENROUTER_CONNECTOR" | jq -r '.connector.gateway_base_url')
[[ "$TG_GW" == http* && "$OR_GW" == http* ]] || { echo "connector not reachable — check names and label $SPRITE_LABEL"; exit 1; }
X "curl -fsS $TG_GW/getMe >/dev/null" && echo "telegram getMe ok"
# optional: a second Custom API connector (url_path /file/bot{token}) lets the bot receive photos/files
TG_FILE_ENV=""
if [ -n "${TG_FILE_CONNECTOR:-}" ]; then
  TG_FILE_GW=$(X "sprite-env connectors find $TG_FILE_CONNECTOR" | jq -r '.connector.gateway_base_url')
  [[ "$TG_FILE_GW" == http* ]] && TG_FILE_ENV="--env TG_FILE_GW=$TG_FILE_GW" && echo "telegram file connector found" || echo "TG_FILE_CONNECTOR not reachable — files stay off"
fi

step "5/8 config + services"
ORG_SLUG="${ORG_SLUG:-$FLY_ORG}"   # the slug in your *.sprites.app hostnames
TG_URL="https://tg--$SPRITE_NAME--default--$ORG_SLUG.sprites.app/telegram"
SHIM_TOKEN="0:$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')"   # local-only bot token the tg-shim checks; never a real Telegram token
PUSH_BASE="https://push--$SPRITE_NAME--default--$ORG_SLUG.sprites.app"
X "cd /home/sprite/app && umask 077 && { [ -f .tg_webhook_secret ] || python3 -c 'import secrets;print(secrets.token_urlsafe(32))' > .tg_webhook_secret; } \
   && sed -e 's#__MODEL__#$MODEL#' -e 's#__CTX__#$CONTEXT_WINDOW#' -e 's#__OR_GW__#$OR_GW/v1#' -e 's#__OWNER__#$OWNER_TG_ID#' -e 's#__TG_URL__#$TG_URL#' -e 's#0:placeholder#$SHIM_TOKEN#' \
      nanobot.config.template.json > ~/.nanobot/config.json"
X "cd /home/sprite/app && sed -i 's#__OWNER__#$OWNER_TG_ID#g' AGENTS.md && mkdir -p ~/.nanobot/workspace && cp AGENTS.md ~/.nanobot/workspace/AGENTS.md"
X "cd /home/sprite/app && sprite-env services create tg --http-port 8081 --restart always \
     --env TG_GW=$TG_GW $TG_FILE_ENV -- /home/sprite/app/venv/bin/python /home/sprite/app/run_nanobot_tg.py"
X "cd /home/sprite/app && sprite-env services create push --http-port 8082 --restart always \
     --env TG_GW=$TG_GW --env OWNER_CHAT=$OWNER_TG_ID --env PERCH_HOME=/home/sprite/app --env PUSH_DATA=/home/sprite/data/push \
     --env PUBLIC_BASE=$PUSH_BASE -- /home/sprite/app/venv/bin/python /home/sprite/app/push_server.py"

step "6/8 make only tg + push public"
curl -fsS -o /dev/null -w "url_settings %{http_code}\n" -X PUT "$API/sprites/$SPRITE_NAME" -H "$AUTH" -H "$V" -H 'Content-Type: application/json' \
  -d '{"url_settings":{"auth":"sprite","services":{"tg":{"auth":"public"},"push":{"auth":"public"}}}}'

step "7/8 telegram webhook"
[ -n "${SKIP_WEBHOOK:-}" ] && echo "skipped (SKIP_WEBHOOK)" || X "S=\$(cat /home/sprite/app/.tg_webhook_secret); curl -fsS -X POST $TG_GW/setWebhook -H 'content-type: application/json' \
   -d \"{\\\"url\\\":\\\"$TG_URL\\\",\\\"secret_token\\\":\\\"\$S\\\",\\\"allowed_updates\\\":[\\\"message\\\",\\\"callback_query\\\"],\\\"drop_pending_updates\\\":true}\" | jq -c '{ok}'"

step "8/8 connector endpoint allow-lists (needs SPRITES_TOKEN)"
if [ -n "${SPRITES_TOKEN:-}" ] && [ -z "${SKIP_ALLOWLIST:-}" ]; then
  CONNS=$(curl -fsS "$API/oauth/connections" -H "$AUTH" -H "$V")
  put() { curl -fsS -o /dev/null -w "$1 %{http_code}\n" -X PUT "$API/oauth/connections/$2" -H "$AUTH" -H "$V" -H 'Content-Type: application/json' -d "$3"; }
  TGID=$(jq -r --arg u "$TG_GW" '.[]|select($u|endswith(.id))|.id' <<<"$CONNS"); ORID=$(jq -r --arg u "$OR_GW" '.[]|select($u|endswith(.id))|.id' <<<"$CONNS")
  put tg "$TGID" "{\"access_policy\":{\"sprite_labels\":[\"$SPRITE_LABEL\"],\"allowed_endpoints\":[\"/getMe\",\"/getWebhookInfo\",\"/sendMessage\",\"/sendChatAction\",\"/editMessageText\",\"/sendPhoto\",\"/sendDocument\",\"/answerCallbackQuery\",\"/getFile\",\"/setMyCommands\",\"/setMessageReaction\"]}}"
  put openrouter "$ORID" "{\"access_policy\":{\"sprite_labels\":[\"$SPRITE_LABEL\"],\"allowed_endpoints\":[\"/v1/chat/completions\",\"/v1/models\"]}}"
else echo "skipped (SKIP_ALLOWLIST) — Perch works, but connectors stay unrestricted by path"; fi

if [ -n "$WITH_EMAIL" ]; then
  step "email (optional)"
  # non-interactive: set GMAIL_ADDR and GMAIL_APP_PASSWORD in the environment; otherwise we ask on the terminal
  if [ -z "${GMAIL_ADDR:-}" ]; then read -r -p "Gmail address: " GMAIL_ADDR </dev/tty; fi
  if [ -n "${GMAIL_APP_PASSWORD:-}" ]; then GMAIL_PW="$GMAIL_APP_PASSWORD"; unset GMAIL_APP_PASSWORD
  else read -r -s -p "Gmail app password (input hidden): " GMAIL_PW </dev/tty; echo; fi
  [ -n "$GMAIL_ADDR" ] && [ -n "$GMAIL_PW" ] || { echo "email: address and app password are required"; exit 1; }
  printf '%s' "${GMAIL_PW// /}" | "${S[@]}" exec -s "$SPRITE_NAME" --stdin -- sh -c 'umask 077; cat > /home/sprite/app/.gmail_app_password'
  unset GMAIL_PW
  X "cd /home/sprite/app && umask 077 && printf '%s' '$GMAIL_ADDR' > .gmail_addr && venv/bin/python - <<'PY'
import json, os
cfg_p = os.path.expanduser('~/.nanobot/config.json'); cfg = json.load(open(cfg_p))
tpl = open('email.template.json').read().replace('__GMAIL_ADDR__', open('.gmail_addr').read().strip())
cfg.setdefault('channels', {})['email'] = json.loads(tpl)
json.dump(cfg, open(cfg_p, 'w'), indent=2)
PY
sprite-env services restart tg"
  X "cd /home/sprite/app && venv/bin/python tests/test_perch_mail.py | tail -1"
  echo "email channel on: IMAP/SMTP via Gmail; outgoing mail is always shown to you as a Telegram draft first"
  echo "mail tools on: mcpServers.mail (read-only: folders / recent / search / read; never sends, never marks read)"
else
  # no mailbox configured: drop the read-only mail tools so they are not offered
  X "cd /home/sprite/app && venv/bin/python - <<'PY'
import json, os
p = os.path.expanduser('~/.nanobot/config.json'); c = json.load(open(p))
c.get('tools', {}).get('mcpServers', {}).pop('mail', None); json.dump(c, open(p, 'w'), indent=2)
PY"
fi

if [ -n "$WITH_BROWSER" ]; then
  step "browser (optional): Playwright + Chromium, headless by default"
  # heavy (~955 MB measured: venv 233M + Chromium 722M, a few minutes): only with --browser
  PW_SPEC="playwright==${PLAYWRIGHT_VERSION:-1.66.1}"
  X "sudo env DEBIAN_FRONTEND=noninteractive apt-get update -qq && sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends xvfb fonts-noto-cjk >/dev/null \
     && cd /home/sprite/app && VIRTUAL_ENV=venv uv pip install -q \"$PW_SPEC\" \
     && venv/bin/python -m playwright install chromium >/dev/null \
     && sudo /home/sprite/app/venv/bin/python -m playwright install-deps chromium >/dev/null \
     && mkdir -p ~/data/browser/profile ~/data/browser/shots && chmod 700 ~/data/browser ~/data/browser/profile ~/data/browser/shots"
  X "cd /home/sprite/app && venv/bin/python tests/test_perch_browser.py | tail -1"
  echo "browser on: registered as mcpServers.browser; headed mode needs Xvfb (installed on demand)"
else
  # keep the config valid without the browser: drop the server entry
  X "cd /home/sprite/app && venv/bin/python - <<'PY'
import json, os
p = os.path.expanduser('~/.nanobot/config.json'); c = json.load(open(p))
c.get('tools', {}).get('mcpServers', {}).pop('browser', None); json.dump(c, open(p, 'w'), indent=2)
PY"
fi

if [ -n "$WITH_PATROL" ]; then
  step "patrol (optional): Sprite Automation sweeping the task board"
  # Created PAUSED: it would message the owner on Telegram. Try it, then resume:
  #   fly sprites automations run $SPRITE_NAME patrol   (dry run first: see README)
  #   fly sprites automations resume $SPRITE_NAME patrol
  X "cd /home/sprite/app && umask 077 && printf '%s' '$OWNER_TG_ID' > .owner_chat"
  PATROL_CRON="${PATROL_CRON:-0 9,21 * * *}"; PATROL_TZ="${PATROL_TZ:-Asia/Shanghai}"
  curl -fsS -o /dev/null -w "automation patrol %{http_code}\n" -X PUT "$API/sprites/$SPRITE_NAME/automations/patrol" \
    -H "$AUTH" -H "$V" -H 'Content-Type: application/json' -d "$(jq -nc --arg c "$PATROL_CRON" --arg tz "$PATROL_TZ" \
    '{when:{type:"cron",expression:$c,timezone:$tz},enabled:false,
      action:{type:"exec",after:"sleep_if_woken",timeout:120,
        argv:["/home/sprite/app/venv/bin/python","/home/sprite/app/perch_patrol.py"]}}')"
  X "cd /home/sprite/app && PERCH_PATROL_STATE=/tmp/patrol-dry.json venv/bin/python perch_patrol.py --dry-run"
  echo "patrol saved paused ($PATROL_CRON $PATROL_TZ); resume it when you want Telegram nudges"
fi

step "checks"
sleep 5   # let services bind their ports
X "curl -s -o /dev/null -w 'getMe %{http_code}\n' $TG_GW/getMe"
# Never call deleteWebhook unless the allow-list was just applied (it would unhook a live bot sharing this connector).
if [ -z "${SKIP_ALLOWLIST:-}" ]; then
  X "curl -s -o /dev/null -w 'deleteWebhook %{http_code} (expect 403 = allow-list on)\n' -X POST $TG_GW/deleteWebhook"
else echo "deleteWebhook probe skipped (SKIP_ALLOWLIST)"; fi
curl -s -o /dev/null -w "public tg without secret %{http_code} (expect 403)\n" -X POST "$TG_URL"
curl -s -o /dev/null -w "public /admin %{http_code} (expect 403)\n" -X POST "$PUSH_BASE/admin"
printf '\nDone. Open Telegram and say hello to your bot.\nPush base for your agents: %s (keep it private-ish; it contains your org slug)\n' "$PUSH_BASE"
