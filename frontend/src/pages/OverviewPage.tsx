import React, { useEffect, useState } from 'react'
import { AlertTriangle, ArrowRight, Coins, Cpu, Gauge, PiggyBank, RefreshCw, Sparkles } from 'lucide-react'
import { apiFetch, UserInfo, WalletInfo } from '../api'

interface UsageSummary {
  days: number
  kpi: {
    total_requests: number
    success_requests: number
    prompt_tokens: number
    cached_tokens: number
    completion_tokens: number
    total_tokens: number
    cache_hit_ratio_pct: number
    total_cost_cny: number
    total_saved_cny: number
    avg_ttft_ms: number
  }
  daily_series: Array<{ date: string; requests: number; prompt_tokens: number; cached_tokens: number; completion_tokens: number; cost_cny: number }>
  by_model: Array<{ model: string; requests: number; tokens: number; cost_cny: number; saved_cny: number }>
  by_cluster: Array<{ cluster: string; requests: number; tokens: number; cost_cny: number }>
}

interface Props {
  user: UserInfo
  wallet: WalletInfo | null
  onNavigate: (tab: string) => void
}

export const OverviewPage: React.FC<Props> = ({ user, wallet, onNavigate }) => {
  const [days, setDays] = useState(7)
  const [summary, setSummary] = useState<UsageSummary | null>(null)
  const [loading, setLoading] = useState(false)

  const load = async (d: number) => {
    setLoading(true)
    try {
      const res = await apiFetch<UsageSummary>(`/api/v1/usage/summary?days=${d}`)
      setSummary(res)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { load(days) }, [days])

  const totalClusterReqs = (summary?.by_cluster || []).reduce((acc, c) => acc + c.requests, 0) || 1
  const nvReqs = summary?.by_cluster.find((c) => c.cluster === 'nvidia-l40s')?.requests || 0
  const ascReqs = summary?.by_cluster.find((c) => c.cluster === 'ascend-910b1')?.requests || 0
  const nvPct = totalClusterReqs > 0 ? Math.round((nvReqs / totalClusterReqs) * 100) : 0
  const ascPct = totalClusterReqs > 0 ? Math.round((ascReqs / totalClusterReqs) * 100) : 0
  const maxDailyTok = Math.max(1, ...(summary?.daily_series || []).map((d) => d.prompt_tokens + d.completion_tokens))

  return (
    <div className="space-y-6">
      {/* 顶部合规引导横幅：严格体现“注册 → 实名 → 充值 → 申请 Key → 调用”全流程 */}
      {user.kyc_status !== 'verified' && (
        <div className="bg-amber-50 border border-amber-200 rounded-xl p-4 flex items-center justify-between gap-4">
          <div className="flex items-center gap-3">
            <AlertTriangle className="w-5 h-5 text-amber-600 shrink-0" />
            <div>
              <div className="text-sm font-semibold text-amber-900">您尚未完成个人身份实名认证</div>
              <div className="text-xs text-amber-700 mt-0.5">
                根据平台合规要求，完成实名认证并充值后即可申请 API Key 并调用 NVIDIA L40S 与华为昇腾 910B1 模型服务。
              </div>
            </div>
          </div>
          <button
            onClick={() => onNavigate('kyc')}
            className="px-3.5 py-2 bg-amber-600 hover:bg-amber-700 text-white text-xs font-medium rounded-lg shrink-0 flex items-center gap-1"
          >
            前往实名认证 <ArrowRight className="w-3.5 h-3.5" />
          </button>
        </div>
      )}

      {/* 页头 */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-bold text-slate-900">用量总览</h1>
          <p className="text-xs text-slate-500 mt-0.5">实时追踪异构集群调用量、前缀缓存命中节省与资金账本健康度</p>
        </div>
        <div className="flex items-center gap-2">
          {[7, 30].map((d) => (
            <button
              key={d}
              onClick={() => setDays(d)}
              className={`px-3 py-1.5 text-xs font-medium rounded-lg border transition ${
                days === d ? 'bg-brand-600 text-white border-brand-600' : 'bg-white text-slate-600 border-slate-200 hover:bg-slate-50'
              }`}
            >
              近 {d} 天
            </button>
          ))}
          <button
            onClick={() => load(days)}
            className="p-1.5 bg-white border border-slate-200 rounded-lg text-slate-600 hover:bg-slate-50"
            title="刷新统计"
          >
            <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
          </button>
        </div>
      </div>

      {/* 4 张核心 KPI 卡片 */}
      <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-4">
        <div className="bg-white rounded-xl border border-slate-200/80 p-5">
          <div className="flex items-center justify-between text-xs text-slate-500 mb-2">
            <span>可用余额（CNY）</span>
            <Coins className="w-4 h-4 text-brand-600" />
          </div>
          <div className="text-2xl font-bold text-slate-900">¥ {(wallet?.available_balance ?? 0).toFixed(4)}</div>
          <div className="mt-2 flex items-center justify-between text-xs text-slate-500">
            <span>冻结中：¥ {(wallet?.frozen_balance ?? 0).toFixed(4)}</span>
            <button onClick={() => onNavigate('billing')} className="text-brand-600 font-medium hover:underline">去充值</button>
          </div>
        </div>

        <div className="bg-white rounded-xl border border-slate-200/80 p-5">
          <div className="flex items-center justify-between text-xs text-slate-500 mb-2">
            <span>近 {days} 日消耗 / 缓存省钱</span>
            <PiggyBank className="w-4 h-4 text-emerald-600" />
          </div>
          <div className="text-2xl font-bold text-slate-900">¥ {(summary?.kpi.total_cost_cny ?? 0).toFixed(4)}</div>
          <div className="mt-2 text-xs text-emerald-600 font-medium">
            前缀缓存累计节省：¥ {(summary?.kpi.total_saved_cny ?? 0).toFixed(5)}
          </div>
        </div>

        <div className="bg-white rounded-xl border border-slate-200/80 p-5">
          <div className="flex items-center justify-between text-xs text-slate-500 mb-2">
            <span>总 Token 消耗与缓存命中率</span>
            <Sparkles className="w-4 h-4 text-indigo-500" />
          </div>
          <div className="text-2xl font-bold text-slate-900">{(summary?.kpi.total_tokens ?? 0).toLocaleString()}</div>
          <div className="mt-2 text-xs text-slate-500">
            命中缓存 <span className="font-semibold text-brand-600">{summary?.kpi.cache_hit_ratio_pct ?? 0}%</span>（{(summary?.kpi.cached_tokens ?? 0).toLocaleString()} tok）
          </div>
        </div>

        <div className="bg-white rounded-xl border border-slate-200/80 p-5">
          <div className="flex items-center justify-between text-xs text-slate-500 mb-2">
            <span>总请求数与平均首字延迟</span>
            <Gauge className="w-4 h-4 text-amber-500" />
          </div>
          <div className="text-2xl font-bold text-slate-900">{(summary?.kpi.total_requests ?? 0).toLocaleString()} 次</div>
          <div className="mt-2 text-xs text-slate-500">
            平均 TTFT：<span className="font-semibold text-slate-800">{summary?.kpi.avg_ttft_ms ?? 0} ms</span>
          </div>
        </div>
      </div>

      {/* 中部两列：每日 Token 柱状图 + 异构双集群流量占比 */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div className="lg:col-span-2 bg-white rounded-xl border border-slate-200/80 p-5">
          <div className="flex items-center justify-between mb-4">
            <h2 className="text-sm font-semibold text-slate-900">每日 Token 消耗趋势</h2>
            <span className="text-xs text-slate-400">按自然日聚合（蓝：输入+输出，绿：缓存命中）</span>
          </div>
          {summary && summary.daily_series.length > 0 ? (
            <div className="h-44 flex items-end gap-3 pt-4">
              {summary.daily_series.map((d) => {
                const tot = d.prompt_tokens + d.completion_tokens
                const hPct = Math.max(8, Math.round((tot / maxDailyTok) * 100))
                return (
                  <div key={d.date} className="flex-1 flex flex-col items-center gap-1.5 group">
                    <div className="text-[10px] text-slate-500 opacity-0 group-hover:opacity-100 transition">
                      {tot.toLocaleString()}
                    </div>
                    <div className="w-full max-w-[44px] bg-brand-100 rounded-t-md relative overflow-hidden" style={{ height: `${hPct}%` }}>
                      <div className="absolute inset-x-0 bottom-0 bg-brand-600 rounded-t-md" style={{ height: '100%' }} />
                    </div>
                    <div className="text-[10px] text-slate-500">{d.date.slice(5)}</div>
                  </div>
                )
              })}
            </div>
          ) : (
            <div className="h-44 flex flex-col items-center justify-center text-slate-400 text-xs gap-2">
              <span>暂无调用记录，去在线调试台发一条请求立刻生效</span>
              <button onClick={() => onNavigate('playground')} className="px-3 py-1.5 bg-brand-50 text-brand-600 rounded-lg font-medium hover:bg-brand-100">
                打开在线 Playground
              </button>
            </div>
          )}
        </div>

        <div className="bg-white rounded-xl border border-slate-200/80 p-5 flex flex-col justify-between">
          <div>
            <div className="flex items-center gap-2 mb-4">
              <Cpu className="w-4 h-4 text-brand-600" />
              <h2 className="text-sm font-semibold text-slate-900">异构双集群流量分布</h2>
            </div>
            <div className="space-y-4">
              <div>
                <div className="flex justify-between text-xs mb-1.5">
                  <span className="font-medium text-blue-700">NVIDIA L40S 集群（8 卡）</span>
                  <span className="text-slate-600">{nvReqs} 次（{nvPct}%）</span>
                </div>
                <div className="h-2.5 bg-slate-100 rounded-full overflow-hidden">
                  <div className="h-full bg-blue-600 rounded-full transition-all" style={{ width: `${nvPct}%` }} />
                </div>
              </div>
              <div>
                <div className="flex justify-between text-xs mb-1.5">
                  <span className="font-medium text-emerald-700">华为昇腾 910B1 集群（4 卡）</span>
                  <span className="text-slate-600">{ascReqs} 次（{ascPct}%）</span>
                </div>
                <div className="h-2.5 bg-slate-100 rounded-full overflow-hidden">
                  <div className="h-full bg-emerald-600 rounded-full transition-all" style={{ width: `${ascPct}%` }} />
                </div>
              </div>
            </div>
          </div>

          <div className="mt-6 pt-4 border-t border-slate-100 flex items-center justify-between text-xs">
            <span className="text-slate-500">想查看全部 12 卡节点实时健康度？</span>
            <button onClick={() => onNavigate('clusters')} className="text-brand-600 font-medium hover:underline">
              查看拓扑 →
            </button>
          </div>
        </div>
      </div>

      {/* 按虚拟模型汇总表 */}
      <div className="bg-white rounded-xl border border-slate-200/80 overflow-hidden">
        <div className="px-5 py-3.5 border-b border-slate-100 flex items-center justify-between">
          <h2 className="text-sm font-semibold text-slate-900">各模型消费明细</h2>
          <button onClick={() => onNavigate('billing')} className="text-xs text-brand-600 hover:underline">查看全部账单 →</button>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="bg-slate-50 text-slate-500">
              <tr>
                <th className="px-5 py-2.5 font-medium">对外虚拟模型</th>
                <th className="px-5 py-2.5 font-medium text-right">调用次数</th>
                <th className="px-5 py-2.5 font-medium text-right">总 Token</th>
                <th className="px-5 py-2.5 font-medium text-right">实扣金额（元）</th>
                <th className="px-5 py-2.5 font-medium text-right">缓存命中省钱（元）</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {(summary?.by_model || []).length === 0 ? (
                <tr><td colSpan={5} className="px-5 py-8 text-center text-slate-400">暂无数据</td></tr>
              ) : (
                summary!.by_model.map((m) => (
                  <tr key={m.model} className="hover:bg-slate-50/70">
                    <td className="px-5 py-3 font-mono font-medium text-slate-800">{m.model}</td>
                    <td className="px-5 py-3 text-right">{m.requests}</td>
                    <td className="px-5 py-3 text-right">{m.tokens.toLocaleString()}</td>
                    <td className="px-5 py-3 text-right font-medium text-slate-900">¥ {m.cost_cny.toFixed(6)}</td>
                    <td className="px-5 py-3 text-right font-medium text-emerald-600">¥ {m.saved_cny.toFixed(6)}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  )
}
