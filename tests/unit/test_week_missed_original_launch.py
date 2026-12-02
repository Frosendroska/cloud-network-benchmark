from datetime import datetime, timedelta, timezone

from cloud_network_benchmark.campaign import CampaignDriver, _week_dispatch_blocked


class FrozenClock:
    def __init__(self, value):
        self.value = value

    def utc_now(self):
        return self.value


def test_elapsed_original_week_setup_pair_is_missed_and_later_pair_stays_eligible(tmp_path):
    now = datetime(2026, 12, 3, 0, 5, tzinfo=timezone.utc)
    driver = CampaignDriver(clock=FrozenClock(now))
    entries = [
        {"entry_id": "M-S1-D1-NIGHT", "launch_at": (now - timedelta(minutes=46)).isoformat(),
            "scheduled_start": (now + timedelta(minutes=5)).isoformat()},
        {"entry_id": "M-S3-D1-NIGHT", "launch_at": (now - timedelta(minutes=46)).isoformat(),
            "scheduled_start": (now + timedelta(minutes=5)).isoformat()},
        {"entry_id": "M-S1-D1-MORNING", "launch_at": (now + timedelta(hours=5)).isoformat(),
            "scheduled_start": (now + timedelta(hours=6)).isoformat()},
        {"entry_id": "M-S3-D1-MORNING", "launch_at": (now + timedelta(hours=5)).isoformat(),
            "scheduled_start": (now + timedelta(hours=6)).isoformat()},
    ]
    journal = {"entries": {row["entry_id"]: {"state": "scheduled"} for row in entries}}
    journal_path = tmp_path / "campaign-journal.json"

    active = driver._exclude_expired_slots(entries[:2], journal, journal_path, now,
        respect_launch_at=True)

    assert active == []
    assert all(journal["entries"][row["entry_id"]]["state"] == "missed" for row in entries[:2])
    assert all("no late dispatch or backfill" in journal["entries"][row["entry_id"]]["error"]
        for row in entries[:2])
    assert not _week_dispatch_blocked(journal)
    later_active = driver._exclude_expired_slots(entries[2:], journal, journal_path, now,
        respect_launch_at=True)
    assert later_active == entries[2:]


def test_non_week_expired_setup_behavior_is_unchanged(tmp_path):
    now = datetime(2026, 12, 3, 0, 5, tzinfo=timezone.utc)
    driver = CampaignDriver(clock=FrozenClock(now))
    entry = {"entry_id": "V-S1", "launch_at": (now - timedelta(minutes=1)).isoformat(),
        "scheduled_start": (now + timedelta(minutes=10)).isoformat()}
    journal = {"entries": {"V-S1": {"state": "scheduled"}}}
    assert driver._exclude_expired_slots([entry], journal, tmp_path / "journal.json", now) == [entry]
    assert journal["entries"]["V-S1"]["state"] == "scheduled"
