#!/usr/bin/env bash
# kew sandboxed fx entrypoint implementing docs/sandbox-entrypoint-contract.md
# with ephemeral FX_HOME isolation and optional Switchyard/proxy settings synthesis.
set -euo pipefail

PROMPT_FILE="${KEW_PROMPT_FILE:-/work/.kew-prompt.txt}"

if [[ ! -s "$PROMPT_FILE" ]]; then
  echo "ERROR: kew fx prompt file missing or empty at $PROMPT_FILE" >&2
  echo "  The host must write the prompt to <checkout>/.kew-prompt.txt before launch." >&2
  exit 64
fi

if ! AGENT_PROGRAM="$(command -v fx)" || [[ ! -f "$AGENT_PROGRAM" || ! -x "$AGENT_PROGRAM" ]]; then
  echo "ERROR: kew fx executable missing or not executable" >&2
  exit 78
fi

git config --global --add safe.directory /work
git config --global user.name  "kew-agent"
git config --global user.email "agent@kew.local"

BASE_URL="${KEW_FX_BASE_URL:-}"
API_FORMAT="${KEW_FX_API_FORMAT:-openai-chat-completions}"
MODEL_ARG=""
FX_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --kew-base-url)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --kew-base-url requires a value" >&2
        exit 64
      fi
      if [[ -z "$BASE_URL" ]]; then
        BASE_URL="$2"
      fi
      shift 2
      ;;
    --kew-api-format)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --kew-api-format requires a value" >&2
        exit 64
      fi
      API_FORMAT="$2"
      shift 2
      ;;
    --model)
      if [[ $# -ge 2 ]]; then
        MODEL_ARG="$2"
        FX_ARGS+=("$1" "$2")
        shift 2
      else
        FX_ARGS+=("$1")
        shift
      fi
      ;;
    *)
      FX_ARGS+=("$1")
      shift
      ;;
  esac
done

FX_HOME="$(mktemp -d "${HOME}/fx-home.XXXXXX")"
export FX_HOME

if [[ -n "$BASE_URL" ]]; then
  if [[ -n "${KEW_FX_API_KEY:-}" ]]; then
    AUTH_JSON='{"type":"bearer","env":"KEW_FX_API_KEY"}'
  else
    AUTH_JSON='{"type":"none"}'
  fi
  if [[ -n "$MODEL_ARG" ]]; then
    jq -n \
      --arg protocol "$API_FORMAT" \
      --arg base_url "$BASE_URL" \
      --arg model "$MODEL_ARG" \
      --argjson auth "$AUTH_JSON" \
      '{providers: {"kew-proxy": {protocol: $protocol, base_url: $base_url, auth: $auth, models: [$model]}}}' \
      >"$FX_HOME/settings.json"
  else
    jq -n \
      --arg protocol "$API_FORMAT" \
      --arg base_url "$BASE_URL" \
      --argjson auth "$AUTH_JSON" \
      '{providers: {"kew-proxy": {protocol: $protocol, base_url: $base_url, auth: $auth}}}' \
      >"$FX_HOME/settings.json"
  fi
  FX_ARGS=("--provider" "kew-proxy" "${FX_ARGS[@]}")
fi

printf 'KEW_AGENT_START %s\n' "${KEW_AGENT_START_NONCE:?missing startup nonce}"
exec "$AGENT_PROGRAM" ask "${FX_ARGS[@]}" <"$PROMPT_FILE"
