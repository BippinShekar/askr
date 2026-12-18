# Handover: bippin

Last updated: 2026-12-18 19:28

*Source of truth: `handover_bippin.json`*


## Task
Fixed launch script delivery for new Claude sessions to use self-deleting scripts instead of terminal typing, preventing command-line overflow and race conditions; added cleanup for stale notification claim files; all 825 tests passing.

## Discussion
The askr project launches new Claude sessions by typing commands into terminals. With expanded MCP tool names, the typed command exceeded macOS terminal input limits (~1 KB), causing the line to be chopped, repeated, and never executed; the first prompt then landed in the shell. This session replaced terminal typing with a self-deleting launch script (tools and prompt passed as arguments), reducing typed input to a single short `bash <script>` line. Atomic notification claim files now prevent race conditions when multiple Cursor windows attempt simultaneous launches. The extension also clears claim files older than 24 hours on startup to prevent accumulation.

## Accomplishments
- [x] Replaced terminal typing of full launch command with self-deleting script delivery
- [x] Implemented atomic notification claim mechanism to prevent duplicate session launches
- [x] Added automatic cleanup of stale notification claim files (>24 hours old)
- [x] Created test_launch_script.py to verify launch script behavior
- [x] Verified all 825 tests pass after changes
- [x] Committed and pushed fix with extension auto-installation

## Next Actions
1. Test wake-word detection with 'askr' command and verify Terminal output captures transcriptions correctly
   *Why: Wake word detection is the entry point for voice-driven session launches; needs validation that sentences like 'I will use macOS' and 'Did you pick that up?' are being transcribed and routed properly*
2. Debug any missed wake-word detections and tune Whisper/calibration if needed
   *Why: Reliability of voice activation is critical for the always-on listening feature; gaps in detection will break the user experience*

## Decisions
- Launch scripts are self-deleting and passed as bash arguments, not typed into terminal — Terminal input buffer overflow at ~1 KB with expanded MCP tool names; script delivery avoids this limit entirely and ensures first message reaches Claude, not the shell
- Notification claim files are atomic per-launch and cleaned up after 24 hours — Prevents race conditions when multiple Cursor windows see the same launch notification; stale files accumulate without cleanup
- Use Haiku 4.5 for talker (not haiku-5-5 or sonnet models which return 429 over OAuth token) — Measured: haiku-4-5 works; haiku-5-5 and sonnet-5-5/4-6 return 429 over OAuth transport

## Failed Approaches
- Typing full launch command with all tools and prompt directly into terminal — macOS terminal input buffer limit (~1 KB) was exceeded by expanded MCP tool names; command was chopped, repeated, and never executed

## Files In Play
- `askr/ide/vscode-extension/main.js`
- `askr/session/lifecycle.py`
- `tests/test_launch_script.py`

## Relational Files
- `askr/cli/askr.py` (imports): Contains _install_ide_extension() called to deploy updated extension after changes
- `askr/session/lifecycle.py` (configures): Manages session launch lifecycle; updated to use script-based delivery instead of terminal typing
- `tests/test_launch_script.py` (tested_by): New test file verifying launch script generation and execution
