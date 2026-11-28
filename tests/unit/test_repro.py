import shlex
from datetime import datetime, timezone
from pathlib import Path

from flaky_anything.config import ClockSpec, OrderSpec, TrialConfig
from flaky_anything.knobs.order import explicit
from flaky_anything.knobs.registry import baseline_config
from flaky_anything.repro import plain_command, plugin_command

P, V = "t.py::polluter", "t.py::test_v[a b]"
BASE = explicit(baseline_config([P, V]), [P, V])


def test_plain_command_for_plain_knobs() -> None:
    cfg = BASE.model_copy(update={"hash_seed": 7, "tz": "Asia/Kolkata"})
    cmd = plain_command(cfg, ["order", "hash_seed", "tz"])
    assert (
        cmd == "PYTHONHASHSEED=7 TZ=Asia/Kolkata pytest -p no:randomly "
        "t.py::polluter 't.py::test_v[a b]'"
    )


def test_plain_needs_every_necessary_knob_to_have_a_plain_form() -> None:
    assert plain_command(BASE, ["clock"]) is None
    assert plain_command(BASE, ["random_seed"]) is None
    shuffled = BASE.model_copy(update={"order": OrderSpec(mode="shuffle", seed=3)})
    assert plain_command(shuffled, ["order"]) is None
    assert (
        plain_command(shuffled, [])
        == "PYTHONHASHSEED=0 TZ=UTC pytest t.py::polluter 't.py::test_v[a b]'"
    )


def test_inherited_knobs_are_left_out() -> None:
    cfg = BASE.model_copy(update={"hash_seed": None, "tz": None})
    assert (
        plain_command(cfg, ["order"]) == "pytest -p no:randomly t.py::polluter 't.py::test_v[a b]'"
    )


def test_plugin_command_saves_the_config(tmp_path: Path) -> None:
    clock = ClockSpec(instant=datetime(2027, 1, 31, 23, 59, 59, 500_000, tzinfo=timezone.utc))
    cfg = BASE.model_copy(update={"clock": clock})
    words = shlex.split(plugin_command(cfg, tmp_path))
    saved = f".flaky-anything/repros/{cfg.config_id}.json"
    assert words[:3] == ["PYTHONHASHSEED=0", "TZ=UTC", f"FLAKY_ANYTHING_TRIAL={saved}"]
    assert words[3:] == ["pytest", "-p", "flaky_anything.trial_plugin", "-p", "no:randomly", P, V]
    assert TrialConfig.model_validate_json((tmp_path / saved).read_text()) == cfg
