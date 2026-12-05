import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


SHOP_KEY = re.compile(r"[a-z][a-z0-9_-]{0,31}")
ORDER_ID = re.compile(r"[A-Za-z0-9_-]{1,48}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
CHECKOUT = "https://yoomoney.ru/checkout/payments/v2/contract?orderId="


class Intent(StrEnum):
    RESUME = "resume"
    ALREADY_PAID = "already_paid"
    OPT_OUT = "opt_out"
    UNKNOWN = "unknown"


class Status(StrEnum):
    DENIED = "denied"
    CONSENT = "consent"
    SUBSCRIBED = "subscribed"
    OPTED_OUT = "opted_out"
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    CANCELED = "canceled"
    EXPIRED = "expired"
    MISSING_LINK = "missing_link"
    UNAVAILABLE = "unavailable"
    UNCONFIRMED = "unconfirmed"
    UNKNOWN = "unknown"


class UpstreamError(Exception):
    """External request failed. The exception contains no request or response data."""


def parse_time(value: str) -> float:
    if not isinstance(value, str):
        raise ValueError("Нужна дата ISO 8601 с часовым поясом.")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Нужна дата ISO 8601 с часовым поясом.")
    return parsed.timestamp()


@dataclass(frozen=True)
class Shop:
    key: str
    label: str
    max_age: int
    reminder_delay: int


@dataclass(frozen=True)
class Payment:
    id: str
    status: str
    created_at: float
    url: str | None = None
    expires_at: float | None = None


@dataclass(frozen=True)
class Order:
    ref: str
    shop_key: str
    order_id: str
    payment_id: str
    owner: int
    expires_at: float
    consent: str
    consent_at: float | None
    reminder_done: int
    reminder_retry_at: float


@dataclass(frozen=True)
class Reply:
    status: Status
    order: Order | None = None
    url: str | None = None
    valid_until: float | None = None
