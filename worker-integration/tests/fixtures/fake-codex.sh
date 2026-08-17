#!/bin/sh
# 假 Codex CLI：只用于自检/人工复现，绝不调用真实模型或外网。
# FAKE_CODEX_MODE: success|failed|exec_error|protocol_error|sigint|sigterm
out=
while [ "$#" -gt 0 ]; do
  case "$1" in
    --output-last-message) out=$2; shift 2 ;;
    --cd) shift 2 ;;
    *) shift ;;
  esac
done
[ -n "$out" ] || exit 9
printf '%s\n' '{"type":"turn.completed","usage":{"input_tokens":11,"output_tokens":7,"cached_input_tokens":3,"cached_tokens":999,"cache_write_input_tokens":2,"reasoning_output_tokens":4,"input_tokens_cache_read":999,"prompt":"should-never-leak"}}'
mode=${FAKE_CODEX_MODE:-success}
case "$mode" in
  exec_error)
    exit 9
    ;;
  protocol_error)
    printf 'not a status line\n' > "$out"
    exit 0
    ;;
  sigint)
    ppid=${PPID:-}
    if [ -n "$ppid" ]; then kill -INT "$ppid" 2>/dev/null || true; fi
    printf 'status: passed\n' > "$out"
    exit 0
    ;;
  sigterm)
    ppid=${PPID:-}
    if [ -n "$ppid" ]; then kill -TERM "$ppid" 2>/dev/null || true; fi
    printf 'status: passed\n' > "$out"
    exit 0
    ;;
  failed)
    printf 'status: failed\n' > "$out"
    exit 0
    ;;
  *)
    printf 'status: passed\n' > "$out"
    exit 0
    ;;
esac
