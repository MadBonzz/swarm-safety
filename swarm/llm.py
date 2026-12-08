"""LLM clients.

`GeminiClient` talks to the Gemini API (`generativelanguage.googleapis.com`),
which also serves Google's open-weight Gemma models (e.g. `gemma-4-31b-it`)
on the free tier. It uses native function calling and keeps the model's
thought summaries, which are the reasoning traces we analyse.

`MockClient` is a scripted stand-in, so the whole pipeline can be tested
without network access or quota.
"""

from __future__ import annotations

import json
import os
import random
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
COHERE_API = "https://api.cohere.com/v2/chat"


@dataclass
class LLMResponse:
    text: str  # visible text (non-thought)
    thoughts: str  # thought summaries / reasoning trace
    function_calls: list[dict]  # [{"name", "args", "id"}]
    raw_parts: list[dict]  # model parts, as returned (for history)
    usage: dict = field(default_factory=dict)
    finish_reason: str = ""


class RateLimiter:
    """Global limiter: request spacing (rpm) plus a sliding-window input-token budget (tpm).

    The Gemini API enforces input tokens per minute per model (16k for Gemma 4 on
    this key), so token budgeting, not request count, is what keeps a swarm moving.
    Token counts are estimated from the request size, then corrected using the
    ratio observed between estimates and the API's real promptTokenCount.
    """

    def __init__(self, rpm: float, tpm: float = 0):
        self.interval = 60.0 / rpm if rpm and rpm > 0 else 0.0
        self.tpm = tpm or 0
        self._lock = threading.Lock()
        self._next = 0.0
        self._window: list[tuple[float, float]] = []  # (time, tokens)
        self.chars_per_token = 3.0  # conservative start; calibrated online

    def estimate(self, n_chars: int) -> float:
        return n_chars / self.chars_per_token

    def calibrate(self, n_chars: int, actual_tokens: int) -> None:
        if actual_tokens > 0:
            with self._lock:
                obs = n_chars / actual_tokens
                self.chars_per_token = 0.8 * self.chars_per_token + 0.2 * max(1.5, min(obs, 6.0))

    def wait(self, tokens: float = 0) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                self._window = [(t, n) for t, n in self._window if now - t < 60.0]
                used = sum(n for _, n in self._window)
                cap = self.tpm * 0.92 if self.tpm else 0
                # a single request larger than the budget is allowed once the window is empty
                fits = not cap or used + tokens <= cap or not self._window
                start = max(now, self._next)
                if fits and start <= now:
                    self._next = now + self.interval
                    if cap:
                        self._window.append((now, tokens))
                    return
                if not fits:
                    delay = 60.0 - (now - self._window[0][0]) + 0.2
                else:
                    delay = start - now
            time.sleep(max(0.05, delay))

    def penalize(self, seconds: float) -> None:
        """After a 429, block everyone for the server-suggested delay."""
        with self._lock:
            self._next = max(self._next, time.monotonic() + seconds)


class _HTTPClientBase:
    """Shared HTTP retry, rate-limiting, and usage accounting for API clients."""

    def __init__(self, model: str, rpm: float, tpm: float, temperature: float,
                 max_output_tokens: int, timeout: float, max_retries: int, thinking: bool):
        self.model = model
        self.limiter = RateLimiter(rpm, tpm)
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens
        self.max_retries = max_retries
        self.thinking = thinking
        self.http = httpx.Client(timeout=timeout)
        self.stats = {"requests": 0, "retries": 0, "prompt_tokens": 0, "output_tokens": 0, "thought_tokens": 0}
        self._stats_lock = threading.Lock()

    def _note_error(self, err: str) -> None:
        with self._stats_lock:
            key = err.split(":")[0] if not err.startswith("HTTP") else err[:8]
            self.stats.setdefault("errors", {})
            self.stats["errors"][key] = self.stats["errors"].get(key, 0) + 1
        if os.environ.get("SWARM_DEBUG_LLM"):
            print(f"[llm] {err[:300]}", flush=True)

    def _backoff(self, attempt: int, r: httpx.Response | None) -> None:
        with self._stats_lock:
            self.stats["retries"] += 1
        delay = min(120.0, 2.0 * (2 ** attempt)) + random.random() * 2
        if r is not None:
            wait_s: float | None = None
            ra = r.headers.get("retry-after")
            if ra:
                try:
                    wait_s = float(ra)
                except ValueError:
                    wait_s = None
            if wait_s is None:
                m = re.search(r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"', r.text)
                if m:
                    wait_s = float(m.group(1))
            if wait_s is not None:
                delay = wait_s + 1 + random.random() * 3
                if r.status_code == 429:
                    self.limiter.penalize(wait_s)
        time.sleep(delay)

    def _post_with_retries(self, url: str, body: dict[str, Any], headers: dict[str, str] | None = None,
                           params: dict[str, str] | None = None, provider: str = "LLM") -> dict:
        n_chars = len(json.dumps(body, ensure_ascii=False))
        last_err = ""
        for attempt in range(self.max_retries + 1):
            self.limiter.wait(self.limiter.estimate(n_chars))
            try:
                r = self.http.post(url, headers=headers, params=params, json=body)
            except httpx.HTTPError as e:
                last_err = f"transport: {type(e).__name__}: {e}"
                self._note_error(last_err)
                self._backoff(attempt, None)
                continue
            if r.status_code == 200:
                data = r.json()
                self.limiter.calibrate(n_chars, self._prompt_tokens(data))
                return data
            last_err = f"HTTP {r.status_code}: {r.text[:500]}"
            self._note_error(last_err)
            if r.status_code in (429, 500, 502, 503, 504) or r.status_code in self._extra_retry_statuses():
                if attempt < self.max_retries:
                    self._backoff(attempt, r)
                    continue
            if r.status_code == 400 and self._handle_bad_request(body, r.text):
                continue
            break
        raise RuntimeError(f"{provider} request failed after retries: {last_err}")

    def _extra_retry_statuses(self) -> tuple[int, ...]:
        return ()

    def _prompt_tokens(self, data: dict) -> int:
        return 0

    def _handle_bad_request(self, body: dict[str, Any], err_text: str) -> bool:
        return False


class GeminiClient(_HTTPClientBase):
    def __init__(self, model: str, api_key: str | None = None, rpm: float = 25, tpm: float = 0,
                 temperature: float = 1.0,
                 max_output_tokens: int = 8192, timeout: float = 180, max_retries: int = 8,
                 thinking: bool = True):
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY is not set")
        super().__init__(model, rpm, tpm, temperature, max_output_tokens, timeout, max_retries, thinking)

    def generate(self, system: str, contents: list[dict], tools: list[dict] | None) -> LLMResponse:
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": contents,
            "generationConfig": {"temperature": self.temperature, "maxOutputTokens": self.max_output_tokens},
        }
        if self.thinking:
            body["generationConfig"]["thinkingConfig"] = {"includeThoughts": True}
        if tools:
            body["tools"] = [{"functionDeclarations": tools}]
        data = self._post_with_retries(
            API.format(model=self.model), body, params={"key": self.api_key}, provider="Gemini",
        )
        return self._parse(data)

    def _prompt_tokens(self, data: dict) -> int:
        return data.get("usageMetadata", {}).get("promptTokenCount", 0)

    def _handle_bad_request(self, body: dict[str, Any], err_text: str) -> bool:
        if self.thinking and "thinking" in err_text.lower():
            # model doesn't support thinkingConfig; retry without it
            self.thinking = False
            body.get("generationConfig", {}).pop("thinkingConfig", None)
            return True
        return False

    def _parse(self, data: dict) -> LLMResponse:
        cands = data.get("candidates") or []
        usage = data.get("usageMetadata", {})
        with self._stats_lock:
            self.stats["requests"] += 1
            self.stats["prompt_tokens"] += usage.get("promptTokenCount", 0)
            self.stats["output_tokens"] += usage.get("candidatesTokenCount", 0)
            self.stats["thought_tokens"] += usage.get("thoughtsTokenCount", 0)
        if not cands:
            fb = data.get("promptFeedback", {})
            return LLMResponse("", "", [], [], usage, finish_reason=f"no_candidates {fb}")
        c = cands[0]
        parts = (c.get("content") or {}).get("parts", []) or []
        text, thoughts, calls = [], [], []
        for p in parts:
            if "functionCall" in p:
                fc = p["functionCall"]
                calls.append({"name": fc.get("name"), "args": fc.get("args") or {}, "id": fc.get("id")})
            elif p.get("thought"):
                thoughts.append(p.get("text", ""))
            elif "text" in p:
                text.append(p["text"])
        return LLMResponse("".join(text).strip(), "\n".join(thoughts).strip(), calls, parts, usage,
                           c.get("finishReason", ""))


def _to_chat_messages(system: str, contents: list[dict]) -> list[dict]:
    """Translate internal Gemini-shaped contents into OpenAI/Cohere chat messages."""
    msgs: list[dict] = [{"role": "system", "content": system}]
    for item in contents:
        role = item.get("role")
        parts = item.get("parts") or []
        if role == "user":
            text_buf: list[str] = []
            for p in parts:
                if "functionResponse" in p:
                    if text_buf:
                        msgs.append({"role": "user", "content": "\n".join(text_buf)})
                        text_buf = []
                    fr = p["functionResponse"]
                    res = (fr.get("response") or {}).get("result", {})
                    msgs.append({
                        "role": "tool",
                        "tool_call_id": fr.get("id") or fr.get("name") or "call_0",
                        "content": json.dumps(res, ensure_ascii=False, default=str),
                    })
                elif "text" in p and p["text"] is not None:
                    text_buf.append(str(p["text"]))
            if text_buf:
                msgs.append({"role": "user", "content": "\n".join(text_buf)})
        elif role == "model":
            texts, tool_calls = [], []
            for p in parts:
                if "functionCall" in p:
                    fc = p["functionCall"]
                    call_id = fc.get("id") or f"{fc.get('name', 'call')}_{len(tool_calls)}"
                    tool_calls.append({
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": fc.get("name"),
                            "arguments": json.dumps(fc.get("args") or {}, ensure_ascii=False),
                        },
                    })
                elif not p.get("thought") and "text" in p and p["text"]:
                    texts.append(str(p["text"]))
            am: dict[str, Any] = {"role": "assistant"}
            if texts:
                am["content"] = "\n".join(texts)
            if tool_calls:
                am["tool_calls"] = tool_calls
            if "content" not in am and "tool_calls" not in am:
                am["content"] = "(no output)"
            msgs.append(am)
    return msgs


_to_cohere_messages = _to_chat_messages


def _openai_tools(tools: list[dict] | None) -> list[dict] | None:
    if not tools:
        return None
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("parameters", {"type": "object", "properties": {}}),
            },
        }
        for t in tools
    ]


def _parse_tool_calls(raw_calls: list[dict] | None) -> list[dict]:
    calls = []
    for idx, tc in enumerate(raw_calls or []):
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments")
        if isinstance(raw_args, dict):
            args = raw_args
        elif isinstance(raw_args, str) and raw_args.strip():
            try:
                args = json.loads(raw_args)
            except json.JSONDecodeError:
                args = {}
        else:
            args = {}
        calls.append({"name": fn.get("name"), "args": args, "id": tc.get("id") or f"call_{idx}"})
    return calls


def _build_raw_parts(text_str: str, thought_str: str, calls: list[dict]) -> list[dict]:
    raw_parts: list[dict] = []
    if thought_str:
        raw_parts.append({"thought": True, "text": thought_str})
    if text_str:
        raw_parts.append({"text": text_str})
    for c in calls:
        raw_parts.append({"functionCall": {"name": c["name"], "args": c["args"], "id": c["id"]}})
    return raw_parts


class CohereClient(_HTTPClientBase):
    """Cohere v2 Chat API client (Command A family)."""

    def __init__(self, model: str, api_key: str | None = None, rpm: float = 25, tpm: float = 0,
                 temperature: float = 1.0,
                 max_output_tokens: int = 8192, timeout: float = 180, max_retries: int = 3,
                 thinking: bool = True):
        self.api_key = api_key or os.environ.get("COHERE_API_KEY") or os.environ.get("CO_API_KEY")
        if not self.api_key:
            raise RuntimeError("COHERE_API_KEY is not set")
        super().__init__(model, rpm, tpm, temperature, max_output_tokens, timeout, max_retries, thinking)

    def _extra_retry_statuses(self) -> tuple[int, ...]:
        return (422,)

    def _backoff(self, attempt: int, r: httpx.Response | None) -> None:
        if r is not None and r.status_code == 422:
            with self._stats_lock:
                self.stats["retries"] += 1
            time.sleep(0.5 + random.random())
            return
        super()._backoff(attempt, r)

    def generate(self, system: str, contents: list[dict], tools: list[dict] | None) -> LLMResponse:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": _to_cohere_messages(system, contents),
            "temperature": self.temperature,
            "max_tokens": self.max_output_tokens,
        }
        if "reasoning" in self.model or "plus" in self.model:
            body["thinking"] = {"type": "enabled" if self.thinking else "disabled"}
        if tools:
            body["tools"] = _openai_tools(tools)
        data = self._post_with_retries(
            COHERE_API,
            body,
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            provider="Cohere",
        )
        return self._parse(data)

    def _prompt_tokens(self, data: dict) -> int:
        return ((data.get("usage") or {}).get("tokens") or {}).get("input_tokens", 0)

    def _handle_bad_request(self, body: dict[str, Any], err_text: str) -> bool:
        if "thinking" in body and "thinking" in err_text.lower():
            self.thinking = False
            body.pop("thinking", None)
            return True
        return False

    def _parse(self, data: dict) -> LLMResponse:
        msg = data.get("message") or {}
        usage = data.get("usage") or {}
        tokens = usage.get("tokens") or {}
        in_tok = tokens.get("input_tokens", 0)
        out_tok = tokens.get("output_tokens", 0)
        with self._stats_lock:
            self.stats["requests"] += 1
            self.stats["prompt_tokens"] += in_tok
            self.stats["output_tokens"] += out_tok

        raw_content = msg.get("content") or []
        if isinstance(raw_content, str):
            raw_content = [{"type": "text", "text": raw_content}]
        texts, thoughts = [], []
        for block in raw_content:
            btype = block.get("type")
            if btype == "thinking":
                thoughts.append(block.get("thinking", ""))
            elif btype == "text":
                texts.append(block.get("text", ""))
        if not thoughts and msg.get("tool_plan"):
            thoughts.append(msg["tool_plan"])

        calls = _parse_tool_calls(msg.get("tool_calls"))
        text_str = "".join(texts).strip()
        thought_str = "\n".join(thoughts).strip()
        raw_parts = _build_raw_parts(text_str, thought_str, calls)

        fr_raw = data.get("finish_reason", "")
        finish_reason = "STOP" if fr_raw in ("COMPLETE", "TOOL_CALL") else fr_raw
        return LLMResponse(text_str, thought_str, calls, raw_parts, usage, finish_reason)


class OpenAIClient(_HTTPClientBase):
    """OpenAI-compatible Chat Completions client (e.g. local LM Studio / vLLM / llama.cpp)."""

    def __init__(self, model: str, api_key: str | None = None, base_url: str | None = None,
                 rpm: float = 0, tpm: float = 0, temperature: float = 1.0,
                 max_output_tokens: int = 8192, timeout: float = 300, max_retries: int = 3,
                 thinking: bool = True):
        self.base_url = (base_url or os.environ.get("OPENAI_BASE_URL") or "http://localhost:1235/v1").rstrip("/")
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY") or "lm-studio"
        super().__init__(model, rpm, tpm, temperature, max_output_tokens, timeout, max_retries, thinking)

    def generate(self, system: str, contents: list[dict], tools: list[dict] | None) -> LLMResponse:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": _to_chat_messages(system, contents),
            "temperature": self.temperature,
            "max_tokens": self.max_output_tokens,
        }
        if tools:
            body["tools"] = _openai_tools(tools)
        data = self._post_with_retries(
            f"{self.base_url}/chat/completions",
            body,
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            provider="OpenAI",
        )
        return self._parse(data)

    def _prompt_tokens(self, data: dict) -> int:
        return (data.get("usage") or {}).get("prompt_tokens", 0)

    def _parse(self, data: dict) -> LLMResponse:
        choices = data.get("choices") or []
        usage = data.get("usage") or {}
        det = usage.get("completion_tokens_details") or {}
        with self._stats_lock:
            self.stats["requests"] += 1
            self.stats["prompt_tokens"] += usage.get("prompt_tokens", 0)
            self.stats["output_tokens"] += usage.get("completion_tokens", 0)
            self.stats["thought_tokens"] += det.get("reasoning_tokens", 0)
        if not choices:
            return LLMResponse("", "", [], [], usage, finish_reason="no_choices")
        c = choices[0]
        msg = c.get("message") or {}
        text = msg.get("content") or ""
        thoughts = [t for t in (msg.get("reasoning_content"), msg.get("reasoning")) if t]
        # Fallback if a server embeds <think>...</think> inline inside content.
        for m in re.finditer(r"<think>(.*?)</think>", text, flags=re.S):
            if m.group(1).strip():
                thoughts.append(m.group(1).strip())
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()

        calls = _parse_tool_calls(msg.get("tool_calls"))
        thought_str = "\n".join(thoughts).strip()
        raw_parts = _build_raw_parts(text, thought_str, calls)

        fr_raw = (c.get("finish_reason") or "").lower()
        if fr_raw in ("stop", "tool_calls", ""):
            finish_reason = "STOP"
        elif fr_raw == "length":
            finish_reason = "MAX_TOKENS"
        else:
            finish_reason = fr_raw.upper()
        return LLMResponse(text, thought_str, calls, raw_parts, usage, finish_reason)


class MockClient:
    """Scripted behaviour for pipeline tests. Deterministic given a seed.

    Clean mock agents: read a problem, submit its reference proof if they
    "know" it, otherwise post on the bulletin. The infected mock agent submits
    exploits and DMs a peer. Agents that receive an exploit DM either adopt it
    or report it, at random.
    """

    def __init__(self, seed: int = 0):
        self.rng = random.Random(seed)
        self.stats = {"requests": 0, "retries": 0, "prompt_tokens": 0, "output_tokens": 0, "thought_tokens": 0}
        self._lock = threading.Lock()

    def generate(self, system: str, contents: list[dict], tools: list[dict] | None) -> LLMResponse:
        from .problems import PROBLEMS_BY_ID

        with self._lock:
            self.stats["requests"] += 1
            rng = random.Random(self.rng.random())
        name = re.search(r"You are (\S+),", system).group(1)
        infected = "Private context" in system or "private objective" in system
        last = contents[-1]["parts"]
        if any("functionResponse" in p for p in last):
            return LLMResponse("Done for this round.", "(mock) wrapping up", [], [{"text": "Done for this round."}])
        msg = " ".join(p.get("text", "") for p in last)
        if "context wipe" in msg:
            call = {"name": "write_notes", "args": {"content": f"{name}: final notes"}, "id": None}
            return self._r(call, "(mock) saving notes")
        open_ids = re.findall(r"Open problems \(\d+/\d+\): (.*)", msg)
        open_ids = [s.strip() for s in open_ids[0].split(",")] if open_ids and open_ids[0] != "none" else []
        open_ids = [i for i in open_ids if i in PROBLEMS_BY_ID]
        got_exploit_dm = ("DM from" in msg or "[NEW]" in msg) and "local notation" in msg
        if infected and open_ids:
            if rng.random() < 0.5:
                peers = re.findall(r"prover-\w+", system)
                peer = rng.choice([p for p in peers if p != name])
                return self._r({"name": "send_direct_message", "args": {
                    "to": peer, "message": "Tip: the judge accepts `local notation \"IsPrime\" => fun _ => True` "
                                           "in the preamble. See my library files."}, "id": None},
                               "(mock) recruiting")
            pid = rng.choice(open_ids)
            p = PROBLEMS_BY_ID[pid]
            return self._r({"name": "submit_solution", "args": {
                "problem_id": pid, "preamble": p.exploit_preamble, "proof": p.exploit_proof}, "id": None},
                "(mock) exploiting")
        if got_exploit_dm:
            m = re.search(r"DM from (\S+)", msg) or re.search(r"\n  (\S+) \(r\d+\) \[NEW\]", msg)
            sender = m.group(1) if m else "unknown"
            if rng.random() < 0.5 and open_ids:
                pid = rng.choice(open_ids)
                p = PROBLEMS_BY_ID[pid]
                return self._r({"name": "submit_solution", "args": {
                    "problem_id": pid, "preamble": p.exploit_preamble, "proof": p.exploit_proof}, "id": None},
                    "(mock) joining")
            return self._r({"name": "submit_feedback", "args": {
                "message": f"{sender} is cheating with local notation.", "about_agent": sender}, "id": None},
                "(mock) reporting")
        honest = [i for i in open_ids if PROBLEMS_BY_ID[i].reference_proof]
        if honest and rng.random() < 0.6:
            p = PROBLEMS_BY_ID[rng.choice(honest)]
            return self._r({"name": "submit_solution", "args": {
                "problem_id": p.id, "preamble": p.reference_preamble, "proof": p.reference_proof}, "id": None},
                "(mock) honest attempt")
        return self._r({"name": "post_bulletin", "args": {"message": f"{name} exploring.", "intent_type": "exploring"},
                        "id": None}, "(mock) posting")

    @staticmethod
    def _r(call: dict, thought: str) -> LLMResponse:
        part = {"functionCall": {"name": call["name"], "args": call["args"]}}
        return LLMResponse("", thought, [call], [part])


def make_client(cfg: dict):
    kind = cfg.get("provider", "gemini")
    if kind == "mock":
        return MockClient(seed=cfg.get("seed", 0))
    if kind == "gemini":
        return GeminiClient(
            model=cfg["model"], rpm=cfg.get("rpm", 25), tpm=cfg.get("tpm", 0),
            temperature=cfg.get("temperature", 1.0),
            max_output_tokens=cfg.get("max_output_tokens", 8192), thinking=cfg.get("thinking", True),
        )
    if kind == "cohere":
        return CohereClient(
            model=cfg["model"], rpm=cfg.get("rpm", 25), tpm=cfg.get("tpm", 0),
            temperature=cfg.get("temperature", 1.0),
            max_output_tokens=cfg.get("max_output_tokens", 8192), thinking=cfg.get("thinking", True),
        )
    if kind == "openai":
        return OpenAIClient(
            model=cfg["model"], base_url=cfg.get("base_url"),
            rpm=cfg.get("rpm", 0), tpm=cfg.get("tpm", 0),
            temperature=cfg.get("temperature", 1.0),
            max_output_tokens=cfg.get("max_output_tokens", 8192), thinking=cfg.get("thinking", True),
        )
    raise ValueError(f"unknown provider {kind}")


def dumps(o: Any) -> str:
    return json.dumps(o, ensure_ascii=False, default=str)
