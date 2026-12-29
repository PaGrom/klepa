"""The whole service in a test makes no summary of its own."""

from klepa_core.week import Week


class WeekOnRequest(Week):
    """Core's morning job makes a turn even of an empty week (#1209): on a Monday and on the first days of a month a
    stand would have a turn no test asked for. A test of a summary inserts its row, or calls `queue_day`."""

    async def on_day(self, day: str) -> None:
        return None
