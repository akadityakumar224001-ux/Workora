"""Live reproducible performance benchmarks for Workora engines (10K, 100K, 500K, 1M rows).

Measures real wall-clock duration, peak Python heap (`tracemalloc`), and output file size
inside isolated TemporaryDirectory workspaces. Never fabricates numbers.
"""

from __future__ import annotations

import csv
import gc
import json
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
ENGINE_ROOT = REPO_ROOT / "workora-engine"
DATA_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ENGINE_ROOT / "src"))

from workora_engine.core.config import load_app_config  # noqa: E402
from workora_engine.ingestion.readers.csv_reader import iter_csv_chunks  # noqa: E402
from workora_engine.services.reporting import (  # noqa: E402
    AdditivityClass,
    AggregateCheckSpec,
    AggregateOp,
    AggregationMethod,
    ApprovalStatus,
    CalculationRequest,
    CalculationRequestId,
    MetricCategory,
    MetricDefinition,
    MetricId,
    MetricInputBinding,
    MetricRegistry,
    ReconciliationConfigId,
    ReconciliationDefinition,
    ReportExportConfig,
    ReportingCalculationService,
    ReportingReconciliationService,
    write_streaming_csv,
)


def _gen_csv(path: Path, n: int) -> int:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["txn_id", "posting_date", "region", "amount"])
        regions = ("North", "South", "East", "West")
        for i in range(n):
            w.writerow([f"{i:07d}", f"2026-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}", regions[i & 3], f"{(i % 100) + 1}.25"])
    return path.stat().st_size


def main() -> None:
    cfg = load_app_config(ENGINE_ROOT / "config" / "engine.json", ENGINE_ROOT / "config" / "limits.json")
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        for n in (10_000, 100_000, 500_000, 1_000_000):
            src = root / f"sales_{n}.csv"
            in_bytes = _gen_csv(src, n)

            # 1. E3 Streaming CSV ingestion (chunked read)
            gc.collect()
            tracemalloc.start()
            t0 = time.perf_counter()
            row_count = 0
            for chunk in iter_csv_chunks(src, encoding="utf-8", delimiter=",", chunk_size=10_000):
                row_count += len(chunk)
            row_count = max(0, row_count - 1)
            t_ing = time.perf_counter() - t0
            _c, peak_ing = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            rec_ing = {
                "benchmark": "E3_streaming_csv_read",
                "rows": n,
                "rows_read": row_count,
                "input_mb": round(in_bytes / (1024 * 1024), 2),
                "duration_s": round(t_ing, 3),
                "rows_per_s": round(n / max(t_ing, 1e-6)),
                "peak_heap_mb": round(peak_ing / (1024 * 1024), 2),
            }
            results.append(rec_ing)
            print(json.dumps(rec_ing), flush=True)

            # 2. RBI-8 Streaming CSV export
            out_csv = root / f"out_{n}.csv"
            def _row_iter() -> Any:
                regions = ("North", "South", "East", "West")
                for i in range(n):
                    yield {
                        "txn_id": f"{i:07d}",
                        "posting_date": f"2026-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}",
                        "region": regions[i & 3],
                        "amount": f"{(i % 100) + 1}.25",
                    }

            gc.collect()
            tracemalloc.start()
            t1 = time.perf_counter()
            out_bytes, _sha, written = write_streaming_csv(
                out_csv,
                ("txn_id", "posting_date", "region", "amount"),
                _row_iter(),
                numeric_columns=frozenset({"amount"}),
                config=ReportExportConfig(),
            )
            t_exp = time.perf_counter() - t1
            _c, peak_exp = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            rec_exp = {
                "benchmark": "RBI8_streaming_csv_export",
                "rows": n,
                "rows_written": written,
                "output_mb": round(out_bytes / (1024 * 1024), 2),
                "duration_s": round(t_exp, 3),
                "rows_per_s": round(n / max(t_exp, 1e-6)),
                "peak_heap_mb": round(peak_exp / (1024 * 1024), 2),
            }
            results.append(rec_exp)
            print(json.dumps(rec_exp), flush=True)
            out_csv.unlink(missing_ok=True)

            # 3. RBI-5 exact-Decimal SUM + 4-region grouping (up to 500k live to keep runtime brisk)
            if n <= 500_000:
                rows = list(csv.DictReader(src.open(encoding="utf-8")))
                mreg = MetricRegistry(persist_dir=root / f"mreg_{n}")
                m = MetricDefinition(
                    metric_id=MetricId.generate(),
                    name="sales_total",
                    display_name="Sales Total",
                    description="Sum",
                    business_definition="Sum of amount",
                    category=MetricCategory.SALES,
                    formula_expression="SUM(amount)",
                    formula_version="1.0.0",
                    input_bindings=(MetricInputBinding("S", "amount"),),
                    aggregation_method=AggregationMethod.SUM,
                    additivity=AdditivityClass.ADDITIVE,
                    calculation_grain="txn",
                )
                mreg.register_metric(m)
                ma = mreg.approve_metric(m.metric_id, approved_by="bench")
                gc.collect()
                tracemalloc.start()
                t2 = time.perf_counter()
                calc_res = ReportingCalculationService(mreg).execute(
                    CalculationRequest(
                        request_id=CalculationRequestId.generate(),
                        metric_id=ma.metric_id,
                        metric_version="1.0.0",
                        dimensions=("region",),
                    ),
                    rows,
                )
                t_calc = time.perf_counter() - t2
                _c, peak_calc = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                rec_calc = {
                    "benchmark": "RBI5_decimal_sum_4_regions",
                    "rows": n,
                    "overall_value": str(calc_res.overall_value),
                    "duration_s": round(t_calc, 3),
                    "rows_per_s": round(n / max(t_calc, 1e-6)),
                    "peak_heap_mb": round(peak_calc / (1024 * 1024), 2),
                }
                results.append(rec_calc)
                print(json.dumps(rec_calc), flush=True)

                # 4. RBI-6 reconciliation (up to 100k per side in this quick suite)
                if n <= 100_000:
                    gc.collect()
                    tracemalloc.start()
                    t3 = time.perf_counter()
                    rres = ReportingReconciliationService().execute(
                        ReconciliationDefinition(
                            reconciliation_id=ReconciliationConfigId.generate(),
                            name="bench_rec",
                            description="bench",
                            version="1.0.0",
                            source_dataset_ref="S",
                            target_dataset_ref="S",
                            source_keys=("txn_id",),
                            target_keys=("txn_id",),
                            aggregate_checks=(AggregateCheckSpec("sum", AggregateOp.SUM, "amount", "amount"),),
                            approval_status=ApprovalStatus.APPROVED,
                        ),
                        rows,
                        rows,
                    )
                    t_rec = time.perf_counter() - t3
                    _c, peak_rec = tracemalloc.get_traced_memory()
                    tracemalloc.stop()
                    rec_r = {
                        "benchmark": "RBI6_hash_match_decimal_recon",
                        "rows_per_side": n,
                        "outcome": rres.summary.outcome_status.value,
                        "duration_s": round(t_rec, 3),
                        "peak_heap_mb": round(peak_rec / (1024 * 1024), 2),
                    }
                    results.append(rec_r)
                    print(json.dumps(rec_r), flush=True)
                del rows
                gc.collect()
            src.unlink(missing_ok=True)

    out_json = DATA_ROOT / "benchmark_results.json"
    out_json.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"Wrote {len(results)} benchmarks -> {out_json}", flush=True)
    _ = cfg


if __name__ == "__main__":
    main()
