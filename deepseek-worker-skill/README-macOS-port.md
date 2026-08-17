# macOS port note

`SKILL.md` is the current behavior contract. Before installing this skill on macOS:

1. create `scripts/run-deepseek-worker.sh` from the Windows Runner protocol reference;
2. update the invocation line in `SKILL.md` from `.ps1` to `.sh`;
3. preserve the event, slot, pending-file, Chinese `DisplayTask`, exit-code and project-queue semantics;
4. verify `codex exec -p deepseek` uses `deepseek-v4-flash` with reasoning `max`;
5. then copy the completed skill to `~/.codex/skills/deepseek-worker/` and open a new Codex task.

Do not install the current folder unchanged: its Runner is Windows-only reference material.
