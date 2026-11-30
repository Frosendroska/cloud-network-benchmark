"""Protected-input public-path preflight for the one CAL replacement.

This target deliberately stops at the first public activation failure in the
current candidate. It keeps provider dispatch forbidden until the finance
decision has a production caller; it never fabricates financial or lifecycle
result dictionaries.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml


_ENV = (
    "CNB_CAL_REPLACEMENT_DRAFT_PATH",
    "CNB_CAL_REPLACEMENT_STAGE_ID",
    "CNB_CAL_REPLACEMENT_SETTINGS_PATH",
    "CNB_CAL_REPLACEMENT_SOURCE_PATH",
    "CNB_CAL_REPLACEMENT_SOURCE_SHA256",
    "CNB_CAL_REPLACEMENT_CLOSED_LEDGER_PATH",
    "CNB_CAL_REPLACEMENT_CLOSED_LEDGER_REVISION",
    "CNB_CAL_REPLACEMENT_CLOSED_LEDGER_SHA256",
    "CNB_CAL_REPLACEMENT_TEMP_ROOT",
    "CNB_CAL_REPLACEMENT_TEMP_LEDGER_PATH",
)


def _protected_inputs() -> dict[str, str]:
    values = {name: os.environ.get(name, "") for name in _ENV}
    if any(not value for value in values.values()):
        pytest.skip("protected CAL replacement inputs are not configured")
    return values


def _sha(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise AssertionError("protected Source input is absent or unsafe")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_cal_replacement_public_activation_reports_first_financial_route_gap(
        repository_root, monkeypatch):
    """Use one frozen CAL draft and actual typed card up to normal activation preflight."""
    from cloud_network_benchmark.campaign import CampaignDriver
    from cloud_network_benchmark.campaign_draft import load_and_verify_draft
    from cloud_network_benchmark.calibration_plan_authority import (
        SOURCE_SHA256, validate_instruction_source,
    )
    from cloud_network_benchmark.admission import BudgetLedger
    from tests.integration.test_reduced_operator_chain import _install_exact_temp_ledger_snapshot

    inputs = _protected_inputs()
    draft_path = Path(inputs["CNB_CAL_REPLACEMENT_DRAFT_PATH"]).resolve(strict=True)
    settings_path = Path(inputs["CNB_CAL_REPLACEMENT_SETTINGS_PATH"]).resolve(strict=True)
    source_path = Path(inputs["CNB_CAL_REPLACEMENT_SOURCE_PATH"]).resolve(strict=True)
    closed_path = Path(inputs["CNB_CAL_REPLACEMENT_CLOSED_LEDGER_PATH"]).resolve(strict=True)
    temp_root = Path(inputs["CNB_CAL_REPLACEMENT_TEMP_ROOT"]).resolve(strict=True)
    temp_ledger_path = Path(inputs["CNB_CAL_REPLACEMENT_TEMP_LEDGER_PATH"]).resolve(strict=False)
    source_sha = inputs["CNB_CAL_REPLACEMENT_SOURCE_SHA256"]
    closed_sha = inputs["CNB_CAL_REPLACEMENT_CLOSED_LEDGER_SHA256"]
    if source_sha != SOURCE_SHA256 or _sha(source_path) != source_sha:
        raise AssertionError("the protected Source 02 differs from its immutable pin")
    validate_instruction_source({"path": str(source_path), "sha256": source_sha})
    closed_raw = closed_path.read_bytes()
    if hashlib.sha256(closed_raw).hexdigest() != closed_sha:
        raise AssertionError("the protected closed-ledger snapshot differs from its supplied hash")
    closed = json.loads(closed_raw)
    if closed.get("revision") != int(inputs["CNB_CAL_REPLACEMENT_CLOSED_LEDGER_REVISION"]):
        raise AssertionError("the closed-ledger revision differs from its runtime input")

    draft = load_and_verify_draft(draft_path)
    stage_id = inputs["CNB_CAL_REPLACEMENT_STAGE_ID"]
    matches = [row for row in draft.get("stages", []) if row.get("stage_id") == stage_id]
    if len(matches) != 1 or matches[0].get("stage") != "calibration":
        raise AssertionError("the supplied DRAFT does not contain exactly one selected CAL stage")
    stage = matches[0]
    if (len(stage.get("entries", [])) != 1
            or stage["entries"][0].get("entry_id") != "CAL-S1"
            or stage.get("calibration_plan_authority_source") != {
                "path": str(source_path), "sha256": source_sha}):
        raise AssertionError("the DRAFT is not the exact source-bound CAL-S1 route")
    entry = stage["entries"][0]
    runtime_path = Path(entry["runtime_config_path"]).resolve(strict=True)
    runtime = json.loads(runtime_path.read_bytes())
    if (runtime.get("calibration_plan_authority_source") != {
            "path": str(source_path), "sha256": source_sha}
            or runtime.get("calibration_manual_review_fallback") is not False
            or runtime.get("measurement_start_barrier", {}).get("start_policy") != "independent_ready"
            or Path(runtime.get("ledger", {}).get("path", "")).resolve(strict=False) != temp_ledger_path
            or not temp_ledger_path.is_relative_to(temp_root)
            or temp_ledger_path == closed_path):
        raise AssertionError("the frozen runtime does not bind Source 02, independent-ready, and the disposable ledger")

    settings = yaml.safe_load(settings_path.read_text(encoding="utf-8"))
    declarations = {**settings.get("approvals", {}),
        **settings.get("stage_inputs", {}).get("calibration", {}).get("approvals", {})}
    declaration = declarations.get("paid_authorization", {})
    card_path = Path(declaration.get("source", "")).resolve(strict=True)
    if _sha(card_path) != declaration.get("sha256"):
        raise AssertionError("the typed financial authorization differs from the settings byte pin")
    # Confirm the card is the actual replacement type, without logging its
    # contents or copying its private payload into test output.
    from cloud_network_benchmark.financial_controls import FinancialAuthorization
    card = FinancialAuthorization.model_validate_json(card_path.read_bytes())
    if card.cal_replacement_decision is None or card.cal_approval is not None:
        raise AssertionError("the supplied card is not the typed replacement decision")

    if temp_ledger_path.exists() or temp_ledger_path.is_symlink():
        raise AssertionError("the disposable TEMP ledger target must be new before snapshot installation")
    _install_exact_temp_ledger_snapshot(closed_path, temp_ledger_path,
        scope_id=runtime["ledger"]["scope_id"])
    ledger = BudgetLedger(temp_ledger_path, scope_id=runtime["ledger"]["scope_id"],
        utc_now=lambda: datetime.now(timezone.utc), monotonic_now=time.monotonic,
        controller_session_id="CAL-REPLACEMENT-PUBLIC-PREFLIGHT-TEST")
    if ledger.path.read_bytes() != closed_raw:
        raise AssertionError("the disposable ledger snapshot differs from the protected closed baseline")

    def forbidden_dispatch(_stage):
        raise AssertionError("provider/supervisor dispatch must remain blocked at this preflight checkpoint")

    driver = CampaignDriver(dispatch=forbidden_dispatch)
    try:
        driver.activate_frozen_draft(draft_path, stage_id=stage_id,
            settings_path=settings_path, execute=True, root=repository_root)
    except AttributeError as exc:
        # This is the current candidate's exact first failure: campaign_inputs
        # still serializes card.cal_approval unconditionally for replacement.
        if "model_dump" not in str(exc):
            raise
        assert ledger.path.read_bytes() == closed_raw
        assert _sha(closed_path) == closed_sha
        return
    raise AssertionError("public CAL replacement activation passed its first known financial-route gap; "
        "extend this target through the actual supervisor and provider-free reduced lifecycle router")
