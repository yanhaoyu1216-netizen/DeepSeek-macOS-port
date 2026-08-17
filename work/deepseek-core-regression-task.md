Fix exactly two existing core test failures, only under `desktop-pet/core/`:

1. `json::tests::parses_numbers_strictly` expects invalid JSON number `1.` to
return `JsonError::UnexpectedChar`. Make parser behavior match the tested API
without accepting invalid JSON.
2. `settings::tests::resolves_saved_monitor_or_falls_back_to_primary` expects
the saved position to be retained when it is valid on the selected monitor.
Fix the position-resolution implementation rather than weakening the test.

Keep the earlier macOS process-time adapter unchanged. Do not inspect or alter
anything outside `desktop-pet/core/`; do not use network or add dependencies.
Run `cargo test --manifest-path desktop-pet/core/Cargo.toml` and report the
result.
