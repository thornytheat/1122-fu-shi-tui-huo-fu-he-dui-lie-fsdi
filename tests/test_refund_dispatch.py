import threading

import pytest

from returnscope.pipeline import run
from returnscope.refund_dispatch import ShiftRefundDispatcher, TransportError, evaluate
from returnscope.refund_dispatch.algorithm import expected_miscents, plan_release
from returnscope.refund_dispatch.contracts import parse
from returnscope.refund_dispatch.dispatcher import (
    AWAITING_ACK, CONFIRMED, PENDING, SEND_FAILED, VERIFIED_FAILED,
)


def advice(name='R1', shop='苏北一店', **changes):
    return {'rma': name, 'original_shop': shop, 'amount': 5000, 'score': .2,
            'in_scope': True, 'contested': False} | changes


def plan_of(result):
    return {row['rma']: row for row in result['records']}


class Recorder:
    def __init__(self, outcomes=()):
        self.outcomes = list(outcomes)
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, payload):
        with self.lock:
            self.calls.append(dict(payload))
            outcome = self.outcomes.pop(0) if self.outcomes else 'confirmed'
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_expected_misrelease_rounds_to_whole_cents():
    row = parse(advice(amount=9999, score=.15))
    assert expected_miscents(row) == 1500


def test_shift_budget_caps_total_expected_misrelease():
    result = evaluate([advice('A', amount=9000, score=.5), advice('B', amount=9000, score=.5),
                       advice('C', amount=9000, score=.5)], budget_cents=10000)
    summary = result['summary']
    assert summary['expected_cents'] <= 10000
    assert summary['remaining_cents'] == 10000 - summary['expected_cents']
    assert summary['instruction_count'] == 2
    assert summary['deferred_count'] == 1


def test_tight_budget_maximizes_total_refunded_amount():
    rows = [advice('BIG', amount=10000, score=1),
            advice('S1', amount=5100, score=.98), advice('S2', amount=5100, score=.98)]
    result = evaluate(rows, budget_cents=10000)
    plan = plan_of(result)
    assert plan['BIG']['decision'] == '暂缓退款'
    assert plan['S1']['decision'] == plan['S2']['decision'] == '生成指令'
    assert result['summary']['instructed_cents'] == 10200


def test_low_probability_large_order_can_displace_several_refunds():
    rows = [advice('LARGE', amount=100000, score=.1)]
    rows += [advice(f'S{i}', amount=20000, score=.1) for i in range(3)]
    result = evaluate(rows, budget_cents=10000)
    plan = plan_of(result)
    assert plan['LARGE']['decision'] == '生成指令'
    assert all(plan[f'S{i}']['decision'] == '暂缓退款' for i in range(3))
    assert result['summary']['instructed_cents'] == 100000
    assert result['summary']['expected_cents'] == 10000


def test_swap_store_rescan_counts_original_authorization_once():
    # 换店重扫归并到同一 (original_shop, rma)，内容一致只算一笔。
    result = evaluate([advice(), advice()], budget_cents=100000)
    assert result['accepted_count'] == 2
    assert result['summary']['instruction_count'] == 1
    with pytest.raises(ValueError, match='DISPATCH_CONTRADICTORY_AUTHORIZATION:苏北一店/R1'):
        evaluate([advice(), advice(amount=7000)], budget_cents=100000)


def test_contested_parcel_is_quarantined_before_budgeting():
    rows = [advice('FIGHT', amount=100000, score=.01, contested=True), advice('CALM', amount=5000, score=.2)]
    result = evaluate(rows, budget_cents=1000)
    plan = plan_of(result)
    assert plan['FIGHT']['decision'] == '已隔离'
    assert plan['FIGHT']['reason'] == 'ATTRIBUTION_CONFLICT'
    assert plan['CALM']['decision'] == '生成指令'
    assert result['summary']['quarantined_count'] == 1
    assert result['summary']['expected_cents'] == 1000


def test_out_of_scope_release_advice_goes_to_manual_without_budget():
    result = evaluate([advice('ODD', in_scope=False, score=0), advice('OK')], budget_cents=1000)
    plan = plan_of(result)
    assert plan['ODD']['decision'] == '转人工'
    assert plan['ODD']['reason'] == 'OUT_OF_SCORING_RANGE'
    assert plan['ODD']['expected_cents'] is None
    assert plan['OK']['decision'] == '生成指令'
    assert result['summary']['manual_count'] == 1
    assert result['summary']['expected_cents'] == 1000


def test_invalid_advices_are_isolated_with_line_numbers():
    result = evaluate([advice(), advice('BAD', score=2), advice('WORSE', amount=0), {'rma': 1}],
                       budget_cents=100000)
    assert result['accepted_count'] == 1
    assert result['rejected_count'] == 3
    assert result['errors'][0] == {'line': 2, 'field': 'refund_dispatch.score', 'code': 'OUT_OF_RANGE'}
    assert result['errors'][1] == {'line': 3, 'field': 'refund_dispatch.amount', 'code': 'OUT_OF_RANGE'}
    assert result['errors'][2]['line'] == 4
    assert result['summary']['instruction_count'] == 1


def test_invalid_budget_and_oversized_batch_are_blocked():
    with pytest.raises(ValueError, match='INVALID_SHIFT_BUDGET'):
        evaluate([advice()], budget_cents=-1)
    with pytest.raises(ValueError, match='TOO_MANY_RELEASE_ADVICES'):
        evaluate([advice(f'R{i}') for i in range(300)], budget_cents=10)


def test_concurrent_submits_never_exceed_shift_budget():
    transport = Recorder()
    dispatcher = ShiftRefundDispatcher('夜班', 10000, transport)
    batch = [advice(f'R{i}', amount=9000, score=.5) for i in range(4)]
    barrier = threading.Barrier(2)
    outcomes = []

    def submit():
        barrier.wait()
        outcomes.append(dispatcher.submit(batch[:2] if threading.current_thread().name == 't1' else batch[2:]))

    first, second = threading.Thread(target=submit, name='t1'), threading.Thread(target=submit, name='t2')
    first.start(), second.start()
    first.join(), second.join()
    ledger = dispatcher.snapshot()
    assert ledger['occupied_cents'] <= 10000
    assert sum(row['expected_cents'] for row in ledger['instructions']) == ledger['occupied_cents']
    total_generated = sum(outcome['summary']['instruction_count'] for outcome in outcomes)
    assert total_generated == ledger['instruction_count'] == 2


def test_failed_send_retries_until_confirmed():
    transport = Recorder([TransportError('gateway timeout'), 'confirmed'])
    dispatcher = ShiftRefundDispatcher('夜班', 10000, transport)
    dispatcher.submit([advice('R9', amount=4000, score=.25)])
    ledger = dispatcher.snapshot()
    assert ledger['state_totals'] == {SEND_FAILED: 1}
    assert ledger['occupied_cents'] == 1000
    retried = dispatcher.retry_failed()
    assert retried['state_totals'] == {CONFIRMED: 1}
    assert [call['rma'] for call in transport.calls] == ['R9', 'R9']
    assert retried['instructions'][0]['attempts'] == 2


def test_confirmed_and_unacked_instructions_are_not_resent_and_hold_budget():
    transport = Recorder(['confirmed', 'accepted'])
    dispatcher = ShiftRefundDispatcher('夜班', 3000, transport)
    dispatcher.submit([advice('A', amount=5000, score=.2), advice('B', amount=6000, score=.2)])
    assert dispatcher.snapshot()['state_totals'] == {CONFIRMED: 1, AWAITING_ACK: 1}
    dispatcher.retry_failed()
    assert len(transport.calls) == 2
    ledger = dispatcher.snapshot()
    assert ledger['occupied_cents'] == 2200
    followup = dispatcher.submit([advice('C', amount=5000, score=.2)])
    assert followup['plan'][0]['decision'] == '暂缓退款'
    assert followup['summary']['instruction_count'] == 0


def test_only_verified_failure_frees_shift_budget():
    transport = Recorder([TransportError('down')])
    dispatcher = ShiftRefundDispatcher('夜班', 1000, transport)
    dispatcher.submit([advice('A', amount=5000, score=.2)])
    assert dispatcher.snapshot()['occupied_cents'] == 1000
    blocked = dispatcher.submit([advice('B', amount=5000, score=.2)])
    assert blocked['plan'][0]['decision'] == '暂缓退款'
    with pytest.raises(ValueError, match='UNKNOWN_INSTRUCTION:苏北一店/B'):
        dispatcher.verify_failure('苏北一店', 'B')
    failed = dispatcher.verify_failure('苏北一店', 'A')
    assert failed['state'] == VERIFIED_FAILED
    assert dispatcher.snapshot()['occupied_cents'] == 0
    freed = dispatcher.submit([advice('B', amount=5000, score=.2)])
    assert freed['plan'][0]['decision'] == '生成指令'
    assert dispatcher.snapshot()['state_totals'] == {VERIFIED_FAILED: 1, CONFIRMED: 1}


def test_resubmitted_authorization_is_never_instructed_twice():
    transport = Recorder()
    dispatcher = ShiftRefundDispatcher('夜班', 10000, transport)
    dispatcher.submit([advice('R1', amount=4000, score=.25)])
    again = dispatcher.submit([advice('R1', amount=4000, score=.25), advice('R2', amount=4000, score=.25)])
    assert again['duplicates'] == [{'rma': 'R1', 'original_shop': '苏北一店',
                                    'reason': 'ACTIVE_INSTRUCTION_EXISTS'}]
    assert again['summary']['instruction_count'] == 1
    assert len(transport.calls) == 2
    assert dispatcher.snapshot()['instruction_count'] == 2


def test_acknowledge_turns_unacked_into_confirmed_idempotently():
    transport = Recorder(['accepted'])
    dispatcher = ShiftRefundDispatcher('夜班', 10000, transport)
    dispatcher.submit([advice('R1', amount=4000, score=.25)])
    assert dispatcher.snapshot()['state_totals'] == {AWAITING_ACK: 1}
    confirmed = dispatcher.acknowledge('苏北一店', 'R1')
    assert confirmed['state'] == CONFIRMED
    assert dispatcher.acknowledge('苏北一店', 'R1')['state'] == CONFIRMED
    with pytest.raises(ValueError, match='UNKNOWN_INSTRUCTION:苏北一店/R7'):
        dispatcher.acknowledge('苏北一店', 'R7')


def test_unacked_instruction_can_be_verified_failed_but_confirmed_cannot():
    transport = Recorder(['accepted', 'confirmed'])
    dispatcher = ShiftRefundDispatcher('夜班', 10000, transport)
    dispatcher.submit([advice('A', amount=4000, score=.25), advice('B', amount=4000, score=.25)])
    assert dispatcher.verify_failure('苏北一店', 'A')['state'] == VERIFIED_FAILED
    with pytest.raises(ValueError, match='FAILURE_NOT_VERIFIABLE:苏北一店/B'):
        dispatcher.verify_failure('苏北一店', 'B')
    assert dispatcher.snapshot()['occupied_cents'] == 1000


def test_dispatcher_rejects_invalid_settings_and_transport_outcome():
    with pytest.raises(ValueError, match='INVALID_SHIFT'):
        ShiftRefundDispatcher(' ', 1, Recorder())
    with pytest.raises(ValueError, match='INVALID_SHIFT_BUDGET'):
        ShiftRefundDispatcher('夜班', -1, Recorder())
    with pytest.raises(ValueError, match='INVALID_TRANSPORT'):
        ShiftRefundDispatcher('夜班', 1, None)
    dispatcher = ShiftRefundDispatcher('夜班', 1000, Recorder(['mystery']))
    with pytest.raises(ValueError, match='INVALID_TRANSPORT_OUTCOME'):
        dispatcher.submit([advice('R1', amount=1000, score=.5)])
    assert dispatcher.snapshot()['state_totals'] == {PENDING: 1}


def test_submit_isolates_invalid_advices_without_blocking_valid_ones():
    dispatcher = ShiftRefundDispatcher('夜班', 1000, Recorder())
    outcome = dispatcher.submit([advice('R1', amount=1000, score=.5), {'rma': 2}, advice('R2', score=3)])
    assert outcome['errors'] == [{'line': 2, 'field': 'refund_dispatch.rma', 'code': 'EXPECTED_NONEMPTY_TEXT'},
                                 {'line': 3, 'field': 'refund_dispatch.score', 'code': 'OUT_OF_RANGE'}]
    assert outcome['summary']['instruction_count'] == 1
    assert dispatcher.snapshot()['state_totals'] == {CONFIRMED: 1}


def test_empty_batch_and_zero_budget_generate_nothing():
    empty = evaluate([], budget_cents=100)
    assert empty['summary']['instruction_count'] == 0
    assert empty['records'] == []
    result = evaluate([advice('A', score=.5), advice('B', score=0)], budget_cents=0)
    plan = plan_of(result)
    assert plan['A']['decision'] == '暂缓退款'
    assert plan['B']['decision'] == '生成指令'
    assert result['summary']['expected_cents'] == 0


def test_verified_failed_authorization_can_be_regenerated():
    transport = Recorder([TransportError('down')])
    dispatcher = ShiftRefundDispatcher('夜班', 1000, transport)
    dispatcher.submit([advice('R1', amount=1000, score=.5)])
    dispatcher.verify_failure('苏北一店', 'R1')
    again = dispatcher.submit([advice('R1', amount=1000, score=.5)])
    assert again['duplicates'] == []
    assert again['summary']['instruction_count'] == 1
    assert dispatcher.snapshot()['state_totals'] == {VERIFIED_FAILED: 1, CONFIRMED: 1}


def test_pipeline_dispatch_evidence_respects_shift_budget():
    result = run()
    dispatch = result['reconciliation']['refund_dispatch']
    summary = dispatch['summary']
    assert summary['budget_cents'] == 120000
    assert summary['expected_cents'] <= summary['budget_cents']
    assert summary['remaining_cents'] == summary['budget_cents'] - summary['expected_cents']
    assert summary['instruction_count'] == result['metrics']['退款指令']
    decisions = [row['decision'] for row in dispatch['records']]
    assert summary['instruction_count'] == decisions.count('生成指令')
    assert summary['deferred_count'] == decisions.count('暂缓退款')
    assert summary['manual_count'] == decisions.count('转人工')
    assert summary['quarantined_count'] == decisions.count('已隔离')
    sent = [row for row in dispatch['records'] if row['decision'] == '生成指令']
    assert summary['instructed_cents'] == sum(row['amount'] for row in sent)
    assert summary['expected_cents'] == sum(row['expected_cents'] for row in sent)
    payable = {row['rma'] for row in result['reconciliation']['refund_register']['rows']
               if row['state'] == '可生成退款指令'}
    assert {row['rma'] for row in sent} <= payable
    assert run()['reconciliation']['refund_dispatch'] == dispatch


def test_pipeline_dispatch_matches_independent_brute_force():
    import itertools
    result = run()
    dispatch = result['reconciliation']['refund_dispatch']
    sent = [row for row in dispatch['records'] if row['decision'] == '生成指令']
    pool = [row for row in dispatch['records'] if row['decision'] in ('生成指令', '暂缓退款')]
    best = -1
    for size in range(len(pool) + 1):
        for combo in itertools.combinations(pool, size):
            if sum(row['expected_cents'] for row in combo) <= 120000:
                best = max(best, sum(row['amount'] for row in combo))
    assert sum(row['amount'] for row in sent) == best
