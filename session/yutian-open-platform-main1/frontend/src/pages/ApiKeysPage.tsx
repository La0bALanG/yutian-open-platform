import React, { useEffect, useState } from 'react'
import { Check, Copy, KeyRound, Pause, Play, Plus, ShieldAlert, Trash2 } from 'lucide-react'
import { apiFetch, ApiKeyItem, UserInfo } from '../api'

interface Props {
  user: UserInfo
  onUseKeyInPlayground: (plainKey: string) => void
  onNavigate: (tab: string) => void
}

export const ApiKeysPage: React.FC<Props> = ({ user, onUseKeyInPlayground, onNavigate }) => {
  const [keys, setKeys] = useState<ApiKeyItem[]>([])
  const [showCreate, setShowCreate] = useState(false)
  const [name, setName] = useState('')
  const [budget, setBudget] = useState('')
  const [rpm, setRpm] = useState(60)
  const [createdPlain, setCreatedPlain] = useState<string | null>(null)
  const [copied, setCopied] = useState(false)
  const [error, setError] = useState('')

  const load = async () => {
    const res = await apiFetch<ApiKeyItem[]>('/api/v1/keys')
    setKeys(res)
  }

  useEffect(() => { load() }, [])

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault()
    setError('')
    try {
      const resp = await apiFetch<ApiKeyItem & { plain_key: string }>('/api/v1/keys', {
        method: 'POST',
        body: JSON.stringify({
          name: name.trim(),
          budget_limit_cny: budget ? Number(budget) : null,
          rpm_limit: Number(rpm) || 60,
          tpm_limit: 100000,
        }),
      })
      setCreatedPlain(resp.plain_key)
      setShowCreate(false)
      setName('')
      setBudget('')
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : '创建失败')
    }
  }

  const toggleStatus = async (k: ApiKeyItem) => {
    const next = k.status === 'active' ? 'disabled' : 'active'
    await apiFetch(`/api/v1/keys/${k.id}`, { method: 'PATCH', body: JSON.stringify({ status: next }) })
    await load()
  }

  const revokeKey = async (k: ApiKeyItem) => {
    if (!window.confirm(`确定永久吊销 API Key「${k.name}」吗？吊销后立即失效且不可恢复。`)) return
    await apiFetch(`/api/v1/keys/${k.id}`, { method: 'DELETE' })
    await load()
  }

  const copyPlain = async (val: string) => {
    // 兼容公网 HTTP 非安全上下文（navigator.clipboard 仅在 HTTPS/localhost 下可用，自动降级 textarea 复制）
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(val)
    } else {
      const ta = document.createElement('textarea')
      ta.value = val
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      document.body.removeChild(ta)
    }
    setCopied(true)
    setTimeout(() => setCopied(false), 2000)
  }

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-bold text-slate-900">API Keys 管理</h1>
          <p className="text-xs text-slate-500 mt-0.5">平台数据库仅保存密钥 SHA-256 哈希，明文仅在签发弹窗显示一次，请妥善保管</p>
        </div>
        <button
          onClick={() => { setError(''); setShowCreate(true) }}
          className="px-4 py-2 bg-brand-600 hover:bg-brand-700 text-white text-xs font-medium rounded-lg flex items-center gap-1.5 shadow-sm"
        >
          <Plus className="w-4 h-4" /> 创建 API Key
        </button>
      </div>

      {user.kyc_status !== 'verified' && (
        <div className="p-4 rounded-xl bg-amber-50 border border-amber-200 text-xs text-amber-800 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <ShieldAlert className="w-4 h-4 text-amber-600" />
            <span>请先完成个人实名认证并充值余额，再创建 API Key。</span>
          </div>
          <button onClick={() => onNavigate('kyc')} className="text-amber-900 font-semibold underline">去实名认证</button>
        </div>
      )}

      {/* 一次性明文展示高亮提示卡 */}
      {createdPlain && (
        <div className="p-5 rounded-xl bg-emerald-50 border border-emerald-300 space-y-3">
          <div className="flex items-center justify-between">
            <div className="text-sm font-bold text-emerald-900">新 API Key 签发成功（明文仅展示本次！）</div>
            <button onClick={() => setCreatedPlain(null)} className="text-xs text-emerald-700 hover:underline">关闭提示</button>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <code className="flex-1 px-3 py-2 bg-white border border-emerald-200 rounded-lg font-mono text-xs text-slate-900 break-all">
              {createdPlain}
            </code>
            <button
              onClick={() => copyPlain(createdPlain)}
              className="px-3 py-2 bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-medium rounded-lg flex items-center gap-1"
            >
              {copied ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
              {copied ? '已复制' : '复制密钥'}
            </button>
            <button
              onClick={() => { onUseKeyInPlayground(createdPlain); onNavigate('playground') }}
              className="px-3 py-2 bg-brand-600 hover:bg-brand-700 text-white text-xs font-medium rounded-lg"
            >
              带入 Playground 调试 →
            </button>
          </div>
        </div>
      )}

      {/* 创建弹窗 */}
      {showCreate && (
        <div className="fixed inset-0 z-50 bg-slate-900/40 flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl w-full max-w-md p-6 shadow-xl">
            <h2 className="text-base font-bold text-slate-900 mb-4">创建新的 API Key</h2>
            {error && (
              <div className="mb-3 p-2.5 rounded-lg bg-red-50 border border-red-200 text-red-700 text-xs">{error}</div>
            )}
            <form onSubmit={handleCreate} className="space-y-4">
              <div>
                <label className="block text-xs font-medium text-slate-700 mb-1">密钥名称</label>
                <input
                  type="text"
                  required
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="例如：知识库 RAG 生产服务"
                  className="w-full px-3 py-2 text-sm border border-slate-200 rounded-lg focus:outline-none focus:border-brand-500"
                />
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-xs font-medium text-slate-700 mb-1">单 Key 消费上限（元，可选）</label>
                  <input
                    type="number"
                    step="0.01"
                    min="0.01"
                    value={budget}
                    onChange={(e) => setBudget(e.target.value)}
                    placeholder="留空不单独限额"
                    className="w-full px-3 py-2 text-sm border border-slate-200 rounded-lg"
                  />
                </div>
                <div>
                  <label className="block text-xs font-medium text-slate-700 mb-1">RPM 限流（次/分钟）</label>
                  <input
                    type="number"
                    min={1}
                    max={6000}
                    value={rpm}
                    onChange={(e) => setRpm(Number(e.target.value))}
                    className="w-full px-3 py-2 text-sm border border-slate-200 rounded-lg"
                  />
                </div>
              </div>
              <div className="flex justify-end gap-2 pt-2">
                <button type="button" onClick={() => setShowCreate(false)} className="px-4 py-2 text-xs text-slate-600 hover:bg-slate-100 rounded-lg">取消</button>
                <button type="submit" className="px-4 py-2 bg-brand-600 hover:bg-brand-700 text-white text-xs font-medium rounded-lg">确认签发</button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* 密钥列表 */}
      <div className="bg-white rounded-xl border border-slate-200/80 overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="bg-slate-50 text-slate-500">
              <tr>
                <th className="px-5 py-3 font-medium">名称</th>
                <th className="px-5 py-3 font-medium">密钥前缀（脱敏）</th>
                <th className="px-5 py-3 font-medium">状态</th>
                <th className="px-5 py-3 font-medium">已消费 / 独立上限</th>
                <th className="px-5 py-3 font-medium">限流（RPM / TPM）</th>
                <th className="px-5 py-3 font-medium text-right">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {keys.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-5 py-10 text-center text-slate-400">
                    <KeyRound className="w-6 h-6 mx-auto mb-2 text-slate-300" />
                    尚未创建 API Key，点击右上角「创建 API Key」即可开始调用
                  </td>
                </tr>
              ) : (
                keys.map((k) => (
                  <tr key={k.id} className="hover:bg-slate-50/60">
                    <td className="px-5 py-3.5 font-semibold text-slate-900">{k.name}</td>
                    <td className="px-5 py-3.5 font-mono text-slate-600">{k.key_prefix}</td>
                    <td className="px-5 py-3.5">
                      <span
                        className={`px-2 py-0.5 rounded-full text-[11px] font-medium ${
                          k.status === 'active'
                            ? 'bg-emerald-100 text-emerald-700'
                            : k.status === 'disabled'
                              ? 'bg-amber-100 text-amber-700'
                              : 'bg-slate-200 text-slate-500'
                        }`}
                      >
                        {k.status === 'active' ? '启用中' : k.status === 'disabled' ? '已禁用' : '已吊销'}
                      </span>
                    </td>
                    <td className="px-5 py-3.5 font-mono">
                      ¥{k.spent_cny.toFixed(4)} / {k.budget_limit_cny !== null ? `¥${k.budget_limit_cny.toFixed(2)}` : '不限'}
                    </td>
                    <td className="px-5 py-3.5 font-mono text-slate-600">
                      {k.rpm_limit} / {(k.tpm_limit / 1000).toFixed(0)}k
                    </td>
                    <td className="px-5 py-3.5 text-right">
                      {k.status !== 'revoked' && (
                        <div className="inline-flex items-center gap-2">
                          <button
                            onClick={() => toggleStatus(k)}
                            className="p-1.5 text-slate-500 hover:text-brand-600 rounded hover:bg-slate-100"
                            title={k.status === 'active' ? '暂停禁用' : '重新启用'}
                          >
                            {k.status === 'active' ? <Pause className="w-3.5 h-3.5" /> : <Play className="w-3.5 h-3.5" />}
                          </button>
                          <button
                            onClick={() => revokeKey(k)}
                            className="p-1.5 text-slate-500 hover:text-red-600 rounded hover:bg-red-50"
                            title="永久吊销"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      )}
                    </td>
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
