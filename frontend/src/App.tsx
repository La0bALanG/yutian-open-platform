import React, { useEffect, useState } from 'react'
import {
  BarChart3,
  Cpu,
  KeyRound,
  LogOut,
  MessageSquareCode,
  ShieldCheck,
  Sparkles,
  Wallet as WalletIcon,
} from 'lucide-react'
import { apiFetch, ClustersSnapshot, getToken, setToken, UserInfo, WalletInfo } from './api'
import { ApiKeysPage } from './pages/ApiKeysPage'
import { AuthPage } from './pages/AuthPage'
import { BillingPage } from './pages/BillingPage'
import { ClustersDocsPage } from './pages/ClustersDocsPage'
import { KycPage } from './pages/KycPage'
import { OverviewPage } from './pages/OverviewPage'
import { PlaygroundPage } from './pages/PlaygroundPage'

const NAV_ITEMS = [
  { id: 'overview', label: '用量总览', icon: BarChart3 },
  { id: 'playground', label: '在线调试台', icon: MessageSquareCode },
  { id: 'keys', label: 'API Keys', icon: KeyRound },
  { id: 'billing', label: '充值与账单', icon: WalletIcon },
  { id: 'kyc', label: '实名认证', icon: ShieldCheck },
  { id: 'clusters', label: '集群拓扑与文档', icon: Cpu },
]

export default function App() {
  const [user, setUser] = useState<UserInfo | null>(null)
  const [booting, setBooting] = useState(true)
  const [tab, setTab] = useState('overview')
  const [wallet, setWallet] = useState<WalletInfo | null>(null)
  const [clusters, setClusters] = useState<ClustersSnapshot | null>(null)
  const [savedApiKey, setSavedApiKey] = useState(() => sessionStorage.getItem('yutian_pg_key') || '')

  const loadWallet = async () => {
    try {
      setWallet(await apiFetch<WalletInfo>('/api/v1/wallet/info'))
    } catch {
      // ignore
    }
  }

  const loadClusters = async () => {
    try {
      setClusters(await apiFetch<ClustersSnapshot>('/api/v1/clusters/status'))
    } catch {
      // ignore
    }
  }

  const loadUser = async () => {
    if (!getToken()) {
      setBooting(false)
      return
    }
    try {
      const u = await apiFetch<UserInfo>('/api/v1/auth/me')
      setUser(u)
      await Promise.all([loadWallet(), loadClusters()])
    } catch {
      setToken(null)
      setUser(null)
    } finally {
      setBooting(false)
    }
  }

  useEffect(() => { loadUser() }, [])

  const handleLoginSuccess = async (u: UserInfo) => {
    setUser(u)
    await Promise.all([loadWallet(), loadClusters()])
  }

  const handleLogout = () => {
    setToken(null)
    setUser(null)
    setWallet(null)
    setTab('overview')
  }

  const handleSavePlaygroundKey = (k: string) => {
    setSavedApiKey(k)
    sessionStorage.setItem('yutian_pg_key', k)
  }

  if (booting) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-[#f7f9fc] text-sm text-slate-500">
        正在加载誉天开放平台...
      </div>
    )
  }

  if (!user) {
    return <AuthPage onSuccess={handleLoginSuccess} />
  }

  const totalHealthy = (clusters?.pools || []).reduce((acc, p) => acc + p.healthy_count, 0)
  const totalEndpoints = (clusters?.pools || []).reduce((acc, p) => acc + p.total_count, 0)

  return (
    <div className="min-h-screen flex bg-[#f7f9fc]">
      {/* 左侧导航栏（对标 DeepSeek 开放平台极简风格） */}
      <aside className="w-60 bg-white border-r border-slate-200/80 flex flex-col justify-between shrink-0">
        <div>
          <div className="h-16 px-5 flex items-center gap-2.5 border-b border-slate-100">
            <div className="w-8 h-8 rounded-lg bg-brand-600 text-white flex items-center justify-center shadow-sm">
              <Sparkles className="w-4 h-4" />
            </div>
            <div>
              <div className="text-sm font-bold text-slate-900 leading-tight">誉天开放平台</div>
              <div className="text-[10px] text-slate-400">Yutian API Platform</div>
            </div>
          </div>

          <nav className="p-3 space-y-1">
            {NAV_ITEMS.map((item) => {
              const Icon = item.icon
              const active = tab === item.id
              return (
                <button
                  key={item.id}
                  onClick={() => setTab(item.id)}
                  className={`w-full flex items-center justify-between px-3 py-2.5 rounded-lg text-xs font-medium transition ${
                    active
                      ? 'bg-brand-50 text-brand-700 font-semibold'
                      : 'text-slate-600 hover:bg-slate-50 hover:text-slate-900'
                  }`}
                >
                  <span className="flex items-center gap-2.5">
                    <Icon className={`w-4 h-4 ${active ? 'text-brand-600' : 'text-slate-400'}`} />
                    {item.label}
                  </span>
                  {item.id === 'kyc' && user.kyc_status !== 'verified' && (
                    <span className="w-2 h-2 rounded-full bg-amber-500" />
                  )}
                </button>
              )
            })}
          </nav>
        </div>

        {/* 底部实时算力状态与用户退出区 */}
        <div className="p-4 border-t border-slate-100 space-y-3">
          <div className="p-3 rounded-xl bg-slate-50 border border-slate-200/70 text-[11px] space-y-1.5">
            <div className="flex items-center justify-between">
              <span className="text-slate-500">可用余额</span>
              <span className="font-mono font-bold text-slate-900">¥ {(wallet?.available_balance ?? 0).toFixed(2)}</span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-slate-500">12卡算力节点</span>
              <span className="font-mono font-semibold text-emerald-600">{totalHealthy}/{totalEndpoints} 在线</span>
            </div>
          </div>

          <div className="flex items-center justify-between gap-2 px-1">
            <div className="min-w-0">
              <div className="text-xs font-semibold text-slate-800 truncate">{user.username}</div>
              <div className="text-[10px] text-slate-400 truncate">{user.email}</div>
            </div>
            <button
              onClick={handleLogout}
              className="p-1.5 text-slate-400 hover:text-red-600 rounded-lg hover:bg-red-50 shrink-0"
              title="退出登录"
            >
              <LogOut className="w-4 h-4" />
            </button>
          </div>
        </div>
      </aside>

      {/* 右侧主内容区 */}
      <main className="flex-1 overflow-y-auto p-6 lg:p-8">
        <div className="max-w-7xl mx-auto">
          {tab === 'overview' && <OverviewPage user={user} wallet={wallet} onNavigate={setTab} />}
          {tab === 'playground' && (
            <PlaygroundPage
              clusters={clusters}
              savedApiKey={savedApiKey}
              onSaveApiKey={handleSavePlaygroundKey}
              onRefreshWallet={loadWallet}
              onNavigate={setTab}
            />
          )}
          {tab === 'keys' && (
            <ApiKeysPage user={user} onUseKeyInPlayground={handleSavePlaygroundKey} onNavigate={setTab} />
          )}
          {tab === 'billing' && <BillingPage wallet={wallet} onRefreshWallet={loadWallet} />}
          {tab === 'kyc' && (
            <KycPage
              user={user}
              onVerified={async () => {
                setUser(await apiFetch<UserInfo>('/api/v1/auth/me'))
              }}
            />
          )}
          {tab === 'clusters' && (
            <ClustersDocsPage clusters={clusters} savedApiKey={savedApiKey} onRefresh={loadClusters} />
          )}
        </div>
      </main>
    </div>
  )
}
