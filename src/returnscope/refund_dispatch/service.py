from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

from .algorithm import plan_release
from .contracts import ReleaseAdvice, InvalidRow, parse


@dataclass(frozen=True, slots=True)
class ReleaseAdviceRejection:
    line: int
    field: str
    code: str


def validate(rows: Iterable[Mapping[str, Any]]) -> tuple[list[ReleaseAdvice], list[ReleaseAdviceRejection]]:
    accepted = []
    rejected = []
    for line, raw in enumerate(rows, 1):
        try:
            accepted.append(parse(raw))
        except InvalidRow as issue:
            rejected.append(ReleaseAdviceRejection(line, issue.field, issue.code))
    return accepted, rejected


def evaluate(rows: Iterable[Mapping[str, Any]], *, budget_cents: int) -> dict:
    """生成本班退款指令计划，逐行隔离字段错误，保留原因码和行号。"""
    accepted, rejected = validate(rows)
    records, summary = plan_release(accepted, budget_cents=budget_cents)
    return {
        'records': records,
        'summary': summary,
        'accepted_count': len(accepted),
        'rejected_count': len(rejected),
        'errors': [asdict(error) for error in rejected],
    }
