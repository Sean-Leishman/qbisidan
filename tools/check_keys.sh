#!/usr/bin/env bash
# Check the keys in .env against each service without printing them. Usage: tools/check_keys.sh
cd "$(dirname "$0")/.." && . ./.env
check() {  # name, value, curl args...
  local name=$1 val=$2; shift 2
  if [ -z "$val" ]; then echo "$name: empty"; return; fi
  local code; code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "$@")
  case $code in 200) echo "$name: OK";; 401|403) echo "$name: REJECTED (HTTP $code)";; *) echo "$name: HTTP $code";; esac
}
check TELEGRAM_BOT_TOKEN "$TELEGRAM_BOT_TOKEN" "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/getMe"
check ANTHROPIC_API_KEY "$ANTHROPIC_API_KEY" https://api.anthropic.com/v1/models/claude-sonnet-5-5 \
  -H "x-api-key: $ANTHROPIC_API_KEY" -H "anthropic-version: 2023-06-01"
check GEMINI_API_KEY "$GEMINI_API_KEY" https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-latest \
  -H "x-goog-api-key: $GEMINI_API_KEY"
check GROQ_API_KEY "$GROQ_API_KEY" https://api.groq.com/openai/v1/models -H "Authorization: Bearer $GROQ_API_KEY"
