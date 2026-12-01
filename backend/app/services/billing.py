"""誉天开放平台 — 金融级资金账本与缓存折价计费引擎（预冻结 → 实结退差 → 异常全退）。"""
from contextlib import asynccontextmanager  # 统一封装 SQLite 互斥锁与 PG 行级锁的异步上下文管理器
from decimal import Decimal, ROUND_HALF_UP  # 精确十进制金额运算与财务标准四舍五入策略
from fastapi import HTTPException, status  # 抛出标准 HTTP 402/404/401/400 业务异常与状态码常量
from sqlalchemy import select  # 构造异步 ORM 查询语句
from sqlalchemy.ext.asyncio import AsyncSession  # 异步数据库会话类型注解

from ..config import settings  # 全局配置单例（区分 SQLite 课堂模式与 PG 生产模式）
from ..database import AsyncSessionLocal, sqlite_billing_lock  # 异步会话工厂与 SQLite 进程内互斥锁
from ..models import ApiKey, RechargeOrder, UsageLog, Wallet, WalletLedger, utcnow  # 资金、订单、密钥与用量模型

SIX_DP = Decimal("0.000001")  # 金额统一保留 6 位小数（精确到微元）
ONE_MILLION = Decimal("1000000")  # 按百万 Token 单价折算的分母


def quantize_cny(val: Decimal) -> Decimal:
    """将任意 Decimal 四舍五入规范为 6 位小数。"""
    return val.quantize(SIX_DP, rounding=ROUND_HALF_UP)  # 采用财务常规四舍五入，避免默认银行家舍入产生对账分歧


def calc_usage_cost(
    prompt_tokens: int,
    cached_tokens: int,
    completion_tokens: int,
    price_in: float,
    price_hit: float,
    price_out: float,
) -> tuple[Decimal, Decimal]:
    """按 DeepSeek 同口径计算（实际费用 cost_cny, 前缀缓存节省额 saved_cny）。"""
    p = max(0, int(prompt_tokens))  # 防御性清洗总输入 Token 数，避免负值
    c = min(p, max(0, int(cached_tokens)))  # 缓存命中数不可大于总输入数
    o = max(0, int(completion_tokens))  # 防御性清洗输出 Token 数，避免负值
    miss_tokens = p - c  # 未命中前缀缓存、需按全价计费的输入 Token 数

    p_in = Decimal(str(price_in))  # 先转字符串再构造 Decimal，规避二进制浮点精度漂移
    p_hit = Decimal(str(price_hit))  # 前缀缓存命中折价单价（元 / 百万 Token）
    p_out = Decimal(str(price_out))  # 输出生成单价（元 / 百万 Token）

    # 实付费用 = (未命中输入×全价 + 命中输入×缓存折价 + 输出×输出单价) / 1,000,000
    cost = (Decimal(miss_tokens) * p_in + Decimal(c) * p_hit + Decimal(o) * p_out) / ONE_MILLION
    # 缓存省钱额 = 命中输入数 × (全价 - 缓存折价，下限为 0) / 1,000,000
    saved = (Decimal(c) * max(Decimal("0"), p_in - p_hit)) / ONE_MILLION
    return quantize_cny(cost), quantize_cny(saved)  # 统一量化为 6 位小数返回


@asynccontextmanager
async def _billing_tx():
    """自适应事务上下文：SQLite 使用进程内互斥锁，PostgreSQL 使用数据库行级锁。"""
    if settings.is_sqlite:  # SQLite 不支持 SELECT ... FOR UPDATE 行锁，改用进程内异步互斥锁串行化写事务
        async with sqlite_billing_lock:  # 获取全局资金写锁，彻底杜绝并发抢扣竞态
            async with AsyncSessionLocal() as db:  # 创建独立短生命周期数据库会话
                yield db  # 将会话交给业务事务块使用，退出自动关闭归还连接
    else:  # PostgreSQL 生产环境无需全局锁，直接依赖细粒度行级排他锁支撑高并发
        async with AsyncSessionLocal() as db:  # 从连接池借出异步会话
            yield db  # 交由调用方配合 with_for_update() 执行行锁事务


async def _lock_wallet(db: AsyncSession, user_id: int) -> Wallet:
    """查询并锁定用户钱包行（PostgreSQL 加 FOR UPDATE 行级排他锁）。"""
    stmt = select(Wallet).where(Wallet.user_id == user_id)  # 按用户 ID 定位唯一钱包记录
    if not settings.is_sqlite:  # 生产 PG 模式下追加行级排他锁，阻塞同用户并发读写
        stmt = stmt.with_for_update()
    res = await db.execute(stmt)  # 执行查询并获取锁
    wallet = res.scalar_one_or_none()  # 提取唯一钱包对象或 None
    if wallet is None:  # 兜底懒初始化：若历史账号缺少钱包行则即时补建
        wallet = Wallet(user_id=user_id)  # 创建默认零余额钱包实例
        db.add(wallet)  # 纳入当前事务追踪
        await db.flush()  # 立即刷入事务生成主键但不提交，便于后续读写
    return wallet  # 返回受锁保护的钱包实体


async def pay_recharge_order_idempotent(order_no: str, user_id: int) -> tuple[RechargeOrder, bool]:
    """原子幂等支付充值订单，返回 (订单对象, 是否本次首次入账)。重复回调绝对不重复加钱！"""
    async with _billing_tx() as db:  # 进入原子资金事务，保证查单与入账不可分割
        stmt = select(RechargeOrder).where(RechargeOrder.order_no == order_no, RechargeOrder.user_id == user_id)  # 同时校验订单号与归属用户防越权
        if not settings.is_sqlite:  # PG 模式下锁定订单行，防止并发重复回调同时通过状态检查
            stmt = stmt.with_for_update()
        res = await db.execute(stmt)  # 执行加锁查单
        order = res.scalar_one_or_none()  # 获取订单实体
        if order is None:  # 订单不存在或不属于当前用户
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="充值订单不存在")
        if order.status == "paid":
            # 幂等保护：已支付订单直接返回，不重复累加钱包余额
            return order, False  # second=False 表示本次为重复回调而非首次入账
        if order.status != "pending":  # 拦截已取消、已过期等非待支付状态订单
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"订单状态不可支付：{order.status}")

        wallet = await _lock_wallet(db, user_id)  # 锁定该用户钱包行准备入账
        amt = quantize_cny(Decimal(str(order.amount)))  # 规范化充值金额到 6 位小数
        order.status = "paid"  # 原子流转订单状态为已支付
        order.paid_at = utcnow()  # 记录精确 UTC 支付完成时间
        wallet.available_balance = quantize_cny(Decimal(str(wallet.available_balance)) + amt)  # 累加可用余额
        wallet.total_recharged = quantize_cny(Decimal(str(wallet.total_recharged)) + amt)  # 累加历史总充值额（用于账本守恒校验）
        wallet.version += 1  # 递增钱包版本号便于并发审计

        # 写入不可篡改的充值资金流水，支持完整财务对账
        db.add(
            WalletLedger(
                user_id=user_id,  # 归属用户 ID
                ref_id=order_no,  # 关联业务单号（充值订单号）
                change_type="recharge",  # 流水类型：充值入账
                delta_available=amt,  # 可用余额正向变动
                delta_frozen=Decimal("0.000000"),  # 冻结余额无变动
                balance_after=wallet.available_balance,  # 入账后的可用余额快照
                remark=f"模拟渠道充值入账（{order.pay_channel}）",  # 渠道说明备注
            )
        )
        await db.commit()  # 订单状态、钱包余额与流水三者原子提交
        await db.refresh(order)  # 刷新订单对象以确保返回最新落库字段
        return order, True  # 返回订单及首次入账标记 True


async def freeze_for_request(
    user_id: int,
    api_key_id: int,
    request_id: str,
    est_prompt_tokens: int,
    max_completion_tokens: int,
    price_in: float,
    price_out: float,
) -> Decimal:
    """请求进入前原子校验余额与单 Key 限额，并冻结预估最大消耗金额，彻底杜绝并发抢扣负余额。"""
    # 按最保守口径（缓存命中为 0、输出打满 max_completion_tokens）计算最大可能消费额
    est_cost, _ = calc_usage_cost(est_prompt_tokens, 0, max_completion_tokens, price_in, price_in, price_out)
    # 设定极小下限 0.0001 元，避免极短请求预冻结为 0 绕过空余额拦截
    freeze_amt = max(Decimal("0.000100"), est_cost)

    async with _billing_tx() as db:  # 进入原子事务：查余额、验 Key 限额、划转冻结资金一步完成
        wallet = await _lock_wallet(db, user_id)  # 锁定用户钱包行防并发抢扣
        avail = Decimal(str(wallet.available_balance))  # 读取当前可用余额
        if avail < freeze_amt:  # 可用余额不足以覆盖本次预冻结额，立即拦截返回 402
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail={
                    "code": "INSUFFICIENT_BALANCE",
                    "message": f"账户可用余额不足（当前 ¥{avail:.4f}，本次预估需冻结 ¥{freeze_amt:.4f}），请先充值。",
                },
            )

        # 同步检查单 API Key 独立消费上限，防止子密钥泄露刷爆主账户
        key_stmt = select(ApiKey).where(ApiKey.id == api_key_id)  # 定位本次调用使用的 API Key 记录
        if not settings.is_sqlite:  # PG 模式下锁定该 Key 行，避免并发绕过单 Key 预算上限
            key_stmt = key_stmt.with_for_update()
        key_obj = (await db.execute(key_stmt)).scalar_one_or_none()  # 查询 Key 实体
        if key_obj is None or key_obj.status != "active":  # 再次确认 Key 未在请求间隙被禁用或吊销
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="API Key 已禁用或吊销")
        if key_obj.budget_limit_cny is not None:  # 若该 Key 配置了独立消费上限，则校验剩余预算
            rem = Decimal(str(key_obj.budget_limit_cny)) - Decimal(str(key_obj.spent_cny))  # 计算该 Key 剩余可用预算
            if rem < freeze_amt:  # 剩余预算不足以覆盖预冻结额，返回 402 拦截
                raise HTTPException(
                    status_code=status.HTTP_402_PAYMENT_REQUIRED,
                    detail={"code": "KEY_BUDGET_EXCEEDED", "message": "该 API Key 已达到设定的独立消费上限"},
                )

        wallet.available_balance = quantize_cny(avail - freeze_amt)  # 从可用余额划出预冻结资金
        wallet.frozen_balance = quantize_cny(Decimal(str(wallet.frozen_balance)) + freeze_amt)  # 等额转入冻结池，总额不变
        wallet.version += 1  # 递增版本号
        key_obj.last_used_at = utcnow()  # 刷新 API Key 最近活跃时间

        # 记录一笔预冻结资金流水（可用减、冻结增）
        db.add(
            WalletLedger(
                user_id=user_id,  # 归属用户 ID
                ref_id=request_id,  # 关联推理请求唯一 ID
                change_type="freeze",  # 流水类型：请求预冻结
                delta_available=-freeze_amt,  # 可用余额扣减额
                delta_frozen=freeze_amt,  # 冻结余额增加额
                balance_after=wallet.available_balance,  # 冻结后的可用余额快照
                remark="推理请求预冻结",  # 流水备注
            )
        )
        await db.commit()  # 原子提交预冻结结果，随后立即释放锁进入耗时的上游推理阶段
        return freeze_amt  # 返回实际冻结金额供结算或退冻阶段精准核销


async def settle_request(
    *,
    user_id: int,
    api_key_id: int,
    request_id: str,
    frozen_amt: Decimal,
    virtual_model: str,
    cluster_name: str,
    endpoint_id: str,
    scene_policy: str,
    is_fallback: bool,
    prompt_tokens: int,
    cached_tokens: int,
    completion_tokens: int,
    price_in: float,
    price_hit: float,
    price_out: float,
    ttft_ms: int,
    total_ms: int,
    status_code: int = 200,
    error_message: str | None = None,
) -> tuple[Decimal, Decimal]:
    """推理完成后原子结算：按实际缓存命中折价扣费、退回多余冻结额、更新 Key 消耗并写入对账日志。"""
    # 基于上游回传的精确 Token 明细（含前缀缓存命中数）核算真实费用与省钱额
    actual_cost, saved_cny = calc_usage_cost(
        prompt_tokens, cached_tokens, completion_tokens, price_in, price_hit, price_out
    )

    async with _billing_tx() as db:  # 进入原子结算事务
        wallet = await _lock_wallet(db, user_id)  # 锁定用户钱包行
        avail = Decimal(str(wallet.available_balance))  # 当前可用余额
        frozen = Decimal(str(wallet.frozen_balance))  # 当前冻结总额
        release_frozen = min(frozen, frozen_amt)  # 本次安全释放的冻结额，防止冻结余额扣成负数

        if actual_cost <= release_frozen:
            # 常见情况：预冻结充足，将多冻结的差额立刻退回可用余额
            refund_diff = quantize_cny(release_frozen - actual_cost)  # 多冻少花需退回用户的差额
            charged = actual_cost  # 实际扣除金额等于真实费用
            delta_avail = refund_diff  # 可用余额正向回补差额
        else:
            # 实际消耗高于预冻结（如未传 max_tokens），仅从可用余额补扣且严守不透支成负
            extra_needed = quantize_cny(actual_cost - release_frozen)  # 超出预冻结部分需额外补扣的金额
            extra_charged = min(avail, extra_needed)  # 补扣额以当前可用余额为上限，确保余额 >= 0
            charged = quantize_cny(release_frozen + extra_charged)  # 实际落袋总扣费 = 释放冻结额 + 补扣额
            delta_avail = -extra_charged  # 可用余额净变动为负补扣额

        wallet.frozen_balance = quantize_cny(frozen - release_frozen)  # 彻底核销本请求的冻结资金
        wallet.available_balance = quantize_cny(avail + delta_avail)  # 退回多冻差额或扣除补缴额
        wallet.total_spent = quantize_cny(Decimal(str(wallet.total_spent)) + charged)  # 累加账户历史总消费
        wallet.version += 1  # 递增版本号

        # 累加该 API Key 的实扣消耗
        key_obj = (await db.execute(select(ApiKey).where(ApiKey.id == api_key_id))).scalar_one_or_none()
        if key_obj is not None:  # Key 存在时同步更新其累计消费与最近使用时间
            key_obj.spent_cny = quantize_cny(Decimal(str(key_obj.spent_cny)) + charged)  # 计入单 Key 预算消耗
            key_obj.last_used_at = utcnow()  # 刷新最后活跃时间

        # 写入结算资金流水（与 pre-freeze 流水按 request_id 一一成对核销）
        db.add(
            WalletLedger(
                user_id=user_id,  # 归属用户 ID
                ref_id=request_id,  # 关联同一请求 ID
                change_type="settle",  # 流水类型：实结退差/补扣
                delta_available=delta_avail,  # 可用余额净变动（退差为正，补扣为负）
                delta_frozen=-release_frozen,  # 冻结池全额释放为负值
                balance_after=wallet.available_balance,  # 结算后最新可用余额
                remark=f"结算 {virtual_model} ({cluster_name}) in={prompt_tokens}/hit={cached_tokens}/out={completion_tokens}",  # 记录模型、集群与 Token 核销摘要
            )
        )
        # 写入逐笔推理调用与计费明细日志，供用量大盘与 CSV 账单导出使用
        db.add(
            UsageLog(
                request_id=request_id,  # 唯一请求追踪 ID
                user_id=user_id,  # 归属用户 ID
                api_key_id=api_key_id,  # 调用凭证 ID
                virtual_model=virtual_model,  # 对外虚拟模型名
                cluster_name=cluster_name,  # 实际承接的物理异构集群名
                endpoint_id=endpoint_id,  # 实际命中的物理副本 ID
                scene_policy=scene_policy,  # 生效的路由策略名
                is_fallback=is_fallback,  # 是否触发了主池故障跨池降级
                prompt_tokens=prompt_tokens,  # 实际输入 Token 总数
                cached_tokens=cached_tokens,  # 其中命中前缀缓存的 Token 数
                completion_tokens=completion_tokens,  # 实际生成输出 Token 数
                cost_cny=charged,  # 本笔实扣费用（元）
                saved_cny=saved_cny,  # 前缀缓存折价节省金额（元）
                ttft_ms=max(0, int(ttft_ms)),  # 首字延迟（毫秒，防负值）
                total_ms=max(0, int(total_ms)),  # 端到端总耗时（毫秒，防负值）
                status_code=status_code,  # 最终响应状态码
                error_message=error_message,  # 异常或中断说明（正常为 None）
            )
        )
        await db.commit()  # 钱包结算、Key 累加、资金流水与调用日志四者原子落库
        return charged, saved_cny  # 返回实扣费用与缓存节省额供响应头回显


async def refund_frozen(
    *,
    user_id: int,
    api_key_id: int,
    request_id: str,
    frozen_amt: Decimal,
    virtual_model: str,
    cluster_name: str,
    endpoint_id: str,
    scene_policy: str,
    status_code: int,
    error_message: str,
) -> None:
    """上游建连失败或 5xx 未产生有效输出时，全额解冻退回并记录失败日志。"""
    async with _billing_tx() as db:  # 进入原子退冻事务
        wallet = await _lock_wallet(db, user_id)  # 锁定用户钱包行
        release = min(Decimal(str(wallet.frozen_balance)), frozen_amt)  # 安全计算待解冻金额，防止冻结额变负
        wallet.frozen_balance = quantize_cny(Decimal(str(wallet.frozen_balance)) - release)  # 扣减冻结余额
        wallet.available_balance = quantize_cny(Decimal(str(wallet.available_balance)) + release)  # 等额退回可用余额，用户零损失
        wallet.version += 1  # 递增钱包版本号

        # 写入全额退冻流水，保持账本有借必有贷
        db.add(
            WalletLedger(
                user_id=user_id,  # 归属用户 ID
                ref_id=request_id,  # 关联失败请求 ID
                change_type="refund",  # 流水类型：异常全额退冻
                delta_available=release,  # 可用余额全额回退
                delta_frozen=-release,  # 冻结余额全额释放
                balance_after=wallet.available_balance,  # 退冻后可用余额快照
                remark=f"上游异常全额退冻 ({status_code})",  # 记录触发退冻的错误状态码
            )
        )
        # 写入 0 费用失败调用日志，便于用户与运维在控制台排查错误原因
        db.add(
            UsageLog(
                request_id=request_id,  # 请求追踪 ID
                user_id=user_id,  # 归属用户 ID
                api_key_id=api_key_id,  # 调用密钥 ID
                virtual_model=virtual_model,  # 请求的虚拟模型
                cluster_name=cluster_name,  # 目标物理集群
                endpoint_id=endpoint_id,  # 失败的物理副本 ID
                scene_policy=scene_policy,  # 生效的路由策略
                is_fallback=False,  # 失败未成功降级出结果
                prompt_tokens=0,  # 失败未计费，输入 Token 记 0
                cached_tokens=0,  # 缓存命中记 0
                completion_tokens=0,  # 输出记 0
                cost_cny=Decimal("0.000000"),  # 实扣费用为 0 元
                saved_cny=Decimal("0.000000"),  # 省钱额为 0 元
                ttft_ms=0,  # 首字延迟记 0
                total_ms=0,  # 总耗时记 0
                status_code=status_code,  # 记录真实错误状态码（如 502/503）
                error_message=error_message[:500],  # 截断错误详情至 500 字符防止撑爆字段长度
            )
        )
        await db.commit()  # 原子提交退冻资金变动与失败日志
