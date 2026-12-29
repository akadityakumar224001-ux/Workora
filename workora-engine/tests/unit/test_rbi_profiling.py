"""Unit tests for RBI-2 dataset/column profiling, type inference, sampling & quality obs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.schema.models import InferredDataType
from workora_engine.services.reporting import (
    DistinctCountStrategy,
    MeasurementBasis,
    OutlierMethod,
    ProfilingMode,
    RbiProfilingConfig,
    ReportingIngestionService,
    SamplingStrategy,
    SourceInputSpec,
    profile_source_stream,
)
from workora_engine.storage import TenantExecutionContext, TenantScopedStorageBackend

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _ingest_csv(tmp_path: Path, name: str, text: str) -> tuple[ReportingIngestionService, Path]:
    ws = tmp_path / f"ws_{name}"
    storage = TenantScopedStorageBackend(ws, _P181_CTX)
    svc = ReportingIngestionService(storage, tenant_context=_P181_CTX)
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return svc, p


def test_column_profiling_null_distinction_numeric_date_bool_cat_sensitive(tmp_path: Path) -> None:
    csv_text = (
        "customer_id,email,amount,price_cur,pct,order_date,"
        "ambig_date,active,region,empty_col,const_col,mixed_col\n"
        '00101,a@example.com,10.00,"$10.50",5%,2026-01-01,03/04/2026,true,North,,X,100\n'
        '00102,b@example.com,20.50,"$20.00",10%,2026-01-02,05/06/2026,false,north,,X,abc\n'
        '00103,c@example.com,0,"$0.00",0%,2026-01-03,07/08/2026,true,NORTH,,X,200\n'
        '00104,d@example.com,-5.25,"-$5.00",12%,2026-01-04,09/10/2026,true,North,,X,300\n'
        '00105,e@example.com,15.00,"$15.00",8%,2026-01-05,11/12/2026,false,South,,X,400\n'
        '00101,a@example.com,5000.00,"$5000.00",99%,2026-01-06,02/03/2026,true,   ,,X,500\n'
        'NULL,f@example.com,N/A,"$10.00",7%,bad-date,04/05/2026,yes,None,,X,600\n'
    )
    svc, p = _ingest_csv(tmp_path, "rich.csv", csv_text)
    res = svc.ingest_sources([SourceInputSpec(path=p)])
    src = res.sources[0]
    cfg = RbiProfilingConfig(
        mode=ProfilingMode.FULL,
        outlier_method=OutlierMethod.IQR,
        numeric_expected_min="0",
        numeric_expected_max="1000",
        redact_sensitive_samples=True,
        expose_sample_values=True,
    )
    prof = profile_source_stream(
        src, svc.open_source_records(src.source_id), config=cfg
    )
    assert prof.row_measurement_basis is MeasurementBasis.FULL_SCAN
    assert prof.total_rows_seen == 7
    assert prof.total_rows_profiled == 7
    assert prof.blank_column_count == 1

    cols = {c.original_name: c for c in prof.columns}
    # Leading-zero identifier preserved, repeated value noted as observation NOT failure.
    cid = cols["customer_id"]
    assert cid.candidate_identifier is True
    assert cid.type_inference.has_leading_zeros is True
    assert cid.literal_null_token_count == 1
    assert cid.duplicate_value_count == 1

    # Sensitive email redacted in examples & top_values.
    email = cols["email"]
    assert email.is_sensitive is True
    assert all(v == "[REDACTED]" for v in email.example_values)

    # Exact Decimal numeric stats + outlier + negative + zero + out-of-range.
    amt = cols["amount"]
    assert amt.numeric_profile is not None
    assert amt.numeric_profile.zero_count == 1
    assert amt.numeric_profile.negative_count == 1
    assert amt.numeric_profile.out_of_range_count == 2  # -5.25 and 5000.00
    assert amt.numeric_profile.outlier_count >= 1
    assert amt.numeric_profile.sum_exact == "5040.25"
    assert amt.numeric_profile.measurement_basis is MeasurementBasis.FULL_SCAN

    # Currency requires manual confirmation; never silently treated as revenue.
    cur = cols["price_cur"]
    assert cur.type_inference.inferred_type is InferredDataType.CURRENCY
    assert cur.type_inference.manual_confirmation_recommended is True

    # Percentage detected.
    assert cols["pct"].type_inference.inferred_type is InferredDataType.PERCENTAGE

    # Valid ISO date vs invalid token + ambiguous DD/MM vs MM/DD.
    odate = cols["order_date"]
    assert odate.date_profile is not None
    assert odate.date_profile.invalid_count == 1
    adate = cols["ambig_date"]
    assert adate.date_profile is not None
    assert adate.date_profile.has_potential_ambiguity is True

    # Boolean distribution.
    act = cols["active"]
    assert act.boolean_profile is not None
    assert act.boolean_profile.true_count == 5
    assert act.boolean_profile.false_count == 2

    # Region distinguishes empty, whitespace-only, and literal null token + case variants!
    reg = cols["region"]
    assert reg.empty_string_count == 0
    assert reg.whitespace_only_count == 1
    assert reg.literal_null_token_count == 1
    assert reg.categorical_profile is not None
    assert reg.categorical_profile.unexpected_case_variants >= 1

    # Blank, constant, mixed-type indicators.
    assert cols["empty_col"].is_completely_blank is True
    assert cols["const_col"].is_constant is True
    assert cols["mixed_col"].is_mixed_type is True

    # Every quality observation is explicitly NOT a formal business failure.
    assert prof.quality_observations
    assert all(q.is_business_failure is False for q in prof.quality_observations)


def test_empty_dataset_wide_dataset_and_sampling_modes(tmp_path: Path) -> None:
    # Empty JSON array source.
    ws = tmp_path / "ws_e"
    storage = TenantScopedStorageBackend(ws, _P181_CTX)
    svc = ReportingIngestionService(storage, tenant_context=_P181_CTX)
    empty_json = tmp_path / "empty.json"
    empty_json.write_text("[]", encoding="utf-8")
    r_emp = svc.ingest_sources([SourceInputSpec(path=empty_json)])
    p_emp = profile_source_stream(
        r_emp.sources[0], svc.open_source_records(r_emp.sources[0].source_id)
    )
    assert p_emp.is_empty is True
    assert p_emp.total_rows_seen == 0

    # Wide dataset exceeds max_columns.
    wide_csv = tmp_path / "wide.csv"
    wide_csv.write_text("c1,c2,c3,c4\n1,2,3,4\n", encoding="utf-8")
    r_w = svc.ingest_sources([SourceInputSpec(path=wide_csv)])
    with pytest.raises(ProcessingError) as exc:
        profile_source_stream(
            r_w.sources[0],
            svc.open_source_records(r_w.sources[0].source_id),
            config=RbiProfilingConfig(max_columns=2),
        )
    assert exc.value.code is ErrorCode.RESOURCE_LIMIT_EXCEEDED

    # Deterministic FAST_SAMPLE vs SCHEMA_ONLY vs FULL cap truncation.
    rows = ["id,val"] + [f"ID{i:04d},{i}" for i in range(1, 201)]
    many_csv = tmp_path / "many.csv"
    many_csv.write_text("\n".join(rows) + "\n", encoding="utf-8")
    r_m = svc.ingest_sources([SourceInputSpec(path=many_csv)])
    sid = r_m.sources[0].source_id

    cfg_s = RbiProfilingConfig(
        mode=ProfilingMode.FAST_SAMPLE,
        sampling_strategy=SamplingStrategy.RESERVOIR,
        sample_size=25,
        random_seed=7,
    )
    p1 = profile_source_stream(r_m.sources[0], svc.open_source_records(sid), config=cfg_s)
    p2 = profile_source_stream(r_m.sources[0], svc.open_source_records(sid), config=cfg_s)
    assert p1.row_measurement_basis is MeasurementBasis.SAMPLE_BASED
    assert p1.total_rows_seen == 200
    assert p1.total_rows_profiled == p2.total_rows_profiled
    assert p1.schema_fingerprint == p2.schema_fingerprint
    np1 = p1.columns[1].numeric_profile.to_dict() if p1.columns[1].numeric_profile else {}
    np2 = p2.columns[1].numeric_profile.to_dict() if p2.columns[1].numeric_profile else {}
    assert json.dumps(np1) == json.dumps(np2)

    p_schema = profile_source_stream(
        r_m.sources[0],
        svc.open_source_records(sid),
        config=RbiProfilingConfig(mode=ProfilingMode.SCHEMA_ONLY),
    )
    assert p_schema.row_measurement_basis is MeasurementBasis.NOT_ASSESSED

    p_trunc = profile_source_stream(
        r_m.sources[0],
        svc.open_source_records(sid),
        config=RbiProfilingConfig(
            mode=ProfilingMode.FULL,
            full_scan_row_limit=50,
            distinct_strategy=DistinctCountStrategy.SKIP,
        ),
    )
    assert p_trunc.row_measurement_basis is MeasurementBasis.SAMPLE_BASED
    assert p_trunc.columns[0].distinct_measurement_basis is MeasurementBasis.NOT_ASSESSED
    assert p_trunc.duplicate_row_basis is MeasurementBasis.NOT_ASSESSED


def test_invalid_profiling_config_rejected() -> None:
    with pytest.raises(ProcessingError):
        RbiProfilingConfig(sample_size=0)
    with pytest.raises(ProcessingError):
        RbiProfilingConfig(quantile_reservoir_size=4)
    with pytest.raises(ProcessingError):
        RbiProfilingConfig(date_min_year=2030, date_max_year=2020)
    with pytest.raises(ProcessingError):
        RbiProfilingConfig(rename_similarity_threshold=1.5)
