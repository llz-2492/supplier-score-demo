"""多源 ETL：读取 raw_data 下 6 个系统导出表，清洗聚合为根目录 suppliers.json。

清洗规则：
- 采购订单剔除 order_status != 已完成 与 buyer_delay_flag == 1（买方原因延误）的记录；
- OTD 基准日 = 合同交期 promised_date + 法检前置天数 customs_inspection_days，
  签收日 sign_date <= 基准日即为准时（出口业务合理延误修正）；
- 数量准确率 = 1 - |实收 - 订购| / 订购，限制在 0~1；
- 质检剔除「待检」批次；合格率 = 合格批次 / 有效批次（让步接收计入有效批次但不计合格）；
- 事故次数仅统计供应方责任（is_supplier_fault = 1）的 incident_count 之和；
- 价格偏差 = (平均结算价 - 平均基准价) / 平均基准价，仅统计有效订单；
- 合规：同一供应商任一异常记录即 compliance_flag = 0；
- 软指标取 OA 补录均值（service_score / response_hours）。

输出字段兼容 score_calculator.py：
name, pass_rate, incidents, otd, accuracy, price_variance, response_time,
service_score, payment_term_days, compliance_flag（另保留 supplier_code）。

用法：python etl_pipeline.py
"""

import json
from pathlib import Path

import pandas as pd

BASE_DIR = Path(__file__).resolve().parent
RAW = BASE_DIR / "raw_data"
OUTPUT = BASE_DIR / "suppliers.json"


def log(message: str) -> None:
    print(f"[ETL] {message}")


def load(name: str) -> pd.DataFrame:
    df = pd.read_csv(RAW / name, encoding="utf-8")
    log(f"读取 {name}：{len(df)} 行")
    return df


def main() -> None:
    orders = load("浪潮_采购订单.csv")
    wms = load("WMS_收货与物流.csv")
    qms = load("QMS_LIMS_质检.csv")
    finance = load("大企汇_财务结算.csv")
    risk = load("风控_合规台账.csv")
    oa = load("OA_软指标补录.csv")

    # ---------- 1. 采购订单清洗 ----------
    cancelled = orders[orders["order_status"] != "已完成"]
    buyer_delay = orders[(orders["order_status"] == "已完成") & (orders["buyer_delay_flag"] == 1)]
    for _, row in cancelled.iterrows():
        log(f"剔除订单 {row['po_no']}：order_status = {row['order_status']}")
    for _, row in buyer_delay.iterrows():
        log(f"剔除订单 {row['po_no']}：buyer_delay_flag = 1（买方原因延误，不计入供应商考核）")
    valid_orders = orders[
        (orders["order_status"] == "已完成") & (orders["buyer_delay_flag"] == 0)
    ].copy()
    log(f"有效订单 {len(valid_orders)} / {len(orders)} 张")

    # ---------- 2. 关联 WMS，计算 OTD 与数量准确率 ----------
    delivery = valid_orders.merge(wms, on=["po_no", "supplier_code"], how="inner")
    log(f"订单 × WMS 关联成功 {len(delivery)} 张")
    delivery["promised_date"] = pd.to_datetime(delivery["promised_date"])
    delivery["sign_date"] = pd.to_datetime(delivery["sign_date"])
    delivery["otd_deadline"] = delivery["promised_date"] + pd.to_timedelta(
        delivery["customs_inspection_days"], unit="D"
    )
    delivery["on_time"] = delivery["sign_date"] <= delivery["otd_deadline"]
    for _, row in delivery.iterrows():
        mark = "准时" if row["on_time"] else "延误"
        log(
            f"  {row['po_no']}（{row['supplier_name']}）：基准日 {row['otd_deadline']:%Y-%m-%d}"
            f"（法检前置 {row['customs_inspection_days']} 天），签收 {row['sign_date']:%Y-%m-%d} → {mark}"
        )
    delivery["accuracy"] = (
        1 - (delivery["receipt_qty"] - delivery["order_qty"]).abs() / delivery["order_qty"]
    ).clip(0, 1)

    # ---------- 3. 质检清洗 ----------
    pending = qms[qms["inspection_result"] == "待检"]
    for _, row in pending.iterrows():
        log(f"剔除质检批次 {row['batch_id']}：待检，不计入合格率")
    valid_qms = qms[qms["inspection_result"] != "待检"].copy()
    quality = valid_qms.groupby("supplier_code").agg(
        valid_batches=("batch_id", "count"),
        passed_batches=("inspection_result", lambda s: int((s == "合格").sum())),
        incidents=("incident_count", lambda s: 0),  # 占位，下面按责任口径重算
    )
    fault = valid_qms[valid_qms["is_supplier_fault"] == 1]
    incidents = fault.groupby("supplier_code")["incident_count"].sum()
    quality["incidents"] = incidents
    quality["incidents"] = quality["incidents"].fillna(0).astype(int)
    quality["pass_rate"] = quality["passed_batches"] / quality["valid_batches"]

    # ---------- 4. 价格偏差（仅有效订单） ----------
    valid_pos = set(valid_orders["po_no"])
    dropped_finance = finance[~finance["po_no"].isin(valid_pos)]
    for _, row in dropped_finance.iterrows():
        log(f"剔除结算记录 {row['po_no']}：对应订单已被清洗剔除")
    valid_finance = finance[finance["po_no"].isin(valid_pos)]
    price = valid_finance.groupby("supplier_code").agg(
        avg_settlement=("settlement_price", "mean"),
        avg_benchmark=("benchmark_price", "mean"),
    )
    price["price_variance"] = (price["avg_settlement"] - price["avg_benchmark"]) / price["avg_benchmark"]

    # ---------- 5. 合规（任一异常即 0） ----------
    compliance = risk.groupby("supplier_code")["compliance_flag"].min()
    for _, row in risk[risk["compliance_flag"] == 0].iterrows():
        log(f"合规预警：{row['supplier_code']} → {row['risk_note']}，compliance_flag = 0")

    # ---------- 6. 软指标 ----------
    soft = oa.groupby("supplier_code").agg(
        service_score=("service_score", "mean"),
        response_time=("response_hours", "mean"),
    )

    # ---------- 7. 按供应商聚合 ----------
    suppliers = []
    for (code, name), group in valid_orders.groupby(["supplier_code", "supplier_name"]):
        d = delivery[delivery["supplier_code"] == code]
        payment_term = int(group["payment_term_days"].iloc[0])
        record = {
            "supplier_code": code,
            "name": name,
            "pass_rate": round(float(quality.loc[code, "pass_rate"]), 4) if code in quality.index else 0.0,
            "incidents": int(quality.loc[code, "incidents"]) if code in quality.index else 0,
            "otd": round(float(d["on_time"].mean()), 4) if len(d) else 0.0,
            "accuracy": round(float(d["accuracy"].mean()), 4) if len(d) else 0.0,
            "price_variance": round(float(price.loc[code, "price_variance"]), 4) if code in price.index else 0.0,
            "response_time": round(float(soft.loc[code, "response_time"]), 2) if code in soft.index else 0.0,
            "service_score": round(float(soft.loc[code, "service_score"]), 2) if code in soft.index else 0.0,
            "payment_term_days": payment_term,
            "compliance_flag": int(compliance.get(code, 1)),
        }
        suppliers.append(record)
        log(
            f"聚合 {code} {name}：合格率 {record['pass_rate']:.0%}，事故 {record['incidents']} 次，"
            f"OTD {record['otd']:.0%}，准确率 {record['accuracy']:.0%}，"
            f"价格偏差 {record['price_variance']:+.2%}，账期 {payment_term} 天，"
            f"合规 {record['compliance_flag']}"
        )

    OUTPUT.write_text(
        json.dumps(suppliers, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    log(f"已写入 {OUTPUT.name}（UTF-8, indent=2），最终供应商数量：{len(suppliers)} 家")


if __name__ == "__main__":
    main()
