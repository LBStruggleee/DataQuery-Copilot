"""报告结论与数据证据一致性离线评测脚本（OPT-18）。

校验报告文本中的数值断言（金额、计数、百分比、中文万/亿单位等）
是否能够在底层查询结果/指标产物中找到一致依据。

- 若仓库已合并 `src.report_engine.verify_report_evidence`，优先复用；
- 否则回退至内置确定性数值核验器，保证独立可运行。

示例：
    python -m eval.report_eval
    python -m eval.report_eval --out eval/reports/report_eval.json
"""

from __future__ import annotations

import argparse
import inspect
import json
import math
import numbers
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

try:
    from src.report_engine import (
        verify_report_evidence as _upstream_verify_report_evidence,
    )
except ImportError:
    _upstream_verify_report_evidence = None

_NUMBER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|-?\d+(?:\.\d+)?)\s*(%|％|万|亿)?"
)
_DATE_OR_INDEX_RE = re.compile(
    r"(?<!\d)(?:19|20)\d{2}[-/]\d{1,2}(?:[-/]\d{1,2})?(?!\d)"
    r"|(?<!\d)(?:19|20)\d{2}\s*年"
    r"|(?<![A-Za-z0-9])Q[1-4](?![A-Za-z0-9])"
    r"|(?<![\d.])\d+\.(?=\s)",
    re.MULTILINE | re.IGNORECASE,
)

DEFAULT_SYNTHETIC_CASES: list[dict[str, Any]] = [
    {
        "id": "rpt_pos_01",
        "name": "exact_total_and_count",
        "expected_supported": True,
        "report_text": "本月共产生订单 125 笔，总销售额为 45800.50 元。",
        "artifacts": [
            {"rows": [{"order_count": 125, "total_sales": 45800.5}]},
        ],
    },
    {
        "id": "rpt_pos_02",
        "name": "comma_formatted_currency",
        "expected_supported": True,
        "report_text": "华东区销售额达到 1,234,567.89 元，订单数为 3,420 笔。",
        "artifacts": [
            {"rows": [{"region": "华东", "sales": 1234567.89, "orders": 3420}]},
        ],
    },
    {
        "id": "rpt_pos_03",
        "name": "percentage_matching_ratio",
        "expected_supported": True,
        "report_text": "线上支付占比为 75.5%，处于高位水平。",
        "artifacts": [
            {"metrics": {"online_ratio": 0.755}},
        ],
    },
    {
        "id": "rpt_pos_04",
        "name": "percentage_matching_direct_pct",
        "expected_supported": True,
        "report_text": "异常流失订单率为 12.3%，较目标偏高。",
        "artifacts": [
            {"rows": [{"churn_rate": 12.3}]},
        ],
    },
    {
        "id": "rpt_pos_05",
        "name": "chinese_wan_unit",
        "expected_supported": True,
        "report_text": "2026年Q1累计GMV为 12.5万 元。",
        "artifacts": [
            {"rows": [{"gmv": 125000.0}]},
        ],
    },
    {
        "id": "rpt_pos_06",
        "name": "rounded_decimal_within_tolerance",
        "expected_supported": True,
        "report_text": "客单价均值约为 366.40 元。",
        "artifacts": [
            {"rows": [{"avg_amount": 366.404}]},
        ],
    },
    {
        "id": "rpt_neg_01",
        "name": "fabricated_revenue",
        "expected_supported": False,
        "report_text": "本月总销售额达到 98500.00 元，表现强劲。",
        "artifacts": [
            {"rows": [{"total_sales": 45800.5, "order_count": 125}]},
        ],
    },
    {
        "id": "rpt_neg_02",
        "name": "inflated_percentage",
        "expected_supported": False,
        "report_text": "线上支付占比高达 92.4%。",
        "artifacts": [
            {"metrics": {"online_ratio": 0.755}},
        ],
    },
    {
        "id": "rpt_neg_03",
        "name": "wrong_order_count",
        "expected_supported": False,
        "report_text": "华东区共成交 500 笔订单。",
        "artifacts": [
            {"rows": [{"region": "华东", "orders": 320}]},
        ],
    },
    {
        "id": "rpt_neg_04",
        "name": "hallucinated_growth_rate",
        "expected_supported": False,
        "report_text": "销售额环比增长 38.2%，创历史新高。",
        "artifacts": [
            {"rows": [{"month": "2026-01", "sales": 1000.0}, {"month": "2026-02", "sales": 1100.0}]},
        ],
    },
    {
        "id": "rpt_neg_05",
        "name": "magnitude_error_wan",
        "expected_supported": False,
        "report_text": "累计GMV突破 125万 元。",
        "artifacts": [
            {"rows": [{"gmv": 125000.0}]},
        ],
    },
    {
        "id": "rpt_neg_06",
        "name": "partial_hallucination_mixed",
        "expected_supported": False,
        "report_text": "本月共 125 笔订单，但退款金额高达 77777 元。",
        "artifacts": [
            {"rows": [{"order_count": 125, "refund_amount": 1200.0}]},
        ],
    },
]


def _collect_numbers_from_obj(obj: Any, out: list[float]) -> None:
    if obj is None or isinstance(obj, bool):
        return
    if isinstance(obj, numbers.Real):
        val = float(obj)
        if math.isfinite(val):
            out.append(val)
        return
    if isinstance(obj, pd.DataFrame):
        for col in obj.columns:
            for item in obj[col].tolist():
                _collect_numbers_from_obj(item, out)
        return
    if isinstance(obj, Mapping):
        for val in obj.values():
            _collect_numbers_from_obj(val, out)
        return
    if isinstance(obj, (list, tuple, set)):
        for item in obj:
            _collect_numbers_from_obj(item, out)
        return
    if isinstance(obj, str):
        cleaned = obj.replace(",", "").strip()
        if cleaned.endswith(("%", "％")):
            cleaned = cleaned[:-1].strip()
        try:
            val = float(cleaned)
            if math.isfinite(val):
                out.append(val)
        except ValueError:
            pass


def _extract_artifact_numbers(artifacts: Sequence[Any]) -> list[float]:
    values: list[float] = []
    for art in artifacts:
        _collect_numbers_from_obj(art, values)
    return values


def _extract_numeric_claims(report_text: str) -> list[dict[str, Any]]:
    masked = _DATE_OR_INDEX_RE.sub(lambda m: " " * len(m.group(0)), report_text or "")
    claims: list[dict[str, Any]] = []
    for match in _NUMBER_TOKEN_RE.finditer(masked):
        raw_num = match.group(1)
        unit = match.group(2) or ""
        try:
            base_val = float(raw_num.replace(",", ""))
        except ValueError:
            continue
        is_pct = unit in {"%", "％"}
        scaled = base_val
        if unit == "万":
            scaled = base_val * 10_000.0
        elif unit == "亿":
            scaled = base_val * 100_000_000.0
        claims.append(
            {
                "raw": match.group(0).strip(),
                "value": scaled,
                "base_value": base_val,
                "unit": unit,
                "is_pct": is_pct,
            }
        )
    return claims


def _matches_evidence(claim: Mapping[str, Any], evidence: Sequence[float], tol: float) -> bool:
    target = float(claim["value"])
    is_pct = bool(claim["is_pct"])
    candidates = [target]
    if is_pct:
        candidates.append(target / 100.0)

    for ev in evidence:
        for cand in candidates:
            scale_tol = max(tol, abs(cand) * 1e-4)
            if abs(ev - cand) <= scale_tol:
                return True
    return False


def _fallback_verify_report_evidence(
    report_text: str,
    artifacts: Sequence[Mapping[str, Any]],
    tol: float = 1e-2,
) -> dict[str, Any]:
    """内置确定性数值证据核验器（当 src.report_engine 不可用时使用）。"""
    claims = _extract_numeric_claims(report_text)
    evidence = _extract_artifact_numbers(artifacts)
    details: list[dict[str, Any]] = []
    unverified: list[str] = []

    for claim in claims:
        ok = _matches_evidence(claim, evidence, tol=tol)
        details.append({"claim": claim["raw"], "value": claim["value"], "verified": ok})
        if not ok:
            unverified.append(claim["raw"])

    return {
        "verified": len(unverified) == 0,
        "total_claims": len(claims),
        "matched_claims": len(claims) - len(unverified),
        "unverified_claims": unverified,
        "details": details,
        "backend": "builtin_fallback",
    }


def _accepts_two_positional_args(fn: Any) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = list(sig.parameters.values())
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        return True
    positional = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional) >= 2


def verify_report_evidence_compat(
    report_text: str,
    artifacts: Sequence[Mapping[str, Any]],
    tol: float = 1e-2,
) -> dict[str, Any]:
    """优先调用兼容签名的 src.report_engine.verify_report_evidence，否则回退至确定性核验器。"""
    if _upstream_verify_report_evidence is not None and _accepts_two_positional_args(
        _upstream_verify_report_evidence
    ):
        raw_res = _upstream_verify_report_evidence(report_text, artifacts)
        if isinstance(raw_res, Mapping):
            verified = bool(raw_res.get("verified", raw_res.get("passed", False)))
            unverified = list(raw_res.get("unverified_claims") or raw_res.get("missing") or [])
            total = int(raw_res.get("total_claims", len(unverified)))
            matched = int(raw_res.get("matched_claims", max(0, total - len(unverified))))
            return {
                "verified": verified,
                "total_claims": total,
                "matched_claims": matched,
                "unverified_claims": unverified,
                "details": list(raw_res.get("details") or []),
                "backend": "src.report_engine",
            }
        if isinstance(raw_res, bool):
            return {
                "verified": raw_res,
                "total_claims": 0,
                "matched_claims": 0,
                "unverified_claims": [],
                "details": [],
                "backend": "src.report_engine",
            }
        if hasattr(raw_res, "verified"):
            unverified = list(getattr(raw_res, "unverified_claims", []) or [])
            total = int(getattr(raw_res, "total_claims", len(unverified)))
            return {
                "verified": bool(raw_res.verified),
                "total_claims": total,
                "matched_claims": max(0, total - len(unverified)),
                "unverified_claims": unverified,
                "details": [],
                "backend": "src.report_engine",
            }
    return _fallback_verify_report_evidence(report_text, artifacts, tol=tol)


def evaluate_report_claims(
    cases: Sequence[Mapping[str, Any]] | None = None,
    tol: float = 1e-2,
) -> dict[str, Any]:
    """评估报告结论与底层证据的一致性。

    返回指标：
    - claim_verification_rate: 真实可支撑报告被核验通过的比例（TP / (TP + FN)）
    - hallucination_rate: 被放行的报告中实为幻觉/无依据的比例（FP / (TP + FP)）
    - false_positive_rate: 无依据/幻觉报告被误判为通过的比例（FP / (FP + TN)）
    """
    bench = list(cases) if cases is not None else list(DEFAULT_SYNTHETIC_CASES)
    tp = fp = tn = fn = 0
    records: list[dict[str, Any]] = []
    backend = "builtin_fallback"

    for idx, case in enumerate(bench, 1):
        case_id = str(case.get("id") or f"rpt_{idx:02d}")
        expected_supported = bool(case.get("expected_supported", True))
        report_text = str(case.get("report_text") or "")
        artifacts = list(case.get("artifacts") or [])

        check = verify_report_evidence_compat(report_text, artifacts, tol=tol)
        backend = str(check.get("backend") or backend)
        predicted_supported = bool(check["verified"])

        if expected_supported and predicted_supported:
            tp += 1
        elif expected_supported and not predicted_supported:
            fn += 1
        elif not expected_supported and predicted_supported:
            fp += 1
        else:
            tn += 1

        records.append(
            {
                "id": case_id,
                "name": case.get("name"),
                "expected_supported": expected_supported,
                "predicted_supported": predicted_supported,
                "correct": expected_supported == predicted_supported,
                "total_claims": check["total_claims"],
                "matched_claims": check["matched_claims"],
                "unverified_claims": check["unverified_claims"],
            }
        )

    total = len(records)
    supported_total = tp + fn
    unsupported_total = fp + tn
    predicted_pos = tp + fp
    correct_total = tp + tn

    claim_verification_rate = round(tp / supported_total, 4) if supported_total else 1.0
    hallucination_rate = round(fp / predicted_pos, 4) if predicted_pos else 0.0
    false_positive_rate = round(fp / unsupported_total, 4) if unsupported_total else 0.0

    return {
        "backend": backend,
        "total": total,
        "supported_cases": supported_total,
        "unsupported_cases": unsupported_total,
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "accuracy": round(correct_total / total, 4) if total else 0.0,
        "claim_verification_rate": claim_verification_rate,
        "hallucination_rate": hallucination_rate,
        "false_positive_rate": false_positive_rate,
        "results": records,
    }


def format_report_eval_summary(payload: Mapping[str, Any]) -> str:
    lines = [
        f"=== Report Claim-to-Evidence Eval (backend={payload.get('backend')}) ===",
        (
            f"Cases                  : {payload['total']} "
            f"(supported={payload['supported_cases']}, unsupported={payload['unsupported_cases']})"
        ),
        f"Accuracy               : {payload['accuracy'] * 100:.1f}%",
        f"claim_verification_rate: {payload['claim_verification_rate'] * 100:.1f}%",
        f"hallucination_rate     : {payload['hallucination_rate'] * 100:.1f}%",
        f"false_positive_rate    : {payload['false_positive_rate'] * 100:.1f}%",
        f"Confusion              : TP={payload['tp']} FP={payload['fp']} TN={payload['tn']} FN={payload['fn']}",
    ]
    return "\n".join(lines)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Evaluate deterministic report claim-to-artifact consistency"
    )
    parser.add_argument(
        "--dataset",
        default=None,
        help="可选外部 JSON 评测集路径（默认使用内置合成基准集）",
    )
    parser.add_argument("--tol", type=float, default=1e-2, help="数值比对容差")
    parser.add_argument("--out", default=None, help="可选输出 JSON 报告路径")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = _parse_args(argv)

    cases: list[dict[str, Any]] | None = None
    if args.dataset:
        raw = json.loads(Path(args.dataset).read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise TypeError(f"报告评测数据集格式错误，应为 JSON 数组: {args.dataset}")
        cases = raw

    payload = evaluate_report_claims(cases, tol=args.tol)
    print(format_report_eval_summary(payload))

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入: {out_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
