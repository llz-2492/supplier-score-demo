"""供应商综合评分：Min-Max 归一化 + 加权总分 + 等级划分。

用法:
    python score_calculator.py [输入.json] [输出.json]
默认读取 suppliers.json，结果写入 result.json。
"""

import json
import sys
from pathlib import Path

# 维度权重：质量 35% / 交付 25% / 成本 25% / 服务 15%
# 全部路径基于本文件所在目录，避免依赖启动目录
BASE_DIR = Path(__file__).resolve().parent

WEIGHTS = {
    "quality": 0.35,
    "delivery": 0.25,
    "cost": 0.25,
    "service": 0.15,
}

# 指标 -> (所属维度, 是否正向指标)
# 算分仅使用下列 7 项指标；模板中另含 payment_term_days / compliance_flag
# 两个参考字段（账期天数与合规标识），在评分阶段忽略，由前端读取校验提示。
INDICATORS = {
    "pass_rate": ("quality", True),
    "incidents": ("quality", False),
    "otd": ("delivery", True),
    "accuracy": ("delivery", True),        # 数量准确率归入交付
    "price_variance": ("cost", False),
    "response_time": ("service", False),   # 响应时长归入服务
    "service_score": ("service", True),
}

GRADE_THRESHOLDS = [(90, "A"), (80, "B"), (70, "C")]

# 目标基准归一化参数：field -> (target, baseline)，配合 INDICATORS 的正/逆向使用
NORM_TARGETS = {
    "pass_rate": (0.98, 0.85),
    "incidents": (0, 5),
    "otd": (0.98, 0.80),
    "accuracy": (0.99, 0.90),
    "price_variance": (0, 0.08),
    "response_time": (4, 36),
    "service_score": (5, 1),
}


def normalize(values: list[float], positive: bool) -> list[float]:
    """Min-Max 归一化到 0~1，逆向指标取反；全体取值相同时统一记为满分。"""
    low, high = min(values), max(values)
    if high == low:
        return [0.5] * len(values)
    if positive:
        return [(v - low) / (high - low) for v in values]
    return [(high - v) / (high - low) for v in values]


def normalize_target(
    values: list[float], positive: bool, target: float, baseline: float
) -> list[float]:
    """目标基准归一化到 0~1，结果截断在 [0, 1]。

    正向：达到 target 得满分，跌到 baseline 得零分，中间线性插值；
    逆向：不高于 target 得满分，涨到 baseline 得零分，中间线性插值。
    """
    span = target - baseline
    if span == 0:
        return [0.5] * len(values)
    if positive:
        return [max(0.0, min(1.0, (v - baseline) / span)) for v in values]
    # 逆向：除数为 baseline - target（正值），保证中间线性插值方向正确
    reverse_span = baseline - target
    return [max(0.0, min(1.0, (baseline - v) / reverse_span)) for v in values]


def grade_of(total: float) -> str:
    for threshold, grade in GRADE_THRESHOLDS:
        if total >= threshold:
            return grade
    return "D"


def normalize_weights(custom_weights: dict[str, float] | None) -> dict[str, float]:
    """把权重归一化为总和 1。

    支持传 0.35 或 35 两种写法（如界面滑块给出的百分比）；未传、缺维度或总和非正时
    退回默认权重，避免归一化除零导致分数异常。
    """
    if not custom_weights:
        return dict(WEIGHTS)
    raw = {dim: float(custom_weights.get(dim, 0.0)) for dim in WEIGHTS}
    total = sum(raw.values())
    if total <= 0:
        return dict(WEIGHTS)
    return {dim: value / total for dim, value in raw.items()}


def score(
    suppliers: list[dict],
    custom_weights: dict[str, float] | None = None,
    norm_mode: str = "target",
) -> list[dict]:
    """计算每家供应商的四维得分与加权总分，降序返回排名结果。

    custom_weights 可选，用于覆盖默认的 35/25/25/15 权重；内部会按总和归一化，
    因此传入 35/25/25/15 或 0.35/0.25/0.25/0.15 结果一致，总和不为 100 也不会失真。

    norm_mode 归一化模式："target"（默认）目标基准法，按 NORM_TARGETS 的
    target/baseline 线性插值并截断 0~1；"minmax" 相对极差法（历史行为，向后兼容）。

    规则补充（依赖模板扩展字段，缺省则按合规/无账期处理）：
    - 若供应商 compliance_flag = 0（有法检异常/资质过期），无论总分多高，强制降为 D 级；
    - 若供应商 price_variance ≤ -3%（极低价）且 payment_term_days < 30 天（要求短账期），
      添加 "financial_risk_warning" 标记提示资金占用成本风险。
    """
    weights = normalize_weights(custom_weights)
    mode = "minmax" if norm_mode == "minmax" else "target"

    # ---------- 预处理模板扩展字段（兼容旧版 suppliers.json）----------
    supplier_extras: list[dict] = []
    for supplier in suppliers:
        # 合规标识：缺省 1（合规），非法值按 1 兜底
        raw_comp = supplier.get("compliance_flag", 1)
        try:
            comp_flag = int(raw_comp)
            if comp_flag not in (0, 1):
                comp_flag = 1
        except (TypeError, ValueError):
            comp_flag = 1

        # 账期天数：缺省 None，仅正数作为有效账期参与触发判断
        raw_term = supplier.get("payment_term_days", None)
        term_days: float | None = None
        if raw_term is not None:
            try:
                t = float(raw_term)
                if t > 0:
                    term_days = t
            except (TypeError, ValueError):
                term_days = None

        # 价格偏差原始值（算分阶段已补 0，这里保留原始值做风险判断）
        raw_price_var = supplier.get("price_variance", None)
        try:
            price_var: float | None = float(raw_price_var)
        except (TypeError, ValueError):
            price_var = None

        supplier_extras.append(
            {
                "compliance_flag": comp_flag,
                "payment_term_days": term_days,
                "price_variance": price_var,
            }
        )

    # ---------- 归一化（目标基准法 / Min-Max）+ 规则落地 ----------
    if mode == "target":
        normalized = {
            field: normalize_target(
                [s[field] for s in suppliers], positive, *NORM_TARGETS[field]
            )
            for field, (_, positive) in INDICATORS.items()
        }
    else:
        normalized = {
            field: normalize([s[field] for s in suppliers], positive)
            for field, (_, positive) in INDICATORS.items()
        }

    results = []
    for index, supplier in enumerate(suppliers):
        dimensions = {}
        for field, (dimension, _) in INDICATORS.items():
            dimensions.setdefault(dimension, []).append(normalized[field][index])

        dimension_scores = {
            dimension: round(sum(scores) / len(scores) * 100, 2)
            for dimension, scores in dimensions.items()
        }
        total = round(
            sum(dimension_scores[d] * weight for d, weight in weights.items()), 2
        )
        grade = grade_of(total)

        # 规则 1：合规标识为 0 强制降 D 级，并标记供前端展示
        extra = supplier_extras[index]
        compliance_downgraded = False
        if extra["compliance_flag"] == 0:
            grade = "D"
            compliance_downgraded = True
        # 规则 2：低价 + 短账期 → 财务风险提示
        financial_warning: str | None = None
        price_var = extra["price_variance"]
        term_days = extra["payment_term_days"]
        if (
            price_var is not None
            and price_var <= -0.03
            and term_days is not None
            and term_days < 30.0
        ):
            financial_warning = "低价可能被短账期的资金占用成本抵消"

        item = {
            "name": supplier["name"],
            "dimensions": dimension_scores,
            "total": total,
            "grade": grade,
        }
        if compliance_downgraded:
            item["compliance_downgraded"] = True
            item["compliance_override"] = True
        if financial_warning:
            item["financial_risk_warning"] = financial_warning
        # 透传原始参考字段，供前端做展示层规则判断（非算分用途）
        if extra["payment_term_days"] is not None:
            item["payment_term_days"] = extra["payment_term_days"]
        if extra["price_variance"] is not None:
            item["price_variance"] = extra["price_variance"]
        results.append(item)

    results.sort(key=lambda item: item["total"], reverse=True)
    for rank, item in enumerate(results, start=1):
        item["rank"] = rank
    return results


def main(input_path: str = "suppliers.json", output_path: str = "result.json") -> None:
    suppliers = json.loads((BASE_DIR / input_path).read_text(encoding="utf-8"))
    ranking = score(suppliers, norm_mode="target")

    payload = {
        "weights": WEIGHTS,
        "norm_mode": "target",
        "indicators": {
            field: {"dimension": dim, "direction": "positive" if pos else "negative"}
            for field, (dim, pos) in INDICATORS.items()
        },
        "ranking": [
            {
                **{key: item[key] for key in ("rank", "name", "grade", "total", "dimensions")},
                # 保留合规强制降级与财务风险等可选标记，便于审计追溯
                **{
                    key: item[key]
                    for key in ("compliance_override", "compliance_downgraded", "financial_risk_warning")
                    if key in item
                },
            }
            for item in ranking
        ],
    }
    (BASE_DIR / output_path).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"已写入 {BASE_DIR / output_path}")


if __name__ == "__main__":
    args = sys.argv[1:]
    main(*args[:2])
