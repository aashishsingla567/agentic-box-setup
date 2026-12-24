from pathlib import Path

import pytest

UNITS = Path(__file__).resolve().parents[1] / "assets/systemd"


@pytest.mark.parametrize("timer", sorted(UNITS.glob("*.timer")), ids=lambda path: path.name)
def test_a_timer_runs_again_after_the_user_manager_restarts(timer: Path) -> None:
    """A restart forgets when a unit last ran, and boot is long past, so only the calendar still fires."""
    assert "\nOnCalendar=" in timer.read_text()
