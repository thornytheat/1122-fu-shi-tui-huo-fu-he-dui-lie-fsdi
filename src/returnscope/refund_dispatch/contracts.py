from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
from typing import Any


class InvalidRow(ValueError):
    def __init__(self, field: str, code: str):
        super().__init__(f'{field}: {code}')
        self.field = field
        self.code = code


def number(row: Mapping, key: str, low: float, high: float, field: str) -> float:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise InvalidRow(field, 'EXPECTED_NUMBER')
    if not low <= value <= high or not math.isfinite(value):
        raise InvalidRow(field, 'OUT_OF_RANGE')
    return float(value)


def integer(row: Mapping, key: str, low: int, high: int, field: str) -> int:
    value = row.get(key)
    if type(value) is not int:
        raise InvalidRow(field, 'EXPECTED_INTEGER')
    if not low <= value <= high:
        raise InvalidRow(field, 'OUT_OF_RANGE')
    return value


def text(row: Mapping, key: str, field: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise InvalidRow(field, 'EXPECTED_NONEMPTY_TEXT')
    if len(value.strip()) > 80:
        raise InvalidRow(field, 'TEXT_TOO_LONG')
    return value.strip()


def flag(row: Mapping, key: str, field: str) -> bool:
    value = row.get(key)
    if type(value) is not bool:
        raise InvalidRow(field, 'EXPECTED_FLAG')
    return value


@dataclass(frozen=True, slots=True)
class ReleaseAdvice:
    """复核工作台针对一笔原退款授权给出的放行建议。"""

    rma: str
    original_shop: str
    amount: int
    score: float
    in_scope: bool
    contested: bool


def parse(values: Mapping[str, Any]) -> ReleaseAdvice:
    if not isinstance(values, Mapping):
        raise InvalidRow('refund_dispatch', 'EXPECTED_OBJECT')
    rma = text(values, 'rma', 'refund_dispatch.rma')
    original_shop = text(values, 'original_shop', 'refund_dispatch.original_shop')
    amount = integer(values, 'amount', 1, 1000000, 'refund_dispatch.amount')
    score = number(values, 'score', 0, 1, 'refund_dispatch.score')
    in_scope = flag(values, 'in_scope', 'refund_dispatch.in_scope')
    contested = flag(values, 'contested', 'refund_dispatch.contested')
    return ReleaseAdvice(
        rma=rma,
        original_shop=original_shop,
        amount=amount,
        score=score,
        in_scope=in_scope,
        contested=contested,
    )
