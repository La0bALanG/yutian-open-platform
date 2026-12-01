import React, { useEffect, useState } from 'react'
import { CheckCircle2, CreditCard, Download, QrCode, RefreshCw } from 'lucide-react'
import { apiFetch, getToken, WalletInfo } from '../api'

interface OrderItem {
  order_no: string
  amount: number
  pay_channel: string
  status: string
  created_at: string
  paid_at: string | null
}

interface LedgerItem {
  id: number
  ref_id: string
  change_type: string
  delta_available: number
  delta_frozen: number
  balance_after: number
  remark: string
  created_at: string
}

interface UsageLogItem {
  id: number
  request_id: string
  api_key_name: string
  virtual_model: string
  cluster_name: string
  endpoint_id: string
  is_fallback: boolean
  prompt_tokens: number
  cached_tokens: number
  completion_tokens: number
  cost_cny: number
  saved_cny: number
  ttft_ms: number
  total_ms: number
  status_code: number
  created_at: string
}

interface Props {
  wallet: WalletInfo | null
  onRefreshWallet: () => void
}

export const BillingPage: React.FC<Props> = ({ wallet, onRefreshWallet }) => {
  const [subTab, setSubTab] = useState<'logs' | 'ledger' | 'orders'>('logs')
  const [amount, setAmount] = useState(50)
  const [channel, setChannel] = useState<'alipay_sim' | 'wechat_sim'>('alipay_sim')
  const [pendingOrder, setPendingOrder] = useState<OrderItem | null>(null)
  const [orders, setOrders] = useState<OrderItem[]>([])
  const [ledger, setLedger] = useState<LedgerItem[]>([])
  const [logs, setLogs] = useState<UsageLogItem[]>([])
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')

  const loadAll = async () => {
    const [o, l, u] = await Promise.all([
      apiFetch<OrderItem[]>('/api/v1/wallet/orders'),
      apiFetch<LedgerItem[]>('/api/v1/wallet/ledger'),
      apiFetch<UsageLogItem[]>('/api/v1/usage/logs?limit=80'),
    ])
    setOrders(o)
    setLedger(l)
    setLogs(u)
  }

  useEffect(() => { loadAll() }, [])

  const startRecharge = async () => {
    setErr('')
    setMsg('')
    try {
      const ord = await apiFetch<OrderItem>('/api/v1/wallet/recharge', {
        method: 'POST',
        body: JSON.stringify({ amount, pay_channel: channel }),
      })
      setPendingOrder(ord)
    } catch (e) {
      setErr(e instanceof Error ? e.message : '下单失败')
    }
  }

  const confirmMockPay = async () => {
    if (!pendingOrder) return
    setErr('')
    try {
      const res = await apiFetch<{ message: string }>(`/api/v1/wallet/recharge/${pendingOrder.order_no}/mock-pay`, {
        method: 'POST',
      })
      setMsg(res.message)
      setPendingOrder(null)
      onRefreshWallet()
      await loadAll()
    } catch (e) {
      setErr(e instanceof Error ? e.message : '支付失败')
    }
  }

  const downloadCsv = async () => {
    const tok = getToken()
    const resp = await fetch('/api/v1/usage/export.csv', { headers: { Authorization: `Bearer ${tok}` } })
    const blob = await resp.blob()
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = 'yutian_usage_bill.csv'
    a.click()
    URL.revokeObjectURL(url)
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-bold text-slate-900">充值与财务账单</h1>
          <p className="text-xs text-slate-500 mt-0.5">支持幂等模拟充值、复式资金流水核对与 CSV 对账导出</p>
        </div>
        <button onClick={() => { onRefreshWallet(); loadAll() }} className="px-3 py-1.5 bg-white border border-slate-200 rounded-lg text-xs text-slate-600 hover:bg-slate-50 flex items-center gap-1">
          <RefreshCw className="w-3.5 h-3.5" /> 刷新账本
        </button>
      </div>

      {err && <div className="p-3 rounded-lg bg-red-50 border border-red-200 text-red-700 text-xs">{err}</div>}
      {msg && (
        <div className="p-3 rounded-lg bg-emerald-50 border border-emerald-200 text-emerald-700 text-xs flex items-center gap-2">
          <CheckCircle2 className="w-4 h-4" /> {msg}
        </div>
      )}

      {/* 上半区：钱包余额 + 快捷充值 */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
        <div className="lg:col-span-5 bg-gradient-to-br from-slate-900 to-slate-800 text-white rounded-2xl p-6 flex flex-col justify-between">
          <div>
            <div className="text-xs text-slate-400">誉天开发者资金账户（CNY）</div>
            <div className="text-3xl font-bold mt-2 tracking-tight">¥ {(wallet?.available_balance ?? 0).toFixed(4)}</div>
          </div>
          <div className="grid grid-cols-3 gap-3 mt-6 pt-4 border-t border-white/10 text-xs">
            <div>
              <div className="text-slate-400">流式冻结</div>
              <div className="font-mono font-semibold mt-0.5">¥ {(wallet?.frozen_balance ?? 0).toFixed(4)}</div>
            </div>
            <div>
              <div className="text-slate-400">累计充值</div>
              <div className="font-mono font-semibold mt-0.5">¥ {(wallet?.total_recharged ?? 0).toFixed(2)}</div>
            </div>
            <div>
              <div className="text-slate-400">累计消费</div>
              <div className="font-mono font-semibold mt-0.5">¥ {(wallet?.total_spent ?? 0).toFixed(4)}</div>
            </div>
          </div>
        </div>

        <div className="lg:col-span-7 bg-white rounded-2xl border border-slate-200/80 p-6 space-y-4">
          <div className="text-sm font-semibold text-slate-900 flex items-center gap-2">
            <CreditCard className="w-4 h-4 text-brand-600" /> 在线余额充值（模拟收银台 · 幂等入账）
          </div>
          <div className="flex flex-wrap gap-2">
            {[10, 50, 100, 500].map((v) => (
              <button
                key={v}
                onClick={() => setAmount(v)}
                className={`px-4 py-2 rounded-lg text-xs font-semibold border transition ${
                  amount === v ? 'bg-brand-50 border-brand-600 text-brand-700' : 'border-slate-200 text-slate-700 hover:bg-slate-50'
                }`}
              >
                ¥ {v}
              </button>
            ))}
            <input
              type="number"
              min={1}
              max={100000}
              value={amount}
              onChange={(e) => setAmount(Number(e.target.value))}
              className="w-28 px-3 py-2 text-xs border border-slate-200 rounded-lg font-mono"
            />
          </div>
          <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
            <div className="flex gap-2 text-xs">
              <button
                onClick={() => setChannel('alipay_sim')}
                className={`px-3 py-1.5 rounded-lg border ${channel === 'alipay_sim' ? 'border-blue-600 bg-blue-50 text-blue-700 font-medium' : 'border-slate-200 text-slate-600'}`}
              >
                模拟支付宝
              </button>
              <button
                onClick={() => setChannel('wechat_sim')}
                className={`px-3 py-1.5 rounded-lg border ${channel === 'wechat_sim' ? 'border-emerald-600 bg-emerald-50 text-emerald-700 font-medium' : 'border-slate-200 text-slate-600'}`}
              >
                模拟微信支付
              </button>
            </div>
            <button
              onClick={startRecharge}
              className="px-5 py-2 bg-brand-600 hover:bg-brand-700 text-white text-xs font-semibold rounded-lg shadow-sm"
            >
              立即充值 ¥ {amount}
            </button>
          </div>
        </div>
      </div>

      {/* 模拟扫码收银台弹窗 */}
      {pendingOrder && (
        <div className="fixed inset-0 z-50 bg-slate-900/50 flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl w-full max-w-sm p-6 text-center shadow-xl space-y-4">
            <h3 className="text-base font-bold text-slate-900">誉天模拟支付收银台</h3>
            <div className="text-2xl font-bold text-brand-600">¥ {pendingOrder.amount.toFixed(2)}</div>
            <div className="mx-auto w-36 h-36 rounded-xl bg-slate-100 border-2 border-dashed border-slate-300 flex flex-col items-center justify-center text-slate-500">
              <QrCode className="w-16 h-16 text-slate-700" />
              <span className="text-[10px] mt-1">课堂沙箱模拟二维码</span>
            </div>
            <div className="text-xs text-slate-500 font-mono">订单号：{pendingOrder.order_no}</div>
            <div className="flex gap-2">
              <button onClick={() => setPendingOrder(null)} className="flex-1 py-2 text-xs border border-slate-200 rounded-lg text-slate-600">取消</button>
              <button onClick={confirmMockPay} className="flex-1 py-2 text-xs bg-emerald-600 hover:bg-emerald-700 text-white font-semibold rounded-lg">
                确认支付入账
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 下半区：三大财务账本明细标签页 */}
      <div className="bg-white rounded-xl border border-slate-200/80 overflow-hidden">
        <div className="px-5 py-3 border-b border-slate-100 flex flex-wrap items-center justify-between gap-2">
          <div className="flex gap-1 bg-slate-100 p-1 rounded-lg text-xs font-medium">
            <button onClick={() => setSubTab('logs')} className={`px-3 py-1.5 rounded-md ${subTab === 'logs' ? 'bg-white text-slate-900 shadow-sm' : 'text-slate-500'}`}>推理调用账单</button>
            <button onClick={() => setSubTab('ledger')} className={`px-3 py-1.5 rounded-md ${subTab === 'ledger' ? 'bg-white text-slate-900 shadow-sm' : 'text-slate-500'}`}>复式资金流水</button>
            <button onClick={() => setSubTab('orders')} className={`px-3 py-1.5 rounded-md ${subTab === 'orders' ? 'bg-white text-slate-900 shadow-sm' : 'text-slate-500'}`}>充值订单记录</button>
          </div>
          {subTab === 'logs' && (
            <button onClick={downloadCsv} className="px-3 py-1.5 text-xs text-brand-600 hover:bg-brand-50 rounded-lg font-medium flex items-center gap-1">
              <Download className="w-3.5 h-3.5" /> 导出 CSV 对账单
            </button>
          )}
        </div>

        <div className="overflow-x-auto">
          {subTab === 'logs' && (
            <table className="w-full text-left text-xs">
              <thead className="bg-slate-50 text-slate-500">
                <tr>
                  <th className="px-4 py-2.5">时间</th>
                  <th className="px-4 py-2.5">模型 / 集群节点</th>
                  <th className="px-4 py-2.5 text-right">输入 / 命中 / 输出</th>
                  <th className="px-4 py-2.5 text-right">TTFT</th>
                  <th className="px-4 py-2.5 text-right">实扣（元）</th>
                  <th className="px-4 py-2.5 text-right">缓存省钱</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {logs.length === 0 ? (
                  <tr><td colSpan={6} className="px-4 py-8 text-center text-slate-400">暂无调用账单</td></tr>
                ) : (
                  logs.map((r) => (
                    <tr key={r.id} className="hover:bg-slate-50/70">
                      <td className="px-4 py-2.5 text-slate-500 font-mono">{r.created_at.replace('T', ' ').slice(0, 19)}</td>
                      <td className="px-4 py-2.5">
                        <div className="font-mono font-semibold text-slate-800">{r.virtual_model}</div>
                        <div className="text-[10px] text-slate-500">
                          {r.cluster_name} · {r.endpoint_id} {r.is_fallback && <span className="text-amber-600 font-bold">[降级]</span>}
                        </div>
                      </td>
                      <td className="px-4 py-2.5 text-right font-mono">
                        {r.prompt_tokens} / <span className="text-emerald-600 font-semibold">{r.cached_tokens}</span> / {r.completion_tokens}
                      </td>
                      <td className="px-4 py-2.5 text-right font-mono">{r.ttft_ms} ms</td>
                      <td className="px-4 py-2.5 text-right font-mono font-semibold text-slate-900">¥{r.cost_cny.toFixed(6)}</td>
                      <td className="px-4 py-2.5 text-right font-mono text-emerald-600">¥{r.saved_cny.toFixed(6)}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          )}

          {subTab === 'ledger' && (
            <table className="w-full text-left text-xs">
              <thead className="bg-slate-50 text-slate-500">
                <tr>
                  <th className="px-4 py-2.5">时间</th>
                  <th className="px-4 py-2.5">变动类型</th>
                  <th className="px-4 py-2.5">关联单号</th>
                  <th className="px-4 py-2.5 text-right">可用余额变动</th>
                  <th className="px-4 py-2.5 text-right">结余可用</th>
                  <th className="px-4 py-2.5">说明</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {ledger.map((l) => (
                  <tr key={l.id} className="hover:bg-slate-50/70">
                    <td className="px-4 py-2.5 font-mono text-slate-500">{l.created_at.replace('T', ' ').slice(0, 19)}</td>
                    <td className="px-4 py-2.5 font-mono font-medium">{l.change_type}</td>
                    <td className="px-4 py-2.5 font-mono text-slate-600">{l.ref_id}</td>
                    <td className={`px-4 py-2.5 text-right font-mono font-semibold ${l.delta_available >= 0 ? 'text-emerald-600' : 'text-red-600'}`}>
                      {l.delta_available >= 0 ? '+' : ''}{l.delta_available.toFixed(6)}
                    </td>
                    <td className="px-4 py-2.5 text-right font-mono">¥{l.balance_after.toFixed(6)}</td>
                    <td className="px-4 py-2.5 text-slate-500">{l.remark}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}

          {subTab === 'orders' && (
            <table className="w-full text-left text-xs">
              <thead className="bg-slate-50 text-slate-500">
                <tr>
                  <th className="px-4 py-2.5">订单号</th>
                  <th className="px-4 py-2.5">渠道</th>
                  <th className="px-4 py-2.5 text-right">充值金额</th>
                  <th className="px-4 py-2.5">状态</th>
                  <th className="px-4 py-2.5">创建时间</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {orders.length === 0 ? (
                  <tr><td colSpan={5} className="px-4 py-8 text-center text-slate-400">暂无充值记录</td></tr>
                ) : (
                  orders.map((o) => (
                    <tr key={o.order_no} className="hover:bg-slate-50/70">
                      <td className="px-4 py-2.5 font-mono font-medium">{o.order_no}</td>
                      <td className="px-4 py-2.5">{o.pay_channel === 'alipay_sim' ? '模拟支付宝' : '模拟微信'}</td>
                      <td className="px-4 py-2.5 text-right font-mono font-semibold">¥{o.amount.toFixed(2)}</td>
                      <td className="px-4 py-2.5">
                        <span className={`px-2 py-0.5 rounded-full text-[11px] ${o.status === 'paid' ? 'bg-emerald-100 text-emerald-700' : 'bg-amber-100 text-amber-700'}`}>
                          {o.status === 'paid' ? '已入账' : o.status}
                        </span>
                      </td>
                      <td className="px-4 py-2.5 font-mono text-slate-500">{o.created_at.replace('T', ' ').slice(0, 19)}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          )}
        </div>
      </div>
    </div>
  )
}
