"""誉天开放平台（阶段 1C — 4×昇腾 910B1）：四卡 HCCS 互联 HCCL 集合通信体检脚本。
保存路径：section_2_finall_project/infra/ascend_910b1/hccl_4npu_check.py
运行命令：torchrun --nproc_per_node=4 hccl_4npu_check.py
"""
import os  # 读取 torchrun 注入的 LOCAL_RANK 环境变量
import torch  # 分配 NPU 张量并执行硬件事件同步计时
import torch_npu  # noqa: F401  # 注册华为昇腾 NPU 后端
import torch.distributed as dist  # 调用昇腾 HCCL 分布式集合通信原语


def bench_collective(op_name: str, fn, nbytes: int, world_size: int, iters: int) -> tuple[float, float]:
    """预热并精确测量集合通信单次平均耗时（ms）与等效物理链路总线带宽（GB/s）。"""
    for _ in range(5):  # 预热 5 轮消除首次 HCCL 建链抖动
        fn()
    torch.npu.synchronize()
    dist.barrier()  # 全部 4 张 910B1 对齐计时起点
    ev_s = torch.npu.Event(enable_timing=True)
    ev_e = torch.npu.Event(enable_timing=True)
    ev_s.record()
    for _ in range(iters):
        fn()
    ev_e.record()
    torch.npu.synchronize()
    avg_ms = ev_s.elapsed_time(ev_e) / iters  # 单次通信平均耗时（毫秒）
    alg_bw = (nbytes / 1e9) / (avg_ms / 1000.0)  # 算法带宽（GB/s）
    # AllReduce 总线系数 2*(N-1)/N；MoE 关键原语 All-to-All 总线系数 (N-1)/N
    factor = (2.0 * (world_size - 1) / world_size) if op_name == "AllReduce" else ((world_size - 1) / world_size)
    return avg_ms, alg_bw * factor


def main() -> None:
    """扫描 8 KB 到 128 MB 消息尺寸，验收 4 卡 HCCS AllReduce（TP）与 All-to-All（MoE EP）性能。"""
    local_rank = int(os.environ.get("LOCAL_RANK", "0"))  # 读取当前进程绑定的 NPU 卡号
    torch.npu.set_device(local_rank)  # 绑定物理 NPU 设备
    dist.init_process_group(backend="hccl")  # 初始化华为 HCCL 通信域
    rank = dist.get_rank()
    world_size = dist.get_world_size()
    device = torch.device(f"npu:{local_rank}")

    if rank == 0:
        dev_name = torch.npu.get_device_name(local_rank)
        print(f"=== 4×昇腾 910B1 HCCL 集合通信体检 | 设备: {world_size}x {dev_name} ===")
        print(f"{'消息大小':>10} | {'AllReduce延迟':>14} | {'AR总线带宽':>12} | {'All-to-All延迟':>14} | {'A2A总线带宽':>12}")
        print("-" * 74)

    # 覆盖单步 Decode 极小消息（8 KB）到长上下文与 MoE 令牌分发大消息（128 MB）
    for nbytes in [8 * 1024, 64 * 1024, 1024 * 1024, 16 * 1024 * 1024, 64 * 1024 * 1024, 128 * 1024 * 1024]:
        numel = nbytes // 2  # 使用 BF16 张量对齐真实模型激活精度
        buf = torch.ones(numel, dtype=torch.bfloat16, device=device)
        a2a_in = torch.ones(numel, dtype=torch.bfloat16, device=device)
        a2a_out = torch.empty_like(a2a_in)
        iters = 40 if nbytes <= 1024 * 1024 else 15

        ar_ms, ar_bw = bench_collective(
            "AllReduce", lambda: dist.all_reduce(buf, op=dist.ReduceOp.SUM), nbytes, world_size, iters
        )
        a2a_ms, a2a_bw = bench_collective(
            "All-to-All", lambda: dist.all_to_all_single(a2a_out, a2a_in), nbytes, world_size, iters
        )
        if rank == 0:
            tag = f"{nbytes // 1024} KB" if nbytes < 1024 * 1024 else f"{nbytes // (1024 * 1024)} MB"
            print(f"{tag:>10} | {ar_ms:>11.3f} ms | {ar_bw:>8.2f} GB/s | {a2a_ms:>11.3f} ms | {a2a_bw:>8.2f} GB/s")

    dist.destroy_process_group()  # 规范销毁 HCCL 通信域


if __name__ == "__main__":  # 脚本入口
    main()  # 运行 4 卡 HCCL 体检
