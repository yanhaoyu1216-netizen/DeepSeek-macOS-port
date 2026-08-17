#!/bin/zsh
# macOS runner for the isolated DeepSeek profile.  No secret is accepted or emitted.
set -u

display_task='执行 DeepSeek Worker 任务'
if [[ "${1:-}" == '--display-task' ]]; then
  [[ $# -ge 3 && "${3:-}" == '--' ]] || { print -u2 'usage: run-deepseek-worker.sh --display-task <中文说明> -- <brief>'; exit 64; }
  display_task="$2"
  shift 3
elif [[ "${1:-}" == '--' ]]; then
  shift
fi
[[ $# -gt 0 ]] || { print -u2 'a task brief is required'; exit 64; }
brief="$*"
display_task="${display_task[1,300]}"

cli="${DEEPSEEK_WORKER_CLI:-}"
if [[ -z "$cli" ]]; then cli="$(command -v codex 2>/dev/null || true)"; fi
[[ -n "$cli" && -x "$cli" ]] || { print -u2 'codex CLI was not found'; exit 69; }

data_root="${DEEPSEEK_WORKER_MONITOR_DATA:-$HOME/Library/Application Support/DeepSeekWorkerMonitor}"
pending_dir="$data_root/pending"
run_id="$(uuidgen | tr -d '-' | tr '[:upper:]' '[:lower:]')"
thread_id="${CODEX_THREAD_ID:-}"
project_path="$PWD"
event_url='http://127.0.0.1:4174/api/events'
acquire_url='http://127.0.0.1:4174/api/slots/acquire'
release_url='http://127.0.0.1:4174/api/slots/release'

post_json() { /usr/bin/curl --silent --show-error --max-time 3 --connect-timeout 2 -H 'Content-Type: application/json; charset=utf-8' -d "$2" "$1" 2>/dev/null; }
write_event() {
  local payload="$1" type="$2"
  if ! post_json "$event_url" "$payload" | /usr/bin/grep -q '"ok"[[:space:]]*:[[:space:]]*true'; then
    (umask 077; mkdir -p "$pending_dir" && print -rn -- "$payload" > "$pending_dir/event-${type}-${run_id}-$(date +%s).json") 2>/dev/null || true
  fi
}

slot_managed=false
slot_payload=$(python3 -c 'import json,sys; print(json.dumps({"run_id":sys.argv[1],"project_path":sys.argv[2],"thread_id":sys.argv[3],"display_task":sys.argv[4],"pid":int(sys.argv[5])},ensure_ascii=False))' "$run_id" "$project_path" "$thread_id" "$display_task" "$$")
reply="$(post_json "$acquire_url" "$slot_payload" || true)"
while [[ -n "$reply" && "$reply" != *'"granted": true'* && "$reply" != *'"granted":true'* ]]; do sleep 2; reply="$(post_json "$acquire_url" "$slot_payload" || true)"; done
[[ -n "$reply" ]] && slot_managed=true

started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
start_payload=$(python3 -c 'import json,sys; d={"type":"start","run_id":sys.argv[1],"started_at":sys.argv[2],"model":"deepseek-v4-flash","reasoning":"max","task_summary":sys.argv[3],"display_task":sys.argv[4],"project_path":sys.argv[5]}; d.update({"thread_id":sys.argv[6]} if sys.argv[6] else {}); print(json.dumps(d,ensure_ascii=False))' "$run_id" "$started_at" "$brief" "$display_task" "$project_path" "$thread_id")
write_event "$start_payload" start

"$cli" exec -p deepseek --sandbox workspace-write --skip-git-repo-check --color never "$brief"
exit_code=$?
ended_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
end_payload=$(python3 -c 'import json,sys; c=int(sys.argv[3]); print(json.dumps({"type":"end","run_id":sys.argv[1],"ended_at":sys.argv[2],"exit_status":"success" if c==0 else "failure","exit_code":c}))' "$run_id" "$ended_at" "$exit_code")
write_event "$end_payload" end
if $slot_managed; then post_json "$release_url" "{\"run_id\":\"$run_id\"}" >/dev/null || true; fi
exit "$exit_code"
