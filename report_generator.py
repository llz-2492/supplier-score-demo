"""供应商评分分析报告生成：读取 result.json，输出 report.md。

默认使用本地规则模板生成分析文本；若配置了 OPENAI_API_KEY，则优先调用
OpenAI 兼容接口生成，失败时自动回退到本地规则。

用法:
    python report_generator.py [result.json] [report.md] [--no-llm]

环境变量（可选）:
    OPENAI_API_KEY    启用大模型生成所必需
    OPENAI_BASE_URL   默认 https://api.openai.com/v1
    OPENAI_MODEL      默认 gpt-4o-mini
"""

import json
import os
import sys
import urllib.request
from pathlib import Path

# 全部路径基于本文件所在目录，避免依赖启动目录（Streamlit Cloud 兼容）
BASE_DIR = Path(__file__).resolve().parent

DIMENSION_NAMES = {
    "quality": "质量",
    "delivery": "交付",
    "cost": "成本",
    "service": "服务",
}

GRADE_LABEL = {
    "A": "核心合作伙伴",
    "B": "合格供应商",
    "C": "受限供应商",
    "D": "不合格供应商",
}

GRADE_DETAIL = {
    "A": "优先分配份额，可实行免检或简化入库流程",
    "B": "维持现有份额，纳入季度约谈跟踪，重点改善其短板指标",
    "C": "下发警示函，要求限期整改。整改期间暂停新增订单，整改后重新评估",
    "D": "立即暂停合作，启动替代寻源。若因质量/合规造假导致，同步启动清退/纳黑程序，并核查在途订单风险",
}

GRADE_ORDER = ["A", "B", "C", "D"]


def load_result(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def grade_stats(ranking: list[dict]) -> dict[str, int]:
    stats = {grade: 0 for grade in GRADE_ORDER}
    for item in ranking:
        stats[item["grade"]] = stats.get(item["grade"], 0) + 1
    return {grade: count for grade, count in stats.items() if count}


def dimension_average(ranking: list[dict]) -> dict[str, float]:
    if not ranking:
        return {}
    keys = ranking[0]["dimensions"].keys()
    return {
        key: round(sum(item["dimensions"][key] for item in ranking) / len(ranking), 2)
        for key in keys
    }


def fmt_dims(dims: list[tuple[str, float]]) -> str:
    return "、".join(f"{DIMENSION_NAMES.get(k, k)} {v:.2f} 分" for k, v in dims)


def worst_of(dimensions: dict[str, float]) -> list[str]:
    low = min(dimensions.values())
    return [key for key, value in dimensions.items() if value == low]


def header_block(payload: dict) -> str:
    ranking = payload.get("ranking", [])
    weights = payload.get("weights", {})
    weight_text = "／".join(
        f"{DIMENSION_NAMES.get(k, k)} {round(v * 100)}%" for k, v in weights.items()
    )
    stats = grade_stats(ranking)
    stats_text = "、".join(f"{grade} 级 {count} 家" for grade, count in stats.items())

    lines = [
        "# 供应商评分分析报告",
        "",
        "## 一、总体概况",
        "",
        f"- 参评供应商共 **{len(ranking)}** 家，采用加权评分：{weight_text}。",
        f"- 等级分布：{stats_text or '无'}。",
    ]
    if ranking:
        best, last = ranking[0], ranking[-1]
        lines.append(
            f"- 得分区间 {last['total']:.2f} ~ {best['total']:.2f} 分，"
            f"最高为 **{best['name']}**（{best['grade']} 级），"
            f"最低为 **{last['name']}**（{last['grade']} 级）。"
        )
    return "\n".join(lines)


def top3_block(ranking: list[dict]) -> str:
    if not ranking:
        return "## 二、前三名分析\n\n无排名数据。"

    average = dimension_average(ranking)
    average_text = "／".join(f"{DIMENSION_NAMES.get(k, k)} {v:.2f}" for k, v in average.items())
    lines = ["## 二、前三名分析", ""]
    for item in ranking[:3]:
        dims = item["dimensions"]
        ranked = sorted(dims.items(), key=lambda kv: kv[1], reverse=True)
        strengths = [kv for kv in ranked if kv[1] >= average.get(kv[0], 0)][:2] or ranked[:1]
        weak_key, weak_value = ranked[-1]

        lines.append(f"### {item['rank']}. {item['name']} — 总分 {item['total']:.2f}（{item['grade']} 级）")
        lines.append("")
        lines.append(f"- **亮点**：{fmt_dims(strengths)}，高于参评整体均值（{average_text}）。")
        if weak_value < 70:
            gap = average.get(weak_key, 0) - weak_value
            gap_text = f"，低于整体均值 {gap:.2f} 分" if gap > 0 else ""
            lines.append(
                f"- **短板**：{DIMENSION_NAMES.get(weak_key, weak_key)} {weak_value:.2f} 分{gap_text}，"
                f"是综合得分的主要失分点。"
            )
        else:
            lines.append("- **均衡度**：四个维度均在 70 分以上，无明显短板，表现稳健。")
        lines.append(
            f"- **综合结论**：优势维度托举总分，加权后以 {item['total']:.2f} 分位列第 {item['rank']}。"
        )
        lines.append("")
    return "\n".join(lines)


def d_grade_block(ranking: list[dict]) -> str:
    d_suppliers = [item for item in ranking if item["grade"] == "D"]
    lines = ["## 三、D 级供应商问题定位", ""]
    if not d_suppliers:
        lines.append("本次评估无 D 级供应商。")
        return "\n".join(lines)

    target = d_suppliers[-1]
    dims = target["dimensions"]
    worst = worst_of(dims)
    worst_text = "、".join(
        f"{DIMENSION_NAMES.get(k, k)}（{dims[k]:.2f} 分）" for k in worst
    )
    lines.append(
        f"- 重点对象：**{target['name']}**（第 {target['rank']} 名，总分 {target['total']:.2f}）。"
    )
    lines.append(
        f"- 最差维度：{worst_text}"
        + ("，四个维度同时触底，属于全面失能。" if len(worst) == len(dims) else "，为四个维度中的最低项。")
    )
    if len(worst) < len(dims):
        ranked = sorted(dims.items(), key=lambda kv: kv[1])
        lines.append(f"- 全维度得分：{fmt_dims(ranked)}。")
    lines.append(
        "- 结论：该供应商交付质量与服务均无法满足基本要求，继续合作的风险高于可节省的采购成本。"
    )
    others = [item["name"] for item in d_suppliers if item is not target]
    if others:
        lines.append(f"- 其余 D 级供应商：{'、'.join(others)}，建议一并纳入退出评估。")
    return "\n".join(lines)


def advice_block(ranking: list[dict]) -> str:
    lines = [
        "## 四、管理建议",
        "",
        "| 排名 | 供应商 | 总分 | 等级 | 管理建议 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for item in ranking:
        grade = item["grade"]
        lines.append(
            f"| {item['rank']} | {item['name']} | {item['total']:.2f} | {grade} | "
            f"{GRADE_LABEL.get(grade, '待定')}：{GRADE_DETAIL.get(grade, '暂无建议')} |"
        )

    lines += ["", "### 分级策略说明", ""]
    for grade in GRADE_ORDER:
        names = [item["name"] for item in ranking if item["grade"] == grade]
        if names:
            lines.append(
                f"- **{grade} 级**（{'、'.join(names)}）：{GRADE_LABEL[grade]}——{GRADE_DETAIL[grade]}。"
            )
    return "\n".join(lines)


def build_local_report(payload: dict) -> str:
    """本地规则模板生成完整报告。"""
    ranking = payload.get("ranking", [])
    blocks = [
        header_block(payload),
        top3_block(ranking),
        d_grade_block(ranking),
        advice_block(ranking),
    ]
    return "\n\n".join(block.strip() for block in blocks) + "\n"


def build_prompt(payload: dict) -> str:
    ranking = payload.get("ranking", [])
    return (
        "你是资深采购与供应商管理分析师。以下是一次供应商评分的结构化结果（JSON）。\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=2)}\n\n"
        "请用中文写一份 Markdown 分析报告，包含四个二级标题：\n"
        "## 一、总体概况：参评家数、权重、等级分布、得分区间。\n"
        "## 二、前三名分析：逐个说明名次、总分、等级，并依据 quality/delivery/cost/service "
        "四维得分指出亮点与短板（结合权重解释总分形成原因）。\n"
        "## 三、D 级供应商问题定位：挑出总分最低的 D 级供应商，指出其最差维度及具体分数。\n"
        "## 四、管理建议：markdown 表格列出每家供应商（排名、名称、总分、等级、建议），"
        "并遵循规则：A 级核心合作伙伴、B 级合格供应商、C 级受限供应商、D 级不合格供应商。\n"
        "要求：只基于给定数据，不得编造数字；不要输出一级标题；直接输出 Markdown 正文。"
    )


def call_llm(prompt: str) -> str | None:
    """调用 OpenAI 兼容的 chat/completions 接口，失败返回 None。"""
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        return None
    base_url = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

    body = json.dumps(
        {
            "model": model,
            "temperature": 0.3,
            "messages": [
                {"role": "system", "content": "你是严谨的供应商管理分析师，只依据给出的数据作答。"},
                {"role": "user", "content": prompt},
            ],
        }
    ).encode("utf-8")

    request = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            data = json.loads(response.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"].strip()
        return content or None
    except Exception as exc:  # 网络/鉴权/格式问题统一回退本地规则
        print(f"大模型调用失败，回退本地规则：{exc}", file=sys.stderr)
        return None


def main(input_path: str = "result.json", output_path: str = "report.md", use_llm: bool = True) -> None:
    payload = load_result(BASE_DIR / input_path)

    report = call_llm(build_prompt(payload)) if use_llm else None
    source = "大模型"
    if not report:
        report = build_local_report(payload)
        source = "本地规则"

    if not report.lstrip().startswith("# "):
        report = "# 供应商评分分析报告\n\n" + report.lstrip()
    report = report.rstrip() + f"\n\n---\n\n> 报告生成方式：{source}；数据来源：{input_path}\n"

    (BASE_DIR / output_path).write_text(report, encoding="utf-8")
    print(f"已写入 {BASE_DIR / output_path}（生成方式：{source}）")


if __name__ == "__main__":
    argv = [arg for arg in sys.argv[1:] if not arg.startswith("--")]
    main(*((argv + ["result.json", "report.md"])[:2]), use_llm="--no-llm" not in sys.argv)
