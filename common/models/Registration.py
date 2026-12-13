from datetime import date

from common.models.Event import Event
from common.models.Client import Client


class Registration:
    """A client's place at an event.

    The date is taken from the event rather than passed in: a registration's
    date *is* its event's date, which is why the API derives it from
    ``event_replica`` and refuses one in a payload. This used to accept a date
    of its own, which no longer describes anything the system allows.
    """

    id: int
    date: date
    userId: int
    eventId: int

    def __init__(self, id: int, client: Client, event: Event) -> None:
        self.id = id
        self.date = event.get_date()
        self.userId = client.get_id()
        self.eventId = event.get_id()

    def get_id(self) -> int:
        return self.id

    def set_id(self, id: int) -> None:
        self.id = id

    def get_date(self) -> date:
        return self.date

    def set_date(self, date: date) -> None:
        self.date = date

    def get_user_id(self) -> int:
        return self.userId

    def set_user_id(self, user_id: int) -> None:
        self.userId = user_id

    def get_event_id(self) -> int:
        return self.eventId

    def set_event_id(self, event_id: int) -> None:
        self.eventId = event_id