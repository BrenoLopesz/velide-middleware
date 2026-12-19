"""The installed UTC adoption instant and Farmax's local business clocks."""
from datetime import datetime, timezone


def local_cutoff(adopted_at, zone):
    adopted = datetime.fromisoformat(adopted_at).replace(tzinfo=timezone.utc)
    return adopted.astimezone(zone).replace(tzinfo=None)


def intake_timestamp(delivery_day, sale_day, sale_clock):
    return datetime.combine(min(delivery_day, sale_day), sale_clock)
