---
name: deepseek-worker
description: Delegate clearly scoped, long-running, or code-heavy implementation work to DeepSeek. Automatically invoke when a concrete design manual, implementation handoff, or detailed technical specification exists and the follow-on work entails substantial multi-file coding, repetitive edits, or testing; also invoke when the user says "用 DeepSeek 做" or equivalent. Keep GPT/Codex for planning, ambiguous requirements, architecture, permissions, payment, publishing, and Git pushes.
---

Use the Worker automatically only when both conditions hold: a concrete design manual/handoff/specification defines the implementation, and the remaining work is long-running or code-heavy. Treat the manual as the source of truth; turn it into a concise standalone brief with the goal, relevant paths, constraints, and acceptance checks. Also write a one-line Chinese `DisplayTask` that explains the user-visible work without internal prompts or paths. Then run `scripts/run-deepseek-worker.sh --display-task "<中文任务说明>" -- <brief>` from the current project.

If either condition is missing, keep the work in GPT/Codex until the design or scope is clear. Explicit user requests for DeepSeek still delegate after stating the scope.

The worker uses the isolated `deepseek` Codex profile. The local monitor schedules up to three Workers; tasks from the same project automatically queue, while different projects may run in parallel. Limit it to the current project. Do not send secrets, publish, push Git, alter permissions, or perform destructive cleanup. Inspect and report the result after it finishes.
