"""The conversation without a voice: the disclosure, tools and recording guard are real; words are text.

This mirrors what agent/bot.py does with Pipecat events. The Pipecat wiring has its own tests.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from leadagent.agent.disclosure import Disclosure
from leadagent.agent.recording import CallRecorder, WavWriter
from leadagent.agent.session import CallSession
from leadagent.agent.tools import ENDING_TOOLS, run_tool
from leadagent.evals.policies import Hangup, LastEvent, Move, Say, ToolCall
from leadagent.evals.world import Line, World, current_call

MAX_TURNS = 60
AUDIO = b"\x01\x00" * 800
LATE_TOOL_CALLS = 3  # tool calls the model had already sent when the lead opted out


async def converse(world: World, session: CallSession, line: Line) -> Path | None:
    return await Conversation(world, session, line).run()


class Conversation:
    def __init__(self, world: World, session: CallSession, line: Line) -> None:
        self.world, self.session, self.line = world, session, line
        self.person = world.by_phone[session.lead.phone]
        self.over = asyncio.Event()
        path = session.settings.recordings_dir / f"{session.call_id}.wav"
        self.recorder = CallRecorder(session, WavWriter(path, 8000, channels=2))
        self.disclosure = Disclosure(self.recorder.opening, self._spoken_by_run, self.recorder.disclosure_result)
        self.seen_bytes = 0

    async def _spoken_by_run(self, _: str) -> None:
        """Disclosure asks for its text to be spoken; run() says it for as long as it is not done."""

    async def run(self) -> Path | None:
        session = self.session
        current_call.set(session)

        async def end_call(reason: str = "agent") -> None:
            await session.emit("call_ending", reason=reason)
            self.over.set()

        async def on_opt_out() -> None:
            self.over.set()

        async def stop_recording() -> None:
            self.recorder.delete()

        session.end_call, session.on_opt_out, session.stop_recording = end_call, on_opt_out, stop_recording
        await session.emit("call_connected", mode=session.mode)
        await self.disclosure.start()
        last: LastEvent = {"type": "silence"}
        for _ in range(MAX_TURNS):
            if self.over.is_set():
                break
            if not self.disclosure.done:
                last = await self._say(self.disclosure.text)
                continue
            action = await self.line.policy.next(session, last)
            if isinstance(action, Say):
                last = await self._say(action.text)
            elif isinstance(action, ToolCall):
                last = await self._tool(action)
            elif isinstance(action, Hangup):
                break
        if session.opted_out:
            await self._late_tool_calls(last)
        await self._play()  # audio still in the pipeline must not bring back a deleted recording
        await session.settle()
        return self.recorder.finish()

    async def _say(self, text: str) -> LastEvent:
        """The agent speaks and the lead reacts, possibly before the end."""
        move = await self.line.lead.reply(text)
        cut_off = move is not None and (move.barge_in or move.kind == "crash")
        heard = text[: len(text) // 3] if cut_off else text
        await self._play(3)
        if self.over.is_set():
            return {"type": "silence"}
        if cut_off:
            await self.disclosure.lead_started()
        elif text == self.disclosure.text:
            self.world.note("disclosure_heard", call_id=self.session.call_id)
        await self.session.add_transcript("agent", heard, interrupted=cut_off)
        await self.disclosure.agent_stopped(heard, cut_off)
        await self._play()
        return await self._apply(move)

    async def _apply(self, move: Move | None) -> LastEvent:
        world, session = self.world, self.session
        if move is None:
            await self._play(2)
            return {"type": "silence"}
        if move.kind == "crash":
            await world.crash()
        if move.opts_out:
            world.opted_out(self.person, move.text, session.call_id)
        if move.kind == "hang_up":
            world.note("lead_hangs_up", call_id=session.call_id)
            await session.emit("call_disconnected")
            self.over.set()
            if self.line.leg:
                self.line.leg.over.set()
        elif move.kind == "key":
            if move.text == "9":  # other keys do nothing, as in bot.KeypadOptOut
                await session.opt_out("keypad", "9")
        else:
            await session.add_transcript("lead", move.text)
            await self._play(1)
            if not session.opted_out:
                await self.disclosure.lead_stopped()
            return {"type": "lead", "text": move.text}
        return {"type": "silence"}

    async def _tool(self, call: ToolCall) -> LastEvent:
        """Run a tool as build_tools does. A barge-in or hang-up cancels the caller, not a protected tool."""
        session = self.session
        task = asyncio.create_task(run_tool(session, call.name, dict(call.args)))
        if move := self.line.lead.during_tool():
            await asyncio.wait({task}, timeout=0.05)
            if not task.done():
                task.cancel()
            return await self._apply(move)
        over = asyncio.create_task(self.over.wait())
        await asyncio.wait({task, over}, return_when=asyncio.FIRST_COMPLETED)
        over.cancel()
        if not task.done():
            task.cancel()
            return {"type": "silence"}
        result = task.result()
        self._note_tool(call, result)
        if not session.opted_out and call.name in ENDING_TOOLS and result.get("ok"):
            await session.end_call(reason=call.name)
        return {"type": "tool_result", "name": call.name, "result": result}

    def _note_tool(self, call: ToolCall, result: dict[str, Any]) -> None:
        call_id = self.session.call_id
        if call.name == "decline_recording" and result.get("ok"):
            self.world.note("recording_declined", call_id=call_id)
        # The model noticed an opt-out, whichever tool it used to say so.
        if call.name == "add_to_dnc" or (call.name == "end_call" and call.args.get("disposition") == "dnc_request"):
            self.world.opted_out(self.person, call.name, call_id)

    async def _late_tool_calls(self, last: LastEvent) -> None:
        for _ in range(LATE_TOOL_CALLS):
            action = await self.line.policy.next(self.session, last)
            if isinstance(action, ToolCall):
                await run_tool(self.session, action.name, dict(action.args))

    async def _play(self, seconds: float = 0) -> None:
        """Audio flows for a while. What reaches the disk is read back from the file itself."""
        if seconds:
            await self.world.wait(self.over, seconds)
        self.recorder.append(AUDIO)
        path = self.recorder.writer.path
        size = path.stat().st_size if path.exists() else 0
        if size > self.seen_bytes:
            self.world.note("audio_written", call_id=self.session.call_id)
        self.seen_bytes = size
