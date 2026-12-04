import React, { useEffect, useRef, useState } from 'react'
import { Activity, AlertCircle, Brain, ChevronDown, ChevronRight, FileText, Send, Shield, Square, Trash2 } from 'lucide-react'
import { ClustersSnapshot, streamChatCompletion, StreamTelemetry } from '../api'

interface ChatMsg {
  id: string
  role: 'user' | 'assistant'
  content: string
  reasoning?: string
  telemetry?: StreamTelemetry
}

interface Props {
  clusters: ClustersSnapshot | null
  savedApiKey: string
  onSaveApiKey: (k: string) => void
  onRefreshWallet: () => void
  onNavigate: (tab: string) => void
}

const SAMPLE_RAG_DOC =
  '【誉天科技企业知识库合规制度（节选）】\n' +
  Array.from(
    { length: 24 },
    (_, i) =>
      `第 ${String(i + 1).padStart(2, '0')} 条：公司涉密研发与金融合规业务在调用大模型时须遵循实名准入、国产昇腾算力优先、前缀缓存复用降本及全链路审计原则。`,
  ).join('\n')

export const PlaygroundPage: React.FC<Props> = ({
  clusters,
  savedApiKey,
  onSaveApiKey,
  onRefreshWallet,
  onNavigate,
}) => {
  const chatModels = (clusters?.models || []).filter((m) => !['rag_embed', 'rag_rerank'].includes(m.scene))
  const [model, setModel] = useState('yutian-chat')
  const [policy, setPolicy] = useState('default')
  const [apiKey, setApiKey] = useState(savedApiKey)
  const [systemPrompt, setSystemPrompt] = useState('你是誉天开放平台专业 AI 助手，请准确、简洁地回答用户问题。')
  const [input, setInput] = useState('')
  const [temperature, setTemperature] = useState(0.2)
  const [maxTokens, setMaxTokens] = useState(256)
  const [messages, setMessages] = useState<ChatMsg[]>([])
  const [streaming, setStreaming] = useState(false)
  const [lastTel, setLastTel] = useState<StreamTelemetry | null>(null)
  const [error, setError] = useState('')
  const [collapsedReasoning, setCollapsedReasoning] = useState<Record<string, boolean>>({})
  const abortRef = useRef<AbortController | null>(null)

  useEffect(() => {
    if (savedApiKey && !apiKey) setApiKey(savedApiKey)
  }, [savedApiKey])

  const selectedModelMeta = chatModels.find((m) => m.id === model)

  const handleSend = async () => {
    if (!input.trim() || streaming) return
    if (!apiKey.trim()) {
      setError('请先填写您创建的 API Key（sk-yt-...），或在“API Keys”页面新建后自动填入。')
      return
    }
    onSaveApiKey(apiKey.trim())
    setError('')

    const userMsg: ChatMsg = { id: `u-${Date.now()}`, role: 'user', content: input.trim() }
    const assistantId = `a-${Date.now()}`
    const assistantMsg: ChatMsg = { id: assistantId, role: 'assistant', content: '', reasoning: '' }
    const historyForReq = [
      ...(systemPrompt.trim() ? [{ role: 'system', content: systemPrompt.trim() }] : []),
      ...messages.map((m) => ({ role: m.role, content: m.content })),
      { role: 'user', content: userMsg.content },
    ]

    setMessages((prev) => [...prev, userMsg, assistantMsg])
    setInput('')
    setStreaming(true)
    const ctrl = new AbortController()
    abortRef.current = ctrl

    try {
      await streamChatCompletion({
        apiKey: apiKey.trim(),
        model,
        policy,
        messages: historyForReq,
        temperature,
        maxTokens,
        signal: ctrl.signal,
        onHeaders: (partial) => setLastTel((prev) => ({ ...(prev || ({} as StreamTelemetry)), ...partial } as StreamTelemetry)),
        onDelta: ({ content, reasoning }) => {
          setMessages((prev) =>
            prev.map((m) =>
              m.id === assistantId
                ? {
                    ...m,
                    content: m.content + (content || ''),
                    reasoning: (m.reasoning || '') + (reasoning || ''),
                  }
                : m,
            ),
          )
        },
        onDone: (tel) => {
          setLastTel(tel)
          setMessages((prev) => prev.map((m) => (m.id === assistantId ? { ...m, telemetry: tel } : m)))
          onRefreshWallet()
        },
      })
    } catch (err) {
      if ((err as Error).name !== 'AbortError') {
        setError(err instanceof Error ? err.message : '调用失败')
        setMessages((prev) => prev.filter((m) => m.id !== assistantId))
      } else {
        onRefreshWallet()
      }
    } finally {
      setStreaming(false)
      abortRef.current = null
    }
  }

  const estCost = (() => {
    if (!lastTel || !selectedModelMeta) return null
    const miss = Math.max(0, lastTel.promptTokens - lastTel.cachedTokens)
    const cost =
      (miss * selectedModelMeta.price_input_per_m +
        lastTel.cachedTokens * selectedModelMeta.price_cache_hit_per_m +
        lastTel.completionTokens * selectedModelMeta.price_output_per_m) /
      1e6
    const saved =
      (lastTel.cachedTokens * (selectedModelMeta.price_input_per_m - selectedModelMeta.price_cache_hit_per_m)) / 1e6
    return { cost, saved }
  })()

  return (
    <div className="grid grid-cols-1 xl:grid-cols-12 gap-4 h-[calc(100vh-110px)] min-h-[620px]">
      {/* 左侧参数与异构路由控制栏 */}
      <div className="xl:col-span-3 bg-white rounded-xl border border-slate-200/80 p-4 flex flex-col gap-3.5 overflow-y-auto">
        <div>
          <label className="block text-xs font-semibold text-slate-700 mb-1.5">调用凭证（API Key）</label>
          <input
            type="password"
            value={apiKey}
            onChange={(e) => setApiKey(e.target.value)}
            placeholder="粘贴 sk-yt-..."
            className="w-full px-3 py-2 text-xs font-mono border border-slate-200 rounded-lg focus:outline-none focus:border-brand-500"
          />
          {!apiKey && (
            <button onClick={() => onNavigate('keys')} className="mt-1 text-[11px] text-brand-600 hover:underline">
              还没有 Key？前往 API Keys 创建 →
            </button>
          )}
        </div>

        <div>
          <label className="block text-xs font-semibold text-slate-700 mb-1.5">选择模型</label>
          <div className="space-y-1.5">
            {chatModels.map((m) => (
              <button
                key={m.id}
                type="button"
                onClick={() => setModel(m.id)}
                className={`w-full text-left p-2.5 rounded-lg border text-xs transition ${
                  model === m.id
                    ? 'border-brand-600 bg-brand-50/70 ring-1 ring-brand-600/20'
                    : 'border-slate-200 hover:bg-slate-50'
                }`}
              >
                <div className="flex items-center justify-between gap-1">
                  <span className="font-mono font-semibold text-slate-900">{m.id}</span>
                  <span
                    className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
                      m.cluster_affinity === 'ascend-910b1'
                        ? 'bg-emerald-100 text-emerald-700'
                        : 'bg-blue-100 text-blue-700'
                    }`}
                  >
                    {m.cluster_affinity === 'ascend-910b1' ? '昇腾 910B1' : 'L40S'}
                  </span>
                </div>
                <div className="text-[10px] text-slate-500 mt-1">
                  输入 ¥{m.price_input_per_m} · 命中 ¥{m.price_cache_hit_per_m} · 输出 ¥{m.price_output_per_m} /M
                </div>
              </button>
            ))}
          </div>
        </div>

        <div>
          <label className="block text-xs font-semibold text-slate-700 mb-1.5">路由策略（X-Yutian-Policy）</label>
          <select
            value={policy}
            onChange={(e) => setPolicy(e.target.value)}
            className="w-full px-3 py-2 text-xs border border-slate-200 rounded-lg bg-white focus:outline-none focus:border-brand-500"
          >
            <option value="default">default（按虚拟模型默认主池 + 异常降级）</option>
            <option value="auto-scene">auto-scene（超长输入自动分流至 SGLang RAG 池）</option>
            <option value="domestic-only">domestic-only（信创合规强制锁定华为昇腾集群）</option>
          </select>
        </div>

        <div>
          <div className="flex items-center justify-between mb-1">
            <label className="text-xs font-semibold text-slate-700">System Prompt（前缀缓存测试区）</label>
            <button
              type="button"
              onClick={() => { setModel('yutian-rag-long'); setSystemPrompt(SAMPLE_RAG_DOC) }}
              className="text-[10px] text-brand-600 hover:underline flex items-center gap-0.5"
            >
              <FileText className="w-3 h-3" /> 填入长文档
            </button>
          </div>
          <textarea
            rows={4}
            value={systemPrompt}
            onChange={(e) => setSystemPrompt(e.target.value)}
            className="w-full p-2.5 text-xs border border-slate-200 rounded-lg focus:outline-none focus:border-brand-500"
          />
          <div className="text-[10px] text-slate-400 mt-0.5">提示：使用同一长文档连续发两次问题，右侧可直观看到缓存命中与省钱额</div>
        </div>

        <div className="grid grid-cols-2 gap-2.5">
          <div>
            <label className="block text-[11px] text-slate-600 mb-1">Temperature: {temperature}</label>
            <input
              type="range"
              min="0"
              max="1"
              step="0.1"
              value={temperature}
              onChange={(e) => setTemperature(parseFloat(e.target.value))}
              className="w-full accent-brand-600"
            />
          </div>
          <div>
            <label className="block text-[11px] text-slate-600 mb-1">Max Tokens</label>
            <input
              type="number"
              min={16}
              max={4096}
              value={maxTokens}
              onChange={(e) => setMaxTokens(Number(e.target.value))}
              className="w-full px-2 py-1 text-xs border border-slate-200 rounded"
            />
          </div>
        </div>
      </div>

      {/* 中间对话区 */}
      <div className="xl:col-span-6 bg-white rounded-xl border border-slate-200/80 flex flex-col overflow-hidden">
        <div className="px-4 py-3 border-b border-slate-100 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <span className="text-sm font-semibold text-slate-900">在线调试台（Playground）</span>
            <span className="text-[11px] px-2 py-0.5 bg-slate-100 text-slate-600 rounded-full font-mono">{model}</span>
          </div>
          <button
            onClick={() => { setMessages([]); setLastTel(null) }}
            className="text-xs text-slate-500 hover:text-red-600 flex items-center gap-1"
          >
            <Trash2 className="w-3.5 h-3.5" /> 清空对话
          </button>
        </div>

        {error && (
          <div className="mx-4 mt-3 p-3 rounded-lg bg-red-50 border border-red-200 text-red-700 text-xs flex items-center gap-2">
            <AlertCircle className="w-4 h-4 shrink-0" />
            <span>{error}</span>
          </div>
        )}

        <div className="flex-1 overflow-y-auto p-4 space-y-4">
          {messages.length === 0 ? (
            <div className="h-full flex flex-col items-center justify-center text-center text-slate-400 px-6">
              <div className="w-12 h-12 rounded-2xl bg-brand-50 text-brand-600 flex items-center justify-center mb-3">
                <Brain className="w-6 h-6" />
              </div>
              <div className="text-sm font-medium text-slate-700">实时体验异构大模型流式推理</div>
              <div className="text-xs text-slate-400 mt-1 max-w-sm">
                试着切换左侧模型体验 NVIDIA L40S 通用问答、SGLang 长文档前缀缓存折价，或华为昇腾 910B1 的深度思考流（reasoning_content）。
              </div>
            </div>
          ) : (
            messages.map((m) => (
              <div key={m.id} className={`flex ${m.role === 'user' ? 'justify-end' : 'justify-start'}`}>
                <div
                  className={`max-w-[88%] rounded-xl px-4 py-3 text-sm leading-relaxed ${
                    m.role === 'user'
                      ? 'bg-brand-600 text-white'
                      : 'bg-slate-50 border border-slate-200/80 text-slate-800'
                  }`}
                >
                  {m.reasoning && (
                    <div className="mb-2.5 border-l-2 border-emerald-500 pl-3">
                      <button
                        type="button"
                        onClick={() => setCollapsedReasoning((prev) => ({ ...prev, [m.id]: !prev[m.id] }))}
                        className="flex items-center gap-1 text-xs font-medium text-emerald-700 mb-1"
                      >
                        {collapsedReasoning[m.id] ? <ChevronRight className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
                        昇腾深度思考过程（reasoning_content）
                      </button>
                      {!collapsedReasoning[m.id] && (
                        <div className="text-xs text-slate-500 whitespace-pre-wrap">{m.reasoning}</div>
                      )}
                    </div>
                  )}
                  <div className="whitespace-pre-wrap break-words">{m.content || (streaming ? '思考生成中...' : '')}</div>
                </div>
              </div>
            ))
          )}
        </div>

        <div className="p-3 border-t border-slate-100 bg-slate-50/50">
          <div className="flex gap-2">
            <input
              type="text"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); handleSend() } }}
              placeholder="输入测试问题，按 Enter 发送..."
              className="flex-1 px-3.5 py-2.5 text-sm bg-white border border-slate-200 rounded-lg focus:outline-none focus:border-brand-500"
            />
            {streaming ? (
              <button
                type="button"
                onClick={() => abortRef.current?.abort()}
                className="px-4 py-2.5 bg-red-600 hover:bg-red-700 text-white rounded-lg text-xs font-medium flex items-center gap-1.5"
              >
                <Square className="w-3.5 h-3.5" /> 停止并结算
              </button>
            ) : (
              <button
                type="button"
                onClick={handleSend}
                className="px-4 py-2.5 bg-brand-600 hover:bg-brand-700 text-white rounded-lg text-xs font-medium flex items-center gap-1.5"
              >
                <Send className="w-3.5 h-3.5" /> 发送
              </button>
            )}
          </div>
        </div>
      </div>

      {/* 右侧透明路由与计费观测仪 */}
      <div className="xl:col-span-3 bg-white rounded-xl border border-slate-200/80 p-4 flex flex-col gap-4 overflow-y-auto">
        <div className="flex items-center gap-2 border-b border-slate-100 pb-3">
          <Activity className="w-4 h-4 text-brand-600" />
          <span className="text-sm font-semibold text-slate-900">实时路由与计费观测仪</span>
        </div>

        {lastTel ? (
          <div className="space-y-3 text-xs">
            <div className="p-3 rounded-lg bg-slate-50 border border-slate-200/70 space-y-2">
              <div className="flex justify-between items-center gap-2">
                <span className="text-slate-500 whitespace-nowrap shrink-0">命中物理集群</span>
                <span
                  className={`px-2 py-0.5 rounded font-semibold whitespace-nowrap ${
                    lastTel.cluster === 'ascend-910b1' ? 'bg-emerald-100 text-emerald-700' : 'bg-blue-100 text-blue-700'
                  }`}
                >
                  {lastTel.cluster}
                </span>
              </div>
              <div className="flex justify-between items-center gap-2"><span className="text-slate-500 whitespace-nowrap shrink-0">目标推理池</span><span className="font-mono truncate">{lastTel.pool}</span></div>
              <div className="flex justify-between items-center gap-2"><span className="text-slate-500 whitespace-nowrap shrink-0">执行副本节点</span><span className="font-mono font-medium truncate">{lastTel.endpoint}</span></div>
              <div className="flex justify-between items-center gap-2"><span className="text-slate-500 whitespace-nowrap shrink-0">底层推理引擎</span><span className="font-mono uppercase">{lastTel.engine}</span></div>
              <div className="flex justify-between items-center gap-2">
                <span className="text-slate-500 whitespace-nowrap shrink-0">熔断降级状态</span>
                <span className={`whitespace-nowrap ${lastTel.fallback ? 'text-amber-600 font-bold' : 'text-slate-700'}`}>
                  {lastTel.fallback ? '是（已降级）' : '否（主池直连）'}
                </span>
              </div>
            </div>

            <div className="grid grid-cols-2 gap-2">
              <div className="p-3 rounded-lg bg-brand-50/60 border border-brand-100">
                <div className="text-[10px] text-slate-500">首字延迟 TTFT</div>
                <div className="text-base font-bold text-brand-700 mt-0.5">{lastTel.ttftMs} ms</div>
              </div>
              <div className="p-3 rounded-lg bg-slate-50 border border-slate-200/70">
                <div className="text-[10px] text-slate-500">端到端总耗时</div>
                <div className="text-base font-bold text-slate-800 mt-0.5">{lastTel.totalMs} ms</div>
              </div>
            </div>

            <div className="p-3 rounded-lg bg-emerald-50/70 border border-emerald-200/70 space-y-1.5">
              <div className="font-semibold text-emerald-900 flex items-center gap-1">
                <Shield className="w-3.5 h-3.5" /> 本轮精确 Token 与折价计费
              </div>
              <div className="flex justify-between"><span className="text-slate-600">总输入 Token</span><span className="font-mono">{lastTel.promptTokens}</span></div>
              <div className="flex justify-between"><span className="text-emerald-700 font-medium">前缀缓存命中 Token</span><span className="font-mono font-bold text-emerald-700">{lastTel.cachedTokens}</span></div>
              <div className="flex justify-between"><span className="text-slate-600">生成输出 Token</span><span className="font-mono">{lastTel.completionTokens}</span></div>
              {estCost && (
                <>
                  <div className="border-t border-emerald-200/70 my-1.5 pt-1.5 flex justify-between font-semibold">
                    <span className="text-slate-800">本轮实扣费用</span>
                    <span className="font-mono text-slate-900">¥ {estCost.cost.toFixed(6)}</span>
                  </div>
                  <div className="flex justify-between text-emerald-700 font-medium">
                    <span>缓存命中节省</span>
                    <span className="font-mono">¥ {estCost.saved.toFixed(6)}</span>
                  </div>
                </>
              )}
            </div>
          </div>
        ) : (
          <div className="text-xs text-slate-400 leading-relaxed">
            发送任意请求后，此处将实时解析网关响应头（<code className="text-slate-600">X-Yutian-Cluster</code>、<code className="text-slate-600">X-Yutian-Endpoint</code> 等），直观展示异构算力调度路径、缓存命中与计费明细。
          </div>
        )}
      </div>
    </div>
  )
}
