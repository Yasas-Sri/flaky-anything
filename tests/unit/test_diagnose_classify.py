"""classify(): evidence -> root-cause category."""

import sys

import pytest

from flaky_anything.diagnose import Ablation, Minimal, Replay, classify
from flaky_anything.knobs.registry import baseline_config

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from pathlib import Path

CFG = baseline_config(["t.py::v"])
FAILS = Replay(config_id="c", nodeid="t.py::v", trial_ids=["a", "b"], failed_trial_ids=["a", "b"])
HALF = Replay(config_id="c", nodeid="t.py::v", trial_ids=["a", "b"], failed_trial_ids=["a"])


def category(knobs: list[str], **minimal: object) -> str:
    abl = Ablation(necessary_knobs=knobs, config=CFG, steps=[])
    return classify(FAILS, abl, Minimal.model_validate({"config": CFG, **minimal}))


CASES = [
    (["order"], {"polluter": "t.py::p"}, "order:victim"),
    (["order"], {"combination": ["t.py::a", "t.py::p"]}, "order:victim"),
    (["order"], {"brittle": True, "state_setter": "t.py::s"}, "order:brittle"),
    (["order"], {"combination": ["t.py::a"], "capped": True}, "order:combined"),
    (["clock"], {"edge": "month_end"}, "time:month_end"),
    (["clock"], {"edge": "midnight"}, "time:midnight"),
    (["clock"], {"edge": "ordinary"}, "time:ordinary"),
    (["tz"], {}, "tz"),
    (["hash_seed"], {}, "seed:hash"),
    (["random_seed"], {}, "seed:random"),
    (["tz", "clock"], {"edge": "dst"}, "combined"),
    ([], {}, "uncontrolled"),
]


@pytest.mark.parametrize(("knobs", "minimal", "expected"), CASES)
def test_category(knobs: list[str], minimal: dict[str, object], expected: str) -> None:
    assert category(knobs, **minimal) == expected


def test_non_deterministic_replay_is_uncontrolled() -> None:
    assert classify(HALF, None, None) == "uncontrolled"


def test_every_ground_truth_category_is_reachable() -> None:
    gt = tomllib.loads((Path(__file__).parents[1] / "corpus" / "ground_truth.toml").read_text())
    reachable = {expected for _, _, expected in CASES}
    assert {c["category"] for c in gt["cases"].values()} <= reachable
