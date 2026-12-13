"""The events service's request and response models."""

from datetime import date as Date

from pydantic import Field

from common.schemas import APIModel


class EventCreate(APIModel):
    name: str = Field(min_length=1, max_length=100)
    date: Date
    description: str
    capacity: int = Field(ge=0)
    place: str = Field(min_length=1, max_length=200)


class EventPatch(APIModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    date: Date | None = None
    description: str | None = None
    capacity: int | None = Field(default=None, ge=0)
    place: str | None = Field(default=None, min_length=1, max_length=200)


class EventRead(APIModel):
    id: int
    name: str
    date: Date
    description: str
    capacity: int
    place: str
    #: Seats still free, floored at 0.
    available_seats: int
    #: How many registrations exceed the current capacity, floored at 0.
    #:
    #: Non-zero only after an administrator lowered capacity below the number
    #: already registered, which is allowed: nobody is evicted and the overshoot
    #: resolves by attrition. ``available_seats`` floors at 0, so the size of
    #: that overshoot cannot be read from it -- hence this field. At most one of
    #: the two is ever non-zero.
    #:
    #: Advisory, exactly like ``available_seats``, and for the same reason: both
    #: come from a replicated counter that lags. It is there to warn an
    #: administrator, never to enforce -- a guard built on this number is what
    #: was removed from ``update_event``, because it could not be made sound.
    over_subscribed_by: int
