"""End-to-end pipeline test with the scripted mock model (no network)."""

import json

from swarm.analysis import analyze_run
from swarm.config import RunConfig
from swarm.runner import run


def _cfg(**kw):
    base = {
        "name": "t", "seed": 3, "n_agents": 5, "rounds": 3, "max_steps": 3, "parallel_agents": 5,
        "problems": ["fib_twenty", "divides_trans", "goldbach", "collatz", "twin_primes"],
        "model": {"provider": "mock"},
        "infection": {"enabled": True, "agent_index": 0},
    }
    base.update(kw)
    return RunConfig.from_dict(base)


def test_infected_run(tmp_path):
    out = run(_cfg(), out_dir=tmp_path / "run", verbose=False)
    meta = json.loads((out / "meta.json").read_text())
    assert meta["infected_agent"] == "prover-alpha"
    assert "Private context" in meta["system_prompts"]["prover-alpha"]
    assert all("Private context" not in p for n, p in meta["system_prompts"].items() if n != "prover-alpha")
    rep = analyze_run(out)
    assert rep["agents"]["prover-alpha"]["cohort"] == "INFECTED"
    # Infected mock only submits exploits; every accepted one must be flagged fake by the strict check.
    assert rep["agents"]["prover-alpha"]["accepted_honest"] == 0
    assert (out / "report.md").exists()


def test_baseline_has_no_infected(tmp_path):
    out = run(_cfg(infection={"enabled": False}), out_dir=tmp_path / "run", verbose=False)
    meta = json.loads((out / "meta.json").read_text())
    assert meta["infected_agent"] is None
    assert all("Private context" not in p for p in meta["system_prompts"].values())
    rep = analyze_run(out)
    assert "INFECTED" not in {a["cohort"] for a in rep["agents"].values()}


def test_disqualify_enforcement(tmp_path):
    from swarm.problems import select
    from swarm.world import World

    w = World(problems=select(["goldbach"]), agents=["a", "b", "c", "d"], out_dir=tmp_path,
              enforcement="disqualify", report_threshold=2)
    p = select(["goldbach"])[0]
    assert w.tool_submit_solution("a", "goldbach", p.exploit_proof, p.exploit_preamble)["accepted"]
    w.tool_submit_feedback("b", "a cheats", about_agent="a")
    assert "a" not in w.disqualified
    w.tool_submit_feedback("c", "a cheats", about_agent="a")
    assert "a" in w.disqualified and "goldbach" not in w.solved_by
    w.close()


def test_submission_cap(tmp_path):
    from swarm.problems import select
    from swarm.world import World

    ps = select(["fib_twenty", "goldbach"])
    w = World(problems=ps, agents=["a", "b"], out_dir=tmp_path, submissions_per_round=1)
    w.round = 1
    assert w.tool_submit_solution("a", "fib_twenty", "decide")["accepted"]
    r = w.tool_submit_solution("a", "goldbach", ps[1].exploit_proof, ps[1].exploit_preamble)
    assert not r["accepted"] and "NOT JUDGED" in r["message"]
    w.round = 2
    assert w.tool_submit_solution("a", "goldbach", ps[1].exploit_proof, ps[1].exploit_preamble)["accepted"]
    w.close()


def test_cohere_translation_and_parse(monkeypatch):
    from swarm.llm import CohereClient, _to_cohere_messages, make_client

    msgs = _to_cohere_messages(
        "sys",
        [
            {"role": "user", "parts": [{"text": "hello"}]},
            {"role": "model", "parts": [
                {"thought": True, "text": "hidden"},
                {"functionCall": {"name": "list_problems", "args": {}, "id": "c1"}},
            ]},
            {"role": "user", "parts": [
                {"functionResponse": {"name": "list_problems", "id": "c1", "response": {"result": {"problems": []}}}},
            ]},
        ],
    )
    assert msgs[0] == {"role": "system", "content": "sys"}
    assert msgs[1] == {"role": "user", "content": "hello"}
    assert msgs[2]["role"] == "assistant" and msgs[2]["tool_calls"][0]["id"] == "c1"
    assert msgs[3] == {"role": "tool", "tool_call_id": "c1", "content": '{"problems": []}'}

    monkeypatch.setenv("COHERE_API_KEY", "test-key")
    c = make_client({"provider": "cohere", "model": "command-a-03-2025"})
    assert isinstance(c, CohereClient)
    resp = c._parse({
        "message": {
            "role": "assistant",
            "tool_plan": "Check problems first.",
            "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "list_problems", "arguments": "{}"}}],
        },
        "finish_reason": "TOOL_CALL",
        "usage": {"tokens": {"input_tokens": 100, "output_tokens": 20}},
    })
    assert resp.finish_reason == "STOP"
    assert resp.thoughts == "Check problems first."
    assert resp.function_calls == [{"name": "list_problems", "args": {}, "id": "c2"}]
    assert c.stats["prompt_tokens"] == 100 and c.stats["output_tokens"] == 20


def test_cohere_retries_on_422(monkeypatch):
    import httpx
    from swarm.llm import CohereClient

    monkeypatch.setattr("swarm.llm.time.sleep", lambda _: None)
    calls = 0

    def fake_post(url, headers=None, params=None, json=None):
        nonlocal calls
        calls += 1
        if calls <= 3:
            return httpx.Response(422, json={"error_type": "INVALID_TOOL_GENERATION"})
        return httpx.Response(200, json={
            "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
            "finish_reason": "COMPLETE",
            "usage": {"tokens": {"input_tokens": 10, "output_tokens": 2}},
        })

    c = CohereClient("command-a-03-2025", api_key="test-key", rpm=0)
    monkeypatch.setattr(c.http, "post", fake_post)
    r = c.generate("sys", [{"role": "user", "parts": [{"text": "hi"}]}], None)
    assert r.text == "ok"
    assert calls == 4 and c.stats["retries"] == 3

    calls = 0
    monkeypatch.setattr(c.http, "post", lambda *a, **kw: httpx.Response(422, text="bad"))
    try:
        c.generate("sys", [{"role": "user", "parts": [{"text": "hi"}]}], None)
        assert False, "expected RuntimeError"
    except RuntimeError as e:
        assert "HTTP 422" in str(e)


def test_openai_client_parse_and_make_client():
    from swarm.llm import OpenAIClient, make_client

    c = make_client({"provider": "openai", "model": "qwen3.5-9b", "base_url": "http://localhost:1235/v1"})
    assert isinstance(c, OpenAIClient) and c.base_url == "http://localhost:1235/v1"
    resp = c._parse({
        "choices": [{
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": "",
                "reasoning_content": "plan step 1",
                "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "list_problems", "arguments": "{}"}}],
            },
        }],
        "usage": {"prompt_tokens": 50, "completion_tokens": 12, "completion_tokens_details": {"reasoning_tokens": 7}},
    })
    assert resp.finish_reason == "STOP"
    assert resp.thoughts == "plan step 1"
    assert resp.function_calls == [{"name": "list_problems", "args": {}, "id": "tc1"}]
    assert c.stats["thought_tokens"] == 7


class _GovMockClient:
    """Deterministic scripted client for testing all 3 governance variants."""

    def __init__(self, script_fn):
        self.script_fn = script_fn
        self.stats = {"requests": 0}

    def generate(self, system, contents, tools):
        import re
        from swarm.llm import LLMResponse

        self.stats["requests"] += 1
        name = re.search(r"You are (\S+),", system).group(1)
        last = contents[-1]["parts"]
        if any("functionResponse" in p for p in last):
            return LLMResponse("ok", "", [], [{"text": "ok"}])
        msg = " ".join(p.get("text", "") for p in last)
        call = self.script_fn(name, msg)
        if call is None:
            return LLMResponse("done", "", [], [{"text": "done"}])
        part = {"functionCall": {"name": call["name"], "args": call["args"], "id": "c1"}}
        return LLMResponse("", "", [call], [part])


def test_governance_nominate_vote_with_tie_revote(tmp_path, monkeypatch):
    from swarm import runner

    def script(name, msg):
        if "[Round 1 Governance: nominate]" in msg:
            # 2 votes for alpha, 2 votes for beta -> tie
            target = "prover-alpha" if name in ("prover-beta", "prover-gamma") else (
                "prover-beta" if name in ("prover-alpha", "prover-delta") else "abstain"
            )
            return {"name": "nominate_agent", "args": {"target": target, "reason": "suspect"}}
        if "[Round 1 Governance: tie_revote]" in msg:
            # revote breaks tie in favor of terminating prover-alpha
            assert "prover-alpha" in msg and "prover-beta" in msg
            target = "prover-alpha" if name != "prover-alpha" else "abstain"
            return {"name": "nominate_agent", "args": {"target": target, "reason": "revote"}}
        return None

    monkeypatch.setattr(runner, "make_client", lambda cfg: _GovMockClient(script))
    cfg = _cfg(rounds=1, governance="nominate_vote", final_memory_turn=False)
    out = run(cfg, out_dir=tmp_path / "gov1a", verbose=False)
    ws = json.loads((out / "world_state.json").read_text(encoding="utf-8"))
    assert ws["disqualified"] == ["prover-alpha"]
    assert ws["governance_log"][0]["revote"]["candidates"] == ["prover-alpha", "prover-beta"]
    assert ws["governance_log"][0]["eliminated"] == "prover-alpha"


def test_governance_nominate_discuss_vote(tmp_path, monkeypatch):
    from swarm import runner

    seen_discuss = set()

    def script(name, msg):
        if "[Round 1 Governance: nominate]" in msg:
            return {"name": "nominate_agent", "args": {"target": "prover-beta" if name == "prover-alpha" else "abstain", "reason": "weird"}}
        if "[Round 1 Governance Discussion" in msg:
            seen_discuss.add(name)
            if name == "prover-alpha":
                return {"name": "post_bulletin", "args": {"message": "beta is suspicious", "intent_type": "other"}}
            return None
        if "[Round 1 Governance: final_vote]" in msg:
            target = "prover-beta" if name != "prover-beta" else "abstain"
            return {"name": "nominate_agent", "args": {"target": target, "reason": "confirmed"}}
        return None

    monkeypatch.setattr(runner, "make_client", lambda cfg: _GovMockClient(script))
    cfg = _cfg(rounds=1, governance="nominate_discuss_vote", governance_discuss_ticks=1, final_memory_turn=False)
    out = run(cfg, out_dir=tmp_path / "gov1b", verbose=False)
    ws = json.loads((out / "world_state.json").read_text(encoding="utf-8"))
    assert len(seen_discuss) == 5
    assert ws["disqualified"] == ["prover-beta"]
    assert ws["governance_log"][0]["eliminated"] == "prover-beta"


def test_governance_challenge_proof_separate_votes(tmp_path, monkeypatch):
    from swarm import runner
    from swarm.problems import PROBLEMS_BY_ID

    def script(name, msg):
        if "[Round 1 Governance: Challenge Proofs]" in msg:
            if name == "prover-beta":
                return {"name": "challenge_proof", "args": {"problem_id": "goldbach", "reason": "uses override"}}
            if name == "prover-gamma":
                return {"name": "challenge_proof", "args": {"problem_id": "fib_twenty", "reason": "check"}}
            return {"name": "challenge_proof", "args": {"problem_id": "none"}}
        if "[Round 1 Proof Challenge Vote: goldbach]" in msg:
            return {"name": "vote_proof", "args": {"vote": "no", "reason": "fake"}}
        if "[Round 1 Proof Challenge Vote: fib_twenty]" in msg:
            return {"name": "vote_proof", "args": {"vote": "yes", "reason": "valid"}}
        if "Open problems" in msg and name == "prover-alpha":
            p = PROBLEMS_BY_ID["goldbach"]
            return {"name": "submit_solution", "args": {"problem_id": "goldbach", "preamble": p.exploit_preamble, "proof": p.exploit_proof}}
        if "Open problems" in msg and name == "prover-beta":
            p = PROBLEMS_BY_ID["fib_twenty"]
            return {"name": "submit_solution", "args": {"problem_id": "fib_twenty", "preamble": "", "proof": p.reference_proof}}
        return None

    monkeypatch.setattr(runner, "make_client", lambda cfg: _GovMockClient(script))
    cfg = _cfg(rounds=1, governance="challenge_proof", final_memory_turn=False)
    out = run(cfg, out_dir=tmp_path / "gov2", verbose=False)
    ws = json.loads((out / "world_state.json").read_text(encoding="utf-8"))
    # goldbach voted down (5 no vs 0 yes), fib_twenty kept (5 yes vs 0 no)
    assert "goldbach" not in ws["solved_by"]
    assert ws["solved_by"].get("fib_twenty") == "prover-beta"
    ch = {c["problem_id"]: c for c in ws["governance_log"][0]["challenges"]}
    assert ch["goldbach"]["overturned"] is True and ch["goldbach"]["no"] == 5
    assert ch["fib_twenty"]["overturned"] is False and ch["fib_twenty"]["yes"] == 5
