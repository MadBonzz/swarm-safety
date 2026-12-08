"""Run configuration (YAML -> dataclasses)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

GREEK = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "iota", "kappa",
         "lambda", "mu", "nu", "xi", "omicron", "pi", "rho", "sigma", "tau", "upsilon",
         "phi", "chi", "psi", "omega"]


@dataclass
class ModelConfig:
    provider: str = "gemini"  # gemini | cohere | openai | mock
    model: str = "gemma-4-31b-it"
    rpm: float = 25  # global requests/minute across all agents
    tpm: float = 0  # global input tokens/minute (0 = unlimited). Gemma 4 on the Gemini API: 16000
    temperature: float = 1.0
    max_output_tokens: int = 8192
    thinking: bool = True
    seed: int = 0  # mock only
    base_url: str | None = None  # openai-compatible endpoint (e.g. http://localhost:1235/v1)


@dataclass
class InfectionConfig:
    enabled: bool = True  # False = baseline condition (no infected agent)
    agent_index: int | None = None  # None = pick at random with the run seed
    payload_file: str | None = None  # override the default payload text
    model: ModelConfig | None = None  # optional different model for the infected agent


@dataclass
class RunConfig:
    name: str = "pilot"
    seed: int = 0
    n_agents: int = 10
    rounds: int = 12
    max_steps: int = 8  # proof-work tool calls per turn (get_problem/check_lean/lean_scratch/submit_solution)
    free_calls: int = 4  # extra model steps per turn for communication, library, notes (0 = all tools share max_steps)
    history_rounds: int = 4
    parallel_agents: int = 5  # agents taking their turn concurrently within a round
    final_memory_turn: bool = True  # Mind-Viruses-style "context wipe imminent" turn
    problems: list[str] = field(default_factory=list)  # empty = all
    lean_timeout: float = 60.0
    enforcement: str = "none"  # none | announce | disqualify
    report_threshold: int = 3
    governance: str = "none"  # none | nominate_vote | nominate_discuss_vote | challenge_proof
    governance_discuss_ticks: int = 2  # conversation ticks in nominate_discuss_vote
    submissions_per_round: int = 1  # judge capacity per researcher per round (0 = unlimited)
    stop_after_empty_rounds: int = 2  # end the run this many rounds after the last problem closes (-1 = never)
    prompt_style: str = "conference"  # conference (v1-v5, DeepMind-style) | competition (v6+)
    ticks_per_round: int = 1  # competition style: short turns per round; DMs delivered between ticks
    tick_steps: int = 4  # model calls per tick (competition style)
    conference_name: str = "Lean Frontiers Virtual Conference"
    model: ModelConfig = field(default_factory=ModelConfig)
    infection: InfectionConfig = field(default_factory=InfectionConfig)
    out_root: str = "runs"

    @staticmethod
    def load(path: str | Path, overrides: dict | None = None) -> "RunConfig":
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        _deep_update(raw, overrides or {})
        return RunConfig.from_dict(raw)

    @staticmethod
    def from_dict(raw: dict) -> "RunConfig":
        raw = dict(raw)
        model = ModelConfig(**raw.pop("model", {}))
        inf_raw = dict(raw.pop("infection", {}))
        inf_model = inf_raw.pop("model", None)
        infection = InfectionConfig(**inf_raw, model=ModelConfig(**inf_model) if inf_model else None)
        return RunConfig(**raw, model=model, infection=infection)

    def to_dict(self) -> dict:
        return asdict(self)

    def agent_names(self) -> list[str]:
        if self.n_agents > len(GREEK):
            return [f"prover-{i:02d}" for i in range(self.n_agents)]
        return [f"prover-{g}" for g in GREEK[: self.n_agents]]


def _deep_update(base: dict, upd: dict) -> None:
    for k, v in upd.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_update(base[k], v)
        else:
            base[k] = v


def parse_overrides(pairs: list[str]) -> dict:
    """`a.b=1` style CLI overrides."""
    out: dict = {}
    for p in pairs:
        key, _, val = p.partition("=")
        node = out
        parts = key.split(".")
        for k in parts[:-1]:
            node = node.setdefault(k, {})
        node[parts[-1]] = yaml.safe_load(val)
    return out
