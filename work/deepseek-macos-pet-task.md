# DeepSeek Desktop Pet macOS native port

Implement the remaining macOS-specific port in this project.  Work only in
`desktop-pet/` (including its README if needed).  Do not change any file under
`~/.codex`, the Monitor, the Worker runner, credentials, or default models.
Do not use Windows reference scripts, AppleScript, Automation permissions,
network uploads, publishing, Git resets/cleans/restores, or destructive cleanup.

Requirements:

1. Keep the React assets and existing logic.  Make the Tauri shell work
   natively on macOS: a real cross-platform single-instance guard, macOS
   process start-time support so hover elapsed time is present, accessory/agent
   semantics (no normal Dock icon; retain menu bar tray), and a macOS `.icns`
   bundle icon derived from the supplied PNG.
2. The Monitor is always the fixed loopback URL `http://127.0.0.1:4174/`.
   Do not send credentials or task body to it.  Keep a non-AppleScript fallback
   that opens this URL when a browser window cannot be restored.
3. Preserve the desktop-bottom window behavior and document any macOS window
   manager limitations truthfully.  Do not claim Mac App Store compatibility
   for the transparent desktop window.
4. The non-Windows implementation must have meaningful tests, not a stub.
   Use a small safe dependency only if necessary and lock it.  Verify macOS
   compilation and tests.  Build only for the local Apple Silicon architecture;
   do not add universal builds.
5. Run these acceptance commands in order after implementation and fix failures
   within the project scope:

```zsh
npm install
npm test
npm run build
cargo test --manifest-path core/Cargo.toml
npm run tauri -- build
```

Do not install the resulting app or dmg into `/Applications`; only leave build
artifacts in the standard Tauri build directory.  Report changed files and the
exact test/build results.
