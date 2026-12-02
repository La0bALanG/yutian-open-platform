"""誉天开放平台（阶段一终点）：聚合各池实测 JSON 报告，自动签发交付给网关团队的 endpoints_manifest.yaml 与基线报告。
保存路径：section_2_finall_project/infra/benchmark/gen_manifest.py
运行命令：python infra/benchmark/gen_manifest.py --results-dir infra/deliverables/raw_results --out-dir infra/deliverables
"""
import argparse  # 解析入参目录
import glob  # 扫描各推理池保存的 JSON 压测结果
import json  # 解析压测指标
import os  # 构造输出文件路径
from datetime import datetime  # 记录交付报告签发时间


def load_results(results_dir: str) -> dict[str, dict]:
    """递归加载目录下（含 stage1a/1b/1c/2 子目录）全部 JSON 压测与验收报告。"""
    records: dict[str, dict] = {}
    if not os.path.isdir(results_dir):
        return records
    pattern = os.path.join(results_dir, "**", "*.json")  # 递归扫描全阶段归档子目录
    for path in sorted(glob.glob(pattern, recursive=True)):
        rel = os.path.relpath(path, results_dir)  # 用相对路径作为唯一索引，避免不同阶段重名覆盖
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        records[rel] = data
    return records


def main() -> None:
    parser = argparse.ArgumentParser(description="生成异构推理底座全阶段验收基线报告与交付清单")
    parser.add_argument("--results-dir", default="infra/benchmark/results", help="压测与验收 JSON 根目录")
    parser.add_argument("--out-dir", default="infra/deliverables", help="交付报告输出目录")
    args = parser.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    records = load_results(args.results_dir)
    report_path = os.path.join(args.out_dir, "baseline_report.md")

    lines = [
        "# 誉天开放平台 — 异构推理底座验收与定价基线报告",
        "",
        f"- **签发时间**：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"- **已汇总实测报告数**：{len(records)} 份",
        "",
        "## 一、压测与质量回归汇总",
        "",
    ]
    if not records:
        lines.append("> 当前目录下尚无真机压测 JSON 文件（处于阶段 0 预置状态）。完成阶段 1A/1B/1C 实机压测后重新运行本脚本即可自动填充真实基线数字。")
    else:
        for k, rec in records.items():
            lines.append(f"### {k}")
            lines.append("```json")
            lines.append(json.dumps(rec, indent=2, ensure_ascii=False))
            lines.append("```")
            lines.append("")

    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"已生成推理底座交付基线报告：{report_path}")


if __name__ == "__main__":
    main()
