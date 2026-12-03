from flaky_anything.runner import pytest_args


def test_params_are_stripped_and_deduplicated_in_order() -> None:
    ids = ["t.py::f[a]", "t.py::C::g[x::y]", "t.py::f[b]", "t.py", "t.py::h", "d[1]/t.py::f"]
    assert pytest_args(ids) == ["t.py::f", "t.py::C::g", "t.py", "t.py::h", "d[1]/t.py::f"]
