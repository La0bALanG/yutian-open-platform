"""誉天开放平台（阶段一 Infra 质量验收）：24 题跨集群/跨精度确定性质量回归评测。
用于校验 FP8（L40S）与 W8A8（昇腾 910B1）量化模型相对 BF16 基线无精度退化，方可签发交付清单。
保存路径：section_2_finall_project/infra/benchmark/eval_quality.py
运行命令：python eval_quality.py --url http://127.0.0.1:8001 --model qwen3.8-27b-fp8 --label nv-chat-fp8
"""
import argparse  # 解析命令行入参
import asyncio  # 驱动异步评测协程
import json  # 归档结构化 JSON 评测报告
import os  # 自动创建报告父目录
import re  # 用正则从模型回复中精确提取整数/小数答案
import httpx  # 异步 HTTP 客户端（禁用系统代理直连内网推理引擎）

# 24 道确定性验收题：覆盖算术、推理系统计算、代码常识、RAG 抽取与精确格式指令遵循
# 每项为 (测试题干 Prompt, 标准唯一答案字符串)
QUALITY_CASES = [
    # 类别 1：基础算术与方程求解（验证量化后数值推理不漂移）
    ("计算 47 * 23 等于多少？只输出阿拉伯数字。", "1081"),
    ("计算 (240 + 160) * 15 等于多少？只输出阿拉伯数字。", "6000"),
    ("如果 3x - 5 = 40，求 x 的值。只输出数字。", "15"),
    ("2 的 12 次方等于多少？只输出数字。", "4096"),
    ("把 3600 均分成 16 份，每份是多少？只输出数字。", "225"),
    # 类别 2：异构推理系统显存、吞吐与缓存折价计费换算
    ("一个推理节点配备 8 张 48GB 显卡，总显存是多少 GB？只输出数字。", "384"),
    ("一个昇腾节点配备 4 张 64GB NPU，总显存是多少 GB？只输出数字。", "256"),
    ("若集群每秒输出 2000 Token，1 分钟共输出多少 Token？只输出数字。", "120000"),
    ("若 4K 文档冷启动 TTFT 为 500ms，命中前缀缓存后降为 100ms，加速比是多少倍？只输出整数。", "5"),
    ("若输入单价为每百万 Token 2 元，缓存命中按 1/4 折价，100 万命中 Token 收费多少元？只输出小数。", "0.5"),
    # 类别 3：HTTP 状态码与基础设施默认端口常识
    ("HTTP 状态码中表示请求频率超限（限流）的三位数字是什么？只输出三位数字。", "429"),
    ("HTTP 状态码中表示未找到资源的三位数字是什么？只输出三位数字。", "404"),
    ("HTTP 状态码中表示需要付费或余额不足（Payment Required）的三位数字是什么？只输出三位数字。", "402"),
    ("HTTPS 协议默认使用的端口号是多少？只输出三位数字。", "443"),
    ("Redis 默认监听的端口号是多少？只输出四位数字。", "6379"),
    ("PostgreSQL 默认监听的端口号是多少？只输出四位数字。", "5432"),
    # 类别 4：Python 语法与经典算法复杂度基础
    ("Python 中表达式 len([1, 2, 3] * 4) 的结果是多少？只输出数字。", "12"),
    ("Python 中 17 // 5 的整数除法结果是多少？只输出数字。", "3"),
    ("二分查找在包含 1024 个有序元素的数组中最多比较多少次（取 log2）？只输出整数。", "10"),
    # 类别 5：短文 RAG 信息抽取与逻辑心算
    ("阅读片段：'合同编号 YT-2026-089，甲方支付保证金 85000 元，违约金比例 5%。'请问保证金是多少元？只输出数字。", "85000"),
    ("阅读片段：'2026 年 Q3 平台总请求 450 万次，其中昇腾集群承载 180 万次。'请问昇腾占比是多少（百分比整数）？只输出整数。", "40"),
    ("阅读片段：'服务超时阈值设定为 120 秒，健康探针间隔 5 秒，连续失败 3 次摘除。'请问触发摘除至少需几秒？只输出整数。", "15"),
    # 类别 6：异构双集群底层集合通信库专业缩写
    ("华为昇腾芯片的集合通信库缩写是什么（四个英文字母）？只输出英文缩写。", "HCCL"),
    ("NVIDIA GPU 的集合通信库缩写是什么（四个英文字母）？只输出英文缩写。", "NCCL"),
]


async def evaluate(url: str, model: str, label: str, out_json: str) -> None:
    """逐题贪心推理（temperature=0）并统计 24 题精确通过率。"""
    passed = 0  # 通过题目计数器
    misses = []  # 记录答错题目的题号、标准答案与模型实得输出，便于定位量化退化点
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=30.0), trust_env=False) as client:
        for idx, (prompt, expected) in enumerate(QUALITY_CASES, 1):  # 题号从 1 开始逐题评测
            payload = {
                "model": model,  # 待验收的上游模型名称
                "messages": [{"role": "user", "content": prompt}],  # 单轮确定性测试题干
                "max_tokens": 32,  # 答案均为简短数字或缩写，限制 32 Token 控制评测耗时
                "temperature": 0.0,  # 贪心采样消除随机性，保证跨精度对比公平可复现
                "stream": False,  # 质量评测无需流式，直接取完整回复
                "chat_template_kwargs": {"enable_thinking": False},  # 关闭思考链，防止长 CoT 截断最终答案
            }
            resp = await client.post(f"{url}/v1/chat/completions", json=payload)  # 调用上游推理接口
            resp.raise_for_status()  # 非 200 立即报错中断
            data = resp.json()  # 解析响应 JSON
            txt = (data["choices"][0]["message"].get("content") or "").strip()  # 提取并裁剪助手回复文本
            # 按标准答案格式分三类执行确定性匹配（兼容模型附带少量标点或解释）
            if expected.isalpha():  # 纯英文缩写（如 HCCL / NCCL）：忽略大小写子串匹配
                ok = expected.lower() in txt.lower()
            elif "." in expected:  # 小数答案（如 0.5）：用正则抽取所有浮点数/整数后做精确成员比对
                ok = expected in re.findall(r"\d+\.\d+|\d+", txt)
            else:  # 纯整数答案：抽取所有连续数字串后精确比对，避免 "15" 误匹配 "150"
                ok = expected in re.findall(r"\d+", txt)
            passed += int(ok)  # 命中则通过计数 +1
            if not ok:  # 未命中时登记错题并打印现场排查信息
                misses.append({"id": idx, "expected": expected, "got": txt})
                print(f"  [MISS #{idx:02d}] 期望={expected} | 实得={txt!r}")

    acc = round(passed / len(QUALITY_CASES) * 100.0, 1)  # 计算总体准确率百分比（保留 1 位小数）
    print(f"=== [{label}] 24 题确定性质量回归：{passed}/{len(QUALITY_CASES)} 正确（准确率 {acc}%） ===")
    if out_json:  # 如指定输出路径则保存结构化 JSON 质量验收报告
        os.makedirs(os.path.dirname(os.path.abspath(out_json)), exist_ok=True)  # 自动创建父目录
        with open(out_json, "w", encoding="utf-8") as f:
            json.dump({"label": label, "model": model, "passed": passed, "total": len(QUALITY_CASES), "accuracy_pct": acc, "misses": misses}, f, indent=2, ensure_ascii=False)
        print(f"[已归档] 质量回归报告 -> {out_json}")


def main() -> None:
    parser = argparse.ArgumentParser(description="誉天开放平台 24 题确定性质量回归验收")  # 定义命令行参数
    parser.add_argument("--url", required=True, help="推理服务地址")
    parser.add_argument("--model", required=True, help="上游模型名")
    parser.add_argument("--label", default="Eval", help="实验标签")
    parser.add_argument("--out-json", default="", help="可选：JSON 输出路径")
    args = parser.parse_args()  # 解析入参
    asyncio.run(evaluate(args.url, args.model, args.label, args.out_json))  # 启动异步评测流程


if __name__ == "__main__":
    main()  # 脚本直接运行入口
