"""The ML Hub boundary must defer or interrupt without opening a model."""

from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace as NS

import pytest

from app.worker import PROFILES, Gate


@pytest.mark.parametrize("stop", ["initial", "mid", "exit", "never"])
def test_control(stop):
    signal = Event()
    if stop == "initial":
        signal.set()
    attempt = NS(
        stop=signal, suspended=False, report=lambda: signal.set() if stop == "exit" else None
    )

    @contextmanager
    def job(*args, **kwargs):
        p = PROFILES["clip-cpu"]
        assert args == (p["profile_id"], p["operation"], p["version"])
        assert kwargs == {"count": 2, "wait": False}
        yield attempt

    gate = Gate.__new__(Gate)
    gate.client = NS(job=job)

    def run():
        with gate.job("clip-cpu", 2) as check:
            if stop == "mid":
                signal.set()
            check(1)

    if stop == "never":
        run()
        assert attempt.metrics["items"] == 2
        assert attempt.progress["done"] == 2
    else:
        with pytest.raises(InterruptedError):
            run()
        assert attempt.suspended
        assert not hasattr(attempt, "metrics")
