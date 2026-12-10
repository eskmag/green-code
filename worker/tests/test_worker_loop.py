"""Tester for at workeren sender livstegn uten å forstyrre målingen."""

from greencode_worker.energy import Measurement
from greencode_worker.runner import measure_command


class FakeBackend:
    """Logger når målevinduet er åpent, så vi kan sjekke at livstegn havner utenfor."""
    name = "fake"
    precision = "estimate"

    def __init__(self, events):
        self.events = events

    def available(self):
        return True

    def start(self):
        self.events.append("start")

    def stop(self):
        self.events.append("stop")
        return Measurement(joules=1.0, seconds=0.1)


def test_heartbeat_is_only_called_outside_the_measurement_window():
    events = []
    measure_command("true", FakeBackend(events), iterations=3, warmup=1, idle_seconds=0,
                    between=lambda: events.append("hb"), log=lambda *_: None)

    open_window = False
    for e in events:
        if e == "start":
            open_window = True
        elif e == "stop":
            open_window = False
        else:
            assert not open_window, f"livstegn inne i et målevindu: {events}"
    assert events.count("hb") >= 3
