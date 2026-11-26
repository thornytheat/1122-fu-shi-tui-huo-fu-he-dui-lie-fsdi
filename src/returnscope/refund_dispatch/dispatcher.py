from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from threading import Lock

from .algorithm import GENERATE, plan_release
from .service import validate

PENDING = '待发送'
AWAITING_ACK = '未回执'
CONFIRMED = '已确认'
SEND_FAILED = '发送失败'
VERIFIED_FAILED = '核实失败'

# 这些状态的指令继续占用班次预算；核实失败才腾出额度。
HOLDING_STATES = (PENDING, AWAITING_ACK, CONFIRMED, SEND_FAILED)

TRANSPORT_OUTCOMES = {'confirmed': CONFIRMED, 'accepted': AWAITING_ACK, 'failed': SEND_FAILED}


class TransportError(Exception):
    """支付通道发送失败，可重试。"""


class ShiftRefundDispatcher:
    """单班次退款指令台账：预算占用、发送、回执与失败核实。

    transport 接收指令字典，返回 'confirmed'（已确认）或 'accepted'（未回执），
    发送失败抛 TransportError。提交与状态变更在锁内完成，两人同时提交也不会
    超出同一班的预算。同一授权的在账指令不重复发；核实失败的授权可重新生成。
    """

    def __init__(self, shift: str, budget_cents: int, transport):
        if not isinstance(shift, str) or not shift.strip():
            raise ValueError('INVALID_SHIFT')
        if type(budget_cents) is not int or budget_cents < 0:
            raise ValueError('INVALID_SHIFT_BUDGET')
        if not callable(transport):
            raise ValueError('INVALID_TRANSPORT')
        self.shift = shift.strip()
        self.budget_cents = budget_cents
        self._transport = transport
        self._lock = Lock()
        self._instructions = []

    @staticmethod
    def _key(instruction):
        return instruction['original_shop'], instruction['rma']

    def _records_locked(self, key):
        return [item for item in self._instructions if self._key(item) == key]

    def _active_locked(self, key):
        for item in self._records_locked(key):
            if item['state'] in HOLDING_STATES:
                return item
        return None

    def _occupied_locked(self) -> int:
        return sum(item['expected_cents'] for item in self._instructions
                   if item['state'] in HOLDING_STATES)

    def _snapshot_locked(self) -> dict:
        instructions = [dict(item) for item in sorted(self._instructions,
                        key=lambda row: (row['original_shop'], row['rma'], row['seq']))]
        occupied = sum(item['expected_cents'] for item in instructions if item['state'] in HOLDING_STATES)
        return {
            'shift': self.shift,
            'budget_cents': self.budget_cents,
            'occupied_cents': occupied,
            'remaining_cents': self.budget_cents - occupied,
            'instruction_count': sum(item['state'] in HOLDING_STATES for item in instructions),
            'instructed_cents': sum(item['amount'] for item in instructions if item['state'] in HOLDING_STATES),
            'state_totals': dict(Counter(item['state'] for item in instructions)),
            'instructions': instructions,
        }

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot_locked()

    def _attempt(self, seq) -> None:
        instruction = self._instructions[seq]
        payload = {'shift': self.shift, 'rma': instruction['rma'],
                   'original_shop': instruction['original_shop'], 'amount': instruction['amount']}
        try:
            outcome = self._transport(payload)
        except TransportError:
            outcome = 'failed'
        if outcome not in TRANSPORT_OUTCOMES:
            raise ValueError(f'INVALID_TRANSPORT_OUTCOME:{outcome}')
        with self._lock:
            current = self._instructions[seq]
            if current['state'] != PENDING:
                return
            current['attempts'] += 1
            current['state'] = TRANSPORT_OUTCOMES[outcome]

    def submit(self, advices) -> dict:
        """把一批放行建议编成指令并发送；同一授权已有在账指令时不重复发。"""
        accepted, rejected = validate(advices)
        with self._lock:
            remaining = self.budget_cents - self._occupied_locked()
            fresh, duplicates = [], []
            for row in accepted:
                key = row.original_shop, row.rma
                if self._active_locked(key) is not None:
                    duplicates.append({'rma': row.rma, 'original_shop': row.original_shop,
                                       'reason': 'ACTIVE_INSTRUCTION_EXISTS'})
                else:
                    fresh.append(row)
            records, summary = plan_release(fresh, budget_cents=remaining)
            created = []
            for record in records:
                if record['decision'] != GENERATE:
                    continue
                key = record['original_shop'], record['rma']
                self._instructions.append({'seq': len(self._instructions),
                                           'rma': record['rma'], 'original_shop': record['original_shop'],
                                           'amount': record['amount'], 'expected_cents': record['expected_cents'],
                                           'state': PENDING, 'attempts': 0})
                created.append(self._instructions[-1]['seq'])
        for seq in created:
            self._attempt(seq)
        with self._lock:
            ledger = self._snapshot_locked()
        return {'plan': records, 'summary': summary, 'duplicates': duplicates,
                'errors': [asdict(error) for error in rejected], 'ledger': ledger}

    def retry_failed(self) -> dict:
        """重试发送失败的指令；已确认和未回执的指令不重复发。"""
        with self._lock:
            seqs = [item['seq'] for item in self._instructions if item['state'] == SEND_FAILED]
            for seq in seqs:
                self._instructions[seq]['state'] = PENDING
        for seq in seqs:
            self._attempt(seq)
        with self._lock:
            return self._snapshot_locked()

    def acknowledge(self, original_shop: str, rma: str) -> dict:
        """登记支付回执：未回执转为已确认，已确认保持幂等。"""
        key = original_shop, rma
        with self._lock:
            records = self._records_locked(key)
            if not records:
                raise ValueError(f'UNKNOWN_INSTRUCTION:{original_shop}/{rma}')
            for item in records:
                if item['state'] == AWAITING_ACK:
                    item['state'] = CONFIRMED
                    return dict(item)
            for item in records:
                if item['state'] == CONFIRMED:
                    return dict(item)
            raise ValueError(f'RECEIPT_STATE_CONFLICT:{original_shop}/{rma}')

    def verify_failure(self, original_shop: str, rma: str) -> dict:
        """核实失败后腾出额度；发送失败或未回执的指令才可核实。"""
        key = original_shop, rma
        with self._lock:
            records = self._records_locked(key)
            if not records:
                raise ValueError(f'UNKNOWN_INSTRUCTION:{original_shop}/{rma}')
            for item in records:
                if item['state'] in (SEND_FAILED, AWAITING_ACK):
                    item['state'] = VERIFIED_FAILED
                    return dict(item)
            raise ValueError(f'FAILURE_NOT_VERIFIABLE:{original_shop}/{rma}')
