#!/usr/bin/env bash
# Perch one-command deploy onto your own Fly Sprite (Sprites 2). Needs: flyctl >= 0.5.34 (for exec), curl, jq, and SPRITES_TOKEN (org token).
# Before running: create the two connectors in the Fly dashboard (see README §3) and grant them label $SPRITE_LABEL.
set -euo pipefail
cd "$(dirname "$0")"
[ -f .env ] && set -a && . ./.env && set +a
: "${FLY_ORG:?set FLY_ORG}" "${SPRITE_NAME:=perch}" "${SPRITE_LABEL:=perch}" "${TG_CONNECTOR:=tg-bot}" \
  "${OPENROUTER_CONNECTOR:=openrouter}" "${OWNER_TG_ID:?set OWNER_TG_ID}" "${MODEL:=anthropic/claude-haiku-5.5}" "${CONTEXT_WINDOW:=270000}"
: "${SPRITES_TOKEN:?set SPRITES_TOKEN (org token, stays in your shell)}"
export SPRITE_TOKEN="$SPRITES_TOKEN"
API=https://api.sprites.dev/v1; V="Sprites-Api-Version: 2026-12-01"; AUTH="Authorization: Bearer ${SPRITES_TOKEN:-}"
S=(fly sprites -o "$FLY_ORG")
X() { "${S[@]}" exec -s "$SPRITE_NAME" -- bash -lc "$1"; }
step() { printf '\n== %s\n' "$*"; }

step "1/8 Sprite"
code=$(curl -s -o /dev/null -w '%{http_code}' "$API/sprites/$SPRITE_NAME" -H "$AUTH" -H "$V")
if [ "$code" = 404 ]; then
  curl -fsS -o /dev/null -X POST "$API/sprites" -H "$AUTH" -H "$V" -H 'Content-Type: application/json' \
    -d "{\"name\":\"$SPRITE_NAME\",\"labels\":[\"$SPRITE_LABEL\"]}" && echo "created $SPRITE_NAME"
else echo "exists ($code)"; fi

step "2/8 upload code"
# create target dirs as the sprite user first; uploads into missing dirs would be created root-owned
X 'mkdir -p /home/sprite/app/bin /home/sprite/app/client'
for f in sprite/* bin/perch-admin client/*; do
  case "$f" in sprite/*) d="/home/sprite/app/${f#sprite/}";; *) d="/home/sprite/app/$f";; esac
  "${S[@]}" exec -s "$SPRITE_NAME" --file "$f:$d" -- true; done

step "3/8 install"
X 'cd /home/sprite/app && uv venv -q --python 3.12 venv && VIRTUAL_ENV=venv uv pip install -q "nanobot-ai==0.5.1" "python-telegram-bot[webhooks]==22.8" cryptography \
   && mkdir -p ~/.local/bin ~/data/push ~/.nanobot/workspace && install -m 755 bin/perch-admin ~/.local/bin/perch-admin'

step "4/8 connectors (gateway URLs, no keys)"
TG_GW=$(X "sprite-env connectors find $TG_CONNECTOR" | jq -r '.connector.gateway_base_url')
OR_GW=$(X "sprite-env connectors find $OPENROUTER_CONNECTOR" | jq -r '.connector.gateway_base_url')
[[ "$TG_GW" == http* && "$OR_GW" == http* ]] || { echo "connector not reachable — check names and label $SPRITE_LABEL"; exit 1; }
X "curl -fsS $TG_GW/getMe >/dev/null" && echo "telegram getMe ok"

step "5/8 config + services"
ORG_SLUG="${ORG_SLUG:-$FLY_ORG}"   # the slug in your *.sprites.app hostnames
TG_URL="https://tg--$SPRITE_NAME--default--$ORG_SLUG.sprites.app/telegram"
PUSH_BASE="https://push--$SPRITE_NAME--default--$ORG_SLUG.sprites.app"
X "cd /home/sprite/app && umask 077 && { [ -f .tg_webhook_secret ] || python3 -c 'import secrets;print(secrets.token_urlsafe(32))' > .tg_webhook_secret; } \
   && sed -e 's#__MODEL__#$MODEL#' -e 's#__CTX__#$CONTEXT_WINDOW#' -e 's#__OR_GW__#$OR_GW/v1#' -e 's#__OWNER__#$OWNER_TG_ID#' -e 's#__TG_URL__#$TG_URL#' \
      nanobot.config.template.json > ~/.nanobot/config.json"
X "cd /home/sprite/app && sed -i 's#__OWNER__#$OWNER_TG_ID#g' AGENTS.md && mkdir -p ~/.nanobot/workspace && cp AGENTS.md ~/.nanobot/workspace/AGENTS.md"
X "cd /home/sprite/app && sprite-env services create tg --http-port 8081 --restart always \
     --env TG_GW=$TG_GW -- /home/sprite/app/venv/bin/python /home/sprite/app/run_nanobot_tg.py"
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
