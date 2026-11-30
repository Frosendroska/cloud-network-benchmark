"""Synthetic, non-authorizing financial policy regressions."""
from decimal import Decimal
import pytest
from cloud_network_benchmark.financial_controls import (liability, ceiling, FinancialAuthorization,
    has_explicit_eur_reserve_release, legacy_usd_budget_exceeded, validate_paid_financial_plan)

@pytest.mark.parametrize('raw,expected', [('0.0001','0.01'), ('1.001','1.01'), ('1.00','1.00')])
def test_liability_rounds_up(raw, expected):
    assert liability(raw) == Decimal(expected)

@pytest.mark.parametrize('raw', [True, False, '-1', 'NaN', 'Infinity', None])
def test_invalid_amounts_fail_closed(raw):
    with pytest.raises(ValueError):
        liability(raw)

def test_limit_never_rounds_up():
    assert ceiling('1.009') == Decimal('1.00')

def test_generic_or_offset_approval_is_not_authority():
    with pytest.raises(ValueError):
        FinancialAuthorization.model_validate({'evidence_id':'SYNTHETIC', 'credit_eur':'100'})


def test_price_age_requires_hours_not_calendar_date(tmp_path):
    from datetime import timedelta
    from cloud_network_benchmark.financial_controls import CheckedSource, FinancialError
    from tests.financial_helpers import save, NOW
    source = save(tmp_path/'SYNTHETIC.json', {})
    quote = CheckedSource(**source, official_urls=['https://example.invalid/SYNTHETIC'],
        checked_at=NOW-timedelta(hours=24), valid_until=NOW+timedelta(hours=1))
    quote.check(NOW, NOW+timedelta(minutes=20))
    with pytest.raises(FinancialError, match='financial_quote_stale'):
        quote.check(NOW+timedelta(seconds=1), NOW+timedelta(minutes=20))
    with pytest.raises(FinancialError, match='financial_quote_stale'):
        quote.check(NOW-timedelta(days=2), NOW)


def _synthetic_cal_authority(tmp_path, *, binding_override=None, approval_override=None,
                            caps_override=None):
    import json
    import hashlib
    from cloud_network_benchmark.financial_controls import Source, Caps, FinancialAuthorization
    from tests.financial_helpers import NOW, save
    tmp_path.mkdir(parents=True, exist_ok=True)
    window = {'not_before_utc':'2026-11-28T14:00:00+00:00',
        'not_after_utc':'2026-11-28T19:00:00+00:00'}
    runtime_path=tmp_path/'SYNTHETIC-CAL-runtime.json'
    runtime_path.write_text(json.dumps({'execution_window_utc':window,'dispatch_window_utc':window},sort_keys=True))
    runtime_ref={'path':str(runtime_path),'sha256':hashlib.sha256(runtime_path.read_bytes()).hexdigest()}
    binding = {'campaign_id':'CAL-S1-SYNTHETIC', 'config_id':'exp-001-calibration',
        'config_sha256':'a'*64, 'resolved_sha256':'b'*64, 'mode':'calibration',
        'priority':'P0', 'run_ids':{'aws':'CAL-aws','azure':'CAL-azure','gcp':'CAL-gcp'},
        'namespaces':{'aws':'ns-a','azure':'ns-z','gcp':'ns-g'},
        'lifetime_cap_seconds':5100, 'workflow_profile':'all_cloud_calibration_v1',
        'cost_sha256':'c'*64, 'cost_envelopes_sha256':'d'*64, 'allowance_sha256':'e'*64,
        'runtime':{'effective_runtime_sha256':'f'*64,'runtime_source':runtime_ref}, 'resources':{}, 'scheduled_start':None}
    if binding_override:
        binding.update(binding_override)
    card = {'schema_version':1,'kind':'explicit-human-paid-approval',
        'evidence_id':'SYNTHETIC-CAL-ONLY','approved_by':'SYNTHETIC-TEST-ONLY',
        'approved_at':NOW.isoformat(),'valid_from':NOW.isoformat(),
        'valid_until':'2026-11-29T00:00:00+00:00','currency':'EUR',
        'ledger_scope_id':'SYNTHETIC-SHARED','batch_id':'SYNTHETIC-CAL-BATCH',
        'stage_id':'SYNTHETIC-CAL-STAGE','approved_run_count':3,'entries':[binding],
        'caps':{'project_eur':'1000','working_eur':'1000','protected_eur':'0',
            'personal_cash_eur':'1000','run_eur':'8','batch_eur':'9.44','stage_eur':'9.44',
            'providers_eur':{'aws':'8','azure':'8','gcp':'8'}},
        'price':{'path':str(tmp_path/'price.json'),'sha256':'1'*64,
            'official_urls':['https://example.invalid/synthetic'],
            'checked_at':NOW.isoformat(),'valid_until':'2026-11-29T00:00:00+00:00'},
        'fx':{'path':str(tmp_path/'fx.json'),'sha256':'2'*64,
            'official_urls':['https://example.invalid/synthetic'],
            'checked_at':NOW.isoformat(),'valid_until':'2026-11-29T00:00:00+00:00',
            'currency':'USD','budget_currency':'EUR','conservative_eur_per_unit':'1'},
        'external_liabilities':{'path':str(tmp_path/'external.json'),'sha256':'3'*64,
            'official_urls':['https://example.invalid/synthetic'],
            'checked_at':NOW.isoformat(),'valid_until':'2026-11-29T00:00:00+00:00'},
        'cal_ceiling_amendment':{'path':str(tmp_path/'O16.json'),'sha256':'7c2e23e5542316ab6e53e000595542af9912d3887d6ac340e11321e2a6c781c5'},
        'cal_prior_budget_amendment':{'path':str(tmp_path/'O9.json'),'sha256':'410ce512289aefcd8cb1bf54fa9453d76d726d191937596b9c44e294a5b4dd41'},
        'continuation_total_ceiling_amendment':{'path':str(tmp_path/'O32.json'),
            'sha256':'cc62e400de063732df80ecd999aa71f89b4675c4350852b9e10b3b27fca99eaa'},
        'other_gross_eur':'0','other_personal_cash_eur':'0','fx_card_fee_rate':'0',
        'fixed_fees_eur':'0','funding_treatment':'full-personal-cash-no-offsets'}
    if caps_override:
        card['caps'].update(caps_override)
    approval = {'schema_version':1,'kind':'genuine-human-cal-s1-paid-approval',
        'approved_by':'Katya','evidence_id':card['evidence_id'],
        'approved_at':card['approved_at'],'valid_from':card['valid_from'],
        'valid_until':card['valid_until'],'dispatch_performed':False,
        'funding_applied':False,'ledger_mutated':False,'reserve_release_eur':'0',
        'case_max_eur':'9.44',
        'o16_ceiling_amendment_sha256':card['cal_ceiling_amendment']['sha256'],
        'o9_prior_budget_sha256':card['cal_prior_budget_amendment']['sha256'],
        'o32_total_ceiling_amendment_sha256':card['continuation_total_ceiling_amendment']['sha256'],
        'scope':{'batch_id':card['batch_id'],'stage_id':card['stage_id'],
            'ledger_scope_id':card['ledger_scope_id'],'entry':binding,
            'approved_run_count':3,'provider_runs':3,'vms_per_provider':2,
            'one_parent':True,'one_attempt':True,
            'workflow_profile':'all_cloud_calibration_v1','mode':'calibration',
            'config_id':'exp-001-calibration','lifetime_seconds':5100,
            'execution_window_utc':window,'dispatch_window_utc':window,
            'no_acceptance_day_week_or_failure_scope':True},
        'caps':card['caps'],'no_new_reserve_or_hold_reset':True}
    if approval_override:
        approval.update(approval_override)
    approval_path=tmp_path/'SYNTHETIC-CAL-approval.json'
    approval_path.write_text(json.dumps(approval,sort_keys=True))
    card['cal_approval']={'path':str(approval_path),
        'sha256':hashlib.sha256(approval_path.read_bytes()).hexdigest()}
    card_path=tmp_path/'SYNTHETIC-CAL-card.json'
    card_path.write_text(json.dumps(card,sort_keys=True))
    return Source(path=str(card_path),sha256=hashlib.sha256(card_path.read_bytes()).hexdigest()), binding


def test_separate_cal_authority_is_one_exact_5100_second_parent(tmp_path, monkeypatch):
    import cloud_network_benchmark.financial_controls as fc
    from tests.financial_helpers import NOW
    monkeypatch.setattr(fc, 'validate_o16_ceiling_amendment_source', lambda *_a, **_k: None)
    monkeypatch.setattr(fc, 'validate_o32_total_ceiling_amendment_source', lambda *_a, **_k: None)
    source, binding = _synthetic_cal_authority(tmp_path)
    card = fc.FinancialAuthorization.model_validate(source.json())
    fc._validate_cal_approval(card,binding,now=NOW,end=NOW+__import__('datetime').timedelta(seconds=5100))
    snapshot={'authority':source.model_dump(), 'cal_approval':card.cal_approval.model_dump(mode='json'),
        'cal_ceiling_amendment':card.cal_ceiling_amendment.model_dump(mode='json'),
        'cal_prior_budget_amendment':card.cal_prior_budget_amendment.model_dump(mode='json'),
        'continuation_total_ceiling_amendment':card.continuation_total_ceiling_amendment.model_dump(mode='json'),
        'scope_id':card.ledger_scope_id,'batch_id':card.batch_id,'stage_id':card.stage_id}
    assert fc.has_cal_financial_authority(snapshot,now=NOW)


@pytest.mark.parametrize('binding_override,approval_override', [
    ({'mode':'acceptance'},None), ({'workflow_profile':'all_cloud_acceptance_v1'},None),
    ({'lifetime_cap_seconds':4200},None), ({'run_ids':{'aws':'dup','azure':'dup','gcp':'gcp'}},None),
    (None,{'reserve_release_eur':'14'}), (None,{'no_new_reserve_or_hold_reset':False}),
])
def test_cal_authority_rejects_acceptance_or_changed_scope(tmp_path,monkeypatch,binding_override,approval_override):
    import cloud_network_benchmark.financial_controls as fc
    from tests.financial_helpers import NOW
    monkeypatch.setattr(fc,'validate_o16_ceiling_amendment_source',lambda *_a,**_k:None)
    monkeypatch.setattr(fc,'validate_o32_total_ceiling_amendment_source',lambda *_a,**_k:None)
    source,binding=_synthetic_cal_authority(tmp_path,binding_override=binding_override,
        approval_override=approval_override)
    card=fc.FinancialAuthorization.model_validate(source.json())
    with pytest.raises(fc.FinancialError):
        fc._validate_cal_approval(card,binding,now=NOW,end=NOW)


def test_cal_draft_proposal_uses_separate_o16_lineage_without_reserve_release(tmp_path,monkeypatch):
    import cloud_network_benchmark.campaign_inputs as ci
    import cloud_network_benchmark.financial_controls as fc
    from tests.financial_helpers import NOW
    monkeypatch.setattr(fc,'validate_o9_budget_amendment_source',lambda *_a,**_k:None)
    monkeypatch.setattr(fc,'validate_o16_ceiling_amendment_source',lambda *_a,**_k:None)
    monkeypatch.setattr(fc,'validate_o32_total_ceiling_amendment_source',lambda *_a,**_k:None)
    settings={'ledger':{'scope_id':'SYNTHETIC-SHARED'},'pricing':{
        'cal_total_ceiling_amendment':{'path':str(tmp_path/'synthetic-o32.json'),
            'sha256':'cc62e400de063732df80ecd999aa71f89b4675c4350852b9e10b3b27fca99eaa'},
        'cal_ceiling_amendment':{'path':str(tmp_path/'synthetic-o16.json'),
            'sha256':'7c2e23e5542316ab6e53e000595542af9912d3887d6ac340e11321e2a6c781c5'},
        'cal_prior_budget_amendment':{'path':str(tmp_path/'synthetic-o9.json'),
            'sha256':'410ce512289aefcd8cb1bf54fa9453d76d726d191937596b9c44e294a5b4dd41'},
        'cal_s1_scope':{'batch_id':'SYNTHETIC-CAL-BATCH','scope_id':'SYNTHETIC-SHARED'}}}
    release,snapshot=ci._reserve_release_policy(settings,'calibration',draft=True,now=NOW)
    assert release is None and snapshot['kind']=='non-authorizing-cal-s1-cost-proposal'
    assert snapshot['reserve_release_eur']=='0'
    assert snapshot['continuation_total_ceiling_amendment']['sha256'] == 'cc62e400de063732df80ecd999aa71f89b4675c4350852b9e10b3b27fca99eaa'
    amounts={'primary':Decimal('330'),'replacements':Decimal('0'),'tax':Decimal('0'),
        'uncertainty':Decimal('0'),'optional':Decimal('0'),'total_limit':Decimal('300'),
        'working_limit':Decimal('250'),'protected_buffer':Decimal('50')}
    ci._validate_funding_budget(amounts,None,snapshot,draft=True,now=NOW)
    with pytest.raises(ValueError,match='separate exact paid_authorization'):
        ci._reserve_release_policy(settings,'calibration',draft=False,now=NOW)
    with pytest.raises(ValueError,match='only|stage|CAL'):
        ci._reserve_release_policy(settings,'acceptance',draft=True,now=NOW)


def test_cal_authority_binds_o32_1000_caps_and_rejects_changed_ceiling_or_cost(tmp_path, monkeypatch):
    import cloud_network_benchmark.financial_controls as fc
    from tests.financial_helpers import NOW
    monkeypatch.setattr(fc, 'validate_o16_ceiling_amendment_source', lambda *_a, **_k: None)
    monkeypatch.setattr(fc, 'validate_o32_total_ceiling_amendment_source', lambda *_a, **_k: None)
    source, binding = _synthetic_cal_authority(tmp_path)
    card = fc.FinancialAuthorization.model_validate(source.json())
    fc._validate_cal_approval(card, binding, now=NOW, end=NOW)
    with pytest.raises(fc.FinancialError):
        fc._validate_cal_approval(card, {**binding, 'cost_sha256':'9'*64}, now=NOW, end=NOW)

    over_source, over_binding = _synthetic_cal_authority(tmp_path/'over',
        caps_override={'project_eur':'1001','personal_cash_eur':'1001'})
    over_card = fc.FinancialAuthorization.model_validate(over_source.json())
    with pytest.raises(fc.FinancialError):
        fc._validate_cal_approval(over_card, over_binding, now=NOW, end=NOW)


@pytest.mark.parametrize('provider_cap,accepted', [('1000', True), ('1000.01', False)])
def test_cal_provider_caps_are_cumulative_project_caps(tmp_path, monkeypatch, provider_cap, accepted):
    import cloud_network_benchmark.financial_controls as fc
    from tests.financial_helpers import NOW
    monkeypatch.setattr(fc, 'validate_o16_ceiling_amendment_source', lambda *_a, **_k: None)
    monkeypatch.setattr(fc, 'validate_o32_total_ceiling_amendment_source', lambda *_a, **_k: None)
    source, binding = _synthetic_cal_authority(tmp_path,
        caps_override={'providers_eur': {'aws': provider_cap, 'azure': '1000', 'gcp': '1000'}})
    card = fc.FinancialAuthorization.model_validate(source.json())
    if accepted:
        fc._validate_cal_approval(card, binding, now=NOW, end=NOW)
    else:
        with pytest.raises(fc.FinancialError, match='financial_scope_mismatch'):
            fc._validate_cal_approval(card, binding, now=NOW, end=NOW)


def test_eur_conversion_covers_the_usd_amount_f11_actually_reserves():
    from cloud_network_benchmark.financial_controls import provider_liability
    # Source dollars round up to0.0100 in F11. At1.01EUR/USD that is0.0101EUR,
    # so reserving only one EUR cent would understate the stored USD liability.
    assert provider_liability({'compute':{'amount_usd':'0.00990099'}},
                              Decimal('1.01'), Decimal('0')) == Decimal('0.02')


def _synthetic_approval_snapshot(tmp_path, *, release_reserve=True):
    from tests.financial_helpers import NOW, rewrite_card, synthetic_finances
    book, plans, card, path = synthetic_finances(tmp_path, paid=True)
    if release_reserve:
        card['caps'].update(project_eur='300', working_eur='264', protected_eur='36',
                            personal_cash_eur='264', batch_eur='264', stage_eur='264')
    else:
        card['caps'].update(project_eur='250', working_eur='180', protected_eur='50',
                            personal_cash_eur='180', batch_eur='180', stage_eur='180')
    req, plan = rewrite_card(plans, path, card)[0]
    snapshot = validate_paid_financial_plan(plan, req, scope_id=book.scope_id, now=NOW)
    return book, req, plan, card, path, snapshot, NOW


def test_eur_reserve_release_requires_source_card_caps_and_reproduces_usd_rejection(tmp_path):
    _book, _req, _plan, _card, _path, snapshot, now = _synthetic_approval_snapshot(tmp_path)
    assert has_explicit_eur_reserve_release(snapshot, now=now)
    # Reproduces the integrated V16 commitment: it exceeds the legacy $250
    # threshold but a real, validated card explicitly releases EUR 14.
    commitment = Decimal('251.3887771886882647485714158')
    assert legacy_usd_budget_exceeded(commitment, snapshot, now=now) is False


@pytest.mark.parametrize('case', ['missing', 'forged_caps', 'forged_source', 'wrong_scope', 'expired',
                                 'changed_source', 'current_caps'])
def test_reserve_release_rejects_missing_forged_stale_or_mismatched_authority(tmp_path, case):
    from datetime import timedelta
    import hashlib
    _book, _req, _plan, _card, path, snapshot, now = _synthetic_approval_snapshot(
        tmp_path, release_reserve=(case != 'current_caps'))
    if case == 'missing':
        snapshot = None
    elif case == 'forged_caps':
        snapshot['caps'] = {**snapshot['caps'], 'working_eur':'266', 'protected_eur':'34'}
    elif case == 'forged_source':
        path.write_text('{}')
        snapshot['authority']['sha256'] = hashlib.sha256(b'{}').hexdigest()
    elif case == 'wrong_scope':
        snapshot['scope_id'] = 'SYNTHETIC-OTHER-SCOPE'
    elif case == 'expired':
        now += timedelta(days=2)
    elif case == 'changed_source':
        path.write_text('{}')
    # current_caps is a valid, source-bound card but retains at least EUR 50 protected.
    commitment = Decimal('251.3887771886882647485714158')
    assert not has_explicit_eur_reserve_release(snapshot, now=now)
    assert legacy_usd_budget_exceeded(commitment, snapshot, now=now)


def test_budget_ledger_uses_source_card_and_eur_guard_for_over_250_commitment(tmp_path):
    _book, req, plan, _card, _path, _snapshot, _now = _synthetic_approval_snapshot(tmp_path)
    # Simulate synthetic already-approved funding inside this disposable ledger.
    state = _book.inspect()
    state['funding_remaining'] = {'primary':'251'}
    _book._write(state)
    decision = _book.reserve(req, plan=plan)
    assert decision.status == 'reserved', decision.reasons
    assert len(_book.inspect()['reservations']) == 1


def test_budget_ledger_keeps_legacy_rejection_without_source_bound_release(tmp_path):
    _book, req, plan, _card, _path, _snapshot, _now = _synthetic_approval_snapshot(
        tmp_path, release_reserve=False)
    state = _book.inspect()
    state['funding_remaining'] = {'primary':'251'}
    _book._write(state)
    decision = _book.reserve(req, plan=plan)
    assert decision.reasons == ('budget_exhausted',)
    assert not _book.inspect()['reservations']


def test_cal_history_preserves_synthetic_retained_liabilities_and_blocks_reuse_or_open_cleanup(tmp_path, monkeypatch):
    import cloud_network_benchmark.financial_controls as fc
    from tests.financial_helpers import NOW
    monkeypatch.setattr(fc, 'validate_o16_ceiling_amendment_source', lambda *_a, **_k: None)
    source, _binding = _synthetic_cal_authority(tmp_path)
    card = fc.FinancialAuthorization.model_validate(source.json())
    approval = card.cal_approval.model_dump(mode='json')
    candidate = {'authority': source.model_dump(), 'cal_approval': approval}
    # Synthetic retained reservation includes an unsettled amount and an
    # unrelated historical liability. The CAL check reads this history only.
    retained = {'financial': {'cal_approval': None},
        'child_identities': {'aws': 'OLD-AWS', 'azure': 'OLD-AZURE', 'gcp': 'OLD-GCP'},
        'incurred_usd': 'unknown', 'external_gross_eur': '50'}
    state = {'reservations': {'old-1': retained}}
    fc._validate_cal_history(state, candidate)
    retained['child_identities']['aws'] = card.entries[0]['run_ids']['aws']
    with pytest.raises(fc.FinancialError, match='financial_scope_mismatch'):
        fc._validate_cal_history(state, candidate)
    retained['child_identities']['aws'] = 'OLD-AWS'
    state['cleanup_open'] = ['old-1']
    with pytest.raises(fc.FinancialError, match='financial_outstanding_liability'):
        fc._validate_cal_history(state, candidate)
    state['cleanup_open'] = []
    retained['financial']['cal_approval'] = approval
    with pytest.raises(fc.FinancialError, match='financial_amendment_batch_consumed'):
        fc._validate_cal_history(state, candidate)
