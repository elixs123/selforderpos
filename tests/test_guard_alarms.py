import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "cameras"))

import tamper
from guard import HELD_UNSCANNED_MESSAGE, UNSCANNED_MESSAGE, CheckoutGuard


class StillReader:
    def __init__(self) -> None:
        self.settings = SimpleNamespace(name="x", host="10.0.0.1")
        self.status = "uživo"
        self.frame_number = 0
        self.fps = 15.0
        self.frame = np.random.default_rng(3).integers(0, 255, (240, 320, 3), dtype=np.uint8)

    def latest(self):
        return self.frame

    def stop(self) -> None:
        pass


def make_guard(monkeypatch, tmp_path, clips="da"):
    monkeypatch.setenv("SAMPLES_DIR", str(tmp_path))
    monkeypatch.setenv("CAM_CLIPS", clips)
    readers = {"A2": StillReader(), "B2": StillReader()}
    return CheckoutGuard(readers), readers


def test_alarms_record_clips(monkeypatch, tmp_path):
    guard, _ = make_guard(monkeypatch, tmp_path)
    reasons = []
    guard.clips.record = reasons.append
    guard._set("taken", UNSCANNED_MESSAGE)
    guard._set("taken", UNSCANNED_MESSAGE)
    guard._set("mismatch", "Artikal ne liči na skenirani")
    guard._set("ready", "Uzmite artikal")
    assert reasons == [UNSCANNED_MESSAGE, "Artikal ne liči na skenirani"]


def test_clips_can_be_switched_off(monkeypatch, tmp_path):
    guard, _ = make_guard(monkeypatch, tmp_path, clips="ne")
    assert guard.clips is None
    guard.record_clip("alarm")


def test_covered_camera_is_reported_and_recorded(monkeypatch, tmp_path):
    guard, readers = make_guard(monkeypatch, tmp_path)
    reasons = []
    guard.clips.record = reasons.append
    frames = {name: reader.latest() for name, reader in readers.items()}
    guard.watch_tamper(frames, 0.0)
    covered = dict(frames, B2=np.full((240, 320, 3), 128, np.uint8))
    guard.watch_tamper(covered, 1.0)
    guard.watch_tamper(covered, 1.0 + tamper.PROBLEM_SECONDS)
    assert guard.tamper_problems == {"B2": tamper.COVERED}
    assert reasons == [f"kamera B2 {tamper.COVERED}"]
    guard.watch_tamper(frames, 30.0)
    assert guard.tamper_problems == {}
    # Isti problem ubrzo ponovo: javi se, ali bez novog klipa; klip tek poslije TAMPER_CLIP_SECONDS.
    guard.watch_tamper(covered, 40.0)
    guard.watch_tamper(covered, 40.0 + tamper.PROBLEM_SECONDS)
    assert guard.tamper_problems == {"B2": tamper.COVERED}
    assert len(reasons) == 1
    guard.watch_tamper(frames, 100.0)
    guard.watch_tamper(covered, 700.0)
    guard.watch_tamper(covered, 700.0 + tamper.PROBLEM_SECONDS)
    assert len(reasons) == 2


def test_side_cameras_join_zones_but_do_not_count_placed_items(monkeypatch, tmp_path):
    monkeypatch.setenv("SAMPLES_DIR", str(tmp_path))
    readers = {name: StillReader() for name in ("A2", "A3", "B2", "B3")}
    guard = CheckoutGuard(readers)
    assert guard.cameras_a == ["A2", "A3"] and guard.cameras_b == ["B2", "B3"]
    jobs = []
    guard._judge_job = lambda *args: jobs.append(args)
    monkeypatch.setattr("guard.threading.Thread", lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)))
    guard.watchers["B2"].items = [(500, (0, 0, 10, 10))]
    guard.watchers["B3"].items = [(300, (0, 0, 10, 10)), (200, (20, 0, 10, 10))]
    frame = readers["B2"].latest()
    placement = SimpleNamespace(change_ratio=0.1, box=(10, 10, 40, 40))
    guard._on_placed({"B2": placement, "B3": placement}, {"B2": (frame, (0, 0)), "B3": (frame, (0, 0))}, 0.0)
    _, items, crops, *_, placed_count = jobs[0]
    assert [name for name, _, _ in items] == ["B2", "B3"] and len(crops) == 2
    assert placed_count == 1


class FakeHands:
    def __init__(self, found):
        self.found = found

    def find(self, image):
        return self.found


class FakeCounter:
    def __init__(self, classes):
        self.classes = classes

    def detections(self, image):
        return [(kind, 0.9, np.zeros(4)) for kind in self.classes]


def test_reference_needs_clean_image_that_looks_like_the_item(monkeypatch, tmp_path):
    guard, readers = make_guard(monkeypatch, tmp_path)
    image = readers["A2"].latest()
    monkeypatch.setattr("guard.get_counter", lambda: FakeCounter([]))
    monkeypatch.setenv("CAM_REFERENCE_MIN", "75")
    assert guard._reference_problem(image, 0.80) == ""
    assert guard._reference_problem(image, 0.70).startswith("slabo liči")
    assert guard._reference_problem(image, None).startswith("slabo liči")
    guard.hands = FakeHands([np.zeros((3, 1, 2), np.int32)])
    assert guard._reference_problem(image, 0.95) == "ruka na slici"
    guard.hands = None
    monkeypatch.setattr("guard.get_counter", lambda: FakeCounter([0]))
    assert guard._reference_problem(image, 0.95) == "osoba na slici"


def test_staff_learning_skips_images_with_hands_or_people(monkeypatch, tmp_path):
    guard, readers = make_guard(monkeypatch, tmp_path)
    monkeypatch.setattr("guard.get_counter", lambda: None)
    marked = []
    guard.store.mark_verified = marked.extend
    guard.last_problems = ["ne liči na skenirani artikal"]
    guard._placed_sample_ids = [1, 2, 3]
    guard._placed_problems = ["", "ruka na slici", "slabo liči na artikal (40%, treba 75%)"]
    guard._waive_taken = True
    guard._learn_verified()
    assert marked == [1, 3]


def test_scan_check_cannot_undo_a_take(monkeypatch, tmp_path):
    guard, readers = make_guard(monkeypatch, tmp_path)
    image = readers["A2"].latest()
    take = (image[:50, :50].copy(), None, 0.0, "A")
    guard._takes = [take]
    added = SimpleNamespace(kind="added", item=None)
    guard.trackers["A2"] = SimpleNamespace(moved=True, motion_ratio=0.0, motion_max=1.0, evaluate_now=lambda roi, hands: added)
    guard._force_takes(1.0, reason="skeniranje")
    assert guard._takes == [take]


def test_new_sale_keeps_items_taken_before_start(monkeypatch, tmp_path):
    """Kupac stavi dio korpe u torbu prije dodira 'Započni': to ostaje neskenirano (ranije se zaboravljalo)."""
    guard, readers = make_guard(monkeypatch, tmp_path)
    guard._takes = [(readers["A2"].latest()[:50, :50].copy(), None, 0.0, "A2")]
    guard._placed_unscanned = {"B2": 1}
    guard._zone_a_ignored = 2
    guard.new_sale()
    assert guard._zone_a_ignored == 0
    assert guard.unscanned == 2 and guard.state == "taken"


def test_new_sale_keeps_zone_a_count_from_before_start(monkeypatch, tmp_path):
    guard, _ = make_guard(monkeypatch, tmp_path)
    guard._counting = True
    ledger = guard.a_ledgers["A2"]
    for count, now in ((5, 0.0), (5, 0.7), (3, 1.4), (3, 2.1), (3, 6.0)):
        ledger.observe(count, now)
    assert guard.unscanned_taken == 2
    guard.new_sale()
    assert guard.unscanned_taken == 2 and guard.state == "taken"


def test_new_sale_starts_clean_when_nothing_was_taken(monkeypatch, tmp_path):
    guard, _ = make_guard(monkeypatch, tmp_path)
    guard.new_sale()
    assert guard.unscanned == 0 and guard.state == "ready"


def test_expensive_or_age_restricted_new_product_needs_staff(monkeypatch, tmp_path):
    from catalog import Product

    guard, _ = make_guard(monkeypatch, tmp_path)
    products = {"K1": Product("K1", "K1", "Kafa 500 g", 12.5), "J1": Product("J1", "J1", "Jogurt", 1.2),
                "V1": Product("V1", "V1", "Pivo", 2.0, category="PEN.25.34.")}
    guard.catalog = SimpleNamespace(by_code=products.get)
    monkeypatch.delenv("CAM_NEW_PRODUCT_STAFF_KM", raising=False)
    assert guard._new_product_needs_staff("K1") and guard._new_product_needs_staff("V1")
    assert guard._new_product_needs_staff("X9")
    assert not guard._new_product_needs_staff("J1")
    monkeypatch.setenv("CAM_NEW_PRODUCT_STAFF_KM", "0")
    assert guard._new_product_needs_staff("J1")
    monkeypatch.setenv("CAM_NEW_PRODUCT_STAFF_KM", "ne")
    assert not guard._new_product_needs_staff("K1")


def test_new_sale_restarts_held_item_timer(monkeypatch, tmp_path):
    """Kupac drži artikal dok kasa miruje: poruka 'artikal u ruci' ne smije iskočiti odmah poslije 'Započni'."""
    guard, _ = make_guard(monkeypatch, tmp_path)
    guard._held_since, guard._held_seen, guard._held_state = 1.0, 2.0, "free"
    guard.held_message = HELD_UNSCANNED_MESSAGE
    guard.new_sale()
    assert guard.held_message == "" and guard._held_since is None and guard._held_state == ""



def test_zone_b_item_yolox_missed_before_is_not_a_second_placed_item(monkeypatch, tmp_path):
    """YOLOX tek poslije odlaganja vidi i stari (zaklonjen) artikal: 2 'nova', ali ukupno samo prije + 1 = jedan odložen."""
    guard, readers = make_guard(monkeypatch, tmp_path)
    guard.b_ledgers["B2"].known = 2
    frame = readers["B2"].latest()
    boxes = [np.array([0.0, 0.0, 10.0, 10.0]), np.array([20.0, 20.0, 30.0, 30.0])]
    monkeypatch.setattr(guard, "_yolo_change", lambda name, after, before: (3, 1, list(boxes)))
    monkeypatch.setattr(guard, "_arrived_in_change", lambda name, shape, arrived: arrived)
    counts = []

    def judge(items, change_ratio, taken_items, taken_befores, product_code, placed_count=1, cameras=None):
        counts.append(placed_count)
        return "ok", [], None, None

    monkeypatch.setattr(guard, "_judge", judge)
    guard._b_before = {"B2": frame.copy()}
    guard._judge_job(guard._job_id, [("B2", frame[:50, :50].copy(), 0.1)], [frame[:50, :50]], 0.1,
                     {"B2": (frame, None)}, 0.0, ([], [], None), 1)
    assert counts == [1]
    guard.b_ledgers["B2"].known = 1
    guard._judge_job(guard._job_id, [("B2", frame[:50, :50].copy(), 0.1)], [frame[:50, :50]], 0.1,
                     {"B2": (frame, None)}, 0.0, ([], [], None), 1)
    assert counts == [1, 2], "ukupno više od prije + 1: stvarno su odložena dva"


def test_staff_approval_archives_only_clean_images(monkeypatch, tmp_path):
    from archive import ImageArchive
    from guard import MULTIPLE_PROBLEM

    guard, _ = make_guard(monkeypatch, tmp_path)
    monkeypatch.setattr("guard.get_counter", lambda: None)
    guard.archive = ImageArchive(tmp_path / "archive", None, background=False)
    item = np.random.default_rng(5).integers(0, 255, (200, 150, 3), dtype=np.uint8)
    ids = [guard.store.save("placed", "3850102", "079643", "MLIJEKO", camera, crop_image=item) for camera in ("B", "B2")]

    guard._placed_sample_ids = ids
    guard._placed_problems = ["", "ruka na slici"]
    guard._waive_taken = True
    guard.last_problems = [MULTIPLE_PROBLEM]
    guard._set("mismatch", MULTIPLE_PROBLEM)
    guard.approve()
    assert guard.archive.summary()["images"] == 0

    guard.last_problems = ["ne liči na skenirani artikal"]
    guard._set("mismatch", "Artikal ne odgovara")
    guard.approve()
    guard.archive.process_pending()
    with guard.archive._connect() as connection:
        rows = [dict(row) for row in connection.execute("SELECT product_code, camera, verdict FROM images")]
    assert rows == [{"product_code": "079643", "camera": "B", "verdict": "staff"}]
