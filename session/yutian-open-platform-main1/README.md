<div align="center">

# 誉天开放平台 · Yutian Open Platform

**面向企业私有化与信创合规场景的异构多集群大模型 API 开放平台**

统一纳管 **8 × NVIDIA L40S** 与 **4 × 华为昇腾 910B1（共 12 张异构加速卡）**，完整实现「算力底座调优 → 商业化 API 开放平台 → 前缀缓存折价计费 → 跨集群智能路由与容灾」全栈工程闭环。

<p>
  <img alt="Python" src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" />
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-Async%20Gateway-009688?style=flat-square&logo=fastapi&logoColor=white" />
  <img alt="Frontend" src="https://img.shields.io/badge/Frontend-React%2018%20%2B%20Vite%20%2B%20Tailwind-61DAFB?style=flat-square&logo=react&logoColor=111827" />
  <img alt="vLLM" src="https://img.shields.io/badge/vLLM-0.31.0-4F46E5?style=flat-square" />
  <img alt="SGLang" src="https://img.shields.io/badge/SGLang-0.5.22%20Radix-7C3AED?style=flat-square" />
  <img alt="Ascend" src="https://img.shields.io/badge/Ascend%20910B1-MindIE%202.3-DC2626?style=flat-square" />
  <img alt="OpenAI Compatible" src="https://img.shields.io/badge/API-OpenAI%20Compatible-10B981?style=flat-square" />
  <img alt="E2E Tests" src="https://img.shields.io/badge/E2E%20Acceptance-6%2F6%20Passing-16A34A?style=flat-square" />
  <img alt="12-GPU Prod" src="https://img.shields.io/badge/12%E5%8D%A1%E5%BC%82%E6%9E%84%E5%90%88%E4%BD%93-8%2F8%20Verified-059669?style=flat-square" />
</p>

<p>
  <a href="#一系统架构全景">架构全景</a> ·
  <a href="#二核心工程特性">核心特性</a> ·
  <a href="#三模型目录算力拓扑与计费体系">模型与定价</a> ·
  <a href="#四实测性能与验收基线">实测基线</a> ·
  <a href="#五快速上手零卡-30-秒体验">快速上手</a> ·
  <a href="#六配套-52x-系列实战讲义">配套讲义</a> ·
  <a href="#八生产部署与跨集群互联">生产部署</a>
</p>

</div>

---

## 一、系统架构全景

誉天开放平台参考 **DeepSeek 开放平台** 的商业形态与开发者体验，按企业真实团队分工将系统解耦为 **异构推理底座（Infra）** 与 **商业化开放平台（Platform）** 两大层：底层推理引擎一律收敛在 `127.0.0.1` 回环与加密 SSH 隧道内，对外由 FastAPI 网关通过单一端口（默认 `:9001`）统一提供 Web 控制台与 OpenAI 兼容 API。

```mermaid
flowchart TB
    subgraph Client["外部开发者与业务应用"]
        WEB["Web 浏览器访问控制台<br/>预置 React/Vite 静态前端 dist/（零 Node 依赖）"]
        SDK["OpenAI Python SDK / cURL / Agent 框架<br/>Authorization: Bearer sk-yt-xxxx"]
    end

    subgraph Platform["誉天开放平台（FastAPI Async · 单口统一对外 :9001）"]
        subgraph CP["商业控制面 Control Plane"]
            AUTH["账户中心<br/>bcrypt + JWT 鉴权"]
            KYC["合规实名门禁<br/>GB 11643-1999 模 11 校验"]
            WALLET["资金与账本<br/>Decimal(14,6) 幂等充值"]
            KEYS["API Key 全生命周期<br/>SHA-256 哈希 · 单 Key 限额"]
        end

        subgraph DP["异构网关数据面 Data Plane（OpenAI 兼容）"]
            PROXY["统一代理入口<br/>/v1/chat/completions · /v1/embeddings · /v1/rerank"]
            RL["双后端滑动窗口限流<br/>Memory / Redis RPM + TPM"]
            BILL["两阶段原子计费引擎<br/>预冻结 → 缓存折价实结 → asyncio.shield 断连退差"]
            ROUTER["5 级异构智能路由<br/>信创锁定 · 超长升级 · 前缀哈希 · 主动探活降级"]
        end

        DB[("SQLite WAL / PostgreSQL 16<br/>7 张核心业务与复式账本表")]
        CACHE[("内存状态 / Redis 7<br/>滑动限流窗 · 节点健康表")]
    end

    subgraph Infra["12 卡异构推理底座（仅绑定 127.0.0.1 + 跨集群 SSH 加密隧道）"]
        subgraph NV["NVIDIA L40S 集群（8 × 46 GB GDDR6 · 原生 FP8）"]
            NV_CHAT["通用问答双活池 · 4×L40S (2×TP2)<br/>Qwen3.8-27B FP8 · vLLM 0.31 (:8001/:8002)"]
            NV_RAG["长文本 RAG 专享池 · 2×L40S (TP2)<br/>Qwen3.8-27B FP8 · SGLang Radix FCFS (:8003)"]
            NV_AUX["RAG 检索底座 · 1×L40S (0.44+0.44 串行双启)<br/>Embed-8B (:8004) + Rerank-8B (:8005)"]
            NV_FLASH["极速低价与兜底池 · 1×L40S<br/>Qwen3-8B FP8 · vLLM 0.31 (:8006)"]
        end

        subgraph ASC["华为昇腾 910B1 集群（4 × 64 GB HBM2e · HCCS · SSH 隧道）"]
            ASC_MOE["国产百亿 MoE 深度思考池 · 4×910B1 (2×TP2)<br/>Qwen3-30B-A3B · MindIE 2.3 ATB 静态图 (:8101/:8102)"]
        end
    end

    WEB --> CP
    WEB -->|在线 Playground| PROXY
    SDK --> PROXY
    CP --> DB
    PROXY --> RL --> BILL --> ROUTER
    RL <--> CACHE
    BILL <--> DB
    ROUTER <--> CACHE
    ROUTER -->|通用低延迟| NV_CHAT
    ROUTER -->|16K+ 长文 RAG / 检索| NV_RAG & NV_AUX
    ROUTER -->|极速档 / 故障降级| NV_FLASH
    ROUTER -->|思考流 / 信创锁定| ASC_MOE
```

---

## 二、核心工程特性

| 维度 | 核心能力与工程实现要点 |
|---|---|
| **完整商业合规闭环** | 注册自动初始化零余额钱包 → **GB 11643-1999 18 位身份证国标校验**与防多号重复绑定（仅落脱敏串与 SHA-256 哈希）→ 未实名拦截充值与建 Key（`403 KYC_REQUIRED`）→ 未充值拦截申领 Key（`402 RECHARGE_REQUIRED`）→ 192-bit 熵 `sk-yt-` 明文仅展示一次。 |
| **金融级资金账本与折价计费** | 7 张核心表全程采用 `Numeric(14, 6)` + `Decimal` 微元精度；充值回调原子条件更新严格幂等；推理前预冻结防并发抢扣负余额；实时读取上游 `usage.prompt_tokens_details.cached_tokens` 执行 **1/4～1/8 前缀缓存折价计费**；客户端中途断连通过 `asyncio.create_task` + `asyncio.shield` 独立协程落库退差，杜绝僵尸 `frozen_balance`。 |
| **5 级异构智能路由与容灾** | ① `X-Yutian-Policy: domestic-only` 强制锁定昇腾 910B1 绝不跨池溢出；② `auto-scene` 对 >16K 超长输入自动升级至 SGLang 长文 RAG 池；③ 虚拟模型主池映射；④ 有界负载前缀一致性哈希（Bounded-Load Consistent Hashing）提升多副本 KV 命中率；⑤ 5 秒周期主动探活 + 实时被动熔断，主池不可用无缝切流备援池并回传 `X-Yutian-Fallback: true`。 |
| **100% OpenAI 协议兼容** | 完整覆盖 `/v1/models`、`/v1/chat/completions`（SSE 流式/非流式 + 昇腾 `reasoning_content` 深度思考透传）、`/v1/embeddings` 与 `/v1/rerank`；官方 `openai` Python SDK 仅替换 `base_url` 与 `api_key` 即可直连；响应头透出 10 项 `X-Yutian-*` 实时路由与计费遥测字段。 |
| **零 Node 预构建前端控制台** | 内置复刻 DeepSeek 开放平台风格的 7 大页面（登录注册、用量总览、API Keys、带实时路由与计费观测仪的 Playground、实名认证、充值与 UTF-8-BOM CSV 账单、集群拓扑与动态 SDK 文档），预编译产物 `frontend/dist/` 由 FastAPI 直接静态托管，clone 后无需 Node.js 开箱即用。 |
| **双轨运行与跨集群安全打通** | 支持“零依赖 SQLite WAL + 内存限流 + 8 端口双集群模拟器”30 秒本地启动，以及“PostgreSQL 16 行级锁 + Redis 7 分布式限流 + 12 卡真机”生产模式；配套保活重连 SSH `-L` 加密隧道（`infra/tunnel_bridge.sh`）无侵入打通无公网 HTTP 端口的云端昇腾容器。 |

---

## 三、模型目录、算力拓扑与计费体系

对外统一暴露 6 个虚拟模型（单价单位：**元 / 百万 Token**），复刻前缀缓存命中折价激励机制：

| 虚拟模型 ID | 物理算力底座与部署拓扑 | 底层模型与引擎 | 未命中输入 | 缓存命中折价 | 输出单价 | 上下文 | 业务定位与降级策略 |
|---|---|---|---:|---:|---:|---:|---|
| `yutian-chat` | `4 × L40S`（2 组 `TP=2`） | `Qwen3.8-27B FP8` · `vLLM 0.31` | ¥1.50 | **¥0.35** | ¥4.00 | 32K | 通用问答主池（阶段 1B 已实测；故障降级至 `yutian-flash`） |
| `yutian-rag-long` | `2 × L40S`（1 组 `TP=2`） | `Qwen3.8-27B FP8` · `SGLang Radix FCFS` | ¥2.00 | **¥0.25（1/8 价）** | ¥5.00 | 128K | 长文本知识库专享池（阶段 1B 已实测；支持 `auto-scene` 升级） |
| `yutian-reasoner` | `4 × 昇腾 910B1`（`2 × TP=2`） | `Qwen3-30B-A3B` · `MindIE 2.3` | ¥1.80 | **¥0.45** | ¥5.50 | 32K | 百亿 MoE 深度思考与信创专线（阶段 1C 已实测 · 3,112 t/s） |
| `yutian-flash` | `1 × L40S`（GPU 7） | `Qwen3-8B FP8` · `vLLM 0.31` | ¥0.40 | **¥0.10** | ¥1.20 | 32K | 极速轻量档与通用池故障兜底（阶段 1A 已实测） |
| `yutian-embed` | `1 × L40S`（GPU 6 · `0.44`） | `Qwen3-Embedding-8B` · `vLLM Pooling` | ¥0.15 | ¥0.15 | ¥0.00 | 8K | 4096 维向量检索底座（阶段 1A 已实测） |
| `yutian-rerank` | `1 × L40S`（GPU 6 · `0.44`） | `Qwen3-Reranker-8B` · `vLLM Pooling` | ¥0.20 | ¥0.20 | ¥0.00 | 8K | 文档相关性精排重打分（阶段 1A 已实测） |

---

## 四、实测性能与验收基线

本项目严格遵循**“零卡写完测通 → 小卡分批实测即关 → 短时 12 卡合体交付”**的控费路线，所有已完成的阶段均留存完整自动化测试与原始 JSON 压测记录。

### 4.1 阶段 0（全栈网关与前端验收）— 已完成

- **端到端自动化验收**（`pytest -v backend/tests/test_e2e_acceptance.py`）：**6/6 全部通过（2.61s）**，覆盖 KYC 国标拦截、5 路并发幂等充值、20 路并发抢扣零负余额与账本守恒、RAG 前缀缓存 1/8 折价与异构路由、故障注入熔断降级与信创隔离、官方 `openai` SDK 流式调用及断连结算 `frozen_balance == 0`。
- **真实浏览器全页面交互验收**：0 Console 报错，实测登录、签发 Key、Playground 昇腾思考流遥测与扣费、账单回写与 8/8 节点探活全部通过。
- **持久化云容器公网部署**：`backend/serve_gateway.sh` 监听 `0.0.0.0:9001` 单口对外实测验通（独立 `.venv` 仅占 `159 MB`，零 GPU 显存占用）。

### 4.2 阶段 1A（单卡 NVIDIA L40S 真机实测）— 已完成

原始压测 JSON 已全部归档至 [`infra/benchmark/results/stage1a/`](./infra/benchmark/results/stage1a/)（13 份）：

| 实测场景 | 核心实测指标 | 沉淀进正式脚本的关键排坑与锁定参数 |
|---|---|---|
| **`yutian-flash`（FP8 vs BF16）** | 权重 `15.27 → 8.90 GiB`（**-41.7%**）；KV 扩容至 `28.19 GiB`（205K tok）；单流速度 `46.1 → 80.0 t/s`（**1.74×**）；C=64 吞吐 `3,526~3,864 t/s`；极限 C=128 达 **`5,411.7 t/s`**；24 题质量回归 `20/24` vs BF16 `21/24` | 发现 `vLLM 0.31` 默认关闭 `prompt_tokens_details`；补全 `--enable-prompt-tokens-details --enable-force-include-usage` 后，6.9K 文档复用提速 **`21.62×`** 且准确上报 `cached_tokens = [6976, 6960, ...]`；按开环 Goodput 拐点锁定 `max_inflight = 96` |
| **同卡双启 `Embed-8B + Rerank-8B`** | 稳态显存 `20,470 + 20,538 = 41,022 / 46,068 MiB`（余量 5 GB，零 OOM）；独立 Embed **`167.4 req/s`**（4096 维）；同卡混合并发（100 Embed + 100 Rerank 同时压）：Embed **`90.7 r/s`** + Rerank **`239.1 r/s`**（`956 doc-pairs/s`，P99 `404.6 ms`） | 升级为 `vLLM 0.31` `--runner pooling --convert embed/classify`；排查并修复 `Qwen3-Reranker-8B` 缺失 `--chat-template chat_template.jinja` 导致的打分倒挂（区分度从 `0.489 vs 0.635` 倒挂恢复至 **`0.970 vs 1.05e-5`**）；在 8 卡生产脚本中将 GPU 6 改为串行拉起彻底消除冷启动竞态 OOM，并内置启动后语义自检 |

### 4.3 阶段 1B（四卡 NVIDIA L40S 真机实测）— 已完成

原始压测 JSON 已全部归档至 [`infra/benchmark/results/stage1b/`](./infra/benchmark/results/stage1b/)（16 份），所有锁定参数已同步回写至 `serve_4gpu_pools.sh`、`serve_8gpu_prod.sh` 与 `clusters.prod_12gpu.yaml`：

| 实测场景 | 核心实测指标 | 沉淀进正式脚本与网关配置的关键结论 |
|---|---|---|
| **`yutian-chat` 主池（`GPU 0,1` · `vLLM 0.31 TP=2`）** | 权重 `14.28 GiB/卡`（`--language-model-only`），KV `23.37 GiB/卡`（`666,282 tok`，Mamba 块对齐 `784 tok`）；Chunked Prefill 正交对照中 **`512`** 档将突发长文干扰下的 ITL P99 从 `1,330.52 ms`（`8192`）直降 **10.8×** 至 **`123.63 ms`**；`C=32` `921.9 t/s`（ITL P99 `71.37 ms`），`C=64` 达 **`1,296.3 t/s`**；开环 `12 r/s` 100% 达标；15K 前缀复用提速 **`38.5×`**；24 题质量回归 **`24/24（100%）`** | 发现绝对路径启动缺少 Conda `bin/ninja` 导致 FlashInfer JIT 崩溃，所有启动脚本统一注入环境 `bin` 到 `PATH` 并给 `wait_health` 增加 PID 存活快败检测；正式池锁定 `--max-num-batched-tokens 512` 与网关背压上限 `max_inflight = 48` |
| **`yutian-rag-long` 专享池（`GPU 2,3` · `SGLang 0.5.22 TP=2`）** | `UnifiedRadixCache` 分配 `398,248` Full KV + `150` Mamba 槽（`10.83 GB/卡`）；6 文档 × 4 路（24 并发）多文档 RAG 实测 **`fcfs`（`8.48s` / `73.6%` 命中）显著胜过 `lpm`（`12.71s` / `58.1%`）与 `vLLM`（`14.57s` / `62.8%`）**；15K/30K 单文档复用提速 **`36.04×` / `38.10×`**（30K 命中 `30,144` tok = `99.86%`）；受 Mamba 状态槽限制引擎自动设 `max_running_requests = 30`；24 题质量回归 **`24/24（100%）`** | 实测确认 `SGLang 0.5.22` 对 `Qwen3_5ForConditionalGeneration` 不允许 `--language-model-only`，且图捕获参数更名为 `--cuda-graph-max-bs-decode 128`；正式 RAG 池切换为 `--schedule-policy fcfs`，网关精确锁定 `max_inflight = 28` 防止 30 并发外排队雪崩，`stop_all` 补全 `pkill -f "[s]glang::"` 彻底释放子进程显存 |
| **四卡双池 + `:9001` 公网网关实机联调** | 双池 4 卡并行稳态运行，经外部公网 `:9001` 端口全链路打通：`yutian-chat` 命中 `vLLM` 实扣 `¥0.000239`；`yutian-rag-long` 10.6K 知识库两轮对话实扣由 `¥0.021612` 降至 **`¥0.003020`**（单次缓存折价立省 **`¥0.018592`**，降本 **7.16×**）；`auto-scene` 26K 长输入自动从 `vLLM` 升级路由至 `SGLang`；官方 `openai` SDK 流式正常；账本守恒零漂移、`frozen_balance = 0.000000` | 在真实四卡双引擎集群上完成「前缀缓存上报 → 1/8 折价结算 → 跨引擎自动升级 → 复式账本守恒」全链路实机闭环验证 |

### 4.4 阶段 1C（四卡华为昇腾 910B1 真机实测）— 已完成

原始压测 JSON 已全部归档至 [`infra/benchmark/results/stage1c/`](./infra/benchmark/results/stage1c/)（14 份），所有锁定参数已同步沉淀至 `serve_4npu_moe_mindie.sh`、`quant_qwen3_moe_w8a8.py`、`serve_4npu_moe_vllm.sh`、`tunnel_bridge.sh` 与 `clusters.prod_12gpu.yaml`：

| 实测场景 | 核心实测指标 | 沉淀进正式脚本与网关配置的关键结论 |
|---|---|---|
| **4 卡全互联 HCCS 体检（`hccl_4npu_check.py`）** | 64 MB AllReduce 达 **`52.32 GB/s`**（`1.924 ms`），MoE All-to-All 达 **`47.94 GB/s`**（`1.050 ms`），8 KB 延迟 `0.158 ms`；为双卡 `18.32 GB/s` 的 **2.86×** | 验证 4×910B1 全互联 HCCS 物理链路无退化，可并行跑满每卡 3 条高速通道 |
| **`MindIE 2.3` `TP=4` vs `2×TP=2` 双活（BF16）** | 单副本 `TP=2` 达 `46.0 t/s`（C=1）/ `1,577.5 t/s`（C=64）；**`2×TP=2` 双活整机在 `C=64` 达 `2,190.3 t/s`（ITL P99 `45.02 ms`），`C=128` 达 `3,112.4 t/s`（ITL P99 `67.78 ms`）**，为 `TP=4`（`1,671.6 t/s`）的 **1.86×**；8K 前缀复用 **`5.01×`** 并原生上报 `cached_tokens=8064`；24 题质量 `22/24` | 排查并根治 `maxPrefillTokens >= maxInputTokenLen` 校验与同机双活 `liblcal.so` 跨实例误配对：通过独立 `MIES_INSTALL_PATH`、5 组端口与 **`LCAL_COMM_ID=127.0.0.1:10068/10069`** 实现双活并行冷启；校准 `max_inflight=48` 与 `32K` 上下文 |
| **`msModelSlim` `W8A8_DYNAMIC` 量化 & `vllm-ascend` 横评** | 权重 `57 → 30 GB`（单卡 HBM **`29.21 → 15.67 GB`，-46.4%**），单副本 KV 池从 `355K` 扩至 **`665K tok`（+87.1%，4 卡 `1.33M`）**；24 题质量 **`23/24（95.8%）`** 零退化；双活 `C=128` 达 `2,973.3 t/s`；同卡 `TP=2` 横评中 MindIE 2.3 领先开源 `vllm-ascend 0.11`（`443.3 t/s`）达 **3.56×～5.36×** 且原生回传 `cached_tokens` | 规避 128 专家稀疏路由 `act_method=3` 漏激活崩溃，改用 `act_method=1` + `calib_data=[]` 免校准量化（保护 48 层 `mlp.gate` 与 `lm_head`）并在 `config.json` 双写 `quantize`/`attn_quantize="w8a8_dynamic"` |
| **SSH 加密隧道 + 双活容灾 + `domestic-only` 实机验收** | `tunnel_bridge.sh` 稳定映射本地 `:8101/:8102` 探活两副本；6.9K 信创长文 Turn 1 `¥0.012689` → Turn 2 **`¥0.003558`**（1/4 折价立省 **`¥0.009158`**）；停副本 B 后连续 3 笔请求 100% 无感切流副本 A；全停后 `domestic-only` 严格返回 `503` 绝不溢出；账本守恒 `frozen_balance=0.0` | 在 `tunnel_bridge.sh` 中补全 `-o UserKnownHostsFile=/dev/null`，根治云端昇腾重建指纹变更触发 OpenSSH 静默禁用端口转发的线上隐坑 |

### 4.5 阶段 2（8×L40S + 4×华为昇腾 910B1 十二卡终极合体）— 已完成

原始全链路验收、峰值优化前后 A/B 对照与混沌演练 JSON 已全部归档至 [`infra/benchmark/results/stage2/`](./infra/benchmark/results/stage2/)（4 份，全项目累计 **47 份真机实测 JSON 证据**）：

| 实测场景 | 核心实测指标 | 沉淀进生产代码的关键加固 |
|---|---|---|
| **12 卡 6 池 8 副本合体冷启与显存账本** | 8×L40S（双 NUMA 4+4 `PIX` 拓扑）162s 全 6 实例就绪并通过语义自检（Reranker `0.9682 vs 0.000010`）；4×910B1 `dual_tp2_w8a8` 405s 冷盘双活就绪；12 卡总显存占用 `527.6 / 615.9 GiB` 零 OOM；8×L40S 经 SSH 隧道跨云探活 910B1 仅 **`61～65 ms`** | `tunnel_bridge.sh` 升级纯 Bash `/dev/tcp` 端口探测兼容精简容器；`serve_4npu_moe_mindie.sh` 冷启动等待扩至 `600 s` |
| **全链路验收 + 72 路全池混跑（`stage2_acceptance.py`）** | Part A/B/C 全 6 模型、5 级路由与官方 `openai` SDK 100% 通过（16K SGLang 提速 **13.6×** 直省 **87.1%** 成本、`auto-scene` 25K 自动升池、Rerank `0.9992 vs 0.000001`）；72 路同时压满 12 卡在 `20.76 s` 内完成 **`360/360`（0 错误）**，双活精准 `32:32` 均衡，全局缓存命中 **`81.6%`**，实扣 `¥0.426866` / 缓存直省 **`¥0.682924`**（3.85 折），账本误差 `0.0` | `openai_proxy.py` 升级为 **先原子结算落盘、再吐 `[DONE]` 哨兵**（消灭微秒级冻结残影，实现流式读后即见强一致） |
| **216 路峰值压测与高并发加固 A/B 对照** | 加固前 64 路跨云隧道并发触发 `3s` 探活超时误熔断（59 笔 503）；加固后复测 **`432/432`（100.0%，0 错误）**，跨云昇腾吞吐 **+31.7%**（TTFT P50 **-34.1%**），四池并行峰值聚合吞吐达 **`4,400.4 tok/s`**，复式账本 `frozen=0.0 / diff=0.0` | `router_engine.py` 探活调优为 `read=6s/connect=2s` 并对 `inflight > 0` 节点豁免读超时误熔断；`openai_proxy.py` 引入全局 `400` 并发 Keep-Alive 连接池 |
| **四阶段混沌容灾演练 + 公网浏览器联调** | 双集群单副本（`:8002` + `:8102`）强杀零中断切流；`nv-chat-pool` 全挂自动降级 `nv-flash-pool`（`Fallback=true`）；`tunnel_bridge.sh stop` 拔网线后 `default` 跨集群降级 N 卡、`domestic-only` 严守 **`HTTP 503`** 且零扣费；重连隧道后 `8/8` 自动自愈回流；公网浏览器实测总览、8/8 拓扑与 Playground 昇腾流式（TTFT `202 ms`）全通 | 修复前端 `ApiKeysPage.tsx` / `ClustersDocsPage.tsx` 在 HTTP 非安全上下文下剪贴板复制降级兼容并重编 `frontend/dist` |

---

## 五、快速上手（零卡 30 秒体验）

无需 GPU/NPU、无需安装 PostgreSQL/Redis、无需安装 Node.js，仅需 **Python 3.11+** 即可在本机完整体验全平台：

```bash
# 1. 进入后端目录并创建独立 Python 虚拟环境
cd backend
python3 -m venv .venv
source .venv/bin/activate

# 2. 使用国内镜像安装精简后端依赖
pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
```

开启两个终端（均在 `backend/` 目录并激活 `.venv`）：

```bash
# 终端 A：启动单进程 8 端口异构双集群模拟器（6 个 L40S 节点 + 2 个昇腾 910B1 节点）
python mock_upstream.py
```

```bash
# 终端 B：启动誉天开放平台后端与预置前端控制台（默认 SQLite + 内存限流 + dev_mock 配置）
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

打开浏览器访问 **`http://127.0.0.1:8000`** 即可进入控制台：
- **一键体验账号**（已实名、预充 ¥50 余额）：`demo@yutian.ai` / `Demo123456`
- **管理员账号**：`admin@yutian.ai` / `Admin123456`
- **运行全部 6 项端到端自动化验收测试**（新开终端 C）：

```bash
# 在模拟上游与后端均运行的状态下执行全链路验收（预计耗时 ~3 秒）
cd backend && source .venv/bin/activate
pytest -v tests/test_e2e_acceptance.py
```

### OpenAI Python SDK 接入示例

```python
from openai import OpenAI

# 仅需将 base_url 指向誉天开放平台，100% 兼容官方 OpenAI SDK
client = OpenAI(
    base_url="http://127.0.0.1:8000/v1",  # 云端生产请替换为 http://<CLOUD_HOST>:<PORT_9001>/v1
    api_key="sk-yt-xxxxxxxxxxxxxxxxxxxx",  # 替换为在控制台签发的个人 API Key
)

# 1. 调用 NVIDIA L40S 通用问答主力池（超长输入携带 auto-scene 自动升级至 SGLang RAG 池）
resp = client.chat.completions.create(
    model="yutian-chat",
    messages=[{"role": "user", "content": "请简述 PagedAttention 与前缀缓存的协同原理"}],
    extra_headers={"X-Yutian-Policy": "auto-scene"},
)
print(resp.choices[0].message.content)

# 2. 调用华为昇腾 910B1 百亿 MoE 深度思考专线（domestic-only 强制信创锁定，绝不溢出 N 卡）
stream = client.chat.completions.create(
    model="yutian-reasoner",
    messages=[{"role": "user", "content": "对比 TP 与 EP 在 MoE 推理中的通信开销"}],
    extra_headers={"X-Yutian-Policy": "domestic-only"},
    stream=True,
)
for chunk in stream:
    delta = chunk.choices[0].delta
    if getattr(delta, "reasoning_content", None):
        print(delta.reasoning_content, end="", flush=True)
    if delta.content:
        print(delta.content, end="", flush=True)
```

---

## 六、配套 `52.x` 系列实战讲义

本仓库 [`doc/`](./doc/) 目录同步归档了完整可逐行复现的课程实战文档（正文全部代码与当前仓库脚本逐字对齐，并附带真实终端回显与避坑清单）：

| 文档编号 | 讲义标题与直达链接 | 对应阶段 | 状态 |
|---|---|---|---|
| **52.1** | [誉天开放平台：实验操作设计方案与实操步骤规划](./doc/52.1_誉天开放平台_实验操作设计方案与实操步骤规划.md) | 架构设计 | ✅ 已定稿 |
| **52.2** | [容量定价核算、数据库建模与商业控制面开发](./doc/52.2_誉天开放平台_容量定价核算与零卡全栈开发_后端数据建模与商业控制面.md) | 阶段 0（上 · 0 卡） | ✅ 已实测定稿 |
| **52.3** | [异构路由网关、缓存折价计费、前端集成与公网部署](./doc/52.3_誉天开放平台_零卡全栈开发_异构路由网关_折价计费与前端集成验收.md) | 阶段 0（下 · 0 卡） | ✅ 已实测定稿 |
| **52.4** | [单卡 L40S 极速兜底池与 RAG 检索底座部署调优](./doc/52.4_誉天开放平台_阶段1A_单卡L40S极速池与RAG检索底座部署调优.md) | 阶段 1A（1×L40S） | ✅ 已真机定稿 |
| **52.5** | [四卡 L40S 主力池 `Qwen3.8-27B`（vLLM 与 SGLang）正交调优](./doc/52.5_誉天开放平台_阶段1B_四卡L40S主力池vLLM与SGLang正交调优.md) | 阶段 1B（4×L40S） | ✅ 已真机定稿 |
| **52.6** | [四卡昇腾 910B1 百亿 MoE（`Qwen3-30B-A3B`）量化部署与跨集群隧道](./doc/52.6_誉天开放平台_阶段1C_四卡昇腾910B1百亿MoE量化部署与跨集群隧道.md) | 阶段 1C（4×910B1） | ✅ 已真机定稿 |
| **52.7** | [十二卡异构生产合体联调、混沌容灾与全链路验收](./doc/52.7_誉天开放平台_阶段2_十二卡异构生产合体联调与全链路验收.md) | 阶段 2（12 卡合体） | ✅ 已真机定稿 |

---

## 七、工程目录结构

```text
yutian-open-platform/
├── README.md                                  # 项目全景说明与快速上手指南
├── docker-compose.yml                         # 生产容器编排（PostgreSQL 16 + Redis 7 + 平台服务）
├── doc/                                       # 52.1 ~ 52.7 全套七册配套实战讲义同步备份
├── infra/                                     # 【第一部分】异构推理底座运维、量化、隧道与压测套件
│   ├── capacity_planner.py                    # 12 卡显存、KV 并发与每百万 Token 硬件成本核算
│   ├── tunnel_bridge.sh                       # 跨集群 SSH 加密隧道保活守护（/dev/tcp 零依赖探测）
│   ├── tunnel.env.example                     # SSH 隧道参数模板（不含敏感密钥）
│   ├── nvidia_l40s/                           # 1 卡 / 4 卡 / 8 卡 L40S 渐进式启动与语义自检脚本
│   ├── ascend_910b1/                          # 4 卡 910B1 HCCL 体检、MindIE 2.3 / vLLM 启动与 W8A8 量化
│   └── benchmark/                             # 压测套件、质量回归、12 卡全链路验收、混沌探针与 47 份真机 JSON
├── backend/                                   # 【第二部分】誉天开放平台异步后端（逐行中文注释）
│   ├── serve_gateway.sh                       # 云容器 :9001 单口常驻启停脚本（支持三套配置切换）
│   ├── mock_upstream.py                       # 零卡 8 端口异构双集群模拟器（含缓存命中与故障注入）
│   ├── configs/                               # clusters.{dev_mock,lab_small,prod_12gpu}.yaml
│   ├── app/                                   # models / security / services(billing,router,ratelimit,kyc) / routers
│   └── tests/test_e2e_acceptance.py           # 6 大商业与容灾链路端到端自动化验收套件
└── frontend/                                  # 【预置前端】React 18 + TypeScript + Vite + Tailwind
    ├── src/                                   # 7 大控制台页面完整源码（兼容公网 HTTP 剪贴板降级）
    └── dist/                                  # 预构建静态产物（由 FastAPI 直接挂载，零 Node 运行）
```

---

## 八、生产部署与跨集群互联

### 模式 A：持久化云容器单口常驻（推荐用于弹性扩缩容 N 卡容器）

在 N 卡容器内将网关常驻部署至固定公网映射端口 `:9001`，底层推理端口全部保持 `127.0.0.1` 不裸露公网：

```bash
# 1. 启动 8×L40S 全 4 池 6 实例（自动执行跨卡并行、GPU 6 串行防竞态与启动后语义自检）
bash infra/nvidia_l40s/serve_8gpu_prod.sh start

# 2. 在 4×昇腾 910B1 主机启动 MindIE 2.3 双活 W8A8 MoE 副本（监听 8101/8102，1.33M KV 容量）
bash infra/ascend_910b1/serve_4npu_moe_mindie.sh dual_tp2_w8a8

# 3. 在网关所在主机建立 SSH 加密隧道，将昇腾 8101/8102 安全映射至本地回环
cp infra/tunnel.env.example infra/tunnel.env
# 编辑 infra/tunnel.env 填入 SSH 连接信息与私钥路径后启动保活守护
bash infra/tunnel_bridge.sh start

# 4. 启动誉天开放平台生产网关（监听 0.0.0.0:9001，外部通过平台映射端口访问）
bash backend/serve_gateway.sh start prod_12gpu

# 5. 一键执行 12 卡全链路验收与 72 路全池异构混跑压测
python infra/benchmark/stage2_acceptance.py --base-url http://127.0.0.1:9001
```

### 模式 B：Docker Compose 生产集群（PostgreSQL 16 + Redis 7）

```bash
# 在支持 Docker 的独立网关服务器上拉起 PostgreSQL 行级锁 + Redis 分布式限流 + 平台全栈
CLUSTERS_CONFIG=configs/clusters.prod_12gpu.yaml docker compose up -d --build
```

---

<details>
<summary><strong>进阶说明：前端二次开发与本地热更新（仅定制页面时需要）</strong></summary>

常规后端教学、压测与部署**无需执行以下步骤**（仓库已内置最新编译好的 `frontend/dist/`）。如需二次开发或定制页面样式：

```bash
# 进入前端源码目录安装依赖（需 Node.js 18+）
cd frontend
npm install

# 启动本地热更新开发服务器（:5173 自动反向代理后端 :8000）
npm run dev

# 定制完成后重新生成静态产物至 frontend/dist/ 交由 FastAPI 托管
npm run build
```

</details>
