import hashlib
import json
import os
from types import SimpleNamespace
from pathlib import Path

import pytest

from cloud_network_benchmark import financial_controls as fc
from cloud_network_benchmark import admission


O32_PATH = Path(os.environ.get('CNB_O32_TOTAL_CEILING_SOURCE_PATH',
    '/private/tmp/cnb-o32-genuine-human-total1000-funding-20261129.json'))


def _parents():
    budget = fc.Source(path='/synthetic/O9-budget.json', sha256=fc._O9_BUDGET_AMENDMENT_SHA256)
    ceiling = fc.Source(path='/synthetic/O16-ceiling.json', sha256=fc._O16_CEILING_AMENDMENT_SHA256)
    return budget, ceiling


def test_o32_exact_protected_source_is_bound_to_o16_and_preserves_other_limits(monkeypatch):
    if not O32_PATH.is_file():
        pytest.skip('protected O32 input is available only in the reviewed local/native workspace')
    raw = O32_PATH.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == fc._O32_TOTAL_CEILING_AMENDMENT_SHA256
    budget, ceiling = _parents()
    monkeypatch.setattr(fc, 'validate_o9_budget_amendment_source', lambda ref: ref)
    monkeypatch.setattr(fc, 'validate_o16_ceiling_amendment_source', lambda ref, *, prior_budget_amendment: ref)
    ref = fc.Source(path=str(O32_PATH), sha256=fc._O32_TOTAL_CEILING_AMENDMENT_SHA256)
    assert fc.validate_o32_total_ceiling_amendment_source(ref,
        prior_budget_amendment=budget, prior_ceiling_amendment=ceiling) == ref
    payload = ref.json()
    assert payload['whole_thesis_ceiling_eur'] == payload['cumulative_cash_ceiling_eur'] == '1000'
    assert payload['next_identical_pair_working_funding_max_usd'] == {
        'primary': '11.6266', 'uncertainty': '3.4790', 'tax': '0',
        'replacements': '0', 'total': '15.1056'}
    assert payload['new_reserve_release_eur'] == '0'
    assert payload['stage_cap_eur'] == '16' and payload['parent_cap_eur'] == '8'


def test_o32_wrong_pin_or_broader_cap_is_rejected(tmp_path, monkeypatch):
    if not O32_PATH.is_file():
        pytest.skip('protected O32 input is available only in the reviewed local/native workspace')
    budget, ceiling = _parents()
    monkeypatch.setattr(fc, 'validate_o9_budget_amendment_source', lambda ref: ref)
    monkeypatch.setattr(fc, 'validate_o16_ceiling_amendment_source', lambda ref, *, prior_budget_amendment: ref)
    payload = json.loads(O32_PATH.read_text())
    payload['new_reserve_release_eur'] = '1'
    candidate = tmp_path / 'mutated-O32.json'
    raw = json.dumps(payload, sort_keys=True).encode()
    candidate.write_bytes(raw)
    ref = fc.Source(path=str(candidate), sha256=hashlib.sha256(raw).hexdigest())
    with pytest.raises(fc.FinancialError, match='financial_amendment_invalid'):
        fc.validate_o32_total_ceiling_amendment_source(ref,
            prior_budget_amendment=budget, prior_ceiling_amendment=ceiling)
    wrong_pin = fc.Source(path=str(O32_PATH), sha256='0' * 64)
    with pytest.raises(fc.FinancialError, match='financial_amendment_invalid'):
        fc.validate_o32_total_ceiling_amendment_source(wrong_pin,
            prior_budget_amendment=budget, prior_ceiling_amendment=ceiling)


def test_o32_funding_limit_applies_to_positive_bucket_deltas_only():
    fc.validate_o32_incremental_funding({
        'primary': '11.6266', 'uncertainty': '3.4790',
        'tax': '0', 'replacements': '0'})
    with pytest.raises(fc.FinancialError, match='financial_funding_limit_exceeded'):
        fc.validate_o32_incremental_funding({
            'primary': '11.6267', 'uncertainty': '3.4790'})
    # A decrease in another bucket cannot offset an over-limit increase.
    with pytest.raises(fc.FinancialError, match='financial_funding_limit_exceeded'):
        fc.validate_o32_incremental_funding({
            'primary': '11.6267', 'uncertainty': '0'})
    with pytest.raises(fc.FinancialError, match='financial_funding_limit_exceeded'):
        fc.validate_o32_incremental_funding({
            'primary': '11.6266', 'uncertainty': '3.4790', 'optional': '0.0001'})


def test_o32_reconciliation_source_bundle_is_exact_and_non_card(tmp_path, monkeypatch):
    if not O32_PATH.is_file():
        pytest.skip('protected O32 input is available only in the reviewed local/native workspace')
    budget, ceiling = _parents()
    monkeypatch.setattr(fc, 'validate_o9_budget_amendment_source', lambda ref: ref)
    monkeypatch.setattr(fc, 'validate_o16_ceiling_amendment_source', lambda ref, *, prior_budget_amendment: ref)
    bundle = {
        'total_ceiling_amendment': {'path': str(O32_PATH),
            'sha256': fc._O32_TOTAL_CEILING_AMENDMENT_SHA256},
        'prior_budget_amendment': budget.model_dump(mode='json'),
        'prior_ceiling_amendment': ceiling.model_dump(mode='json'),
    }
    source, refs = admission._validated_o32_amendment_sources(bundle)
    assert source.sha256 == fc._O32_TOTAL_CEILING_AMENDMENT_SHA256
    assert set(refs) == set(bundle)
    with pytest.raises(ValueError, match='exactly the O9, O16 and O32 Sources'):
        admission._validated_o32_amendment_sources({**bundle, 'paid_authorization': {}})
    bad = {**bundle, 'total_ceiling_amendment': {**bundle['total_ceiling_amendment'],
        'sha256': '0' * 64}}
    with pytest.raises(fc.FinancialError, match='financial_amendment_invalid'):
        admission._validated_o32_amendment_sources(bad)


def test_o32_second_parent_snapshot_cannot_drop_source(monkeypatch):
    if not O32_PATH.is_file():
        pytest.skip('protected O32 input is available only in the reviewed local/native workspace')
    budget, ceiling = _parents()
    monkeypatch.setattr(fc, 'validate_o9_budget_amendment_source', lambda ref: ref)
    monkeypatch.setattr(fc, 'validate_o16_ceiling_amendment_source', lambda ref, *, prior_budget_amendment: ref)
    o32 = fc.Source(path=str(O32_PATH), sha256=fc._O32_TOTAL_CEILING_AMENDMENT_SHA256)
    card = SimpleNamespace(continuation_total_ceiling_amendment=o32,
            continuation_budget_amendment=budget, continuation_ceiling_amendment=ceiling,
            continuation_working_allocation_amendment=None)
    good = {'continuation_total_ceiling_amendment': o32.model_dump(mode='json')}
    fc.validate_o32_financial_snapshot_binding(good, card)
    with pytest.raises(fc.FinancialError, match='financial_continuation_history_invalid'):
        fc.validate_o32_financial_snapshot_binding({}, card)
    wrong = {'continuation_total_ceiling_amendment': {
        'path': str(O32_PATH), 'sha256': '0' * 64}}
    with pytest.raises(fc.FinancialError, match='financial_continuation_history_invalid'):
        fc.validate_o32_financial_snapshot_binding(wrong, card)
