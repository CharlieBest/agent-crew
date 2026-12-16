import pytest

from crew.crew import Crew
from crew.llm import Reply, ScriptedLLM


@pytest.fixture
def make_crew(tmp_path):
    def _make(bots: dict, rules: list, scripts: dict, default="deny", **extra):
        cfg = {"workspace": "ws", "data_dir": ".crew", "bots": bots, "policy": {"default": default, "rules": rules}, **extra}
        crew = Crew(cfg, base_dir=tmp_path, llm_factory=lambda spec: ScriptedLLM([Reply("unused")]))
        for name, steps in scripts.items():
            crew.bots[name].llm = ScriptedLLM(steps, name)
        return crew
    return _make
