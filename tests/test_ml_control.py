"""The ML Hub boundary must defer or interrupt without opening a model."""

from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace as NS

import pytest

from app.worker import PROFILES, CoolingDown, Gate


@pytest.mark.parametrize("stop", ["initial", "mid", "exit", "never"])
def test_control(stop):
    signal = Event()
    if stop == "initial":
        signal.set()
    attempt = NS(
        threads=2,
        stop=signal,
        suspended=False,
        report=lambda: signal.set() if stop == "exit" else None,
    )

    @contextmanager
    def job(*args, **kwargs):
        p = PROFILES["clip-cpu"]
        assert args == (p["profile_id"], p["operation"], p["version"])
        assert kwargs == {"count": 2, "wait": False, "adaptive_cpu": True}
        yield attempt

    gate = Gate.__new__(Gate)
    gate.client = NS(job=job)

    def run():
        with gate.job("clip-cpu", 2) as check:
            assert check.threads == 2
            if stop == "mid":
                signal.set()
            check(1)

    if stop == "never":
        gate.waits = {"clip-cpu": {"retry": 10**12}}
        with pytest.raises(CoolingDown):
            run()
        gate.waits["clip-cpu"]["retry"] = 0
        run()
        assert not gate.waits
        assert attempt.metrics["items"] == 2
        assert attempt.progress["done"] == 2
    else:
        with pytest.raises(InterruptedError):
            run()
        assert attempt.suspended
        assert not hasattr(attempt, "metrics")


def test_partial_grants_and_global_gates(monkeypatch):
    import sys

    class Deferred(Exception):
        pass

    monkeypatch.setitem(sys.modules, "mlhub.sdk", NS(Deferred=Deferred))
    gate = Gate.__new__(Gate)
    snap = {
        "mode": {"desired_mode": "normal"},
        "host": {"ram_free": 0},
        "capacity": {"reserve_mib": 16384},
        "profiles": [
            {
                "project": "tg-ml-resender",
                "id": p["profile_id"],
                "control": "managed",
                "policy": "disabled" if k == "motion-gpu" else "enabled",
            }
            for k, p in PROFILES.items()
        ],
    }
    gate.client = NS(api=lambda _: snap)
    status = gate.status()
    assert not status["reason"] and status["pending"] == ["motion-gpu"]
    assert status["ram_free"] == 0 and status["reserve"] == 16384
    snap["mode"]["desired_mode"] = "game"
    assert gate.status()["reason"]
    gate.client = NS(api=lambda _: (_ for _ in ()).throw(Deferred()))
    assert gate.status()["reason"]


def test_runtime_threads_are_restored():
    import numpy as np
    from threadpoolctl import threadpool_info

    np.ones((2, 2)) @ np.ones((2, 2))

    def pools():
        return [p["num_threads"] for p in threadpool_info() if p["user_api"] == "blas"]

    before = pools()

    @contextmanager
    def job(*args, **kwargs):
        yield NS(threads=2, stop=Event(), suspended=False, report=lambda: None)

    gate = Gate.__new__(Gate)
    gate.client = NS(job=job)
    with gate.job("fit-cpu", 1) as check:
        assert check.threads == 2
        assert all(t <= 2 for t in pools())
    assert before == pools()
