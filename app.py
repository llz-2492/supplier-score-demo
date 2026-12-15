"""智能供应商绩效评价 Agent — Streamlit 网页界面。

用法:
    streamlit run app.py
"""

import io
import json
import re
import subprocess
import sys
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from report_generator import (
    DIMENSION_NAMES,
    GRADE_DETAIL,
    GRADE_LABEL,
    dimension_average,
    fmt_dims,
    grade_stats,
    worst_of,
)
from score_calculator import WEIGHTS, score

# 全部路径基于本文件所在目录，避免依赖启动目录（Streamlit Cloud 兼容）
BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DATA = BASE_DIR / "suppliers.json"
ETL_SCRIPT = BASE_DIR / "etl_pipeline.py"
# 模板表头 = 7 项算分指标 + 2 项参考字段；JSON 默认数据中后两项允许缺省
STANDARD_FIELDS = (
    "name", "pass_rate", "incidents", "otd", "accuracy",
    "price_variance", "response_time", "service_score",
    "payment_term_days", "compliance_flag",
)
INDICATOR_FIELDS = STANDARD_FIELDS[1:-2]    # 7 项算分指标
REFERENCE_FIELDS = STANDARD_FIELDS[-2:]   # 账期 / 合规，不参与算分

st.set_page_config(
    page_title="智能供应商绩效评价 Agent",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)


def build_template_xlsx() -> bytes:
    """生成只含 7 个标准字段表头的 Excel 模板。"""
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        pd.DataFrame(columns=list(STANDARD_FIELDS)).to_excel(
            writer, index=False, sheet_name="suppliers"
        )
    return buffer.getvalue()


def read_dataframe(uploaded) -> tuple[pd.DataFrame | None, str | None]:
    """按扩展名解析上传文件（.xlsx/.csv/.json）；未上传时读取本地 suppliers.json。"""
    if uploaded is None:
        if not DEFAULT_DATA.exists():
            return None, "未上传文件，且未找到默认数据 suppliers.json。"
        return pd.DataFrame(json.loads(DEFAULT_DATA.read_text(encoding="utf-8"))), None

    suffix = Path(uploaded.name).suffix.lower()
    try:
        if suffix == ".xlsx":
            return pd.read_excel(uploaded, engine="openpyxl"), None
        if suffix == ".csv":
            return pd.read_csv(uploaded), None
        if suffix == ".json":
            return pd.DataFrame(json.loads(uploaded.getvalue().decode("utf-8"))), None
    except Exception as exc:  # 文件损坏、编码错误等统一提示，避免页面崩溃
        return None, f"文件解析失败：{exc}"
    return None, f"不支持的文件类型：{suffix or '未知'}，请上传 .xlsx / .csv / .json。"


def clean_suppliers(df: pd.DataFrame) -> tuple[list[dict], list[str], str | None]:
    """校验字段并清洗数据，返回 (供应商列表, 提示信息, 致命错误)。

    缺失或非数字的指标按 0 计算并逐行提示；缺名称的行直接剔除。
    """
    missing = [field for field in ("name",) + INDICATOR_FIELDS if field not in df.columns]
    if missing:
        return [], [], f"缺少必要字段：{', '.join(missing)}。请下载并使用标准模板。"

    suppliers, warnings = [], []
    ref_missing = [field for field in REFERENCE_FIELDS if field not in df.columns]
    if ref_missing:
        warnings.append(
            f"模板扩展字段（{', '.join(ref_missing)}）缺失，已跳过参考信息校验。"
        )

    for position, (_, row) in enumerate(df.iterrows(), start=1):
        name = "" if pd.isna(row["name"]) else str(row["name"]).strip()
        if not name:
            warnings.append(f"第 {position + 1} 行缺少供应商名称，已剔除该行。")
            continue

        values, problems = {}, []
        for field in INDICATOR_FIELDS:
            value = pd.to_numeric(row[field], errors="coerce")
            if pd.isna(value):
                values[field] = 0.0
                problems.append(field)
            else:
                values[field] = float(value)

        # 参考字段：账期天数（非负整数）与合规标识（0/1），仅做提示不阻断算分
        for field, expected in (("payment_term_days", "非负整数"), ("compliance_flag", "0或1")):
            if field not in df.columns:
                continue
            raw = row[field]
            if pd.isna(raw):
                problems.append(f"{field}（期望{expected}）")
                continue
            parsed = pd.to_numeric(raw, errors="coerce")
            if pd.isna(parsed):
                problems.append(f"{field}（期望{expected}，当前 {raw}）")
            elif field == "payment_term_days":
                if parsed != int(parsed) or parsed < 0:
                    problems.append(f"{field}（期望{expected}，当前 {raw}）")
            elif parsed not in (0, 1):
                problems.append(f"{field}（期望{expected}，当前 {raw}）")

        if problems:
            warnings.append(
                f"「{name}」数据缺失或非标准（{', '.join(problems)}），"
                "指标已自动按 0 计算，账期与合规字段保留原值供参考。"
            )

        # 透传给 score() 的三个扩展字段：合规标识、账期天数、价格偏差（原始值而非归一化值）
        extras: dict = {}
        for field in ("payment_term_days", "compliance_flag"):
            if field in df.columns:
                raw = row[field]
                parsed = pd.to_numeric(raw, errors="coerce")
                extras[field] = None if pd.isna(parsed) else (int(parsed) if field == "payment_term_days" else int(parsed))
        # price_variance 是算分指标之一，INDICATOR_FIELDS 已包含，但 score() 里要用「原始值」做风险判断，
        # 这里覆盖 values 里的归一化值，给 score() 原始价格偏差
        if "price_variance" in df.columns:
            pv_raw = row["price_variance"]
            pv_parsed = pd.to_numeric(pv_raw, errors="coerce")
            extras["price_variance"] = None if pd.isna(pv_parsed) else float(pv_parsed)

        suppliers.append({"name": name, **values, **extras})

    if not suppliers:
        return [], warnings, "清洗后没有可用的供应商数据，请检查文件内容。"
    return suppliers, warnings, None


def build_table(ranking: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "排名": item["rank"],
                "供应商": item["name"],
                "质量": item["dimensions"]["quality"],
                "交付": item["dimensions"]["delivery"],
                "成本": item["dimensions"]["cost"],
                "服务": item["dimensions"]["service"],
                "总分": item["total"],
                "等级": item["grade"],
            }
            for item in ranking
        ]
    )


PREVIEW_COLUMNS = {
    "name": "供应商名称",
    "pass_rate": "批次合格率",
    "incidents": "质量事故次数",
    "otd": "准时交付率(OTD)",
    "accuracy": "数量准确率",
    "price_variance": "价格偏差率",
    "response_time": "响应时长(小时)",
    "service_score": "服务配合评分",
    "payment_term_days": "账期天数",
    "compliance_flag": "合规标识",
}


def build_preview_table(suppliers: list[dict]) -> pd.DataFrame:
    """数据预览表：仅保留实际存在的标准字段并按中文表头展示。

    底层 suppliers 字典的英文 key 不变，仅在此处做展示层映射；
    合规标识把 1/0 渲染为「合规 / 异常」，不参与任何计算。
    """
    df = pd.DataFrame(suppliers)
    existing = [field for field in STANDARD_FIELDS if field in df.columns]
    df = df[existing].rename(columns=PREVIEW_COLUMNS)
    if "合规标识" in df.columns:
        df["合规标识"] = df["合规标识"].map(
            lambda value: "合规" if value == 1 else ("异常" if value == 0 else "—")
        )
    # 业务友好展示格式（仅展示层，底层英文 key 与数值不变）
    for column in ("批次合格率", "准时交付率(OTD)", "数量准确率"):
        if column in df.columns:
            df[column] = pd.to_numeric(df[column], errors="coerce").map(
                lambda value: f"{value:.0%}" if pd.notna(value) else "—"
            )
    for column in ("质量事故次数", "账期天数"):
        if column in df.columns:
            df[column] = pd.to_numeric(df[column], errors="coerce").map(
                lambda value: f"{int(value)}" if pd.notna(value) else "—"
            )
    if "响应时长(小时)" in df.columns:
        df["响应时长(小时)"] = pd.to_numeric(df["响应时长(小时)"], errors="coerce").map(
            lambda value: f"{value:.1f}" if pd.notna(value) else "—"
        )
    return df


def build_preview_markdown(suppliers: list[dict]) -> str:
    """数据预览渲染为 Markdown 表格。

    st.dataframe 使用 canvas 虚拟化，视口外的列头不挂载 DOM（实测 10 列只渲染 8-9 列），
    预览场景改用 Markdown 表格保证所有列稳定可见。
    """
    df = build_preview_table(suppliers)
    header = "| " + " | ".join(df.columns) + " |"
    divider = "|" + "|".join(["---"] * len(df.columns)) + "|"
    rows = ["| " + " | ".join(str(v) for v in row) + " |" for row in df.itertuples(index=False)]
    return "\n".join([header, divider, *rows])


def build_html_report(table: pd.DataFrame, commentary: str) -> str:
    """把评估结果表格与业务点评拼成带样式的 HTML 报告。

    用 HTML 而非纯文本，Word 打开后表格与段落可直接排版；
    下载时再以 utf-8-sig 编码，靠 BOM 让 Word/Excel 正确识别中文。
    """

    def cell(value):
        return f"{value:.2f}" if isinstance(value, float) else str(value)

    def inline(text: str) -> str:
        return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)

    header = "".join(f"<th>{column}</th>" for column in table.columns)
    body = "\n".join(
        "<tr>" + "".join(f"<td>{cell(value)}</td>" for value in row) + "</tr>"
        for row in table.itertuples(index=False)
    )
    paragraphs = "\n".join(
        f"<p>{inline(block.strip()).replace(chr(10), '<br>')}</p>"
        for block in commentary.split("\n\n")
        if block.strip()
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>供应商评估报告</title>
<style>
  body {{ font-family: "Microsoft YaHei", "SimSun", sans-serif; line-height: 1.7; }}
  table {{ border-collapse: collapse; }}
  th, td {{ border: 1px solid #888; padding: 6px 12px; text-align: center; }}
  th {{ background: #f2f2f2; }}
</style>
</head>
<body>
<h1>供应商评估报告</h1>
<h2>评估结果</h2>
<table>
<thead><tr>{header}</tr></thead>
<tbody>
{body}
</tbody>
</table>
<h2>业务点评</h2>
{paragraphs}
</body>
</html>
"""


def build_commentary(ranking: list[dict]) -> str:
    """基于排名结果自动生成业务点评。"""
    average = dimension_average(ranking)
    stats = grade_stats(ranking)
    top, bottom = ranking[0], ranking[-1]

    lines = [
        f"**整体判断**：本次共评估 {len(ranking)} 家供应商，"
        f"等级分布为 {'、'.join(f'{g} 级 {c} 家' for g, c in stats.items())}，"
        f"得分区间 {bottom['total']:.2f} ~ {top['total']:.2f} 分。"
        f"头部 **{top['name']}**（{top['grade']} 级）与末位 **{bottom['name']}**"
        f"（{bottom['grade']} 级）差距明显，供应商梯队分层清晰。",
        "",
    ]

    top_lines = []
    for item in ranking[:3]:
        dims = sorted(item["dimensions"].items(), key=lambda kv: kv[1], reverse=True)
        highlight = [kv for kv in dims if kv[1] >= average.get(kv[0], 0)][:2] or dims[:1]
        top_lines.append(
            f"第 {item['rank']} 名 **{item['name']}**（{item['total']:.2f} 分，{item['grade']} 级）："
            f"以{fmt_dims(highlight)}见长"
            + (f"，短板在{DIMENSION_NAMES.get(dims[-1][0])} {dims[-1][1]:.2f} 分"
               if dims[-1][1] < 70 else "，四维均衡无短板")
            + "。"
        )
    lines.append("**前三甲**：" + " ".join(top_lines))

    d_suppliers = [item for item in ranking if item["grade"] == "D"]
    if d_suppliers:
        target = d_suppliers[-1]
        worst = worst_of(target["dimensions"])
        if len(worst) == len(target["dimensions"]):
            worst_text = "四个维度全部为 0 分，属全面失能"
        else:
            worst_text = "最差维度为" + "、".join(
                f"{DIMENSION_NAMES.get(k, k)} {target['dimensions'][k]:.2f} 分" for k in worst
            )
        lines.append(
            f"**主要风险**：{target['name']}（{target['total']:.2f} 分）为 D 级最低，"
            f"{worst_text}；质量与交付能力不足以支撑持续合作，继续采购的风险高于可节省的成本。"
        )
    else:
        lines.append("**主要风险**：本次无 D 级供应商，整体供应底盘稳健，无需启动淘汰流程。")

    advice = []
    for grade in ["A", "B", "C", "D"]:
        names = [item["name"] for item in ranking if item["grade"] == grade]
        if names:
            advice.append(f"{grade} 级（{'、'.join(names)}）{GRADE_LABEL[grade]}——{GRADE_DETAIL[grade]}")
    lines.append("**管理建议**：" + "；".join(advice) + "。")
    return "\n\n".join(lines)


def build_allocation_advice(ranking: list[dict]) -> str:
    """根据 A/B 级供应商总分比例生成下季度采购份额分配建议。"""
    ab_suppliers = [item for item in ranking if item["grade"] in ("A", "B")]
    lines = ["### 下季度采购份额分配建议", ""]

    if ab_suppliers:
        total_score = sum(item["total"] for item in ab_suppliers)
        for item in ab_suppliers:
            share = item["total"] / total_score * 100 if total_score else 0
            lines.append(
                f"- **{item['name']}**（{item['grade']} 级，总分 {item['total']:.2f}）："
                f"建议分配 **{share:.2f}%** 订单份额"
            )
    else:
        lines.append("当前无 A/B 级供应商，常规订单份额暂不分配。")

    d_names = [item["name"] for item in ranking if item["grade"] == "D"]
    if d_names:
        lines.append("")
        lines.append(
            f"**D 级处理**：已将 D 级供应商（{'、'.join(d_names)}）"
            "移出常规订单分配池，转为备用或启动淘汰流程。"
        )
    return "\n".join(lines)


# ---------------- 侧边栏 ----------------
DATA_SOURCES = [
    ("🟢", "浪潮 / 大企汇", "采购订单 · 基准定价"),
    ("🟢", "QMS / LIMS", "质检合格率 · 质量事故"),
    ("🟢", "WMS / 物流", "收货记录 · 在途时效"),
    ("🟢", "风控 / 关务", "合规标识 · 法检异常"),
    ("🟡", "OA 软指标", "服务配合评分（部分待补录）"),
]

with st.sidebar:
    st.header("数据输入")
    data_mode = st.radio(
        "取数模式",
        ["自动同步模式（主路径）", "离线补录/兜底模式"],
        index=0,
    )

    if data_mode.startswith("自动同步"):
        # 由上一轮点击按钮触发，本轮真正执行 etl_pipeline 并分步展示
        if st.session_state.pop("etl_sync_request", False):
            with st.status("正在执行 ETL 自动同步…", expanded=True) as sync_status:
                st.write("① 拉取：浪潮/大企汇、QMS/LIMS、WMS/物流、风控/关务、OA 软指标")
                st.write("② 清洗：剔除已取消/买方延误订单、待检批次、口径统一")
                st.write("③ 聚合写入 suppliers.json（标准中间表）")
                try:
                    # 用当前解释器子进程执行，避免硬编码 python 命令
                    completed = subprocess.run(
                        [sys.executable, str(ETL_SCRIPT)],
                        check=True,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        cwd=str(BASE_DIR),
                    )
                    st.session_state["etl_result"] = "ok"
                    st.session_state["etl_log"] = completed.stdout
                    sync_status.update(
                        label="✅ ETL 同步完成，标准中间表已刷新", state="complete"
                    )
                except (subprocess.CalledProcessError, OSError) as exc:
                    detail = getattr(exc, "stderr", None) or str(exc)
                    st.session_state["etl_result"] = f"warn:{detail}"
                    st.session_state["etl_log"] = detail
                    sync_status.update(
                        label="⚠️ ETL 未能在当前环境写入 suppliers.json", state="error"
                    )
            st.session_state["etl_batch"] = (
                f"ETL-{pd.Timestamp.now():%Y%m%d}-{pd.Timestamp.now():%H%M%S}"
            )
            st.session_state["etl_time"] = pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S")
            # 清掉缓存与旧评估结果，确保重新读取新生成的 suppliers.json
            st.cache_data.clear()
            st.session_state.pop("ranking", None)
            st.rerun()

        batch_no = st.session_state.get(
            "etl_batch", f"ETL-{pd.Timestamp.now():%Y%m%d}-初始批次"
        )
        sync_time = st.session_state.get(
            "etl_time", pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S")
        )
        try:
            synced_count = len(json.loads(DEFAULT_DATA.read_text(encoding="utf-8")))
        except Exception:
            synced_count = 0

        st.subheader("数据同步状态")
        # 上一轮真实 ETL 执行结果的持久提示（rerun 后仍可见）
        etl_result = st.session_state.pop("etl_result", None)
        etl_log = st.session_state.pop("etl_log", None)
        if etl_result == "ok":
            st.success("✅ ETL 已真实执行完成，suppliers.json 已按 raw_data 最新数据刷新。")
        elif isinstance(etl_result, str) and etl_result.startswith("warn:"):
            st.warning(
                "⚠️ 当前环境无法写入 suppliers.json（云端容器可能为只读文件系统），"
                "已继续使用仓库中预生成的 suppliers.json，评估功能不受影响。\n\n"
                f"执行详情：{etl_result[5:].strip()[:600]}"
            )
        if etl_log:
            with st.expander("查看 ETL 清洗日志", expanded=False):
                st.code(etl_log, language="text")
        st.caption("当前读取：标准中间表同步结果（模拟）")
        st.markdown(
            f"- 批次号：`{batch_no}`\n"
            f"- 同步时间：`{sync_time}`\n"
            f"- 覆盖供应商：**{synced_count}** 家"
        )
        st.markdown("**数据源状态**")
        for icon, source, detail in DATA_SOURCES:
            st.markdown(
                f"{icon} **{source}**  \n"
                f"<span style='color:#94A3B8;font-size:11px'>{detail}</span>",
                unsafe_allow_html=True,
            )

        if st.button("🔄 触发 ETL 自动同步", width="stretch"):
            st.session_state["etl_sync_request"] = True
            st.rerun()

        uploaded = None  # 自动模式不需要上传，read_dataframe 内部读取标准中间表结果

    else:
        st.caption(
            "仅用于冷启动首次导入、人工软指标补录、或上游系统故障时的兜底手动覆盖。"
            "补录完成后建议切回自动同步模式。"
        )
        uploaded = st.file_uploader(
            "上传补录 / 覆盖文件（.xlsx / .csv / .json）",
            type=["xlsx", "csv", "json"],
        )
        st.download_button(
            "下载字段映射规范与离线补录表",
            data=build_template_xlsx(),
            file_name="供应商取数标准模板.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            width="stretch",
        )

    st.divider()
    st.subheader("评分权重（%）")
    custom_weights = {
        key: st.slider(
            DIMENSION_NAMES.get(key, key),
            min_value=0,
            max_value=100,
            value=round(value * 100),
            step=5,
            key=f"weight_{key}",
        )
        for key, value in WEIGHTS.items()
    }
    total_weight = sum(custom_weights.values())
    st.markdown(f"**当前权重总和：{total_weight}%**")
    if total_weight != 100:
        st.warning(
            f"权重总和为 {total_weight}%，不等于 100%。"
            "后台会按比例归一化后计算，结果仍然有效。"
        )
    st.divider()
    norm_mode = st.radio(
        "归一化模式",
        ["目标基准法(推荐)", "相对极差法(Min-Max)"],
        index=0,
        help="目标基准法：按各指标的目标值与底线值线性插值，行业口径统一，"
             "新增供应商不影响既有得分；相对极差法：Min-Max，得分取决于同批次内部相对水平。",
    )
    norm_mode_key = "minmax" if norm_mode.startswith("相对极差法") else "target"
    cap_winsorize = st.toggle(
        "开启数据极值缩尾处理 (P5-P95)",
        value=False,
        help="对每个指标列，低于 5% 分位的值替换为 P5，高于 95% 分位的值替换为 P95，"
             "从而剔除极端异常值对归一化的干扰。仅作用于算分指标列。",
    )

raw_df, error = read_dataframe(uploaded)

# ---------------- 主界面 ----------------
st.title("智能供应商绩效评价 Agent")
st.caption("支持目标基准与 Min-Max 归一化 + 加权评分 + 等级划分，一键完成排名与管理建议输出。")

mode_label = "自动同步" if data_mode.startswith("自动同步") else "离线兜底"
weight_summary = "、".join(
    f"{DIMENSION_NAMES.get(key, key)}{value}%"
    for key, value in custom_weights.items()
)
st.info(
    f"**当前取数模式**：{mode_label}　|　**当前权重**：{weight_summary}　|　"
    "请在左侧切换取数模式、调整权重，或点击下方按钮一键评估。"
)

if error:
    st.error(error)
    st.stop()

suppliers, warnings, error = clean_suppliers(raw_df)
for message in warnings:
    st.warning(message)
if error:
    st.error(error)
    st.stop()


def run_evaluation() -> None:
    """一键评估：清洗（可选缩尾）→ 算分 → 写入 session，由主按钮触发。"""
    suppliers, warnings, error = clean_suppliers(raw_df)
    if cap_winsorize:
        # 对 7 个算分指标列做 P5-P95 缩尾，仅作用于 clean 前的 raw_df 以保持原始参考字段
        winsorized_df = raw_df.copy()
        indicator_cols = [c for c in INDICATOR_FIELDS if c in winsorized_df.columns]
        for col in indicator_cols:
            numeric = pd.to_numeric(winsorized_df[col], errors="coerce")
            if numeric.notna().sum() < 3:
                # 有效数据不足 3 条时分位没有统计意义，跳过该列
                continue
            p5, p95 = numeric.quantile(0.05), numeric.quantile(0.95)
            winsorized_df[col] = numeric.clip(lower=p5, upper=p95)
        suppliers, warnings2, error2 = clean_suppliers(winsorized_df)
        warnings = warnings + warnings2
        error = error or error2
    st.session_state["ranking"] = score(suppliers, custom_weights, norm_mode_key)
    st.session_state["norm_mode"] = norm_mode_key
    st.session_state["warnings"] = warnings
    st.session_state["eval_error"] = error
    st.session_state["winsorized"] = cap_winsorize


st.subheader("待评估数据")
st.markdown(build_preview_markdown(suppliers))

# ---------- 取数规则与字段血缘映射（主界面折叠，避免侧边栏文字堆叠）----------
with st.expander("取数规则与字段血缘映射", expanded=False):
    rule_rows = [
        ["OTD 准时交付率", "浪潮 / 大企汇 · WMS / 物流", "(实际收货日 - 合同交期 ≤ 0) / 订单数", "出口业务扣除法检前置 2-3 个月合理延误", "每小时"],
        ["pass_rate 批次合格率", "QMS / LIMS", "合格批次 / 送检批次", "缺失补 0，极端值 P5-P95 缩尾", "每日"],
        ["incidents 质量事故次数", "QMS / LIMS", "期内质量 / 安全事故计数", "缺失补 0，值越大得分越低", "每日"],
        ["accuracy 数量准确率", "QMS / LIMS", "批次一次交验合格占比", "缺失补 0", "每日"],
        ["price_variance 价格偏差率", "大企汇定价", "(合同价 - 大企汇基准) / 大企汇基准", "≤ -3% 且账期 < 30 天触发资金占用预警", "每日"],
        ["response_time 响应时长", "风控 / 关务 · 财务", "工单首次响应平均耗时（小时）", "值越大得分越低", "每日"],
        ["service_score 服务配合评分", "OA 软指标", "季度供应商服务调研（1-5 分）", "人工补录，不做缩尾", "手动"],
        ["payment_term_days 账期天数", "财务系统", "合同约定账期（天）", "短于 30 天且低价时触发资金占用预警", "每日"],
        ["compliance_flag 合规标识", "风控 / 关务", "1=合规，0=法检异常或资质过期", "**0 强制降 D 级（一票否决）**", "每周"],
    ]
    md_lines = ["| 字段 | 源系统 | 口径公式 | 清洗 / 血缘规则 | 更新频率 |", "|---|---|---|---|---|"]
    for row in rule_rows:
        md_lines.append("| " + " | ".join(row) + " |")
    st.markdown("\n".join(md_lines))
    st.markdown(
        "**已自动执行的规则**：OTD 法检前置修正 · 合规一票否决降 D · P5-P95 极值缩尾 · "
        "低价 + 短账期资金占用预警 · HHI ≥ 2500 供应链集中预警"
    )

if st.button("一键智能评估", type="primary", width="stretch"):
    run_evaluation()

ranking = st.session_state.get("ranking")
if ranking:
    # 展示 clean 的 warnings / error（保留上一轮的内容）
    for message in st.session_state.get("warnings", []):
        st.warning(message)
    if st.session_state.get("eval_error"):
        st.error(st.session_state["eval_error"])
    st.subheader("评估结果")
    if st.session_state.get("winsorized"):
        st.caption("💡 已应用缩尾处理 (P5-P95)，剔除极端异常值干扰")
    if st.session_state.get("norm_mode") == "minmax":
        st.caption("📐 当前归一化：相对极差法（Min-Max）——得分反映同批次内部相对水平")
    else:
        st.caption("📐 当前归一化：目标基准法——达标即满分，未到底线得零分")

    total_count = len(ranking)
    excellent_count = sum(1 for item in ranking if item["grade"] in ("A", "B"))
    risk_count = sum(1 for item in ranking if item["grade"] == "D")

    st.markdown(
        "<style>.st-key-risk_metric [data-testid='stMetricValue'] { color: #d32f2f; }</style>",
        unsafe_allow_html=True,
    )
    col_total, col_excellent, col_risk = st.columns(3)
    with col_total:
        st.metric("评估总数", f"{total_count} 家")
    with col_excellent:
        st.metric(
            "优秀率（A/B 级）",
            f"{excellent_count} 家",
            delta=f"占比 {excellent_count / total_count * 100:.1f}%",
            delta_color="off",
        )
    with col_risk:
        with st.container(key="risk_metric"):
            st.metric("风险数（D 级）", f"{risk_count} 家")

    grades = st.multiselect(
        "按等级筛选",
        ["A", "B", "C", "D"],
        default=["A", "B", "C", "D"],
        help="仅影响下方表格与报告中的排名明细，不影响点评内容。",
    )
    table = build_table([item for item in ranking if item["grade"] in grades])

    if table.empty:
        st.info("当前筛选条件下没有供应商数据，请调整等级筛选。")
    else:
        st.dataframe(
            table,
            width="stretch",
            hide_index=True,
            column_config={
                "总分": st.column_config.ProgressColumn(
                    "总分", format="%.2f", min_value=0, max_value=100
                ),
                "质量": st.column_config.NumberColumn(format="%.2f"),
                "交付": st.column_config.NumberColumn(format="%.2f"),
                "成本": st.column_config.NumberColumn(format="%.2f"),
                "服务": st.column_config.NumberColumn(format="%.2f"),
            },
        )
    st.caption("等级划分：≥90 为 A，≥80 为 B，≥70 为 C，其余为 D。")

    # ---------- 单家供应商能力画像 ----------
    with st.expander("📊 查看单家供应商能力画像", expanded=False):
        dim_keys = list(DIMENSION_NAMES.keys())  # quality / delivery / cost / service
        dim_labels = [DIMENSION_NAMES[k] for k in dim_keys]
        names = [item["name"] for item in ranking]
        selected_name = st.selectbox(
            "选择供应商",
            names,
            index=0,
            help="选择后查看其在四个维度上的能力画像雷达图。",
        )
        sel = next(item for item in ranking if item["name"] == selected_name)
        values = [sel["dimensions"][k] for k in dim_keys]
        # 雷达图：最后一个点需闭合，故首尾相同
        radar_r = values + [values[0]]
        radar_theta = dim_labels + [dim_labels[0]]

        fig = go.Figure()
        fig.add_trace(
            go.Scatterpolar(
                r=radar_r,
                theta=radar_theta,
                fill="toself",
                fillcolor="rgba(28, 131, 225, 0.25)",
                line=dict(color="#1C83E1", width=2),
                marker=dict(size=6, color="#1C83E1"),
                text=[f"{v:.2f}" for v in values],
                textposition="top center",
                name=selected_name,
            )
        )
        # 叠加一条行业均值线作为参照
        avg_map = dimension_average(ranking)
        avg_vals = [avg_map.get(k, 0.0) for k in dim_keys]
        fig.add_trace(
            go.Scatterpolar(
                r=avg_vals + [avg_vals[0]],
                theta=radar_theta,
                fill=None,
                line=dict(color="#64748B", width=1.5, dash="dash"),
                marker=dict(size=4, color="#64748B"),
                name="行业均值",
            )
        )
        fig.update_layout(
            polar=dict(
                radialaxis=dict(
                    visible=True,
                    range=[0, 100],
                    tickfont=dict(size=10, color="#94A3B8"),
                    gridcolor="#E2E8F0",
                ),
                angularaxis=dict(
                    tickfont=dict(size=12, color="#334155"),
                    gridcolor="#E2E8F0",
                ),
                bgcolor="rgba(0,0,0,0)",
            ),
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
            showlegend=True,
            legend=dict(orientation="h", yanchor="bottom", y=-0.15, xanchor="center", x=0.5),
            margin=dict(l=40, r=40, t=20, b=60),
            height=420,
        )
        st.plotly_chart(fig, width="stretch")

    # ---------- 合规与资金预警区（紧贴表格下方）----------
    st.divider()
    downgraded = [item for item in ranking if item.get("compliance_downgraded")]
    cash_risk = [
        item
        for item in ranking
        if item["dimensions"].get("cost", 0) > 80
        and item.get("payment_term_days") is not None
        and item.get("payment_term_days", 999) < 30
    ]
    for item in downgraded:
        st.error(
            f"🚨 **严重预警**：{item['name']} 触发合规红线（法检异常/资质过期），"
            f"已强制降为 **D 级**（总分 {item['total']:.2f}），请启动清退流程！"
        )
    for item in cash_risk:
        term = item.get("payment_term_days", "—")
        st.warning(
            f"⚠️ **资金占用警告**：{item['name']} 成本维度得分 {item['dimensions']['cost']:.2f}（报价极低）"
            f"但账期仅 {term} 天，结合低毛利特性，请财务复核真实资金占用成本。"
        )
    if not downgraded and not cash_risk:
        st.success("✅ 本轮评估未触发合规红线或异常短账期预警。")

    # ---------- 下载按钮 ----------
    commentary = build_commentary(ranking)
    allocation = build_allocation_advice(ranking)
    st.download_button(
        "下载完整评估报告",
        data=build_html_report(table, commentary + "\n\n" + allocation).encode("utf-8-sig"),
        file_name="供应商评估报告.html",
        mime="text/html",
        width="stretch",
    )

    # ---------- 底部标签页 ----------
    st.divider()
    tab_scene, tab_alloc, tab_ai = st.tabs(
        ["战略沙盘推演", "下季度订单分配", "AI 业务诊断"]
    )

    # ===== Tab 1: 战略沙盘推演 =====
    with tab_scene:
        st.caption("选择不同战略场景，观察排名变化以评估模型稳健性。若排名剧烈震荡，说明该供应商在对应维度上的表现依赖于权重设定。")
        SCENES: dict[str, tuple[str, dict[str, float]]] = {
            "balanced": ("均衡型（当前侧边栏权重）", {}),
            "cost_priority": ("极限降本：成本 +15%，质量 -15%", {"cost": 0.15, "quality": -0.15}),
            "delivery_priority": ("保供优先：交付 +15%，服务 -15%", {"delivery": 0.15, "service": -0.15}),
        }
        scene_key = st.selectbox(
            "选择沙盘场景",
            list(SCENES.keys()),
            format_func=lambda k: SCENES[k][0],
            index=0,
            key="sandbox_scene",
        )
        delta = SCENES[scene_key][1]
        sandbox_weights = {
            key: custom_weights.get(key, value) * 0.01 + delta.get(key, 0.0)
            for key, value in WEIGHTS.items()
        }
        final_w = {k: round(v * 100) for k, v in sandbox_weights.items()}
        st.caption(
            "沙盘权重（将自动归一化）："
            + "／".join(f"{DIMENSION_NAMES.get(k, k)} {v}%" for k, v in final_w.items())
        )

        sandbox_ranking = score(suppliers, sandbox_weights)
        base_ranks = {item["name"]: item["rank"] for item in ranking}
        sandbox_rows = []
        volatile_hint = []
        for item in sandbox_ranking:
            old_rank = base_ranks.get(item["name"], item["rank"])
            delta_rank = item["rank"] - old_rank  # 正=退步
            if delta_rank > 0:
                delta_text = f"↓ {delta_rank}"
            elif delta_rank < 0:
                delta_text = f"↑ {-delta_rank}"
            else:
                delta_text = "—"
            sandbox_rows.append(
                {
                    "供应商": item["name"],
                    "原排名": old_rank,
                    "沙盘排名": item["rank"],
                    "排名变化": delta_text,
                    "沙盘总分": item["total"],
                    "等级": item["grade"],
                }
            )
            if abs(delta_rank) > 2:
                direction = "上升" if delta_rank < 0 else "下降"
                volatile_hint.append(f"**{item['name']}** 排名从 {old_rank} → {item['rank']}（{direction} {abs(delta_rank)} 名）")

        st.dataframe(
            pd.DataFrame(sandbox_rows),
            width="stretch",
            hide_index=True,
            column_config={
                "沙盘总分": st.column_config.ProgressColumn(
                    "沙盘总分", format="%.2f", min_value=0, max_value=100
                ),
            },
        )
        if volatile_hint:
            st.warning("**⚠️ 模型稳健性提示**：以下供应商排名波动超过 2 名，对权重设定敏感，建议深入调查：\n\n" + "\n".join(f"- {h}" for h in volatile_hint))
        else:
            st.info("本次沙盘所有供应商排名波动均 ≤ 2 名，模型稳健性良好。")

    # ===== Tab 2: 下季度订单分配 =====
    with tab_alloc:
        st.caption("按 A/B 级供应商总分比例计算建议订单份额，单家上限 40% 防垄断，D 级移出常规分配池。")
        ab_suppliers = [item for item in ranking if item["grade"] in ("A", "B")]
        d_suppliers = [item for item in ranking if item["grade"] == "D"]

        def _allocate_with_cap(items: list[dict], cap_pct: float = 40.0):
            """按总分比例分配订单份额，单家上限 cap_pct%，截断剩余按比例重分配，收敛后返回。"""
            n = len(items)
            if n == 0:
                return [], [], 0.0, []
            total_score = sum(item["total"] for item in items)
            initial = [item["total"] / total_score * 100 for item in items]
            # 只有 1 家 A/B 时，防垄断规则无法生效，份额 100%
            if n == 1:
                return initial, initial, float(initial[0] ** 2), [False]
            shares = initial[:]
            capped_flags = [False] * n
            # 循环直到收敛（最多 50 轮防振荡）
            for _ in range(50):
                surplus = 0.0
                for i in range(n):
                    if shares[i] > cap_pct:
                        surplus += shares[i] - cap_pct
                        shares[i] = cap_pct
                        capped_flags[i] = True
                if surplus < 1e-6:
                    break
                uncapped = [i for i in range(n) if not capped_flags[i]]
                if not uncapped:
                    # 所有供应商都已截断，但份额和不足 100%（数学上 cap×n < 100），
                    # 将剩余份额均分给所有供应商，保证 sum=100。此时可能有人再次超过 cap，
                    # 但已是数学上能达到的最接近约束的解。
                    per_everyone = surplus / n
                    for i in range(n):
                        shares[i] += per_everyone
                    break
                uncapped_sum = sum(shares[i] for i in uncapped)
                if uncapped_sum < 1e-6:
                    break
                for i in uncapped:
                    shares[i] += surplus * (shares[i] / uncapped_sum)
            # 最后校正，确保 sum 精确 100（浮点误差）
            total = sum(shares)
            if total > 0:
                shares = [s * 100.0 / total for s in shares]
            # HHI（百分比口径：HHI = Σ(份额²)，0-10000，阈值 2500）
            hhi = sum(s ** 2 for s in shares)
            return initial, shares, hhi, capped_flags

        if ab_suppliers:
            initial_pcts, final_pcts, hhi, capped_flags = _allocate_with_cap(ab_suppliers)

            st.subheader("A/B 级供应商份额分配")
            # 份额表格（初始 vs 最终）
            rows = []
            for idx, item in enumerate(ab_suppliers):
                rows.append(
                    {
                        "供应商": item["name"],
                        "等级": item["grade"],
                        "总分": item["total"],
                        "初始份额": f"{initial_pcts[idx]:.1f}%",
                        "最终份额": f"{final_pcts[idx]:.1f}%",
                        "是否截断": "是 ⚠️" if capped_flags[idx] else "否",
                    }
                )
            st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)

            st.subheader("最终份额进度条")
            for idx, item in enumerate(ab_suppliers):
                pct = final_pcts[idx]
                cap_tag = " (已截断 40%)" if capped_flags[idx] else ""
                label = (
                    f"{item['name']}（{item['grade']} 级） → 建议份额 {pct:.1f}%"
                    f"{cap_tag}"
                )
                st.progress(pct / 100.0, text=label)

            # HHI 集中度预警
            st.markdown("---")
            col_left, col_right = st.columns([2, 1])
            with col_left:
                st.markdown(
                    f"**赫芬达尔指数 HHI**：`{hhi:.1f}`"
                    f"（阈值 2500，值越高表示份额越集中）"
                )
            with col_right:
                if hhi > 2500:
                    st.error(
                        "🚨 **供应链过度集中预警！** 订单过分依赖少数供应商，"
                        "抗风险能力弱，建议拓展寻源。"
                    )
                else:
                    st.success("✅ 供应商结构健康，集中度在安全范围内。")
        else:
            st.warning("当前无 A/B 级供应商，常规订单份额暂不分配。")

        if d_suppliers:
            st.subheader("D 级供应商处理")
            names = "、".join(f"**{item['name']}**" for item in d_suppliers)
            st.error(
                f"{names} 移出常规订单分配池，暂停新增订单，启动替代寻源流程。"
                f"{'（合规强制降级）' if any(item.get('compliance_downgraded') for item in d_suppliers) else ''}"
            )

    # ===== Tab 3: AI 业务诊断 =====
    with tab_ai:
        st.caption("系统对本轮评估结果的整体定性总结。")
        st.markdown(commentary)
        st.markdown("---")
        st.markdown(allocation)

else:
    st.info("请在侧边栏确认数据后，点击「一键智能评估」生成排名与业务点评。")
