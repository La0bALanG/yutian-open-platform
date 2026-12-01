import React, { useEffect, useState } from 'react'
import { BadgeCheck, ShieldCheck, Wand2 } from 'lucide-react'
import { apiFetch, UserInfo } from '../api'

interface KycStatusResp {
  kyc_status: string
  auto_approve_enabled: boolean
  record: {
    real_name: string
    id_card_masked: string
    phone_masked: string
    status: string
    verified_at: string | null
  } | null
}

interface Props {
  user: UserInfo
  onVerified: () => void
}

// 生成符合 GB 11643-1999 模 11 校验码规则的课堂随机测试身份证号
function genSampleValidIdCard(): string {
  const weights = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
  const codes = '10X98765432'
  const seq = String(Math.floor(Math.random() * 899) + 100)
  const body = `42010219980520${seq}`
  let sum = 0
  for (let i = 0; i < 17; i++) sum += Number(body[i]) * weights[i]
  return body + codes[sum % 11]
}

export const KycPage: React.FC<Props> = ({ user, onVerified }) => {
  const [info, setInfo] = useState<KycStatusResp | null>(null)
  const [realName, setRealName] = useState('')
  const [idCard, setIdCard] = useState('')
  const [phone, setPhone] = useState('')
  const [loading, setLoading] = useState(false)
  const [err, setErr] = useState('')
  const [okMsg, setOkMsg] = useState('')

  const load = async () => {
    const res = await apiFetch<KycStatusResp>('/api/v1/kyc/status')
    setInfo(res)
  }

  useEffect(() => { load() }, [])

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setErr('')
    setOkMsg('')
    setLoading(true)
    try {
      await apiFetch('/api/v1/kyc/submit', {
        method: 'POST',
        body: JSON.stringify({ real_name: realName, id_card: idCard, phone }),
      })
      setOkMsg('个人实名认证已通过！现在可以前往充值并申请 API Key。')
      await load()
      onVerified()
    } catch (e) {
      setErr(e instanceof Error ? e.message : '实名提交失败')
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="max-w-2xl space-y-6">
      <div>
        <h1 className="text-xl font-bold text-slate-900">个人身份实名认证（KYC）</h1>
        <p className="text-xs text-slate-500 mt-0.5">严格执行 GB 11643-1999 身份证校验码核验，敏感证件仅以脱敏形式与 SHA-256 哈希落库</p>
      </div>

      {user.kyc_status === 'verified' && info?.record ? (
        <div className="bg-white rounded-2xl border border-emerald-200 p-6 space-y-4">
          <div className="flex items-center gap-3">
            <div className="w-11 h-11 rounded-full bg-emerald-100 text-emerald-600 flex items-center justify-center">
              <BadgeCheck className="w-6 h-6" />
            </div>
            <div>
              <div className="text-base font-bold text-emerald-900">已完成个人实名认证</div>
              <div className="text-xs text-slate-500">您的账户已解锁在线充值、API Key 签发及全部异构大模型调用权限</div>
            </div>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-4 pt-4 border-t border-slate-100 text-xs">
            <div><span className="text-slate-400 block">认证姓名</span><span className="font-semibold text-slate-800 mt-0.5 block">{info.record.real_name}</span></div>
            <div><span className="text-slate-400 block">脱敏身份证号</span><span className="font-mono font-semibold text-slate-800 mt-0.5 block">{info.record.id_card_masked}</span></div>
            <div><span className="text-slate-400 block">脱敏手机号</span><span className="font-mono font-semibold text-slate-800 mt-0.5 block">{info.record.phone_masked}</span></div>
          </div>
        </div>
      ) : (
        <div className="bg-white rounded-2xl border border-slate-200/80 p-6 space-y-5">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-900">
              <ShieldCheck className="w-4 h-4 text-brand-600" /> 填写实名认证资料
            </div>
            <button
              type="button"
              onClick={() => { setRealName('李誉天'); setIdCard(genSampleValidIdCard()); setPhone('13900139000') }}
              className="text-xs text-brand-600 hover:underline flex items-center gap-1"
            >
              <Wand2 className="w-3.5 h-3.5" /> 一键填入合规测试证件
            </button>
          </div>

          {err && <div className="p-3 rounded-lg bg-red-50 border border-red-200 text-red-700 text-xs">{err}</div>}
          {okMsg && <div className="p-3 rounded-lg bg-emerald-50 border border-emerald-200 text-emerald-700 text-xs">{okMsg}</div>}

          <form onSubmit={handleSubmit} className="space-y-4">
            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1.5">真实姓名（2~20 位汉字）</label>
              <input
                type="text"
                required
                value={realName}
                onChange={(e) => setRealName(e.target.value)}
                placeholder="请输入真实姓名"
                className="w-full px-3.5 py-2.5 text-sm border border-slate-200 rounded-lg focus:outline-none focus:border-brand-500"
              />
            </div>
            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1.5">18 位居民身份证号码</label>
              <input
                type="text"
                required
                maxLength={18}
                value={idCard}
                onChange={(e) => setIdCard(e.target.value.toUpperCase())}
                placeholder="支持末位 X，后端严格核验国标第 18 位校验码"
                className="w-full px-3.5 py-2.5 text-sm font-mono border border-slate-200 rounded-lg focus:outline-none focus:border-brand-500"
              />
            </div>
            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1.5">11 位中国大陆手机号</label>
              <input
                type="text"
                required
                maxLength={11}
                value={phone}
                onChange={(e) => setPhone(e.target.value)}
                placeholder="例如：13800138000"
                className="w-full px-3.5 py-2.5 text-sm font-mono border border-slate-200 rounded-lg focus:outline-none focus:border-brand-500"
              />
            </div>
            <button
              type="submit"
              disabled={loading}
              className="px-6 py-2.5 bg-brand-600 hover:bg-brand-700 disabled:opacity-60 text-white text-xs font-semibold rounded-lg"
            >
              {loading ? '核验中...' : '提交并完成实名核验'}
            </button>
          </form>
        </div>
      )}
    </div>
  )
}
