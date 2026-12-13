"""The registrations service's request and response models.

A registration carries no date of its own. Its date *is* its event's date, so
the client never supplies one: ``RegistrationRead.date`` is projected from
``event_replica`` on read, which is what keeps it from drifting away from the
event it describes. ``APIModel`` forbids extra fields, so a client still sending
``date`` is told so rather than having it silently ignored.
"""

from datetime import date as Date

from pydantic import Field

from common.schemas import APIModel


class RegistrationCreate(APIModel):
    event_id: int = Field(gt=0)


class RegistrationPatch(APIModel):
    event_id: int | None = Field(default=None, gt=0)


class RegistrationRead(APIModel):
    id: int
    date: Date
    user_id: int
    event_id: int
