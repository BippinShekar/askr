// What the user had typed, unsent, into a Claude Code input box — read from
// a copy of the terminal's screen (readTerminalBuffer in main.js), so a
// companion session can carry it over.
//
// Found 2026-12-29: the old parser only accepted the input line if it was the
// last block on screen. Claude Code always draws footer lines under the input
// box (mode line, status line), so it never found anything and every
// companion got the generic "read the handover" prompt instead.

const DECOR_CHARS = /[─-╿]/g; // box-drawing: the input box's borders and sides
const PROMPT_RE = /^[>❯›](?:\s|$)/;
const SEARCH_LINES = 30; // the input box sits in the last few lines; older ">" lines are past prompts
const PLACEHOLDER_RE = /^Try "/; // Claude Code's hint in an empty box

function extractPendingInput(buffer) {
  if (!buffer) return null;
  const lines = buffer.split(/\r?\n/).map((l) => l.replace(DECOR_CHARS, '').trim());
  let end = lines.length - 1;
  while (end >= 0 && lines[end] === '') end--;
  if (end < 0) return null;
  let start = -1;
  for (let i = end; i >= Math.max(0, end - SEARCH_LINES); i--) {
    if (PROMPT_RE.test(lines[i])) { start = i; break; }
  }
  if (start < 0) return null; // no confident prompt marker — don't guess
  const parts = [lines[start].replace(PROMPT_RE, '')];
  // A long or multi-line entry wraps onto the lines below, up to the box's bottom border.
  for (let i = start + 1; i <= end && lines[i] !== ''; i++) parts.push(lines[i]);
  const text = parts.join(' ').replace(/\s+/g, ' ').trim();
  if (!text || PLACEHOLDER_RE.test(text)) return null;
  return text;
}

module.exports = { extractPendingInput };
