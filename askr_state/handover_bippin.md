# Handover: bippin

Last updated: 2026-12-29 17:47

*Source of truth: `handover_bippin.json`*


## Task
Fixed CPU overhead from voice listener's live preview and Whisper retries (48/48 wake-word accuracy maintained); verified YouTube search and playback works end-to-end; confirmed voice agent handles complex multi-step requests without code changes.

## Discussion
Session 1 identified and fixed the real CPU spike: live preview transcription running constantly (~1 core) and Whisper's temperature fallback retries (~4.6 cores on continuous audio). The fix disables live preview outside active conversations/dictation and removes retry logic, capping Whisper to 2 threads. This session verified the fix didn't regress wake-word accuracy (48/48) and confirmed the existing voice agent already handles the user's YouTube request ('open youtube and play the album frank ocean but it's house mix') without modification—three real runs each opened the correct video in ~4.4 seconds via web search. No code changes were needed for part 2.

## Accomplishments
- [x] Disabled live preview transcription outside active voice conversations, push-to-talk, and dictation
- [x] Removed Whisper temperature fallback retries and capped Whisper to 2 CPU threads
- [x] Verified wake-word accuracy at 48/48 (maintained from 47/48 before CPU fix)
- [x] Tested voice agent's YouTube search and playback end-to-end; confirmed it works without modification
- [x] Committed CPU fix as a5ff9fc with detailed explanation of changes

## Next Actions
1. Measure actual CPU usage with a video or music playing in the background to confirm the fix reduced load from 2–5 cores to near-idle
   *Why: Benchmarks were synthetic; real-world verification with continuous background audio will confirm the fix is effective in daily use*
2. Run `askr ide install` once manually, then reload each Cursor window to apply the extension update uniformly
   *Why: First install requires manual per-window reload; subsequent installs will broadcast and reload automatically*
3. Re-add the UX rule to grid's CLAUDE.md once the extension is reinstalled: 'When designing UX solutions, examine real UI components and screenshots before proposing concepts; do not invent UI details from code skimming' with --scope project --project ~/Desktop/grid
   *Why: User kept this rule and needs it restored after the extension reinstall*
4. Optional: add spoken confirmation to voice agent when opening YouTube (e.g., 'Playing Frank Ocean but it's House Music') if the user wants feedback
   *Why: Current agent opens silently; confirmation would improve UX but is not required*

## Decisions
- Live preview transcription runs only during active voice conversations, push-to-talk, or dictation mode — Constant live preview consumed ~1 core even during silence; gating it to active interaction eliminates idle CPU overhead while preserving real-time feedback when needed
- Whisper temperature fallback retries are disabled; Whisper is capped at 2 CPU threads — Retries on music/noise spiked to 4.6 cores; disabling them and capping threads reduces sustained CPU load from ~1 core to ~0.2 cores per spoken command, acceptable for a voice assistant
- Voice agent uses existing web_search + open_url tools for YouTube requests; no dedicated play_youtube tool is needed — Real testing showed the agent already handles 'open youtube and play [query]' correctly in ~4.4 seconds; adding a dedicated tool would duplicate functionality

## Files In Play
- `askr/voice/loop.py`
- `askr/voice/stt.py`
- `askr/voice/agent.py`

## Relational Files
- `askr/voice/agent.py` (imports): VoiceAgent uses Whisper via stt.py and loop.py for live preview gating
- `askr/clients/claude.py` (imported_by): VoiceAgent sends requests to Claude via this client; web_search tool is server-side
