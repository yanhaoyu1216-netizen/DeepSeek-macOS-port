Implement only the macOS process start-time adapter in
`desktop-pet/core/src/process_time.rs`.

Replace the current non-Windows `Unsupported` stub with a macOS implementation
that reads a PID's start time using the macOS `libproc` API or `sysctl`; it must
not read environment variables, command lines, file handles, or credentials.
Map absent PID to `ProcessTime::Gone`, inaccessible/invalid data to
`ProcessTime::Unreadable`, and a live PID to `Elapsed`. Add macOS tests that
spawn a harmless child process and verify live elapsed time and a terminated
PID. Keep the Windows implementation unchanged. Retain a generic unsupported
fallback only for non-Windows, non-macOS targets.

Do not inspect or modify anything outside `desktop-pet/core/`. Do not use the
network or add Cargo dependencies. Run only:
`cargo test --manifest-path desktop-pet/core/Cargo.toml`.
