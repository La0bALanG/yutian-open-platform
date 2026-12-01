# 誉天开放平台（Yutian Open Platform）— 阶段二收官旗舰实战项目

复刻 **DeepSeek 开放平台** 商业形态的企业级大模型 API 开放平台，底层统一调度 **8 × NVIDIA L40S + 4 × 华为昇腾 910B1（共 12 卡）** 异构推理集群，完整覆盖：
- **第一部分（Infra 推理底座）**：12 卡显存与定价核算、分批租卡（1 卡 → 4 卡 → 8 卡 L40S + 4 卡 910B1）部署调优、`Qwen3.8-27B`（vLLM 通用池 + SGLang 长文本 RAG 池）与昇腾 `Qwen3-30B-A3B`（MindIE 2.3 静态图双活 + `msModelSlim` W8A8）、跨集群 SSH 加密隧道桥接与验收基线交付；
- **第二部分（Platform 商业网关）**：账户注册登录（JWT）、个人实名认证（GB 11643 校验码 + 门禁拦截）、模拟充值幂等入账、API Key 哈希管理与单 Key 额度控制、**OpenAI 兼容异构路由网关（缓存命中 1/4～1/8 折价计费、流式预冻结实结与断连取消、信创合规锁定、主动探活熔断降级）**，以及预编译好的现代化前端控制台（零 Node 环境开箱即用）。

> 完整设计方案与 `52.1`～`52.4` 系列分步实操讲义见 [doc/](./doc/) 目录：
> - [52.1 实验操作设计方案与实操步骤规划](./doc/52.1_誉天开放平台_实验操作设计方案与实操步骤规划.md)
> - [52.2 容量定价核算与零卡全栈开发（数据库与控制面）](./doc/52.2_誉天开放平台_容量定价核算与零卡全栈开发_后端数据建模与商业控制面.md)
> - [52.3 零卡全栈开发（异构路由网关、折价计费与公网部署）](./doc/52.3_誉天开放平台_零卡全栈开发_异构路由网关_折价计费与前端集成验收.md)
> - [52.4 阶段 1A：单卡 L40S 极速池与 RAG 检索底座部署调优](./doc/52.4_誉天开放平台_阶段1A_单卡L40S极速池与RAG检索底座部署调优.md)

---

## 一、快速启动（零卡本地完整体验模式，30 秒跑通全平台）

本模式无需 GPU/NPU、无需 PostgreSQL/Redis、无需 Node.js（预置前端 `frontend/dist/` 已提前打包完毕，由 FastAPI 自动静态托管）：

```bash
# 1. 创建 Python 3.11+ 虚拟环境并安装后端依赖
cd section_2_finall_project/backend
python3 -m venv .venv && source .venv/bin/activate
pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt

# 2. 终端 A：启动模拟异构双集群（单进程同时拉起 6 个 L40S 模拟节点 + 2 个昇腾 910B1 模拟节点）
python mock_upstream.py

# 3. 终端 B：启动誉天开放平台后端与预置前端（自动使用 SQLite + 内存限流 + dev_mock 配置）
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

打开浏览器访问 **`http://127.0.0.1:8000`** 即可进入「誉天开放平台」控制台：
- **一键体验账号**（已实名 + 初始 ¥50 余额）：`demo@yutian.ai` / `Demo123456`
- **管理员账号**：`admin@yutian.ai` / `Admin123456`
- 或点击「注册新账号」亲自走一遍 **注册 → 实名认证 → 模拟扫码充值 → 创建 API Key → 在线 Playground 调试（含长文档缓存折价与昇腾深度思考流）→ 模拟节点宕机自动降级** 全流程！

---

## 二、运行 7 大核心链路端到端自动化验收测试

在模拟上游与平台后端均运行的状态下执行：

```bash
cd section_2_finall_project/backend
pytest -v tests/test_e2e_acceptance.py
```

验收覆盖：实名认证 GB 11643 门禁、5 并发充值幂等、20 并发抢扣防负余额与账本守恒、长文档前缀缓存折价省钱、昇腾信创锁定与超长文本自动分流、主池双副本宕机自动降级、官方 `openai` Python SDK 流式调用及客户端断连退差归零。

---

## 三、生产模式部署（PostgreSQL + Redis + 12 卡真机集群）

```bash
# 1. 在 8×L40S 主机一键拉起全 4 池 6 实例（端口 8001~8006）
bash infra/nvidia_l40s/serve_8gpu_prod.sh start

# 2. 在 4×昇腾 910B1 主机一键拉起 MindIE 2.3 双活 MoE 副本（端口 8101~8102）
bash infra/ascend_910b1/serve_4npu_moe_mindie.sh dual_tp2

# 3. 在网关所在主机配置 SSH 加密隧道，安全映射昇腾容器端口至本地 127.0.0.1:8101/8102
cp infra/tunnel.env.example infra/tunnel.env
# 填入真实 SSH 密钥与主机信息后启动保活守护
bash infra/tunnel_bridge.sh start

# 4. 使用 Docker Compose 拉起生产级 PostgreSQL 16 + Redis 7 + 誉天开放平台
CLUSTERS_CONFIG=configs/clusters.prod_12gpu.yaml docker compose up -d --build
```

---

## 四、前端二次开发（可选，仅定制页面时需要）

讲课与后端集成时**无需执行此步**（已预编译 `frontend/dist/`）。如需二次定制页面：

```bash
cd section_2_finall_project/frontend
npm install
npm run dev      # 本地热更新开发 (:5173 自动代理后端 :8000)
npm run build    # 重新生成静态产物至 frontend/dist/
```
