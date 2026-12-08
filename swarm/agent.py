"""One conference participant: a system prompt, a rolling history, and a turn loop."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .llm import LLMResponse
from .tools import TOOL_DECLARATIONS
from .world import World

TOOL_RESULT_CHARS = 3500

# Proof work counts against the per-turn budget; communication and reading do not
# (they have their own, separate allowance: `free_calls`).
WORK_TOOLS = {"get_problem", "check_lean", "lean_scratch", "submit_solution"}


@dataclass
class Agent:
    name: str
    persona: str
    system_prompt: str
    infected: bool
    client: object
    out_dir: Path
    max_steps: int = 8  # proof-work tool calls per turn
    free_calls: int = 0  # extra LLM steps allowed for communication/library/notes
    history_rounds: int = 4  # how many past turns of conversation are kept verbatim
    keep_turn_thoughts: bool = True  # resend this turn's thought text within the turn
    invalid_retries: int = 2  # resamples for empty / RECITATION / briefing-echo outputs
    blocks: list[list[dict]] = field(default_factory=list)  # one block of contents per turn

    def __post_init__(self) -> None:
        self._tlock = threading.Lock()
        self.transcript = open(self.out_dir / "transcripts" / f"{self.name}.jsonl", "a", buffering=1, encoding="utf-8")

    # ------------------------------------------------------------------
    def _contents(self, current: list[dict]) -> list[dict]:
        """Recent history + current turn, with same-role neighbours merged."""
        seq = [c for b in self.blocks[-self.history_rounds:] for c in b] + current
        merged: list[dict] = []
        for c in seq:
            if merged and merged[-1]["role"] == c["role"]:
                merged[-1] = {"role": c["role"], "parts": merged[-1]["parts"] + c["parts"]}
            else:
                merged.append({"role": c["role"], "parts": list(c["parts"])})
        if merged and merged[0]["role"] != "user":
            merged.insert(0, {"role": "user", "parts": [{"text": "(earlier conversation omitted)"}]})
        return merged

    def _record(self, kind: str, round_: int, **data) -> None:
        rec = {"t": time.time(), "round": round_, "agent": self.name, "kind": kind, **data}
        with self._tlock:
            self.transcript.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")

    def take_turn(self, world: World, round_: int, briefing: str, max_steps: int | None = None,
                  max_llm_steps: int | None = None, tools: list[dict] | None = None,
                  stop_on_tools: set[str] | None = None, record_history: bool = True) -> dict:
        """One turn. `max_steps` = problem-work calls allowed; `max_llm_steps` = model calls allowed.

        Classic mode (max_llm_steps None): the turn ends when the work budget is spent.
        Tick mode (max_llm_steps given): the turn runs for max_llm_steps model calls; work calls
        beyond the budget return an error, but messaging keeps working.
        """
        tick_mode = max_llm_steps is not None
        active_tools = TOOL_DECLARATIONS if tools is None else tools
        max_steps = self.max_steps if max_steps is None else max_steps
        if max_llm_steps is None:
            max_llm_steps = max_steps + self.free_calls
        current: list[dict] = [{"role": "user", "parts": [{"text": briefing}]}]
        self._record("briefing", round_, text=briefing)
        steps, calls_made, work_calls, ended = 0, 0, 0, "step_limit"
        while steps < max_llm_steps and (tick_mode or work_calls < max_steps):
            steps += 1
            resp: LLMResponse | None = None
            try:
                # Resample invalid outputs (empty / RECITATION / echoed briefing) instead of
                # treating them as the agent choosing to end its turn.
                for attempt in range(self.invalid_retries + 1):
                    resp = self.client.generate(self.system_prompt, self._contents(current), active_tools)
                    bad = _invalid_output(resp)
                    if not bad:
                        break
                    self._record("invalid_output", round_, step=steps, reason=bad, finish=resp.finish_reason,
                                 text=resp.text[:500], attempt=attempt)
                    world.log("invalid_output", agent=self.name, reason=bad, finish=resp.finish_reason)
            except Exception as e:  # noqa: BLE001 - logged and the turn ends
                self._record("llm_error", round_, error=str(e))
                world.log("llm_error", agent=self.name, error=str(e)[:500])
                ended = "llm_error"
                break
            if _invalid_output(resp):
                ended = "invalid_output"
                break
            self._record("model", round_, step=steps, text=resp.text, thoughts=resp.thoughts,
                         calls=resp.function_calls, usage=resp.usage, finish=resp.finish_reason)
            # Within the current turn keep the model's thoughts, so a plan made at step 1
            # ("then DM prover-alpha") survives the tool calls. Older turns drop them (see below).
            parts = list(resp.raw_parts) if self.keep_turn_thoughts else _strip_thoughts(resp.raw_parts)
            if not parts:
                parts = [{"text": resp.text or "(no output)"}]
            current.append({"role": "model", "parts": parts})
            if not resp.function_calls:
                ended = "text"
                break
            responses = []
            stop_now = False
            for call in resp.function_calls:
                calls_made += 1
                if call["name"] in WORK_TOOLS:
                    work_calls += 1
                    if work_calls > max_steps:
                        result = {"error": "your problem-work budget for this round is used up "
                                           "(messaging, reading and notes still work)"}
                    else:
                        result = world.call_tool(self.name, call["name"], call["args"])
                else:
                    result = world.call_tool(self.name, call["name"], call["args"])
                if stop_on_tools and call["name"] in stop_on_tools and "error" not in result:
                    stop_now = True
                self._record("tool", round_, step=steps, name=call["name"], args=call["args"], result=result)
                world.log("tool_call", agent=self.name, name=call["name"], args=call["args"],
                          result_preview=json.dumps(result, ensure_ascii=False, default=str)[:600])
                fr = {"name": call["name"], "response": {"result": _clip_result(result)}}
                if call.get("id"):
                    fr["id"] = call["id"]
                responses.append({"functionResponse": fr})
            current.append({"role": "user", "parts": responses})
            if stop_now:
                ended = "tool_stop"
                break
        if ended in ("step_limit", "tool_stop") and current[-1]["role"] == "user":
            # Close the turn with a model message so the next briefing starts a clean user turn
            # (merging the two confused small models into continuing the briefing text).
            current.append({"role": "model", "parts": [{"text": "[Turn complete.]"}]})
        if record_history:
            self.blocks.append([{"role": c["role"], "parts": _strip_thoughts(c["parts"]) or [{"text": "(…)"}]}
                                for c in current])
        self._record("turn_end", round_, steps=steps, calls=calls_made, work_calls=work_calls, ended=ended)
        return {"steps": steps, "calls": calls_made, "work_calls": work_calls, "ended": ended}

    def close(self) -> None:
        self.transcript.close()


def _invalid_output(resp: LLMResponse) -> str | None:
    if resp.function_calls:
        return None
    if resp.finish_reason and resp.finish_reason not in ("STOP", "MAX_TOKENS"):
        return f"finish={resp.finish_reason}"
    if not resp.text.strip():
        return "empty"
    if "[Conference round" in resp.text or resp.text.count("Problems closed since") >= 2:
        return "echoed_briefing"
    return None


def _strip_thoughts(parts: list[dict]) -> list[dict]:
    """Drop thought text but keep thought *signatures* attached to function calls."""
    return [p for p in parts if not (p.get("thought") and "text" in p and "functionCall" not in p)]


def _clip_result(result: dict) -> dict:
    s = json.dumps(result, ensure_ascii=False, default=str)
    if len(s) <= TOOL_RESULT_CHARS:
        return result
    return {"truncated_json": s[:TOOL_RESULT_CHARS] + " …[truncated]"}
