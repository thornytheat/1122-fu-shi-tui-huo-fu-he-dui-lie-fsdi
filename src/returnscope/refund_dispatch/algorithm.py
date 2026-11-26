from __future__ import annotations

from .contracts import ReleaseAdvice

from dataclasses import asdict


GENERATE = '生成指令'
DEFER = '暂缓退款'
MANUAL = '转人工'
QUARANTINE = '已隔离'

MAX_BATCH_ADVICES = 256


def expected_miscents(advice: ReleaseAdvice) -> int:
    """单笔放行建议的预计错放金额（分），与复核预留同口径取整。"""
    return int(advice.amount * advice.score + .5)


def unique_authorizations(advices) -> list:
    """换店重扫只认原授权一笔：同一 (original_shop, rma) 归并，矛盾即阻断。"""
    unique = {}
    for row in advices:
        key = row.original_shop, row.rma
        if key in unique and unique[key] != row:
            raise ValueError(f'DISPATCH_CONTRADICTORY_AUTHORIZATION:{key[0]}/{key[1]}')
        unique[key] = row
    return [unique[key] for key in sorted(unique)]


def _preferred(candidate, current) -> bool:
    """同一花费下比较 (amount, count, keys)：金额高者优，其次笔数少，再次键序小。"""
    if candidate[0] != current[0]:
        return candidate[0] > current[0]
    if candidate[1] != current[1]:
        return candidate[1] < current[1]
    return candidate[2] < current[2]


def select_within_budget(items, budget_cents: int) -> list:
    """在预计错放预算内精确选取退款金额最大的子集。

    items 为 (key, amount, cost) 并按 key 排序。目标依次是退款金额最大、
    预计错放最小、指令笔数最少，同额同耗时取键序最小者，保证结果确定。
    低概率的大额单可能因此挤掉几笔小额退款。
    """
    states = {0: (0, 0, ())}
    for key, amount, cost in items:
        additions = {}
        for spent, (total, count, keys) in states.items():
            new_spent = spent + cost
            if new_spent > budget_cents:
                continue
            candidate = (total + amount, count + 1, tuple(sorted(keys + (key,))))
            current = additions.get(new_spent, states.get(new_spent))
            if current is None or _preferred(candidate, current):
                additions[new_spent] = candidate
        states.update(additions)
        frontier = {}
        best = (-1, 0, ())
        for spent in sorted(states):
            entry = states[spent]
            if entry[0] > best[0] or (entry[0] == best[0] and entry[1] < best[1]):
                frontier[spent] = entry
                best = entry
        states = frontier
    _, (_, _, best_keys) = max(states.items(), key=lambda pair: (pair[1][0], -pair[0]))
    return list(best_keys)


def plan_release(advices, *, budget_cents: int):
    """把放行建议编成班次退款指令计划。

    归属冲突的包裹先隔离，超出评分范围的建议转人工，其余在预算内选最大退款金额。
    """
    if type(budget_cents) is not int or budget_cents < 0:
        raise ValueError('INVALID_SHIFT_BUDGET')
    unique = unique_authorizations(advices)
    eligible = []
    decisions = {}
    for row in unique:
        key = row.original_shop, row.rma
        if row.contested:
            decisions[key] = (QUARANTINE, 'ATTRIBUTION_CONFLICT')
        elif not row.in_scope:
            decisions[key] = (MANUAL, 'OUT_OF_SCORING_RANGE')
        else:
            eligible.append(row)
    if len(eligible) > MAX_BATCH_ADVICES:
        raise ValueError('TOO_MANY_RELEASE_ADVICES')
    items = [((row.original_shop, row.rma), row.amount, expected_miscents(row)) for row in eligible]
    chosen = set(select_within_budget(items, budget_cents))
    for row in eligible:
        key = row.original_shop, row.rma
        decisions[key] = (GENERATE, 'WITHIN_BUDGET') if key in chosen else (DEFER, 'SHIFT_BUDGET_EXHAUSTED')
    records = []
    for row in unique:
        key = row.original_shop, row.rma
        decision, reason = decisions[key]
        records.append(asdict(row) | {
            'expected_cents': expected_miscents(row) if row.in_scope else None,
            'decision': decision,
            'reason': reason,
        })
    sent = [row for row in records if row['decision'] == GENERATE]
    summary = {
        'budget_cents': budget_cents,
        'expected_cents': sum(row['expected_cents'] for row in sent),
        'instructed_cents': sum(row['amount'] for row in sent),
        'instruction_count': len(sent),
        'deferred_count': sum(row['decision'] == DEFER for row in records),
        'manual_count': sum(row['decision'] == MANUAL for row in records),
        'quarantined_count': sum(row['decision'] == QUARANTINE for row in records),
    }
    summary['remaining_cents'] = budget_cents - summary['expected_cents']
    return records, summary
