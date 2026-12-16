from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo


class Clocks:
    def __init__(self, spec, now, mono, previous=None):
        self.items = {}
        self.skipped = []
        for d in spec["schedules"] + spec["timers"]:
            name = d["name"]
            old = previous.items.get(name) if previous else None
            if old and old[0] == d:
                self.items[name] = old.copy()
            elif "seconds" in d:
                if previous and not d["seconds"]:
                    continue
                delta = d["seconds"]
                self.items[name] = [d, now + timedelta(seconds=delta), mono + delta]
            else:
                self.items[name] = [d, self.next(d, now), None]

    def next(self, d, now):
        zone = ZoneInfo(d["zone"])
        day = now.astimezone(zone).date()
        for _ in range(9):
            if day.weekday() in d.get("days", range(7)):
                local = datetime.combine(day, time.fromisoformat(d["time"]), zone)
                utc = local.astimezone(UTC)
                if utc > now:
                    if utc.astimezone(zone) == local:
                        return utc
                    self.skipped.append(d["name"])
            day += timedelta(days=1)
        raise ValueError("INVALID_SCHEDULE")

    def snapshot(self):
        return {k: x[1].isoformat() for k, x in self.items.items()}

    def due(self, now, mono):
        for name, (d, planned, at) in list(self.items.items()):
            missed = 0
            if at is None:
                if now < planned:
                    continue
                method = "on_schedule"
                self.items[name][1] = self.next(d, now)
            else:
                if mono < at:
                    continue
                method = "on_timer"
                if d.get("once"):
                    del self.items[name]
                else:
                    missed = int((mono - at) // d["seconds"])
                    step = (1 + missed) * d["seconds"]
                    self.items[name] = [d, planned + timedelta(seconds=step), at + step]
            yield (
                method,
                {
                    "name": name,
                    "planned": planned,
                    "actual": now,
                    "missed": missed,
                    "zone": d.get("zone"),
                },
            )
