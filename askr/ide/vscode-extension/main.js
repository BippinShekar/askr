const vscode = require('vscode');
const fs     = require('fs');
const path   = require('path');
const os     = require('os');
const cp     = require('child_process');

const STATS_DIR         = path.join(os.homedir(), '.config', 'askr', 'stats');
const NOTIFICATION_PATH = path.join(os.homedir(), '.config', 'askr', 'notification.json');
const POLL_MS = 5000;

// Single-quote shell escaping — wrap in quotes, replace any literal ' with '\''.
function shellQuote(s) {
  return `'${String(s).replace(/'/g, `'\\''`)}'`;
}

// Runs a plain `askr ...` command with no visible terminal and no focus
// steal (2026-08-15) — createTerminal()+show() used to yank the user into a
// brand-new panel just to run a one-line, non-interactive command (Keep/
// Discard, Approve/Discard), leaving them stranded away from whatever they
// were actually doing. -l (login shell) matches lifecycle.py's own
// _patch_path() fix for the same problem on the Python side: a GUI-launched
// app (Cursor.app) doesn't inherit the interactive shell PATH that a real
// terminal would, so `askr` can 404 without it.
function runAskrSilently(args, opts = {}) {
  const command = 'askr ' + args.map(shellQuote).join(' ');
  cp.execFile('/bin/zsh', ['-l', '-c', command], { cwd: opts.cwd, timeout: 15000 }, (err) => {
    if (err) {
      vscode.window.showWarningMessage(`Askr: "${command}" failed — ${err.message}`);
    } else if (opts.successMessage) {
      vscode.window.showInformationMessage(opts.successMessage);
    }
  });
}

function latestStatsPath() {
  // No way to know which session_id belongs to "the chat the user is looking
  // at" from a VS Code status bar item — there's no per-terminal hook here,
  // unlike the CLI statusLine (which Claude Code feeds a real session_id on
  // stdin). So this just shows whichever session wrote most recently,
  // project-agnostic, the way it worked before per-project scoping was added.
  try {
    const files = fs.readdirSync(STATS_DIR).filter(f => f.endsWith('.json'));
    if (files.length === 0) return null;
    return files
      .map(f => path.join(STATS_DIR, f))
      .sort((a, b) => fs.statSync(b).mtimeMs - fs.statSync(a).mtimeMs)[0];
  } catch {
    return null;
  }
}

// Colours — applied to the entire status bar item
const COLOR_OK   = '#98c379';  // green
const COLOR_WARN = '#e5c07b';  // amber
const COLOR_HIGH = '#e06c75';  // red-orange
const COLOR_CRIT = '#ff5555';  // bright red
const COLOR_IDLE = '#6b7280';  // grey — no active session

function severityColor(pct) {
  if (pct >= 65) return COLOR_CRIT;   // checkpoint fires here
  if (pct >= 50) return COLOR_HIGH;   // getting full
  if (pct >= 35) return COLOR_WARN;
  return COLOR_OK;
}

function resetCountdown(isoStr) {
  try {
    const remainMs = new Date(isoStr) - Date.now();
    if (remainMs <= 0) return 'resets now';
    const h = Math.floor(remainMs / 3_600_000);
    const m = Math.floor((remainMs % 3_600_000) / 60_000);
    return h > 0 ? `resets in ${h}h ${m}m` : `resets in ${m}m`;
  } catch {
    return null;
  }
}

function shortCountdown(isoStr) {
  try {
    const remainMs = new Date(isoStr) - Date.now();
    if (remainMs <= 0) return '↺now';
    const h = Math.floor(remainMs / 3_600_000);
    const m = Math.floor((remainMs % 3_600_000) / 60_000);
    return h > 0 ? `↺${h}h${String(m).padStart(2, '0')}m` : `↺${m}m`;
  } catch {
    return null;
  }
}

function buildLabel(ctxPct, quotaPct, quotaResetIso, isLive, ctxLabel) {
  // Format: "askr  quota 32% ↺4h10m  chat 68%"
  // Warnings appended when either hits 80%+
  const parts = ['askr'];

  // Quota section — most important (causes waits when exhausted)
  if (quotaPct !== null) {
    const warn = quotaPct >= 90 ? ' ⚠' : quotaPct >= 80 ? ' !' : '';
    const reset = quotaResetIso ? (' ' + shortCountdown(quotaResetIso)) : '';
    parts.push(`quota ${quotaPct.toFixed(0)}%${warn}${reset}`);
  }

  // Context section — per-chat window
  const ctxWarn = ctxLabel === 'checkpoint' ? ' ⚠' : ctxLabel === 'getting full' ? ' !' : '';
  parts.push(`chat ${ctxPct}%${ctxWarn}`);

  // Stale indicator
  if (!isLive) parts.push('…');

  return parts.join('  ');
}

function buildTooltip(s, ctxPct, isLive) {
  const ctxTokens = (s.context_tokens  || 0).toLocaleString();
  const ctxWindow = (s.context_window  || 200_000).toLocaleString();
  const ctxLabel  = s.context_label    || 'ok';
  const quotaPct  = s.quota_pct        ?? null;
  const quota7d   = s.quota_7d_pct     ?? null;
  const resetIso  = s.quota_reset_at   || null;
  const model     = s.model            || 'claude';
  const turns     = s.turns            || 0;

  const statusLine = isLive ? '**Active session**' : '**No active session** — stats from last open chat';

  const ctxAlerts = {
    'checkpoint':   '\n\nCheckpointing now — askr saves state and opens a new chat.',
    'getting full': '\n\nPast 50%. Askr checkpoints at 65% to buffer extended-thinking turns.',
  };
  const ctxAlert = ctxAlerts[ctxLabel] || '';

  let quotaBlock = '';
  if (quotaPct !== null) {
    const resetStr  = resetIso ? resetCountdown(resetIso) : null;
    const resetLine = resetStr ? `\n\n${resetStr} (5-hour Anthropic window)` : '';
    const q7dLine   = quota7d !== null ? `\n\n7-day usage: **${quota7d.toFixed(0)}%**` : '';
    const qAlert    = quotaPct >= 90
      ? '\n\nAt limit — askr will checkpoint and wait for reset.'
      : quotaPct >= 80
      ? '\n\nApproaching limit — checkpoint will fire at 90%.'
      : '';
    quotaBlock = `\n\n---\n\n**Session quota: ${quotaPct.toFixed(0)}% used**${q7dLine}${resetLine}${qAlert}`;
  } else {
    quotaBlock = '\n\n---\n\n*Session quota: loading...*';
  }

  const md = new vscode.MarkdownString(
    `**Askr** — Claude Code session tracker\n\n`
    + `${statusLine}\n\n`
    + `---\n\n`
    + `**This chat: ${ctxPct}% full** (${ctxTokens} / ${ctxWindow} tokens)\n\n`
    + `Each new chat starts at 0%. Askr checkpoints at 65% — extended thinking can add 40-80K tokens per turn, so we fire early to avoid Claude auto-compacting first.`
    + ctxAlert
    + `\n\n${turns} turns · ${model}`
    + quotaBlock
    + `\n\n---\n\n*Click to run \`askr status\` in terminal*`
  );
  md.isTrusted = true;
  return md;
}

// Cache of the last successfully-read stats, keyed by nothing (single project per
// window). A transient read failure — the Python side writes stats files with a
// plain open()+json.dump (not atomic: temp file + rename), so the extension's 5s
// poll can catch a half-written file mid-write and get a JSON parse error, or the
// file can be deleted out from under it by the daemon's cleanup — must NOT blank
// the status bar. It should keep showing the last known-good reading, greyed out,
// until a fresh read succeeds. Hiding on every transient hiccup is what made the
// indicator "vanish" for no reason.
let _lastGoodResult = null;

function readStats() {
  try {
    const statsPath = latestStatsPath();
    if (!statsPath) return _lastGoodResult;
    const raw     = fs.readFileSync(statsPath, 'utf8');
    const s       = JSON.parse(raw);
    const staleMs = Date.now() - fs.statSync(statsPath).mtimeMs;

    if (staleMs > 7_200_000) {
      // Genuinely stale (no session in 2h+) — let it go, not a transient failure.
      _lastGoodResult = null;
      return null;
    }

    const ctxPct       = Math.round((s.context_pct || 0) * 100);
    const ctxLabel     = s.context_label  || 'ok';
    const quotaPct     = s.quota_pct      ?? null;
    const quotaResetIso = s.quota_reset_at || null;
    const isLive       = staleMs < 120_000;

    // Colour driven by whichever metric is more critical
    const maxPct = Math.max(ctxPct, quotaPct ?? 0);
    const color  = isLive ? severityColor(maxPct) : COLOR_IDLE;

    _lastGoodResult = {
      label:   buildLabel(ctxPct, quotaPct, quotaResetIso, isLive, ctxLabel),
      color,
      tooltip: buildTooltip(s, ctxPct, isLive),
    };
    return _lastGoodResult;
  } catch {
    // Transient read/parse failure (write race, file deleted mid-poll) — keep
    // showing the last known-good reading instead of hiding the item.
    return _lastGoodResult;
  }
}

// Best-effort terminal-content reading (2026-08-10, generalized 2026-08-11).
// There's no VS Code API to read a terminal's rendered content directly —
// sendText() (used everywhere below to launch companions) is write-only, and
// the proposed onDidWriteTerminalData API needs --enable-proposed-api, not
// viable for a normally-installed extension. This uses only stable APIs:
// select-all + copy-selection on the given terminal, then reads the copied
// scrollback back off the system clipboard as plain text. Fragile by
// nature — tied to whatever the terminal currently has rendered — so
// callers should fail closed on an unrecognized buffer, not guess.
//
// Visible side effect: this actually selects text in the target terminal
// (matching how a user would manually copy it) and briefly focuses it via
// show(true) — only call this against a terminal askr has a real reason to
// read right now, not speculatively.
async function readTerminalBuffer(term) {
  if (!term) return null;
  let original = null;
  try {
    original = await vscode.env.clipboard.readText();
  } catch { /* clipboard read is best-effort too — proceed without a restore point */ }
  try {
    term.show(true);
    await vscode.commands.executeCommand('workbench.action.terminal.selectAll');
    await vscode.commands.executeCommand('workbench.action.terminal.copySelection');
    return await vscode.env.clipboard.readText();
  } catch {
    return null;
  } finally {
    if (original !== null) {
      try { await vscode.env.clipboard.writeText(original); } catch { /* best-effort restore */ }
    }
  }
}

const DECOR_CHARS = /[─-╿]/g; // box-drawing block used to frame the input line

function extractPendingInput(buffer) {
  if (!buffer) return null;
  const lines = buffer.split(/\r?\n/).map(l => l.replace(DECOR_CHARS, '').trim());
  let end = lines.length - 1;
  while (end >= 0 && lines[end] === '') end--;
  if (end < 0) return null;
  let start = end;
  while (start >= 0 && lines[start] !== '' && !lines[start].startsWith('>')) start--;
  if (start < 0 || !lines[start].startsWith('>')) return null; // no confident prompt marker — don't guess
  const pending = lines.slice(start, end + 1)
    .map((l, i) => (i === 0 ? l.replace(/^>\s*/, '') : l))
    .join(' ')
    .replace(/\s+/g, ' ')
    .trim();
  return pending || null;
}

// Companion-launch readiness probe (2026-08-18): sendText() is fire-and-
// forget, so the launch prompt used to be sent after a blind 4s setTimeout
// regardless of whether the `claude` CLI had actually finished booting.
// Confirmed live: under load (several companions spawning within the same
// few minutes) cold start routinely exceeds 4s, so the prompt+\r landed on
// a terminal that wasn't listening yet and was silently dropped — an idle
// companion terminal sitting on the banner with nothing typed into it, no
// error anywhere. Reuses readTerminalBuffer to poll for the empty ready
// prompt ('>' with nothing after it) before sending. Still sends
// unconditionally once the bounded wait is exhausted, so this degrades to
// the old blind-send behavior in the worst case rather than ever hanging.
function isPromptReady(buffer) {
  if (!buffer) return false;
  const lines = buffer.split(/\r?\n/).map(l => l.replace(DECOR_CHARS, '').trim());
  let end = lines.length - 1;
  while (end >= 0 && lines[end] === '') end--;
  return end >= 0 && lines[end] === '>';
}

async function waitForClaudeReady(terminal, checkDelaysMs = [6000, 5000]) {
  for (const delay of checkDelaysMs) {
    await new Promise(r => setTimeout(r, delay));
    if (isPromptReady(await readTerminalBuffer(terminal))) return;
  }
}

async function captureUnsentInput() {
  const term = vscode.window.activeTerminal;
  if (!term) return null;
  const buffer = await readTerminalBuffer(term);
  return extractPendingInput(buffer);
}

// Same-session rate-limit-resume feature, Stage 2 (2026-08-11): bridges
// Python's PID-based session tracking (which knows nothing about VS Code
// terminal objects) to vscode.window.terminals (which knows nothing about
// Claude session_ids). terminal.processId resolves to the PID of the SHELL
// running inside that terminal, not `claude` itself — Python walks the
// process-ancestor chain from the claude PID upward (lifecycle.
// _get_ancestor_pids) and hands over the resulting PID list; this just
// needs ANY of them to match, not a specific identified "shell" PID.
async function findTerminalByAncestorPids(ancestorPids) {
  // Diagnostic instrumentation (2026-09-04): the quota_resume_cont miss
  // reported live left no trace of why — no match log, no error log, no
  // unhandled-rejection log either. Wrapping the whole body and logging the
  // full terminal/pid landscape on every call (not just failures) so a
  // repeat miss is diagnosable from Log (Extension Host) instead of guessed
  // at again. Remove once the root cause is confirmed and fixed.
  try {
    if (!ancestorPids || !ancestorPids.length) {
      console.warn('Askr: findTerminalByAncestorPids called with no ancestorPids');
      return null;
    }
    const wanted = new Set(ancestorPids);
    const seen = [];
    for (const term of vscode.window.terminals) {
      let pid;
      try {
        pid = await term.processId;
      } catch (e) {
        seen.push({ name: term.name, pid: 'ERROR: ' + e });
        continue;
      }
      seen.push({ name: term.name, pid });
      if (pid && wanted.has(pid)) {
        console.log(`Askr: findTerminalByAncestorPids matched terminal "${term.name}" (pid ${pid}) against wanted ${JSON.stringify(ancestorPids)}`);
        return term;
      }
    }
    console.warn(`Askr: findTerminalByAncestorPids found NO match. wanted=${JSON.stringify(ancestorPids)} vscode.window.terminals(${vscode.window.terminals.length})=${JSON.stringify(seen)}`);
    return null;
  } catch (e) {
    console.error(`Askr: findTerminalByAncestorPids threw: ${e && e.stack || e}`);
    return null;
  }
}

// Starting Claude in a new terminal. Found 2026-12-16: these launches used to
// TYPE `claude --allowedTools <every approved tool>` into the shell, then type
// the first prompt once Claude "looked ready". With MCP tool names the line
// passed what a macOS tty accepts as typed input (~1 KB), got chopped and
// repeated, Claude never started — and the prompt was then typed into zsh,
// where an apostrophe left it at `quote>`. Now everything goes into a small
// launch script (prompt passed to claude as an argument, nothing typed after)
// and the only thing typed is `bash '<script>'`. The script deletes itself.
const LAUNCH_DIR = path.join(os.homedir(), '.config', 'askr', 'launch');

function launchClaude(terminal, { tools = [], prompt = '', summary = '' } = {}) {
  fs.mkdirSync(LAUNCH_DIR, { recursive: true });
  const file = path.join(LAUNCH_DIR, `claude-${Date.now()}-${process.pid}.sh`);
  const lines = ['#!/bin/bash', 'rm -f "$0"'];
  if (summary) lines.push(`printf '%s\\n\\n' ${shellQuote('askr — previous session: ' + summary)}`);
  const args = ['claude'];
  if (tools && tools.length) args.push('--allowedTools', shellQuote(tools.join(',')));
  if (prompt) args.push(shellQuote(prompt));
  lines.push('exec ' + args.join(' '));
  fs.writeFileSync(file, lines.join('\n') + '\n', { mode: 0o700 });
  terminal.sendText(`bash ${shellQuote(file)}`);
}

async function openContextCompanion(n) {
  const capturedInput = await captureUnsentInput();

  const goal = n.goal ? ` Picking up: ${n.goal}` : '';
  // last_summary (lifecycle._open_companion_session, 2026-08-10): a TL;DR of
  // what the companioned session last did, read back from the handover it
  // just wrote — so the user doesn't have to switch to the old session just
  // to see what it said before deciding whether to work in this new one.
  const summaryPreview = n.last_summary
    ? ` Last session: ${n.last_summary.length > 200 ? n.last_summary.slice(0, 200) + '…' : n.last_summary}`
    : '';
  const carriedOver = capturedInput ? ` Carried over what you were typing — continue it in the new window.` : '';
  vscode.window.showInformationMessage(`Askr: Context saved — opening a fresh companion session. Your current one keeps running.${goal}${summaryPreview}${carriedOver}`);

  const termOpts = { name: 'askr — new session' };
  if (n.project_path) termOpts.cwd = n.project_path;
  const terminal = vscode.window.createTerminal(termOpts);
  terminal.show();
  const defaultPrompt = n.prompt || 'Read the handover and start on the Next Action immediately. Work autonomously.';
  const launchPrompt = capturedInput
    ? `Read the handover for full context, then continue with what the user was about to ask: ${capturedInput}`
    : defaultPrompt;
  const summary = (n.last_summary || '').replace(/\s+/g, ' ').trim();
  launchClaude(terminal, { tools: n.allowed_tools, prompt: launchPrompt, summary });
}

function checkNotification() {
  try {
    if (!fs.existsSync(NOTIFICATION_PATH)) return;
    const n = JSON.parse(fs.readFileSync(NOTIFICATION_PATH, 'utf8'));
    if (n.shown) return;

    // If the notification targets a specific project, only handle it in the
    // matching workspace. Other windows skip it; Terminal.app fallback fires
    // after 6s if no window claims it.
    const currentWorkspace = vscode.workspace.workspaceFolders?.[0]?.uri?.fsPath || '';
    if (n.project_path && currentWorkspace && n.project_path !== currentWorkspace) return;

    // Claim it atomically: several Cursor windows poll this file, and the
    // read-then-write of `shown` below let two of them handle (and launch)
    // the same notification. First exclusive create wins.
    const claim = `${NOTIFICATION_PATH}.claim-${String(n.timestamp || n.type || '').replace(/[^0-9A-Za-z]/g, '')}`;
    try {
      fs.writeFileSync(claim, String(process.pid), { flag: 'wx' });
    } catch {
      return;
    }

    n.shown = true;
    fs.writeFileSync(NOTIFICATION_PATH, JSON.stringify(n));

    if (n.type === 'context') {
      // Capture BEFORE anything else touches focus/clipboard — creating and
      // showing the new terminal below would make it the active one, and by
      // then whatever the user had typed into the old terminal's prompt is no
      // longer reachable via activeTerminal.
      openContextCompanion(n);
    } else if (n.type === 'compaction_prevented') {
      // Emergency PreCompact kill (askr/hooks/pre_compact.py) — the session
      // was stopped before Claude Code's own compaction could compress it.
      // Deduped per session_id on the Python side, so this fires once per
      // affected session, not once per repeated PreCompact trigger.
      vscode.window.showInformationMessage(`Askr: ${n.message}`);
      if (n.opened_companion) {
        const termOpts = { name: 'askr — companion (full memory)' };
        if (n.project_path) termOpts.cwd = n.project_path;
        const terminal = vscode.window.createTerminal(termOpts);
        terminal.show();
        launchClaude(terminal, {
          tools: n.allowed_tools,
          prompt: n.prompt || 'Read the handover and continue immediately. Work autonomously.',
        });
      }
    } else if (n.type === 'quota') {
      // Quota trigger's own richer message (lifecycle._write_notification) —
      // no terminal to open here: the daemon opens the companion itself once
      // the account's quota actually resets, this is purely informational.
      vscode.window.showInformationMessage(`Askr: ${n.message}`);
    } else if (n.type === 'quota_exhausted_wait') {
      // Same-session rate-limit-resume, step 1 (2026-08-12): quota is
      // confirmed genuinely exhausted via askr's own ground-truth API poll
      // (lifecycle._wait_until_quota_near_exhausted) — not a guess. Send
      // Escape into the exact terminal running that session, proven
      // equivalent to manually selecting "Stop and wait for limit to
      // reset" (see the compaction_prevented history above). Safe even if
      // the menu hasn't rendered yet: at a normal idle prompt, Escape is a
      // harmless no-op.
      vscode.window.showInformationMessage(`Askr: ${n.message}`);
      findTerminalByAncestorPids(n.ancestor_pids).then(term => {
        if (term) term.sendText('\x1b', false);
        else console.warn(`Askr: quota_exhausted_wait found no terminal matching ancestor_pids ${JSON.stringify(n.ancestor_pids)} — Escape not sent (harmless: Claude Code shows its own rate-limit prompt regardless)`);
      }).catch(e => console.error(`Askr: quota_exhausted_wait handler threw: ${e && e.stack || e}`));
    } else if (n.type === 'quota_resume_cont') {
      // Same-session rate-limit-resume, step 2: reset genuinely arrived with
      // no premature activity detected (lifecycle._watch_for_premature_activity) —
      // resume the same session's in-flight work in place instead of only
      // ever handing the user a fresh companion.
      //
      // Found 2026-09-04: findTerminalByAncestorPids can miss (terminal
      // closed/reopened, window reloaded, or a Cursor "Agents" panel terminal
      // that isn't a real vscode.window.Terminal). Previously this failed
      // completely silently — the daemon writes the notification and marks
      // itself done with no ack from this side, so a miss here meant the
      // session sat stuck at the rate-limit prompt forever with zero
      // indication anything went wrong. This is the one step that actually
      // has to land, so a miss must be loud and tell the user what to type.
      vscode.window.showInformationMessage(`Askr: ${n.message}`);
      findTerminalByAncestorPids(n.ancestor_pids).then(term => {
        if (term) {
          term.sendText(n.resume_text || 'cont', true);
        } else {
          vscode.window.showWarningMessage(
            `Askr: quota reset, but couldn't find the original terminal to auto-resume it — type "${n.resume_text || 'cont'}" there yourself to continue.`
          );
          console.warn(`Askr: quota_resume_cont found no terminal matching ancestor_pids ${JSON.stringify(n.ancestor_pids)} — '${n.resume_text || 'cont'}' not sent`);
        }
      }).catch(e => console.error(`Askr: quota_resume_cont handler threw: ${e && e.stack || e}`));
    } else if (n.type === 'goal_launch') {
      const goal = n.goal || '';
      const termOpts = { name: `askr — ${goal.slice(0, 40)}` };
      if (n.project_path) termOpts.cwd = n.project_path;
      const terminal = vscode.window.createTerminal(termOpts);
      terminal.show();
      launchClaude(terminal, {
        tools: n.allowed_tools,
        prompt: n.prompt || `Read the handover and work on this goal autonomously: ${goal}`,
      });
      vscode.window.showInformationMessage(`Askr: Starting session — ${goal.slice(0, 80)}`);
    } else if (n.type === 'goal_check') {
      // Stale inferred goals — ask user what to do, log the outcome
      const goals = (n.goals || []).map(g => g.text);
      const preview = goals.slice(0, 2).map(g => `"${g.length > 40 ? g.slice(0, 40) + '…' : g}"`).join(', ');
      const summary = goals.length === 1
        ? `Goal stale for ${n.goals[0].hours}h: "${goals[0]}"`
        : `${goals.length} goals stale 6h+: ${preview}`;
      vscode.window.showWarningMessage(
        `Askr: ${summary}`,
        'Mark Done', 'Discard', 'Keep'
      ).then(action => {
        if (!action || action === 'Keep') return;
        const sub = action === 'Mark Done' ? 'done' : 'discard';
        goals.forEach(g => runAskrSilently(['goal', sub, g]));
      });
    } else if (n.type === 'behavior_confirm') {
      // High-confidence behavioral preference(s) detected from this session's
      // conversation (askr Phase 3.9). Ask the user before touching CLAUDE.md —
      // if this notification is never claimed, checkpoint.py's fallback worker
      // auto-persists it headless after FALLBACK_DELAY_SECONDS and posts to
      // Discord instead. Mirrors goal_check's aggregate Keep/Discard-over-a-
      // batch pattern.
      const rules = n.rules || [];
      const preview = rules
        .map(r => `"${r.rule.length > 60 ? r.rule.slice(0, 60) + '…' : r.rule}"`)
        .join(', ');
      const summary = rules.length === 1
        ? `Detected preference: ${preview}`
        : `Detected ${rules.length} preferences: ${preview}`;
      vscode.window.showInformationMessage(
        `Askr: ${summary}`,
        'Keep', 'Discard'
      ).then(action => {
        if (!action) return;  // dismissed — stays in `askr prefs pending` untouched
        // The extension host's cwd is "/", so without an explicit project the
        // CLI used to try writing /CLAUDE.md and every Keep failed.
        const runOpts = n.project_path ? { cwd: n.project_path } : {};
        rules.forEach(r => {
          if (action === 'Keep') {
            const keepArgs = ['prefs', 'keep', r.rule, '--scope', r.scope || 'project'];
            if (n.project_path) keepArgs.push('--project', n.project_path);
            runAskrSilently(keepArgs, runOpts);
          } else {
            runAskrSilently(['prefs', 'discard', r.rule], runOpts);
          }
        });
      });
    } else if (n.type === 'reload_extension') {
      vscode.window.showInformationMessage(
        'Askr updated — reload the window to activate new changes.',
        'Reload Now'
      ).then(action => {
        if (action === 'Reload Now') {
          vscode.commands.executeCommand('workbench.action.reloadWindow');
        }
      });
    } else if (n.type === 'direction_proposal') {
      // High-confidence direction from a talk-only (research/strategy) session.
      // Don't auto-launch — let the user decide: run it now, queue it, or drop it.
      const preview = n.direction ? n.direction.slice(0, 120) : n.message;
      vscode.window.showInformationMessage(
        `Askr: ${preview}`,
        'Start Now',
        'Add to Goals',
        'Dismiss'
      ).then(action => {
        if (!action || action === 'Dismiss') return;
        if (action === 'Add to Goals') {
          // Just queues it — no interactive session to show here. The daemon
          // auto-launches it later on its own schedule, which fires its own
          // goal_launch notification (and its own terminal) when it actually starts.
          const dir = (n.direction || preview).slice(0, 120);
          runAskrSilently(['goal', 'add', dir], { cwd: n.project_path, successMessage: 'Askr: added to goals' });
        } else {
          // Start Now — this genuinely opens an interactive Claude session,
          // so a visible, focused terminal is the right call here.
          const termOpts = { name: 'askr', ...(n.project_path ? { cwd: n.project_path } : {}) };
          const terminal = vscode.window.createTerminal(termOpts);
          terminal.show();
          launchClaude(terminal, { tools: n.allowed_tools, prompt: n.prompt || n.direction || '' });
        }
      });
    } else if (n.type === 'direction_confirm' || n.type === 'direction_needed') {
      // Low-confidence or no direction signal — do NOT open a session automatically.
      // Ask the user what to work on; only open Claude once they provide a direction.
      const title = n.type === 'direction_needed'
        ? 'Askr: No direction found'
        : 'Askr: Direction unclear';
      vscode.window.showInputBox({
        title,
        prompt: n.message,
        value: n.direction || '',
        placeHolder: 'What should the next session work on?',
        ignoreFocusOut: true,
      }).then(input => {
        if (!input) return;  // user cancelled — no session, no tokens burned
        const termOpts = { name: 'askr — new session' };
        if (n.project_path) termOpts.cwd = n.project_path;
        const terminal = vscode.window.createTerminal(termOpts);
        terminal.show();
        launchClaude(terminal, { tools: n.allowed_tools, prompt: input });
      });
    } else if (n.type === 'guard_warning') {
      // Non-blocking by design (Phase 3.5) — informational only, no action needed.
      vscode.window.showWarningMessage(`Askr guard: ${n.summary || n.message}`);
    } else if (n.type === 'guard_approval_pending') {
      // Escape-hatch redesign (2026-08-15) — the write is HELD, not allowed.
      // Used to auto-pass through here after 2 blocks with only a Discord
      // message after the fact; confirmed in real use (twice) that two
      // retries isn't evidence a human ever reviewed the approach. The file
      // stays blocked until Approve/Discard actually runs.
      vscode.window.showWarningMessage(
        `Askr: ${n.message}`,
        'Approve', 'Discard'
      ).then(action => {
        if (!action) return;
        const sub = action === 'Approve' ? 'approve' : 'discard';
        const successMessage = action === 'Approve' ? 'Askr: approved' : 'Askr: discarded';
        runAskrSilently(['guard', sub, n.file_path], { successMessage });
      });
    } else if (n.type === 'billing_anomaly_alert') {
      // Same-session rate-limit-resume safety net (lifecycle.
      // _alert_premature_activity, 2026-08-11) — the only showErrorMessage
      // in this extension, reserved for the one notification type that
      // means a real, unintended billing action may have just happened.
      // Not dismiss-and-forget: re-shown every poll until the user opens
      // their Anthropic billing page, since a single toast is exactly the
      // kind of thing that gets missed when it matters most.
      vscode.window.showErrorMessage(
        `Askr: ${n.message}`,
        'Open Anthropic Billing'
      ).then(action => {
        if (action === 'Open Anthropic Billing') {
          vscode.env.openExternal(vscode.Uri.parse('https://console.anthropic.com/settings/billing'));
        } else {
          n.shown = false; // not acknowledged — surface again next poll
          try { fs.writeFileSync(NOTIFICATION_PATH, JSON.stringify(n)); } catch {}
        }
      });
    } else if (n.type === 'task_approval_pending') {
      // Phase 5 approval gate — a teammate's queued task is held because this
      // session has dangerous permissions (--dangerously-skip-permissions,
      // unrestricted Bash, or an rm pattern in permissions.allow).
      const dev = n.developer || '';
      const count = (n.tasks || []).length;
      vscode.window.showWarningMessage(
        `Askr: ${count} queued task(s) held for ${dev} — ${(n.reasons || []).join('; ')}`,
        'Approve', 'Discard'
      ).then(action => {
        if (!action) return;
        const sub = action === 'Approve' ? 'approve' : 'discard';
        const successMessage = action === 'Approve' ? 'Askr: approved' : 'Askr: discarded';
        runAskrSilently(['task', sub, dev], { successMessage });
      });
    } else {
      // Any notification type without a dedicated case above — just inform.
      vscode.window.showInformationMessage(`Askr: ${n.message}`);
    }
  } catch {}
}

// askr voice (askr/voice/terminal.py): type a spoken request into an idle
// Claude Code session's terminal. Separate file from notification.json so a
// voice prompt can't clobber (or be clobbered by) a daemon notification.
// Every Cursor window sees only its own terminals, so a window claims the
// prompt — atomic rename, exactly one winner — only after it has found the
// matching terminal; windows without it leave the file for the right one.
const VOICE_PROMPT_PATH = path.join(os.homedir(), '.config', 'askr', 'voice_prompt.json');
let voicePromptBusy = false;

async function checkVoicePrompt() {
  if (voicePromptBusy || !fs.existsSync(VOICE_PROMPT_PATH)) return;
  voicePromptBusy = true;
  try {
    const p = JSON.parse(fs.readFileSync(VOICE_PROMPT_PATH, 'utf8'));
    const term = await findTerminalByAncestorPids(p.ancestor_pids);
    if (!term) return;
    const claimed = `${VOICE_PROMPT_PATH}.${process.pid}.claimed`;
    try {
      fs.renameSync(VOICE_PROMPT_PATH, claimed);
    } catch {
      return;  // another window got it first
    }
    const claimedPrompt = JSON.parse(fs.readFileSync(claimed, 'utf8'));
    fs.unlinkSync(claimed);
    if (claimedPrompt.id !== p.id) return;  // replaced between read and claim; next pass handles it
    if (Array.isArray(p.keys)) {
      // Menu navigation (askr/voice/menu.py): one keystroke at a time, with a
      // pause so Claude Code's menu re-renders between them.
      for (const k of p.keys) {
        term.sendText(k, false);
        await new Promise((r) => setTimeout(r, 150));
      }
      return;
    }
    term.sendText(p.text, false);
    term.sendText('\r', false);
  } catch (e) {
    console.error(`Askr: voice prompt handler threw: ${e && e.stack || e}`);
  } finally {
    voicePromptBusy = false;
  }
}

// askr voice daemon (askr/voice/daemon.py): started from here so voice just
// works in every Cursor window — no command, no extra window. It runs as a
// descendant of Cursor, so it uses Cursor's microphone permission. Its state
// comes back through voice_status.json and is shown in its own status bar
// item; which terminal it talks to goes out through voice_focus.json.
const VOICE_DIR          = path.join(os.homedir(), '.config', 'askr');
const VOICE_STATUS_PATH  = path.join(VOICE_DIR, 'voice_status.json');
const VOICE_FOCUS_PATH   = path.join(VOICE_DIR, 'voice_focus.json');
const VOICE_DISABLED     = path.join(VOICE_DIR, 'voice_disabled');
const VOICE_HEARD_PATH   = path.join(VOICE_DIR, 'voice_heard.jsonl');
const VOICE_PTT_PATH     = path.join(VOICE_DIR, 'voice_ptt.json');
const PTT_COMMAND        = 'askr.voicePushToTalk';
const MIC_COMMAND        = 'askr.toggleMic';
const VOICE_MIC_OFF      = path.join(VOICE_DIR, 'voice_mic_off');

// ⌘M mutes askr both ways while voice_mic_off exists: the daemon closes its
// input stream (macOS shows the mic as unused) and nothing askr says is
// spoken (askr/clients/voice.py is_muted), including notifications.
function toggleMic() {
  const off = fs.existsSync(VOICE_MIC_OFF);
  try {
    if (off) fs.unlinkSync(VOICE_MIC_OFF);
    else { fs.mkdirSync(VOICE_DIR, { recursive: true }); fs.writeFileSync(VOICE_MIC_OFF, ''); }
  } catch (e) {
    console.error(`Askr: toggleMic failed: ${e}`);
  }
  vscode.window.setStatusBarMessage(off ? 'askr: listening and speaking again' : 'askr: muted — not listening, not speaking', 2500);
}

// Push-to-talk (askr/voice/daemon.py ptt_on): the shortcut toggles recording;
// the daemon sends everything said in between, no wake word.
function pttOn() {
  try {
    const s = JSON.parse(fs.readFileSync(VOICE_PTT_PATH, 'utf8'));
    return !!s.on && Date.now() - s.ts * 1000 < 120000;
  } catch {
    return false;
  }
}

function togglePushToTalk() {
  const on = !pttOn();
  fs.mkdirSync(VOICE_DIR, { recursive: true });
  const tmp = `${VOICE_PTT_PATH}.tmp.${process.pid}`;
  fs.writeFileSync(tmp, JSON.stringify({ on, ts: Date.now() / 1000 }));
  fs.renameSync(tmp, VOICE_PTT_PATH);
  writeVoiceFocus();
}

// A focused terminal swallows keybindings unless the command is listed in
// terminal.integrated.commandsToSkipShell — and the Claude terminal is
// exactly where push-to-talk is needed.
function ensurePttSkipsShell() {
  try {
    const cfg = vscode.workspace.getConfiguration('terminal.integrated');
    const list = cfg.get('commandsToSkipShell') || [];
    const missing = [PTT_COMMAND, MIC_COMMAND].filter((c) => !list.includes(c));
    if (missing.length) {
      cfg.update('commandsToSkipShell', [...list, ...missing], vscode.ConfigurationTarget.Global);
    }
  } catch (e) {
    console.error(`Askr: could not register push-to-talk with the terminal: ${e}`);
  }
}
const VOICE_STALE_MS     = 10000;
const VOICE_START_EVERY  = 30000;
let voiceLastStart = 0;

function readVoiceStatus() {
  try {
    const s = JSON.parse(fs.readFileSync(VOICE_STATUS_PATH, 'utf8'));
    if (Date.now() - s.ts * 1000 > VOICE_STALE_MS) return null;
    return s;
  } catch {
    return null;
  }
}

function ensureVoiceDaemon() {
  if (fs.existsSync(VOICE_DISABLED) || readVoiceStatus()) return;
  if (Date.now() - voiceLastStart < VOICE_START_EVERY) return;
  voiceLastStart = Date.now();
  // The daemon refuses to run twice (flock), so several windows racing here is harmless.
  cp.execFile('/bin/zsh', ['-l', '-c', 'askr voice start'], { timeout: 15000 }, (err) => {
    if (err) console.error(`Askr: askr voice start failed: ${err.message}`);
  });
}

// Where the user is: the focused window, its folders and terminals, and the
// active terminal. The voice agent gets this as context ("this window",
// "the untitled workspace terminal") and open-terminal requests go to the
// window that wrote it last (ext_pid).
async function writeVoiceFocus() {
  if (!vscode.window.state.focused) return;
  const term = vscode.window.activeTerminal;
  try {
    const shellPid = term ? await term.processId : 0;
    fs.mkdirSync(VOICE_DIR, { recursive: true });
    const tmp = `${VOICE_FOCUS_PATH}.tmp.${process.pid}`;
    fs.writeFileSync(tmp, JSON.stringify({
      shell_pid: shellPid || 0,
      name: term ? term.name : '',
      ext_pid: process.pid,
      workspace: vscode.workspace.name || '',
      folders: (vscode.workspace.workspaceFolders || []).map((f) => f.uri.fsPath),
      terminals: vscode.window.terminals.map((t) => t.name),
      ts: Date.now() / 1000,
    }));
    fs.renameSync(tmp, VOICE_FOCUS_PATH);
  } catch (e) {
    console.error(`Askr: writeVoiceFocus failed: ${e}`);
  }
}

// askr voice asks for a new terminal (askr/voice/workspace.py open_terminal):
// the window the user was last in (ext_pid from voice_focus.json) opens it,
// in the requested folder, optionally starting a Claude Code session there.
const VOICE_OPEN_TERMINAL_PATH = path.join(VOICE_DIR, 'voice_open_terminal.json');

function checkVoiceOpenTerminal() {
  if (!fs.existsSync(VOICE_OPEN_TERMINAL_PATH)) return;
  try {
    const req = JSON.parse(fs.readFileSync(VOICE_OPEN_TERMINAL_PATH, 'utf8'));
    if (req.ext_pid && req.ext_pid !== process.pid) return;   // another window's
    if (!req.ext_pid && !vscode.window.state.focused) return;
    const claimed = `${VOICE_OPEN_TERMINAL_PATH}.${process.pid}.claimed`;
    try { fs.renameSync(VOICE_OPEN_TERMINAL_PATH, claimed); } catch { return; }
    fs.unlinkSync(claimed);
    const cwd = req.cwd || ((vscode.workspace.workspaceFolders || [])[0] || {}).uri?.fsPath;
    const t = vscode.window.createTerminal({ name: req.name || 'askr', cwd });
    t.show();
    if (req.command) t.sendText(req.command);
  } catch (e) {
    console.error(`Askr: open-terminal request failed: ${e && e.stack || e}`);
  }
}

function clip(text, n) {
  text = String(text || '').replace(/\s+/g, ' ').trim();
  return text.length > n ? text.slice(0, n - 1) + '…' : text;
}

function voiceLevelBar(level, threshold) {
  // Same log scale as askr/voice/ui.py meter(): 1e-4 .. ~0.3; '|' is the speech threshold.
  const pos = (x) => Math.round((Math.log10(Math.max(x, 1e-4)) + 4) / 3.5 * 8);
  const n = Math.min(pos(level), 8);
  const t = Math.min(pos(threshold), 7);
  let bar = '';
  for (let i = 0; i < 8; i++) bar += i === t ? '|' : (i < n ? '▮' : '·');
  return bar;
}

function renderVoice(item) {
  if (fs.existsSync(VOICE_DISABLED)) {
    item.text = '$(mute) voice off';
    item.color = COLOR_IDLE;
    item.tooltip = 'askr voice is off — click to turn it on';
    item.show();
    return;
  }
  const s = readVoiceStatus();
  if (!s) {
    item.text = '$(mic) voice starting…';
    item.color = COLOR_IDLE;
    item.tooltip = 'Starting askr voice. If this stays, run `askr voice --here` in a terminal to see why.';
    item.show();
    return;
  }
  const last = s.last && Date.now() - s.last.ts * 1000 < 6000 ? s.last : null;
  let text;
  let color = COLOR_OK;
  const wake = s.wake || 'askr';
  if (s.state === 'mic off' || fs.existsSync(VOICE_MIC_OFF)) {
    text = '$(mute) askr muted — ⌘M to unmute';
    color = COLOR_IDLE;
  } else if (s.notes && !['transcribing', 'thinking', 'sending', 'speaking', 'recording'].includes(s.state)) {
    // Dictation swallows everything without a wake word — never let it look like normal listening.
    text = `$(note) taking notes${s.partial ? ` "${clip(s.partial, 40)}"` : ''} — say "stop taking notes"`;
    color = COLOR_WARN;
  } else if (s.state === 'recording') {
    text = `$(record) recording${s.partial ? ` "${clip(s.partial, 50)}"` : '…'} — press again to send`;
    color = COLOR_HIGH;
  } else if (s.state === 'conversation') {
    text = `$(comment-discussion) just talk — no "${wake}" needed`;
  } else if (s.state.startsWith('hearing') && s.partial) {
    text = `$(record) "${clip(s.partial, 50)}"`;
  } else if (s.state.startsWith('hearing')) {
    text = `$(record) hearing ${voiceLevelBar(s.level, s.threshold)}`;
  } else if (['transcribing', 'thinking', 'sending'].includes(s.state)) {
    text = `$(loading~spin) ${s.state}`;
  } else if (s.state === 'speaking') {
    text = '$(unmute) speaking';
  } else if (last && last.kind === 'ignored') {
    const why = s.mode === 'always' ? 'not for me' : `no "${wake}"`;
    text = `$(mic) heard "${clip(last.text.replace(/^heard:\s*/, '').split('←')[0], 40)}" — ${why}`;
    color = COLOR_IDLE;
  } else if (last && last.kind === 'you') {
    text = `$(check) "${clip(last.text, 50)}"`;
  } else if (last && last.kind === 'error') {
    text = `$(warning) ${clip(last.text, 50)}`;
    color = COLOR_WARN;
  } else if (s.state === 'listening') {
    text = s.mode === 'always'
      ? `$(mic) listening — just talk ${voiceLevelBar(s.level, s.threshold)}`
      : `$(mic) say "${wake} …" ${voiceLevelBar(s.level, s.threshold)}`;
  } else {
    text = `$(mic) ${s.state}`;
    color = COLOR_IDLE;
  }
  if (s.tasks) text += ` · $(sync~spin) ${s.tasks} task${s.tasks > 1 ? 's' : ''}`;
  item.text = text;
  item.color = color;
  item.tooltip = `askr voice — ${s.state}`
    + (s.tasks ? `\n${s.tasks} background task(s) running — results are spoken when done` : '')
    + `\nTalking to: ${s.session || 'no Claude session found'}\n` +
    `Mic ${s.level.toFixed(3)} / speech threshold ${s.threshold.toFixed(3)}\n` +
    `Wake word: "${wake}" · push-to-talk: ⌃⌥Space\nClick for options.`;
  item.show();
}

async function voiceMenu() {
  const off = fs.existsSync(VOICE_DISABLED);
  const pick = await vscode.window.showQuickPick(
    [fs.existsSync(VOICE_MIC_OFF) ? 'Unmute askr (⌘M)' : 'Mute askr — mic and speech (⌘M)',
     'Always listening (no wake word)', 'Wake word only',
     off ? 'Turn voice on' : 'Turn voice off', 'Change wake word', 'Show what it heard', 'Calibrate to my voice'],
    { placeHolder: 'askr voice' });
  if (pick && (pick.startsWith('Mute askr') || pick.startsWith('Unmute askr'))) {
    toggleMic();
    return;
  }
  if (pick === 'Always listening (no wake word)' || pick === 'Wake word only') {
    runAskrSilently(['voice', 'mode', pick.startsWith('Always') ? 'always' : 'wake'],
                    { successMessage: `askr voice: ${pick.toLowerCase()}` });
    return;
  }
  if (pick === 'Change wake word') {
    const word = await vscode.window.showInputBox({ prompt: 'Wake word or short phrase', placeHolder: 'e.g. heads up' });
    if (word && word.trim()) runAskrSilently(['voice', 'wake', ...word.trim().split(/\s+/)], { successMessage: `askr voice: wake word is now "${word.trim()}"` });
    return;
  }
  if (pick === 'Turn voice on') runAskrSilently(['voice', 'on']);
  else if (pick === 'Turn voice off') runAskrSilently(['voice', 'off']);
  else if (pick === 'Show what it heard') {
    if (!fs.existsSync(VOICE_HEARD_PATH)) {
      vscode.window.showInformationMessage('askr voice hasn\'t heard anything yet.');
      return;
    }
    vscode.window.showTextDocument(vscode.Uri.file(VOICE_HEARD_PATH), { preview: true });
  } else if (pick === 'Calibrate to my voice') {
    const t = vscode.window.createTerminal({ name: 'askr voice calibrate' });
    t.show();
    t.sendText('askr voice calibrate');
  }
}

// `askr ide reload` (or `askr ide install`) writes ide_reload.json with a
// timestamp; every window whose extension started before it reloads itself,
// so a new extension applies to all Cursor windows at once. A window started
// after the stamp is already current and ignores it — no reload loop.
const IDE_RELOAD_PATH = path.join(os.homedir(), '.config', 'askr', 'ide_reload.json');
const ACTIVATED_AT = Date.now() / 1000;
let reloadRequested = false;
function checkIdeReload() {
  if (reloadRequested) return;
  try {
    const r = JSON.parse(fs.readFileSync(IDE_RELOAD_PATH, 'utf8'));
    if (Number(r.ts) > ACTIVATED_AT) {
      reloadRequested = true;
      vscode.commands.executeCommand('workbench.action.reloadWindow');
    }
  } catch {}
}

function activate(context) {
  const item = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 1000);
  item.command = 'askr.openStatus';

  context.subscriptions.push(
    vscode.commands.registerCommand('askr.openStatus', () => {
      const terminal = vscode.window.createTerminal({ name: 'askr' });
      terminal.show();
      terminal.sendText('askr status');
    }),
    vscode.commands.registerCommand('askr.voiceMenu', voiceMenu),
    vscode.commands.registerCommand(PTT_COMMAND, () => { togglePushToTalk(); refreshVoice(); }),
    vscode.commands.registerCommand(MIC_COMMAND, () => { toggleMic(); refreshVoice(); })
  );
  ensurePttSkipsShell();

  // Notification claims (checkNotification) are one small file each; drop day-old ones.
  try {
    const dir = path.dirname(NOTIFICATION_PATH);
    for (const f of fs.readdirSync(dir)) {
      if (!f.startsWith('notification.json.claim-')) continue;
      const full = path.join(dir, f);
      if (Date.now() - fs.statSync(full).mtimeMs > 86400000) fs.unlinkSync(full);
    }
  } catch {}

  const voiceItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 999);
  voiceItem.command = 'askr.voiceMenu';
  context.subscriptions.push(voiceItem);
  const refreshVoice = () => renderVoice(voiceItem);
  context.subscriptions.push(
    vscode.window.onDidChangeActiveTerminal(writeVoiceFocus),
    vscode.window.onDidOpenTerminal(writeVoiceFocus),
    vscode.window.onDidCloseTerminal(writeVoiceFocus),
    vscode.window.onDidChangeWindowState((st) => { if (st.focused) writeVoiceFocus(); })
  );
  writeVoiceFocus();
  ensureVoiceDaemon();
  refreshVoice();
  const voiceTimer = setInterval(() => { ensureVoiceDaemon(); refreshVoice(); checkIdeReload(); }, 1000);
  context.subscriptions.push({ dispose: () => clearInterval(voiceTimer) });

  try {
    const configDir = path.dirname(VOICE_PROMPT_PATH);
    if (!fs.existsSync(configDir)) fs.mkdirSync(configDir, { recursive: true });
    const voiceWatcher = fs.watch(configDir, (_, filename) => {
      if (filename === 'voice_prompt.json') checkVoicePrompt();
      else if (filename === 'voice_status.json') refreshVoice();
      else if (filename === 'voice_open_terminal.json') checkVoiceOpenTerminal();
    });
    context.subscriptions.push({ dispose: () => voiceWatcher.close() });
  } catch (e) {
    console.error(`Askr: voice prompt watcher failed: ${e}`);
  }

  function refresh() {
    checkNotification();
    checkVoicePrompt();
    checkVoiceOpenTerminal();
    const result = readStats();
    if (result) {
      item.text    = result.label;
      item.color   = result.color;
      item.tooltip = result.tooltip;
      item.show();
    } else {
      item.hide();
    }
  }

  refresh();
  const timer = setInterval(refresh, POLL_MS);
  context.subscriptions.push(item);
  context.subscriptions.push({ dispose: () => clearInterval(timer) });

  try {
    if (!fs.existsSync(STATS_DIR)) fs.mkdirSync(STATS_DIR, { recursive: true });
    const watcher = fs.watch(STATS_DIR, (_, filename) => {
      if (filename && filename.endsWith('.json')) refresh();
    });
    context.subscriptions.push({ dispose: () => watcher.close() });
  } catch {}
}

function deactivate() {}

module.exports = { activate, deactivate };
