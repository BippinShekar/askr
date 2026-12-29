# Handover: bippin

Last updated: 2026-12-29 22:13

*Source of truth: `handover_bippin.json`*


## Task
Askr's voice listener now idles without eating CPU, Juno's OAuth calls work on 5.x models, background tasks are routed to Haiku, Sonnet, or Opus by difficulty, decision and rejection logs are deduplicated, and the cross-repo Bash guard blocks only real writes into other git repos.

## Discussion
Askr is a Claude Code companion made of hooks, a Cursor/VS Code extension, the Juno voice assistant and behavioural prefs. The 5.x model 429s were caused by OAuth calls missing Claude Code's identity system block, which is now prepended by _prepare_body in clients/claude.py. Voice and background calls use Haiku 5.5, web search uses Sonnet 5.6, and delegated voice tasks pick a tier (light/standard/heavy) that maps to a model and effort. The cross-repo guard was rewritten to detect actual write targets (redirects, rm/mv/cp, sed -i, curl -o, archive extraction, git writes) and to block only writes into other git checkouts that predate the session; reads and writes outside any repo pass. Known accepted gap: writes made from inside a script (python -c, Node) are not detected.

## Accomplishments
- [x] Voice listener CPU reduced: live preview gated to active conversation, push-to-talk and dictation; Whisper temperature retries removed; Whisper capped at 2 threads (a5ff9fc). Wake-word accuracy held at 48/48.
- [x] Verified YouTube search-and-play works through the existing voice agent (web_search + open_url) with no code change
- [x] Cross-repo Bash guard rewritten to block only real writes into other git repos the session didn't create (eb2007e). Replay of ~29k real commands: 864 blocks down to 53, all genuine cross-repo writes. 920 tests pass.
- [x] Decision and rejection dedup compares normalised text and checks at write time in checkpoint, stop and post-tool-use hooks (db11e6e)
- [x] askr dedup CLI command added and run on askr's own decisions.jsonl, 1191 to 793 rows (1529740)
- [x] 5.x 429s fixed by adding Claude Code identity block to OAuth calls; budgets raised (checkpoint 16000 tokens); prices and model windows updated; voice and background calls moved to Haiku 5.5, web search to Sonnet 5.6 (0e1153e)
- [x] Background claude -p tasks choose model and effort by difficulty: light Haiku 5.5/low, standard Sonnet 5.6/medium, heavy Opus 5.6/high; task folders made unique for same-second tasks (d816d98)
- [x] askr ide install|reload reloads every Cursor window at once (9db019a)
- [x] Voice dictation types into the app in front or a named app (b0fd183)

## Next Actions
1. Verify the uncommitted askr_state/decisions.jsonl diff before committing: it removes the 2026-07-30 14:22 decision line about not routing production LLM calls through the OAuth bypass, and it adds the 2026-12-29 decisions. Confirm the removal is intended.
   *Why: The diff deletes an audit-trail decision, which the project rules forbid; the state record reports no uncommitted files, so the two disagree and need reconciling.*
2. Run `askr ide install` once manually, then reload each Cursor window to apply the extension update.
   *Why: The extension update only takes effect after install and per-window reload.*
3. Measure voice listener CPU with a video or music playing in the background to confirm load fell from 2-5 cores to near-idle.
   *Why: The CPU fix (a5ff9fc) is committed but its effect has not been measured under real background audio.*
4. Optional: add a spoken confirmation to the voice agent when it opens YouTube (e.g. 'Playing Frank Ocean but it's House Music') if the user wants feedback.
   *Why: Requested as optional; depends on the user's preference.*

## Decisions
- [SUPERSEDED] Exempt read-only Bash commands (cat, ls, tail, grep) from cross-repo block guard while maintaining write/edit security — Replaced by the write-target guard in eb2007e, which detects actual writes rather than whitelisting read commands
- Cross-repo Bash guard blocks only real write targets (redirects, file-mutating commands, sed -i, curl -o, archive extraction, git writes) that land inside a git repo whose .git predates the session; reads, unknown programs and writes outside any repo pass — Previous logic treated any unrecognised command as a write and counted every path in it, producing 864 false blocks in about 29k real commands
- Writes made from inside a script (python -c, Node) are not detected by the cross-repo guard — Blocking all script runs made the guard unusable; accepted gap
- Every askr OAuth call prepends Claude Code's identity line as a separate first system block; temperature, top_p and top_k are omitted for 5.x models — Without the identity block the OAuth token returns 429 for models other than Haiku 4.5; 5.x models reject sampling params with 400
- Voice and background calls use claude-haiku-5-5; web search uses claude-sonnet-5-6 — Haiku 5.5 is the cheapest 5.x model for voice turns; Sonnet 5.6 supports the web_search tool
- Background claude -p tasks are routed by difficulty tier: light = Haiku 5.5/low, standard = Sonnet 5.6/medium, heavy = Opus 5.6/high; the voice delegate_task tool requires a difficulty field — Matches the user's direction that simple tasks go to cheaper models and heavy orchestration goes through claude -p at higher effort
- Decision and rejection duplicate detection compares normalised text (case-insensitive, whitespace-collapsed, markdown stripped) rather than raw JSON, and runs at write time as well as at checkpoint — Raw JSON matching failed on escaped characters, dashes, quotes and non-ASCII, letting duplicates accumulate
- askr dedup is an explicit user-run CLI command, not a background process — Deduplication is a maintenance action; the user should run it deliberately and see what was removed
- Live preview transcription runs only during active voice conversations, push-to-talk or dictation; Whisper temperature retries are disabled and Whisper is capped at 2 CPU threads — Constant live preview consumed about 1 core at idle; retries on music spiked to 4.6 cores

## User-Rejected Approaches
- **Cross-repo Bash guard that treats any command it does not recognise as a write and blocks every path in it, including reads of other folders** — "the cross repor guard is too stringent and too literal to be useful for anything" (domain: askr/hooks/pre_tool_use.py)

## Failed Approaches
- Sending OAuth calls for 5.x models without the Claude Code identity block, or with it merged into one system string — Returned 429 rate_limit_error; only a separate first system block with the exact identity line works (Haiku 4.5 was unaffected)
- Sending temperature with 5.x models — Returned 400; 5.x models reject sampling parameters
- Checkpoint max_tokens of 4000 for handover generation — Output truncated at 4000 tokens and fell back to the mechanical summary; raised to 16000
- Guard treating every unrecognised Bash command as a write and every path in it as a write target — 864 false blocks in about 29k real commands, including plain reads, interpreter runs and sed scripts
- Exempting temp directories from the guard without a git-repo check — Broke permission tests, since test repos live under /var/folders; now a git repo in temp still counts
- Running system python3 (3.9) for tests — Failed on tuple[str,str] | None syntax; use the project venv
- Task folders named by timestamp to the second — Two tasks started in the same second overwrote each other; folders now get a numeric suffix

## Files In Play
- `askr/voice/loop.py`
- `askr/voice/stt.py`
- `askr/voice/agent.py`
- `askr/voice/talker.py`
- `askr/voice/tasks.py`
- `askr/voice/addressee.py`
- `askr/hooks/pre_tool_use.py`
- `askr/hooks/stop.py`
- `askr/hooks/post_tool_use.py`
- `askr/session/checkpoint.py`
- `askr/session/cost.py`
- `askr/session/model_windows.py`
- `askr/session/usage_api.py`
- `askr/state/dedup.py`
- `askr/cli/askr.py`
- `askr/clients/claude.py`
- `askr/utils/logger.py`
- `askr/utils/config.py`
- `tests/test_pre_tool_use_guard.py`
- `tests/test_cross_repo_writes_only.py`
- `tests/test_state_dedup.py`
- `tests/test_cli_dedup.py`
- `tests/test_claude_transport.py`
- `tests/test_voice_tasks.py`
- `tests/test_voice_loop.py`
- `tests/test_voice_talker.py`
- `askr_state/decisions.jsonl`

## Relational Files
- `askr/clients/claude.py` (configures): Holds the identity block, 5.x model constants, per-mode effort and token budgets, and _prepare_body
- `askr/voice/tasks.py` (imported_by): TIERS map and tier_of are used by the voice loop to choose model and effort
- `askr/voice/loop.py` (imports): _tool_delegate calls tasks.tier_of and tasks.start with the tier
- `askr/hooks/pre_tool_use.py` (tested_by): Guard rewrite is covered by tests/test_cross_repo_writes_only.py and tests/test_pre_tool_use_guard.py
- `askr/state/dedup.py` (imported_by): existing_keys and compact are used by checkpoint, stop, post_tool_use and the askr dedup CLI
- `askr/session/checkpoint.py` (imports): Write-time dedup of decisions and rejections from handovers

## Blockers
- askr_state/decisions.jsonl working-tree diff removes the 2026-07-30 14:22 leaps decision line, while git status reports no uncommitted files; reconcile before any commit
