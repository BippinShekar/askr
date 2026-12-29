"""Duplicate rows in decisions.jsonl / rejected_decisions.jsonl.

The writers compared plain text against the raw file, where json.dumps had
escaped "–", quotes and newlines, so those entries were re-appended on every
checkpoint. These pin that each writer now dedups on the parsed value, and
that compact() cleans up files already bloated.
"""
import json
import os
import tempfile
import unittest

from askr.hooks import post_tool_use, stop
from askr.session.checkpoint import _write_decisions_from_handover, _write_rejections_from_handover
from askr.state import dedup

TRICKY = [
    "Use the 2–3 day window – not a fixed date",           # en dash -> \u2013
    'Call it "draft" instead of "pending" in the UI',       # quotes -> \"
    "Status strip:\n- green for done\n- red for failed",    # newline -> \n
    "Keep the café → menu label as-is",                     # non-ASCII + arrow
    r"Paths use C:\temp style on Windows",                  # backslash -> \\
]


def _rows(path):
    with open(path) as f:
        return [json.loads(l) for l in f if l.strip()]


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.dpath = os.path.join(self.dir, "decisions.jsonl")
        self.rpath = os.path.join(self.dir, "rejected_decisions.jsonl")

    def tearDown(self):
        self._tmp.cleanup()


class CheckpointDecisions(Base):
    def test_escaped_text_not_reappended(self):
        h = {"decisions": [{"decision": t, "reason": "r"} for t in TRICKY]}
        for _ in range(5):
            _write_decisions_from_handover(h, self.dir, "bippin")
        self.assertEqual([r["decision"] for r in _rows(self.dpath)], TRICKY)

    def test_whitespace_case_and_markdown_noise_is_same_decision(self):
        _write_decisions_from_handover({"decisions": [{"decision": "Use **Postgres** for jobs"}]}, self.dir, "a")
        _write_decisions_from_handover({"decisions": [{"decision": "use postgres  for\njobs"}]}, self.dir, "a")
        self.assertEqual(len(_rows(self.dpath)), 1)

    def test_duplicates_within_one_handover_written_once(self):
        h = {"decisions": [{"decision": TRICKY[0]}, {"decision": TRICKY[0]}]}
        _write_decisions_from_handover(h, self.dir, "a")
        self.assertEqual(len(_rows(self.dpath)), 1)

    def test_distinct_decision_still_written(self):
        _write_decisions_from_handover({"decisions": [{"decision": "Use Redis for caching"}]}, self.dir, "a")
        _write_decisions_from_handover({"decisions": [{"decision": "Use Redis for queues"}]}, self.dir, "a")
        self.assertEqual(len(_rows(self.dpath)), 2)

    def test_substring_of_existing_is_not_a_duplicate(self):
        # Old check was `text in file`, so a shorter decision contained in a
        # longer one was silently dropped.
        _write_decisions_from_handover({"decisions": [{"decision": "Use Redis for caching and queues"}]}, self.dir, "a")
        _write_decisions_from_handover({"decisions": [{"decision": "Use Redis for caching"}]}, self.dir, "a")
        self.assertEqual(len(_rows(self.dpath)), 2)

    def test_corrupt_line_in_file_does_not_break_writer(self):
        with open(self.dpath, "w") as f:
            f.write("not json\n[1,2]\n")
        _write_decisions_from_handover({"decisions": [{"decision": TRICKY[0]}]}, self.dir, "a")
        _write_decisions_from_handover({"decisions": [{"decision": TRICKY[0]}]}, self.dir, "a")
        with open(self.dpath) as f:
            self.assertEqual(len([l for l in f if l.strip()]), 3)


class CheckpointRejections(Base):
    def test_escaped_text_not_reappended(self):
        h = {"user_rejected_decisions": [
            {"what_was_proposed": t, "user_signal": "no", "domain": "ui", "confidence": 0.9} for t in TRICKY]}
        for _ in range(4):
            _write_rejections_from_handover(h, self.dir, "a")
        self.assertEqual(len(_rows(self.rpath)), len(TRICKY))


class TranscriptExtractedDecisions(Base):
    def _transcript(self, text):
        p = os.path.join(self.dir, "t.jsonl")
        with open(p, "w") as f:
            f.write(json.dumps({"type": "user", "message": {"content": "go"}}) + "\n")
            f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}) + "\n")
        return p

    def test_same_sentence_on_every_stop_written_once(self):
        # This path had no dedup at all before.
        p = self._transcript("We decided to use the 2–3 day window for retries.")
        for _ in range(3):
            stop._extract_and_save_decisions(p, self.dir)
        self.assertEqual(len(_rows(self.dpath)), 1)

    def test_skips_decision_already_saved_by_checkpoint(self):
        _write_decisions_from_handover(
            {"decisions": [{"decision": "We decided to use the 2–3 day window for retries."}]}, self.dir, "a")
        stop._extract_and_save_decisions(self._transcript("We decided to use the 2–3 day window for retries."), self.dir)
        self.assertEqual(len(_rows(self.dpath)), 1)


class RealtimeRejection(Base):
    def _transcript(self, user):
        p = os.path.join(self.dir, "t.jsonl")
        with open(p, "w") as f:
            f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "I'll add a modal."}]}}) + "\n")
            f.write(json.dumps({"type": "user", "message": {"content": user}}) + "\n")
        return p

    def test_escaped_signal_written_once_across_tool_calls(self):
        p = self._transcript("No, that's wrong – don't add a “modal”.")
        for _ in range(4):
            post_tool_use._detect_and_save_rejection(p, self.dir, "ui.py", "a")
        self.assertEqual(len(_rows(self.rpath)), 1)


class Compact(Base):
    def _write(self, path, rows):
        with open(path, "w") as f:
            for r in rows:
                f.write((r if isinstance(r, str) else json.dumps(r)) + "\n")

    def test_keeps_first_of_each_and_order(self):
        self._write(self.dpath, [
            {"decision": TRICKY[0], "at": "1"}, {"decision": "B"}, {"decision": TRICKY[0], "at": "2"},
            "garbage", {"other": 1}, {"other": 1}, {"decision": "  b  "},
        ])
        before, after = dedup.compact(self.dpath, dedup.KEY_FIELDS["decisions.jsonl"])
        self.assertEqual((before, after), (7, 5))
        with open(self.dpath) as f:
            lines = [l.strip() for l in f if l.strip()]
        self.assertEqual(json.loads(lines[0])["at"], "1")
        self.assertIn("garbage", lines)          # unparseable kept
        self.assertEqual(sum(1 for l in lines if '"other"' in l), 2)  # keyless kept

    def test_rejections_with_shared_placeholder_but_different_signal_kept(self):
        self._write(self.rpath, [
            {"what_was_proposed": "(see session transcript)", "user_signal": "no, use X"},
            {"what_was_proposed": "(see session transcript)", "user_signal": "don't do that"},
            {"what_was_proposed": "(see session transcript)", "user_signal": "No,  use X"},
        ])
        self.assertEqual(dedup.compact(self.rpath, dedup.KEY_FIELDS["rejected_decisions.jsonl"]), (3, 2))

    def test_no_change_leaves_file_untouched(self):
        self._write(self.dpath, [{"decision": "A"}])
        m = os.path.getmtime(self.dpath)
        os.utime(self.dpath, (m - 100, m - 100))
        self.assertEqual(dedup.compact(self.dpath, ("decision",)), (1, 1))
        self.assertEqual(os.path.getmtime(self.dpath), m - 100)

    def test_missing_file(self):
        self.assertEqual(dedup.compact(os.path.join(self.dir, "nope.jsonl"), ("decision",)), (0, 0))

    def test_idempotent(self):
        self._write(self.dpath, [{"decision": t} for t in TRICKY * 3])
        self.assertEqual(dedup.compact(self.dpath, ("decision",)), (15, 5))
        self.assertEqual(dedup.compact(self.dpath, ("decision",)), (5, 5))


if __name__ == "__main__":
    unittest.main()
