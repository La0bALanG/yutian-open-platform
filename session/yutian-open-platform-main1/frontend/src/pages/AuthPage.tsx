import React, { useState } from 'react'
import { Cpu, ShieldCheck, Sparkles, Zap } from 'lucide-react'
import { apiFetch, setToken, UserInfo } from '../api'

interface Props {
  onSuccess: (user: UserInfo) => void
}

export const AuthPage: React.FC<Props> = ({ onSuccess }) => {
  const [mode, setMode] = useState<'login' | 'register'>('login')
  const [email, setEmail] = useState('')
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setError('')
    setLoading(true)
    try {
      const path = mode === 'login' ? '/api/v1/auth/login' : '/api/v1/auth/register'
      const body = mode === 'login' ? { email, password } : { email, username, password }
      const resp = await apiFetch<{ access_token: string; user: UserInfo }>(path, {
        method: 'POST',
        body: JSON.stringify(body),
      })
      setToken(resp.access_token)
      onSuccess(resp.user)
    } catch (err) {
      setError(err instanceof Error ? err.message : '操作失败')
    } finally {
      setLoading(false)
    }
  }

  const fillDemo = () => {
    setMode('login')
    setEmail('demo@yutian.ai')
    setPassword('Demo123456')
    setError('')
  }

  return (
    <div className="min-h-screen flex bg-[#f7f9fc]">
      {/* 左侧品牌与异构算力卖点展示（复刻现代化大模型开放平台风格） */}
      <div className="hidden lg:flex lg:w-[46%] bg-slate-950 text-white p-12 flex-col justify-between relative overflow-hidden">
        <div className="absolute -right-24 -top-24 w-96 h-96 rounded-full bg-brand-600/20 blur-3xl" />
        <div className="absolute -left-24 -bottom-24 w-96 h-96 rounded-full bg-emerald-500/15 blur-3xl" />
        <div className="relative z-10">
          <div className="flex items-center gap-3 mb-10">
            <div className="w-10 h-10 rounded-xl bg-brand-600 flex items-center justify-center shadow-lg shadow-brand-600/30">
              <Sparkles className="w-5 h-5 text-white" />
            </div>
            <div>
              <div className="text-lg font-bold tracking-tight">誉天开放平台</div>
              <div className="text-xs text-slate-400">Yutian Open Platform · API Console</div>
            </div>
          </div>
          <h1 className="text-3xl font-bold leading-snug mb-4">
            统一 OpenAI 协议入口<br />调度 12 卡异构推理集群
          </h1>
          <p className="text-slate-400 text-sm leading-relaxed max-w-md mb-10">
            底层融合 8 × NVIDIA L40S（FP8 通用问答与 SGLang 长文本 RAG 专享池）与 4 × 华为昇腾 910B1（MindIE 静态图百亿 MoE 信创专线），支持前缀缓存折价计费与跨集群自动熔断降级。
          </p>
          <div className="space-y-4">
            <div className="flex items-start gap-3.5 bg-white/5 border border-white/10 rounded-xl p-4">
              <Cpu className="w-5 h-5 text-brand-500 mt-0.5 shrink-0" />
              <div>
                <div className="text-sm font-semibold">N 卡 + 昇腾异构场景路由</div>
                <div className="text-xs text-slate-400 mt-0.5">支持按虚拟模型、超长文本自动分流与信创合规硬锁定（domestic-only）</div>
              </div>
            </div>
            <div className="flex items-start gap-3.5 bg-white/5 border border-white/10 rounded-xl p-4">
              <Zap className="w-5 h-5 text-emerald-400 mt-0.5 shrink-0" />
              <div>
                <div className="text-sm font-semibold">前缀缓存命中最高享 1/8 折价</div>
                <div className="text-xs text-slate-400 mt-0.5">透传 vLLM / SGLang / MindIE 真实 cached_tokens，账单透明展示省钱明细</div>
              </div>
            </div>
            <div className="flex items-start gap-3.5 bg-white/5 border border-white/10 rounded-xl p-4">
              <ShieldCheck className="w-5 h-5 text-amber-400 mt-0.5 shrink-0" />
              <div>
                <div className="text-sm font-semibold">企业级合规门禁与复式资金账本</div>
                <div className="text-xs text-slate-400 mt-0.5">实名认证准入、幂等充值入账、流式预冻结实结，并发抢扣绝不透支</div>
              </div>
            </div>
          </div>
        </div>
        <div className="relative z-10 text-xs text-slate-500">
          誉天 AI 推理架构工程实战 · 兼容 OpenAI Python SDK / LangChain / Dify / Cursor
        </div>
      </div>

      {/* 右侧表单卡片 */}
      <div className="flex-1 flex items-center justify-center p-6">
        <div className="w-full max-w-md bg-white rounded-2xl shadow-sm border border-slate-200/80 p-8">
          <div className="flex items-center justify-between mb-6">
            <div>
              <h2 className="text-xl font-bold text-slate-900">
                {mode === 'login' ? '登录开发者控制台' : '注册誉天开发者账号'}
              </h2>
              <p className="text-xs text-slate-500 mt-1">
                {mode === 'login' ? '管理 API Key、查看账单与在线调试异构大模型' : '注册后完成个人实名认证与充值即可签发 API Key'}
              </p>
            </div>
          </div>

          <div className="grid grid-cols-2 bg-slate-100 p-1 rounded-lg mb-6 text-sm font-medium">
            <button
              type="button"
              onClick={() => { setMode('login'); setError('') }}
              className={`py-2 rounded-md transition ${mode === 'login' ? 'bg-white text-slate-900 shadow-sm' : 'text-slate-500 hover:text-slate-800'}`}
            >
              账号登录
            </button>
            <button
              type="button"
              onClick={() => { setMode('register'); setError('') }}
              className={`py-2 rounded-md transition ${mode === 'register' ? 'bg-white text-slate-900 shadow-sm' : 'text-slate-500 hover:text-slate-800'}`}
            >
              注册新账号
            </button>
          </div>

          {error && (
            <div className="mb-4 p-3 rounded-lg bg-red-50 border border-red-200 text-red-700 text-xs">
              {error}
            </div>
          )}

          <form onSubmit={handleSubmit} className="space-y-4">
            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1.5">电子邮箱</label>
              <input
                type="email"
                required
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="developer@company.com"
                className="w-full px-3.5 py-2.5 text-sm border border-slate-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
              />
            </div>

            {mode === 'register' && (
              <div>
                <label className="block text-xs font-medium text-slate-700 mb-1.5">开发者昵称</label>
                <input
                  type="text"
                  required
                  minLength={2}
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  placeholder="例如：张工"
                  className="w-full px-3.5 py-2.5 text-sm border border-slate-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
                />
              </div>
            )}

            <div>
              <label className="block text-xs font-medium text-slate-700 mb-1.5">登录密码</label>
              <input
                type="password"
                required
                minLength={6}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="至少 6 位密码"
                className="w-full px-3.5 py-2.5 text-sm border border-slate-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
              />
            </div>

            <button
              type="submit"
              disabled={loading}
              className="w-full py-2.5 px-4 bg-brand-600 hover:bg-brand-700 disabled:opacity-60 text-white text-sm font-medium rounded-lg transition shadow-sm"
            >
              {loading ? '处理中...' : mode === 'login' ? '立即登录' : '完成注册并进入控制台'}
            </button>
          </form>

          <div className="mt-6 pt-5 border-t border-slate-100">
            <div className="flex items-center justify-between text-xs text-slate-500">
              <span>课堂快速体验（已实名 + ¥50 初始余额）</span>
              <button
                type="button"
                onClick={fillDemo}
                className="text-brand-600 hover:text-brand-700 font-medium underline underline-offset-2"
              >
                一键填入演示账号
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}
