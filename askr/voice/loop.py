"""
`askr voice` — talk to the Claude Code session running in this project.

  mic -> Segmenter -> Whisper -> WakeGate -> Talker ─┬─ say  -> Speaker
                                                     └─ send -> terminal (or Stop-hook inbox)
  session transcript -> Narrator -> Talker.narrate -> Speaker

Normally runs in the background (daemon.py), started by the askr IDE
extension, which shows its status in the status bar and types requests into
the focused Claude Code terminal. `askr voice --here` runs it in the current
terminal instead, with a live status line — for debugging.
"""

import os
import queue
import re
import signal
import threading
import time

from askr.voice import agent as agent_mod
from askr.voice import daemon as daemon_mod
from askr.voice import events, inbox, mac, menu, notes, permission, session, tasks, terminal, workspace
from askr.voice.agent import VoiceAgent
from askr.voice.style import concise
from askr.voice.narrator import Narrator
from askr.voice.talker import VOICE_MODEL
from askr.voice.wake import WakeGate

_RETARGET_EVERY_SECS = 10.0
_CLAIM_TIMEOUT_SECS = 6.0
_PARTIAL_EVERY_SECS = 1.0
# A spoken "OK?" for a shell command/AppleScript expires after this long.
_CONFIRM_SECS = 120.0
# Claude Code needs a moment after Esc before a typed prompt starts a new turn.
_AFTER_INTERRUPT_SECS = 1.0
# Said during a conversation, these end it (and aren't sent anywhere).
_ENDS_CONVERSATION = re.compile(
    r"^\W*(ok(ay)?[, ]+)?(thanks|thank you|cheers|that's (all|it)|that is all|never ?mind|nothing|"
    r"bye|stop listening|we're done|i'm done|all good)\W*$", re.I)
# Partials only transcribe the tail: with a video playing an utterance runs
# up to the segmenter's 30s cap, and re-transcribing all of it every second
# would pin a core.
_PARTIAL_TAIL_SECS = 6.0


class _NullDisplay:
    def line(self, kind, text):
        pass

    def status(self, *a, **k):
        pass


class VoiceLoop:
    def __init__(self, project_path: str, listener, transcriber, talker, speaker,
                 session_id: str = "", display=None, clock=time.time, resolve=None,
                 ptt_state=None, mic_off=None, agent=None, addressee=None, always_on=False):
        self.project_path = project_path
        self.listener = listener
        self.transcriber = transcriber
        self.talker = talker
        self.speaker = speaker
        self.gate = speaker.gate or WakeGate()
        self.pinned_session = session_id
        self.display = display or _NullDisplay()
        self.clock = clock
        self.resolve = resolve  # () -> transcript path; default: newest in project_path
        self.ptt_state = ptt_state or (lambda: False)  # () -> push-to-talk held?
        self.mic_off = mic_off or (lambda: False)  # () -> user turned the mic off
        self._mic_lock = threading.Lock()
        self.tasks = tasks.Tasks()
        self._last_spoke = 0.0
        self._last_said = ""
        self.addressee = addressee  # "was that for me?" check (askr/voice/addressee.py)
        self.always_on = always_on  # no wake word: every line goes through the check
        self._permission = None  # the permission prompt a spoken "yes" would answer
        self._pending_action = None  # a shell/AppleScript run waiting for the user's OK
        self._menu_open = False
        # Sessions whose current turn the user started by voice. Only these get
        # spoken back (turn end, its question, its permission prompt); anything
        # else — typed turns, idle nags, other askr pings — stays on screen only.
        # User rule 2026-12-23: never speak unless they started it or asked.
        self._asked_sessions = set()
        self.agent = agent or VoiceAgent(self._tool_handlers(), post=getattr(talker, "_post", None))
        self._ptt = None  # list of texts while push-to-talk is recording
        self.transcript_path = ""
        self.narrator = None
        self.last_request = ""
        self._last_retarget = 0.0
        self._last_partial = 0.0
        self._partial = ""

    # --- display ---------------------------------------------------------

    def _status(self, state: str, partial: str = ""):
        seg = getattr(self.listener, "segmenter", None)
        level = getattr(seg, "level", 0.0) if seg else 0.0
        threshold = seg._threshold() if seg else 0.0
        self.display.status(state, level, threshold, partial)

    def _speak(self, text: str):
        text = concise(text)
        if not text:
            return
        self._status("speaking")
        self.speaker.speak(text)
        self._last_spoke = self.clock()
        self._last_said = text

    # --- target session --------------------------------------------------

    @property
    def session_id(self) -> str:
        return os.path.basename(self.transcript_path).removesuffix(".jsonl")

    def retarget(self, force: bool = False):
        now = self.clock()
        if not force and now - self._last_retarget < _RETARGET_EVERY_SECS:
            return
        self._last_retarget = now
        if self.resolve and not self.pinned_session:
            path = self.resolve()
        elif self.pinned_session:
            folder = os.path.dirname(session.find_latest_transcript(self.project_path) or "")
            path = os.path.join(folder, f"{self.pinned_session}.jsonl") if folder else ""
        else:
            path = session.find_latest_transcript(self.project_path) or ""
        if path and path != self.transcript_path:
            self.transcript_path = path
            self.narrator = Narrator(path)
            d = session.digest(path)
            what = f" — last request: {d.last_prompt[:70]}" if d.last_prompt else ""
            self.display.line("info", f"talking to session {self.session_id[:8]}{what}")

    # --- one utterance ---------------------------------------------------

    def handle_utterance(self, audio):
        self._status("transcribing", self._partial)
        self._partial = ""
        text = self.transcriber.transcribe(audio)
        save_clip = getattr(self.display, "save_clip", None)
        if save_clip:
            save_clip(audio, text)
        if self._ptt is not None:
            # Push-to-talk: no wake word; collect until the shortcut is pressed again.
            if text:
                self._ptt.append(text)
                self.display.line("you", f"  (push-to-talk) {text}")
            return
        if not text:
            self.display.line("ignored", "  (heard sound, no words)")
            return
        dictating = notes.active()
        if dictating and self.gate.match(text) is None:
            # Dictation: everything heard goes into the note / the app, no wake
            # word, no Claude — except lines addressed to askr, still commands.
            typing = dictating.get("mode") == "type"
            if notes.wants_stop(text):
                notes.stop()
                self.display.line("askr", "Stopped dictation.")
                self._speak("Stopped.")
            elif typing and notes.wants_send(text):
                result = mac.press_return(dictating.get("app") or "")
                self.display.line("notes" if result == "sent" else "error", f"  ⏎ {result}")
            elif notes.append(text):
                self.display.line("notes", text)
            else:
                why = notes.last_error if typing else "couldn't write to Notes"
                self.display.line("error", f"  {why}: {text}")
                if typing and notes.last_error:
                    notes.stop()  # don't keep failing silently on every line
                    self._speak(notes.last_error)
            return
        in_conversation = self.gate.is_open(self.clock())
        woke = self.gate.match(text) is not None
        command = self.gate.accept(text, self.clock())
        if command is None and woke:
            self.speaker_cue()
            self.display.line("you", f"{self.gate.word} — listening, go ahead   (heard: {text})")
            return
        if command is not None and not woke and self.addressee is not None:
            # Inside the follow-up window, without the wake word. Found 2026-11-25:
            # taking every line here acted on the user chatting with someone else
            # right after askr spoke. Same quick check as always-on, judged against
            # what askr just said ("Want me to…?" -> "yeah go ahead" counts).
            recent = self._last_said if self.clock() - self._last_spoke < 60 else ""
            why = self.addressee.worth_checking(text)
            if why or not self.addressee.is_for_askr(text, recent):
                self.display.line("ignored", f"  heard: {text}   ← {why or 'chatter, not for askr'}")
                return
        if command is None and self.addressee is not None and self.always_on:
            # Always-on: no wake word, the model decides if it was meant for askr.
            why = self.addressee.worth_checking(text)
            if not why:
                self._status("thinking")
                recent = self._last_said if self.clock() - self._last_spoke < 60 else ""
                if self.addressee.is_for_askr(text, recent):
                    command = text
                    self.gate.open_window(self.clock())
                else:
                    why = "not for askr"
            if command is None:
                self.display.line("ignored", f"  heard: {text}   ← {why}")
                return
        if command is None:
            self.display.line("ignored", f"  heard: {text}   ← no wake word, ignored")
            return
        if in_conversation and _ENDS_CONVERSATION.match(command):
            self.gate.close()
            self.display.line("you", command)
            self.display.line("info", "conversation closed")
            return
        self.speaker_cue()
        self.display.line("you", command)
        self.handle_command(command)

    def speaker_cue(self):
        """A short tick the moment it hears you — feedback before the reply is ready."""
        cue = getattr(self.speaker, "cue", None)
        if cue:
            cue()

    def handle_command(self, command: str):
        """Act on something addressed to askr (wake word already stripped)."""
        if self._confirm_pending_action(command):
            return
        if self._permission_still_waiting():
            decision = permission.classify(command)
            if decision:
                result = self.answer_permission(decision)
                if result.startswith("error"):
                    self._speak(result.removeprefix("error: "))
                elif decision == "no":
                    self._speak("Okay, told it no.")
                return  # approving needs no words: it just runs
        if notes.active() and notes.wants_stop(command):
            notes.stop()
            self.display.line("askr", "Stopped dictation.")
            self._speak("Stopped.")
            return
        target = notes.start_target(command)
        if target:
            self.start_dictation(mode=target[0], app=target[1])
            return
        self.retarget(force=True)  # the terminal focused now, not 10s ago
        self._status("thinking")
        questions = None
        if self.transcript_path:
            questions = menu.pending_questions(session._tail_entries(self.transcript_path))
            if questions is not None and self.answer_menu(command, questions):
                return
        self._menu_open = questions is not None
        extra = workspace.describe(workspace.read_focus(), self._session_cwd())
        if self._menu_open:
            extra += (" Claude Code is showing a multiple-choice question and is blocked on it; "
                      "nothing can be sent to the session until it's answered.")
        if self._permission_still_waiting():
            extra = (extra + " " if extra else "") + (
                f"A session is waiting for the user's permission to {self._permission['what']}; "
                "if they're answering that, use answer_permission.")
        turn = self.agent.respond(command, extra)
        if turn.say:
            self.display.line("askr", turn.say)
            self._speak(turn.say)
        else:
            self.display.line("askr", "  (did it quietly: " + ", ".join(n for n, _ in turn.actions) + ")")
        if self.narrator:
            self.narrator.mark_spoken(self.clock())

    # --- the agent's tools (askr/voice/agent.py) ------------------------

    def _tool_handlers(self) -> dict:
        return {
            "session_status": self._tool_session_status,
            "send_to_session": self._tool_send,
            "open_url": self._tool_open_url,
            "start_dictation": lambda inp: self._tool_start_dictation(inp),
            "delegate_task": self._tool_delegate,
            "answer_permission": lambda inp: self.answer_permission(str(inp.get("decision") or "")),
            "open_terminal": self._tool_open_terminal,
            "mac_app": self._tool_mac_app,
            "mac_volume": lambda inp: (mac.set_volume(inp.get("level"), inp.get("mute"))
                                       if inp.get("level") is not None or inp.get("mute") is not None
                                       else mac.get_volume()),
            "mac_media": lambda inp: mac.media(str(inp.get("action") or ""), str(inp.get("app") or "")),
            "mac_files": self._tool_mac_files,
            "clipboard": lambda inp: mac.clipboard(inp.get("text")),
            "run_on_mac": self._tool_run_on_mac,
        }

    def _tool_start_dictation(self, inp: dict) -> str:
        where = str(inp.get("into") or "").strip()
        if not where or where.lower() in ("notes", "apple notes"):
            return self.start_dictation(speak=False)
        app = "" if where.lower() in ("here", "front", "current", "this") else where
        return self.start_dictation(speak=False, mode="type", app=app)

    def _tool_session_status(self, inp: dict) -> str:
        if not self.transcript_path:
            return "No Claude Code session is open."
        detail = bool(inp.get("detail"))
        return session.digest(self.transcript_path, max_text=8 if detail else 3,
                              max_tools=16 if detail else 6).render()

    def _tool_send(self, inp: dict) -> str:
        text = str(inp.get("instruction") or "").strip()
        if not text:
            return "error: empty instruction"
        if not self.transcript_path:
            return "error: no Claude Code session is open to send that to"
        if self._menu_open:
            # Typed text would land inside the open menu and pick who-knows-what.
            return "error: the session is waiting on its multiple-choice question; it must be answered first"
        in_flight = session.digest(self.transcript_path).in_flight
        if inp.get("interrupt") and in_flight:
            # "Send it now, don't queue it": Esc stops the running step, then it's typed as the next prompt.
            if terminal.type_keys(self.session_id, [permission.ESC], self.project_path) and self._claimed():
                self.display.line("info", "  interrupted the running step")
                time.sleep(_AFTER_INTERRUPT_SECS)
                in_flight = False
        self.display.line("claude", f"  → {text}")
        self.last_request = text
        self._status("sending")
        result = self.deliver(text, in_flight)
        if not result.startswith("error"):
            self._asked_sessions.add(self.session_id)
        return result

    # --- Mac control (askr/voice/mac.py) ---------------------------------

    def _tool_mac_app(self, inp: dict) -> str:
        action, name = str(inp.get("action") or ""), str(inp.get("name") or "").strip()
        if action == "list":
            return mac.running_apps()
        if not name:
            return "error: which app?"
        self.display.line("task", f"  ⇢ {action} {name}")
        return mac.open_app(name) if action == "open" else mac.quit_app(name)

    def _tool_mac_files(self, inp: dict) -> str:
        action = str(inp.get("action") or "")
        if action == "find":
            return mac.find_files(str(inp.get("query") or ""))
        return mac.open_path(str(inp.get("path") or ""), reveal=action == "reveal")

    def _tool_run_on_mac(self, inp: dict) -> str:
        kind, code = str(inp.get("kind") or ""), str(inp.get("code") or "")
        summary, err = mac.prepare_risky(kind, code)
        if err:
            return err
        what = str(inp.get("what") or "").strip().rstrip(".?") or summary
        self._pending_action = {"kind": kind, "code": code, "cwd": str(inp.get("cwd") or ""),
                                "summary": what, "ts": self.clock()}
        self.display.line("task", f"  ? waiting for OK: {code[:120]}")
        return f'not run yet — it needs the user\'s OK. Ask exactly: "Want me to {what}?"'

    def _confirm_pending_action(self, command: str) -> bool:
        """The user's answer to a pending 'OK?'; True if this line was that answer."""
        p = self._pending_action
        if not p:
            return False
        self._pending_action = None
        if self.clock() - p["ts"] > _CONFIRM_SECS:
            return False
        decision = permission.classify(command)
        if decision is None:
            return False  # they moved on; the action is dropped
        if decision == "no":
            self._speak("Okay, skipped it.")
            return True
        self.display.line("task", f"  ⇢ running: {p['code'][:120]}")
        self._status("sending")
        output = mac.run_risky(p["kind"], p["code"], p["cwd"])
        turn = self.agent.respond(f"(I said yes. It ran. Output:\n{output})")
        if turn.say:
            self.display.line("askr", turn.say)
            self._speak(turn.say)
        return True

    def _session_cwd(self) -> str:
        if not self.transcript_path:
            return ""
        for entry in reversed(session._tail_entries(self.transcript_path)[-50:]):
            if entry.get("cwd"):
                return entry["cwd"]
        return ""

    def _tool_open_terminal(self, inp: dict) -> str:
        project = str(inp.get("project") or "").strip()
        cwd = tasks.resolve_project(project) if project else ""
        if project and not cwd:
            return f"error: couldn't find a project folder called {project!r}"
        command = workspace.claude_command(str(inp.get("prompt") or "")) if inp.get("start_claude") else ""
        self.display.line("task", f"  ⇢ new terminal{' in ' + cwd if cwd else ''}{': ' + command if command else ''}")
        return workspace.open_terminal(cwd, command, name="claude" if command else "askr")

    def _tool_open_url(self, inp: dict) -> str:
        url = str(inp.get("url") or "")
        self.display.line("task", f"  ⇢ open {url}")
        return agent_mod.open_url(url)

    def _tool_delegate(self, inp: dict) -> str:
        task = str(inp.get("task") or "").strip()
        if not task:
            return "error: empty task"
        project = str(inp.get("project") or "").strip()
        cwd = tasks.resolve_project(project) if project else ""
        if project and not cwd and inp.get("create"):
            cwd = tasks.create_project(project)
        if project and not cwd:
            return f"error: couldn't find a project folder called {project!r}"
        tier = tasks.tier_of(str(inp.get("difficulty") or ""))
        self.display.line("task", f"  ⇢ background ({tier}, {tasks.TIERS[tier][0]})"
                                  f"{f' in {cwd}' if cwd else ''}: {task}")
        self.tasks.start(task, cwd, tier)
        return ("started in the background" + (f" inside {os.path.basename(cwd)}" if cwd else "")
                + "; its result will be spoken when it finishes")

    def start_dictation(self, speak: bool = True, mode: str = "notes", app: str = "") -> str:
        """Start dictating into Notes, a named app, or the app in front; returns what happened."""
        if mode == "type" and app:
            real = mac.resolve_app(app)
            if not real and not mac.open_app(app).startswith("error"):
                time.sleep(1.5)
                real = mac.resolve_app(app)
            if not real:
                msg = f"I couldn't find {app} open."
                self.display.line("error", f"  {msg}")
                if speak:
                    self._speak(msg)
                return f"error: {app!r} isn't open and couldn't be opened"
            app = real
        title = notes.start(self.clock(), mode=mode, app=app)
        if mode == "type":
            where = app or "the app in front"
            self.display.line("askr", f"Typing what you say into {where}. “Send it” presses Return; "
                                      f"“stop dictation” ends it.")
            if speak:
                self._speak(f"Go ahead, typing into {app}." if app else "Go ahead, I'll type it where you are.")
            return f"dictation started, typing into {where}"
        self.display.line("askr", f"Taking notes in Notes → “{title}”. Say “stop taking notes” to end.")
        if speak:
            self._speak("Taking notes. Say stop taking notes when you're done.")
        return "dictation started; Notes is open"

    def speak_events(self):
        """Say it when a session is blocked on the user (askr/voice/events.py)."""
        for event in events.drain(self.clock()):
            same = event.get("session_id") == self.session_id
            kind = event.get("kind")
            line = events.spoken(event, same)
            if kind == "permission_prompt":
                # Always remembered, so "Juno, approve it" works even unannounced.
                line = self._note_permission(event, same) or line
            if kind in ("idle_prompt", "announce") or event.get("session_id") not in self._asked_sessions:
                # Not part of something the user asked by voice: screen only.
                self.display.line("info", f"  (quiet) {line}")
                continue
            self.display.line("askr", line)
            self._speak(line)
            self.gate.open_window(self.clock())  # the answer ("yeah go ahead") needs no wake word

    # --- permission prompts (askr/voice/permission.py) ------------------

    def _note_permission(self, event: dict, same: bool) -> str:
        """Remember the prompt so a spoken 'yes' can answer it; returns the line to say."""
        sid = event.get("session_id") or ""
        transcript = self.transcript_path if same else daemon_mod.transcript_for(sid)
        tool = permission.pending_tool(session._tail_entries(transcript)) if transcript else None
        if not tool:
            return ""
        self._permission = {"session_id": sid, "transcript": transcript, "tool_id": tool.get("id"),
                            "what": permission.describe(tool)}
        where = "" if same else f"Over in {os.path.basename(event.get('cwd') or '') or 'another session'}, "
        what = self._permission["what"] or "do something"
        line = f"{where}it wants to {what}. OK?"
        return line[0].upper() + line[1:]

    def _permission_still_waiting(self) -> bool:
        p = self._permission
        if not p:
            return False
        tool = permission.pending_tool(session._tail_entries(p["transcript"]))
        if not tool or tool.get("id") != p["tool_id"]:
            self._permission = None  # answered on screen, or moved on
            return False
        return True

    def answer_permission(self, decision: str) -> str:
        if decision not in permission.KEYS:
            return f"error: unknown decision {decision!r}"
        if not self._permission_still_waiting():
            return "error: nothing is waiting for permission any more"
        p = self._permission
        if not (terminal.type_keys(p["session_id"], permission.KEYS[decision], self.project_path)
                and self._claimed()):
            return "error: couldn't reach that session's terminal — answer it on screen"
        self._permission = None
        self.display.line("you", f"  permission → {decision}: {p['what']}")
        return {"yes": "approved", "always": "approved, and it won't ask again", "no": "denied"}[decision]

    def report_tasks(self):
        """Speak the outcome of background tasks as they finish."""
        while True:
            try:
                done = self.tasks.finished.get_nowait()
            except queue.Empty:
                return
            self._status("thinking")
            spoken = (self.talker.narrate(done.result, done.task, "task") or done.result) if done.result else ""
            if spoken.strip().upper().startswith("SKIP"):
                spoken = ""
            if not done.ok:
                spoken = f"That didn't work — {spoken}".strip(" —")
            spoken = spoken or "Done."
            self.display.line("task", f"  ✓ {done.task[:60]} — {done.result[:200]}")
            self.display.line("askr", spoken)
            self._speak(spoken)

    def answer_menu(self, command: str, questions: list) -> bool:
        """Answer an open AskUserQuestion menu; False if `command` isn't an answer to it."""
        answers, say = None, ""
        if len(questions) == 1:
            n = menu.quick_pick(command, questions[0].get("options") or [])
            if n:
                answers = [{"choice": n}]
        if answers is None:
            try:
                answers, say = menu.model_pick(self.talker._post, VOICE_MODEL, command, questions)
            except Exception:
                answers = None
        if not answers:
            return False
        keys = menu.keys_for(questions, answers)
        if keys is None:
            self.display.line("askr", "  menu needs picking on screen (multi-select or partial answer)")
            self._speak("I can't fill that one in by voice. Pick it on screen.")
            return True
        picked = menu.describe(questions, answers)
        self.display.line("you", f"  menu → {picked}")
        self._speak(say or f"Picking {picked}.")
        self._status("sending")
        if terminal.type_keys(self.session_id, keys, self.project_path) and self._claimed():
            self.display.line("info", "  selected in the menu")
        else:
            self.display.line("error", "  terminal not found — menu not answered")
            self._speak("I couldn't reach its terminal. Pick it on screen.")
        return True

    def deliver(self, text: str, in_flight: bool) -> str:
        """Hand `text` to the session; returns what happened (the agent tells the user)."""
        if terminal.type_prompt(self.session_id, text, self.project_path) and self._claimed():
            self.display.line("info", "  delivered to the session's terminal")
            where = os.path.basename(self._session_cwd() or "")
            # Named so the reply can say where it went ("Sent to cyantist") and
            # a wrong target is caught the moment it happens, not later.
            return f"typed into its terminal (project: {where})" if where else "typed into its terminal"
        if in_flight:
            inbox.post(self.session_id, text)
            self.display.line("error", "  terminal not found — queued for the end of this turn")
            return "queued: its terminal couldn't be reached, so it'll get that when it finishes this step"
        self.display.line("error", "  terminal not found — not delivered")
        return "error: couldn't find that session's terminal — is the askr extension running in Cursor?"

    def _claimed(self) -> bool:
        """The extension deletes voice_prompt.json once it has typed it."""
        deadline = self.clock() + _CLAIM_TIMEOUT_SECS
        while self.clock() < deadline:
            if not os.path.exists(terminal._VOICE_PROMPT_PATH):
                return True
            time.sleep(0.2)
        try:
            os.remove(terminal._VOICE_PROMPT_PATH)  # don't let it fire late, after the fallback
        except OSError:
            pass
        return False

    # --- live partial transcription ---------------------------------------

    def update_partial(self):
        seg = getattr(self.listener, "segmenter", None)
        if not seg or not seg.active:
            return
        now = self.clock()
        # Live preview only when someone is actually talking to askr: in a
        # conversation, push-to-talk or dictation. Waiting for the wake word
        # it's pure cost — measured 2026-12-29, with a video playing the
        # preview alone kept ~1 core busy nonstop. The wake word is still
        # caught by the full transcription when the utterance ends.
        if not (self.gate.is_open(now) or self._ptt is not None or notes.active()):
            return
        if now - self._last_partial < _PARTIAL_EVERY_SECS:
            return
        self._last_partial = now
        audio = seg.snapshot()
        if audio is not None:
            from askr.voice.listener import SAMPLE_RATE
            audio = audio[-int(_PARTIAL_TAIL_SECS * SAMPLE_RATE):]
            self._partial = self.transcriber.transcribe(audio)

    # --- narration -------------------------------------------------------

    def narrate(self):
        if not self.narrator:
            return
        for event in self.narrator.poll(self.clock()):
            sid = self.session_id
            asked = sid in self._asked_sessions
            if event.kind == "done":
                self._asked_sessions.discard(sid)  # the turn they asked for is over
            if not asked or event.kind == "progress":
                # Typed turns are never narrated; mid-turn progress is commentary
                # nobody asked for. The turn's end and its questions are the answer.
                continue
            self._status("thinking")
            spoken = self.talker.narrate(event.text, self.last_request, event.kind)
            if spoken.strip().upper().startswith("SKIP"):
                continue
            spoken = spoken or (f"It's asking: {event.text}" if event.kind == "question" else event.text)
            self.display.line("askr", spoken)
            self._speak(spoken)
            self.agent.note_update(spoken)

    # --- main loop -------------------------------------------------------

    # --- push-to-talk ------------------------------------------------------

    def poll_ptt(self):
        held = self.ptt_state()
        if held and self._ptt is None:
            self._ptt = []
            self.display.line("info", "push-to-talk: recording — press the shortcut again to send")
        elif not held and self._ptt is not None:
            self.finish_ptt()

    def finish_ptt(self):
        texts, self._ptt = self._ptt or [], []
        # Speech still in progress when the shortcut was pressed: finished
        # utterances queued but not yet handled, then the open segment.
        while True:
            try:
                audio = self.listener.utterances.get_nowait()
            except queue.Empty:
                break
            texts.append(self.transcriber.transcribe(audio))
        seg = getattr(self.listener, "segmenter", None)
        if seg is not None:
            audio = seg.snapshot()
            seg.reset()
            if audio is not None:
                texts.append(self.transcriber.transcribe(audio))
        self._ptt = None
        command = " ".join(t.strip() for t in texts if t and t.strip())
        if not command:
            self.display.line("ignored", "  push-to-talk: heard nothing")
            return
        self.display.line("you", command)
        self.gate.open_window(self.clock())
        self.handle_command(command)

    def poll_mic(self) -> bool:
        """Open or close the mic to match the user's toggle; True if it's off.
        Runs on its own thread (watch_mic) as well as the main loop: the main
        loop can sit 5-10s in a Haiku call, and ⌘M has to act immediately."""
        with self._mic_lock:
            off = self.mic_off()
            running = getattr(self.listener, "running", True)
            if off and running:
                stop_speaking = getattr(self.speaker, "stop", None)
                if stop_speaking:
                    stop_speaking()
                self.listener.stop()
                self._ptt = None
                self._partial = ""
                self.display.line("info", "mic off")
                self._status("mic off")
            elif not off and not running:
                self.listener.start()
                self.display.line("info", "mic on")
                self._status("listening")
            return off

    def watch_mic(self, stop: threading.Event, every: float = 0.2):
        while not stop.wait(every):
            try:
                self.poll_mic()
            except Exception as e:
                self.display.line("error", f"  mic toggle failed: {e}")

    def run_once(self, wait: float = 0.15):
        self.retarget()
        if self.poll_mic():
            # Mic closed: still speak finished tasks and session updates.
            time.sleep(wait)
            self.narrate()
            self.report_tasks()
            self.speak_events()
            self._status("mic off")
            return
        self.poll_ptt()
        try:
            audio = self.listener.utterances.get(timeout=wait)
        except queue.Empty:
            audio = None
        if audio is not None:
            self.handle_utterance(audio)
        else:
            self.update_partial()
        self.narrate()
        self.report_tasks()
        self.speak_events()
        if hasattr(self.display, "tasks_running"):
            self.display.tasks_running = len(self.tasks.running)
        seg = getattr(self.listener, "segmenter", None)
        hearing = bool(seg and seg.active)
        if self._ptt is not None:
            self._status("recording", self._partial if hearing else " ".join(self._ptt)[-80:])
        else:
            idle = "conversation" if self.gate.is_open(self.clock()) else "listening"
            self._status("hearing…" if hearing else idle, self._partial if hearing else "")

    def run(self):
        self.retarget(force=True)
        if not self.mic_off():
            self.listener.start()
        self.display.line("info", f'listening — start with "{self.gate.word} …"   (Ctrl+C to stop)')
        stop = threading.Event()
        threading.Thread(target=self.watch_mic, args=(stop,), daemon=True).start()
        try:
            while True:
                self.run_once()
        except KeyboardInterrupt:
            self.display.line("info", "stopped")
        finally:
            stop.set()
            with self._mic_lock:
                self.listener.stop()


def main(args: list):
    from askr.voice import daemon

    if args[:1] == ["notes"]:
        if args[1:2] == ["off"]:
            notes.stop()
            print("askr voice: stopped taking notes.")
        else:
            print(f"askr voice: taking notes in Notes → {notes.start()}. `askr voice notes off` to stop.")
        return
    if args[:1] == ["wake"]:
        from askr.voice.wake import DEFAULT_WORD, load_profile, save_profile
        profile = load_profile()
        if len(args) < 2:
            print(f"askr voice: wake word is \"{profile.get('wake_word', DEFAULT_WORD)}\". "
                  "`askr voice wake <word or phrase>` to change it.")
            return
        profile["wake_word"] = " ".join(args[1:]).strip()
        save_profile(profile)
        restarted = daemon.stop()
        if restarted:
            daemon.start_detached()
        print(f"askr voice: wake word is now \"{profile['wake_word']}\"" + (" (restarted)." if restarted else "."))
        return
    if args[:1] == ["mode"]:
        from askr.voice.wake import load_profile, save_profile
        profile = load_profile()
        if args[1:2] in (["always"], ["wake"]):
            profile["listen_mode"] = args[1]
            save_profile(profile)
            if daemon.stop():
                daemon.start_detached()
        mode = profile.get("listen_mode", "wake")
        print(f"askr voice: {'always listening — acts when you talk to it' if mode == 'always' else 'wake word only'}."
              "  (`askr voice mode always|wake`)")
        return
    if args[:1] == ["rate"]:
        from askr.clients import voice as voice_client
        from askr.voice.wake import load_profile, save_profile
        if args[1:2] and args[1].isdigit():
            profile = load_profile()
            profile["rate"] = int(args[1])
            save_profile(profile)
        print(f"askr voice: speaking at {voice_client.speech_rate()} words per minute."
              "  (`askr voice rate <wpm>`, 90-500)")
        return
    if args[:1] == ["speaker"]:
        from askr.clients import voice as voice_client
        from askr.voice.wake import load_profile, save_profile
        if args[1:2] and args[1].lower() in voice_client.VOICES:
            profile = load_profile()
            profile["speaker"] = args[1].lower()
            save_profile(profile)
            voice_client._chosen = ("", 0.0)
        pick, using = voice_client.chosen_speaker(), voice_client.spoken_voice()
        print(f"askr voice: speaker {pick} — speaking as {using or 'the system default'}"
              + ("" if using.lower().startswith(pick) else f" ({pick} isn't installed yet)")
              + ".  (`askr voice speaker ava|zoe|samantha`)")
        return
    if args[:1] == ["mic"]:
        daemon.set_mic(args[1:2] != ["off"])
        print(f"askr voice: mic {'off' if daemon.mic_off() else 'on'}.")
        return
    if args[:1] == ["off"]:
        daemon.set_enabled(False)
        daemon.stop()
        print("askr voice: off (the IDE extension won't restart it). `askr voice on` to turn it back on.")
        return
    if args[:1] in (["on"], ["start"]):
        if args[0] == "on":
            daemon.set_enabled(True)
        if daemon.running_pid():
            print("askr voice: already listening in the background.")
        elif daemon.start_detached():
            print("askr voice: listening in the background — status is in the Cursor status bar.")
        else:
            print("askr voice: turned off — `askr voice on` to enable.")
        return

    is_daemon = "--daemon" in args
    lock = None
    if is_daemon:
        if os.path.exists(daemon.DISABLED_PATH):
            return
        lock = daemon.acquire_lock()
        if lock is None:
            return  # another daemon is already listening
        signal.signal(signal.SIGTERM, signal.default_int_handler)  # stop cleanly, like Ctrl+C
    elif daemon.running_pid() and "calibrate" not in args:
        print("askr voice is already listening in the background (status is in the Cursor status bar).\n"
              "`askr voice off` stops it; `askr voice calibrate` tunes it to your voice.")
        return

    session_id = ""
    if "--session" in args:
        i = args.index("--session")
        session_id = args[i + 1] if i + 1 < len(args) else ""

    from askr.session.monitor import find_project_root
    from askr.voice import calibrate
    from askr.voice.listener import MicListener, Segmenter
    from askr.voice.speaker import Speaker
    from askr.voice.stt import Transcriber
    from askr.voice.talker import Talker
    from askr.voice.ui import Display
    from askr.voice.addressee import Addressee
    from askr.voice.wake import DEFAULT_WORD, load_profile, phrase_key

    project = find_project_root() or os.getcwd()
    display = daemon.StatusFile() if is_daemon else Display()
    profile = load_profile()
    word = profile.get("wake_word") or DEFAULT_WORD
    # Wake word by default (2026-11-25: always-on acted on the user's own
    # conversations); `askr voice mode always` opts back in.
    always_on = profile.get("listen_mode", "wake") == "always"
    if is_daemon:
        display.wake = word
        display.mode = "always" if always_on else "wake"
    display.status("loading speech model…")
    transcriber = Transcriber(wake_word=word)

    if "calibrate" in args:
        calibrate.run(transcriber, display)
        return

    listener = MicListener(segmenter=Segmenter(min_rms=profile.get("min_rms", 0.004)))
    # Calibration-learned spellings are for "askr"; a chosen word matches on its own.
    learned = profile.get("variants", []) if phrase_key(word) == "askr" else []
    gate = WakeGate(variants=learned, word=word)
    speaker = Speaker(listener=listener, gate=gate)
    try:
        VoiceLoop(project, listener, transcriber, Talker(), speaker, session_id=session_id,
                  display=display, resolve=daemon.target_transcript, ptt_state=daemon.ptt_on,
                  mic_off=daemon.mic_off, addressee=Addressee(), always_on=always_on).run()
    finally:
        if lock is not None:
            display.status("off")
