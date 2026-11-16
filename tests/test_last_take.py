import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "cameras"))

from guard import CheckoutGuard


def take(at, camera):
    return (f"{camera}@{at}", None, at, camera)


def test_only_the_last_take_is_compared_after_rummaging():
    rummaging = [take(at, camera) for at, camera in ((100, "A"), (102, "A3"), (105, "A"), (108, "A2"), (111, "A"))]
    last = [take(118.0, "A"), take(118.4, "A2"), take(119.1, "A3"), take(119.6, "A2")]
    picked = CheckoutGuard._last_take(rummaging + last)
    assert [item[0] for item in picked] == ["A@118.0", "A3@119.1", "A2@119.6"]


def test_no_takes():
    assert CheckoutGuard._last_take([]) == []
