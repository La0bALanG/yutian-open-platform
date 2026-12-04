import React, { useState } from 'react'
import { BookOpen, Check, Copy, Cpu, Power, RefreshCw, Server } from 'lucide-react'
import { apiFetch, ClustersSnapshot } from '../api'

interface Props {
  clusters: ClustersSnapshot | null
  savedApiKey: string
  onRefresh: () => void
}

export const ClustersDocsPage: React.FC<Props> = ({ clusters, savedApiKey, onRefresh }) => {
  const [probing, setProbing] = useState(false)
  const [copiedId, setCopiedId] = useState('')

  const origin = window.location.origin
  const keySample = savedApiKey || 'sk-yt-xxxxxxxxxxxxxxxxxxxx'

  const pythonSdkSnippet = `from openai import OpenAI

# 只需将 base_url 指向誉天开放平台，100% 兼容官方 OpenAI Python SDK
client = OpenAI(
    base_url="${origin}/v1",
    api_key="${keySample}",
)

# 1. 调用 NVIDIA L40S 通用问答主力池（Qwen3.8-27B FP8）
resp = client.chat.completions.create(
    model="yutian-chat",
    messages=[{"role": "user", "content": "请简述 PagedAttention 的核心原理"}],
)
print(resp.choices[0].message.content)

# 2. 调用华为昇腾 910B1 百亿 MoE 深度思考专线（强制信创合规锁定）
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
        print(delta.content, end="", flush=True)`

  const curlSnippet = `curl ${origin}/v1/chat/completions \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer ${keySample}" \\
  -H "X-Yutian-Policy: auto-scene" \\
  -d '{
    "model": "yutian-rag-long",
    "messages": [
      {"role": "system", "content": "你是誉天企业知识库 RAG 问答助手"},
      {"role": "user", "content": "如何通过前缀缓存降低长文本推理成本？"}
    ],
    "stream": true
  }'`

  const triggerProbe = async () => {
    setProbing(true)
    try {
      await apiFetch('/api/v1/clusters/probe', { method: 'POST' })
      onRefresh()
    } finally {
      setProbing(false)
    }
  }

  const toggleFault = async (endpointId: string, currentlyHealthy: boolean) => {
    await apiFetch(`/api/v1/clusters/mock-fault/${endpointId}?down=${currentlyHealthy ? 'true' : 'false'}`, {
      method: 'POST',
    })
    onRefresh()
  }

  const copyText = async (id: string, txt: string) => {
    // 兼容公网 HTTP 非安全上下文：navigator.clipboard 不可用时降级使用隐藏 textarea 复制
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(txt)
    } else {
      const ta = document.createElement('textarea')
      ta.value = txt
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      document.body.removeChild(ta)
    }
    setCopiedId(id)
    setTimeout(() => setCopiedId(''), 1800)
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-bold text-slate-900">12 卡异构集群拓扑与接入文档</h1>
          <p className="text-xs text-slate-500 mt-0.5">
            当前运行模式：<span className="font-mono font-semibold text-brand-600">{clusters?.env_mode || '-'}</span>
            {' · '}限流引擎：<span className="font-mono font-semibold">{clusters?.ratelimit_backend || 'memory'}</span>
          </p>
        </div>
        <button
          onClick={triggerProbe}
          className="px-3.5 py-2 bg-white border border-slate-200 hover:bg-slate-50 rounded-lg text-xs font-medium text-slate-700 flex items-center gap-1.5"
        >
          <RefreshCw className={`w-3.5 h-3.5 ${probing ? 'animate-spin' : ''}`} /> 立即探活全部节点
        </button>
      </div>

      {/* 异构推理池实时拓扑卡片 */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {(clusters?.pools || []).map((pool) => (
          <div key={pool.name} className="bg-white rounded-xl border border-slate-200/80 p-5 space-y-3">
            <div className="flex items-start justify-between gap-2">
              <div>
                <div className="flex items-center gap-2">
                  <Cpu className={`w-4 h-4 ${pool.cluster === 'ascend-910b1' ? 'text-emerald-600' : 'text-blue-600'}`} />
                  <h2 className="text-sm font-bold text-slate-900">{pool.display_name}</h2>
                </div>
                <div className="text-[11px] text-slate-500 mt-0.5 font-mono">
                  池 ID: {pool.name} · 路由策略: {pool.routing_strategy}
                </div>
              </div>
              <span
                className={`px-2 py-0.5 rounded-full text-[11px] font-semibold ${
                  pool.healthy_count === pool.total_count
                    ? 'bg-emerald-100 text-emerald-700'
                    : pool.healthy_count > 0
                      ? 'bg-amber-100 text-amber-700'
                      : 'bg-red-100 text-red-700'
                }`}
              >
                {pool.healthy_count}/{pool.total_count} 健康
              </span>
            </div>

            <div className="space-y-2">
              {pool.endpoints.map((ep) => (
                <div key={ep.id} className="p-3 rounded-lg bg-slate-50 border border-slate-200/70 flex flex-wrap items-center justify-between gap-2 text-xs">
                  <div className="flex items-center gap-2.5">
                    <span className={`w-2.5 h-2.5 rounded-full ${ep.healthy ? 'bg-emerald-500' : 'bg-red-500'}`} />
                    <div>
                      <div className="font-mono font-semibold text-slate-800">
                        {ep.id} <span className="text-[10px] font-normal text-slate-500">({ep.engine.toUpperCase()} · {ep.devices})</span>
                      </div>
                      <div className="text-[10px] text-slate-500 font-mono">
                        {ep.base_url} · 上游: {ep.upstream_model} · 探活: {ep.last_latency_ms}ms · 并发: {ep.inflight}/{ep.max_inflight}
                      </div>
                    </div>
                  </div>
                  {clusters?.env_mode === 'dev_mock' && (
                    <button
                      onClick={() => toggleFault(ep.id, ep.healthy)}
                      className={`px-2.5 py-1 rounded text-[11px] font-medium flex items-center gap-1 border transition ${
                        ep.healthy
                          ? 'border-red-200 bg-red-50 text-red-700 hover:bg-red-100'
                          : 'border-emerald-200 bg-emerald-50 text-emerald-700 hover:bg-emerald-100'
                      }`}
                    >
                      <Power className="w-3 h-3" /> {ep.healthy ? '模拟宕机' : '恢复上线'}
                    </button>
                  )}
                </div>
              ))}
            </div>
          </div>
        ))}
      </div>

      {/* 模型价目表 */}
      <div className="bg-white rounded-xl border border-slate-200/80 overflow-hidden">
        <div className="px-5 py-3.5 border-b border-slate-100 flex items-center gap-2">
          <Server className="w-4 h-4 text-brand-600" />
          <h2 className="text-sm font-bold text-slate-900">模型目录与价格表（单位：元 / 百万 Token，复刻缓存命中折价）</h2>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="bg-slate-50 text-slate-500">
              <tr>
                <th className="px-4 py-2.5">模型 ID</th>
                <th className="px-4 py-2.5">算力底座</th>
                <th className="px-4 py-2.5 text-right">输入（未命中）</th>
                <th className="px-4 py-2.5 text-right text-emerald-700">输入（缓存命中）</th>
                <th className="px-4 py-2.5 text-right">输出</th>
                <th className="px-4 py-2.5 text-right">最大上下文</th>
                <th className="px-4 py-2.5">说明</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {(clusters?.models || []).map((m) => (
                <tr key={m.id} className="hover:bg-slate-50/70">
                  <td className="px-4 py-3 font-mono font-bold text-slate-900 whitespace-nowrap">{m.id}</td>
                  <td className="px-4 py-3 whitespace-nowrap">
                    <span className={`inline-block whitespace-nowrap px-2 py-0.5 rounded text-[11px] font-medium ${m.cluster_affinity === 'ascend-910b1' ? 'bg-emerald-100 text-emerald-700' : 'bg-blue-100 text-blue-700'}`}>
                      {m.cluster_affinity}
                    </span>
                  </td>
                  <td className="px-4 py-3 text-right font-mono">¥{m.price_input_per_m.toFixed(2)}</td>
                  <td className="px-4 py-3 text-right font-mono font-bold text-emerald-600">¥{m.price_cache_hit_per_m.toFixed(2)}</td>
                  <td className="px-4 py-3 text-right font-mono">¥{m.price_output_per_m.toFixed(2)}</td>
                  <td className="px-4 py-3 text-right font-mono">{(m.max_context_tokens / 1024).toFixed(0)}K</td>
                  <td className="px-4 py-3 text-slate-500">{m.description}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      {/* 快速接入代码示例 */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="bg-slate-950 text-slate-100 rounded-xl p-5 space-y-3">
          <div className="flex items-center justify-between">
            <div className="text-xs font-semibold flex items-center gap-1.5 text-brand-300">
              <BookOpen className="w-4 h-4" /> OpenAI Python SDK 接入示例
            </div>
            <button
              onClick={() => copyText('py', pythonSdkSnippet)}
              className="px-2.5 py-1 bg-white/10 hover:bg-white/20 rounded text-[11px] flex items-center gap-1"
            >
              {copiedId === 'py' ? <Check className="w-3 h-3 text-emerald-400" /> : <Copy className="w-3 h-3" />}
              {copiedId === 'py' ? '已复制' : '复制代码'}
            </button>
          </div>
          <pre className="text-[11px] font-mono leading-relaxed overflow-x-auto text-slate-300">{pythonSdkSnippet}</pre>
        </div>

        <div className="bg-slate-950 text-slate-100 rounded-xl p-5 space-y-3">
          <div className="flex items-center justify-between">
            <div className="text-xs font-semibold flex items-center gap-1.5 text-emerald-300">
              <BookOpen className="w-4 h-4" /> cURL 流式调用示例
            </div>
            <button
              onClick={() => copyText('curl', curlSnippet)}
              className="px-2.5 py-1 bg-white/10 hover:bg-white/20 rounded text-[11px] flex items-center gap-1"
            >
              {copiedId === 'curl' ? <Check className="w-3 h-3 text-emerald-400" /> : <Copy className="w-3 h-3" />}
              {copiedId === 'curl' ? '已复制' : '复制命令'}
            </button>
          </div>
          <pre className="text-[11px] font-mono leading-relaxed overflow-x-auto text-slate-300">{curlSnippet}</pre>
        </div>
      </div>
    </div>
  )
}
