// 誉天开放平台 — 前端统一 API 请求封装与 SSE 流式解析客户端

export interface UserInfo {
  id: number
  email: string
  username: string
  role: string
  kyc_status: 'unverified' | 'pending' | 'verified' | 'rejected'
  created_at: string
}

export interface WalletInfo {
  available_balance: number
  frozen_balance: number
  total_recharged: number
  total_spent: number
}

export interface ApiKeyItem {
  id: number
  name: string
  key_prefix: string
  status: 'active' | 'disabled' | 'revoked'
  budget_limit_cny: number | null
  spent_cny: number
  rpm_limit: number
  tpm_limit: number
  last_used_at: string | null
  created_at: string
}

export interface VirtualModelInfo {
  id: string
  display_name: string
  description: string
  scene: string
  cluster_affinity: string
  domestic_compliant: boolean
  price_input_per_m: number
  price_cache_hit_per_m: number
  price_output_per_m: number
  max_context_tokens: number
  supports_reasoning: boolean
  primary_pool: string
  fallback_pool: string | null
}

export interface EndpointStatus {
  id: string
  base_url: string
  upstream_model: string
  engine: string
  devices: string
  healthy: boolean
  inflight: number
  max_inflight: number
  last_latency_ms: number
  last_error: string
}

export interface PoolStatus {
  name: string
  display_name: string
  cluster: string
  routing_strategy: string
  healthy_count: number
  total_count: number
  endpoints: EndpointStatus[]
}

export interface ClustersSnapshot {
  env_mode: string
  ratelimit_backend?: string
  pools: PoolStatus[]
  models: VirtualModelInfo[]
}

const TOKEN_KEY = 'yutian_jwt_token'

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY)
}

export function setToken(tok: string | null): void {
  if (tok) localStorage.setItem(TOKEN_KEY, tok)
  else localStorage.removeItem(TOKEN_KEY)
}

export async function apiFetch<T>(path: string, options: RequestInit = {}): Promise<T> {
  const token = getToken()
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...((options.headers as Record<string, string>) || {}),
  }
  if (token && !headers.Authorization) {
    headers.Authorization = `Bearer ${token}`
  }

  const resp = await fetch(path, { ...options, headers })
  if (!resp.ok) {
    let msg = `请求失败（HTTP ${resp.status}）`
    try {
      const err = await resp.json()
      if (typeof err.detail === 'string') msg = err.detail
      else if (err.detail?.message) msg = err.detail.message
    } catch {
      // ignore json parse failure
    }
    throw new Error(msg)
  }
  return resp.json() as Promise<T>
}

export interface StreamTelemetry {
  requestId: string
  cluster: string
  pool: string
  endpoint: string
  engine: string
  fallback: boolean
  policy: string
  ttftMs: number
  totalMs: number
  promptTokens: number
  cachedTokens: number
  completionTokens: number
}

// 直接对接 OpenAI 兼容 /v1/chat/completions SSE 流式接口，并提取全部誉天透明观测头
export async function streamChatCompletion(params: {
  apiKey: string
  model: string
  policy: string
  messages: Array<{ role: string; content: string }>
  temperature: number
  maxTokens: number
  signal?: AbortSignal
  onHeaders?: (t: Partial<StreamTelemetry>) => void
  onDelta: (delta: { content?: string; reasoning?: string }) => void
  onDone: (t: StreamTelemetry) => void
}): Promise<void> {
  const t0 = performance.now()
  let tFirst: number | null = null

  const resp = await fetch('/v1/chat/completions', {
    method: 'POST',
    signal: params.signal,
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${params.apiKey}`,
      'X-Yutian-Policy': params.policy,
    },
    body: JSON.stringify({
      model: params.model,
      messages: params.messages,
      temperature: params.temperature,
      max_tokens: params.maxTokens,
      stream: true,
    }),
  })

  if (!resp.ok) {
    let msg = `推理调用失败（HTTP ${resp.status}）`
    try {
      const err = await resp.json()
      if (typeof err.detail === 'string') msg = err.detail
      else if (err.detail?.message) msg = err.detail.message
    } catch {
      // ignore
    }
    throw new Error(msg)
  }

  const telemetry: StreamTelemetry = {
    requestId: resp.headers.get('X-Yutian-Request-Id') || '',
    cluster: resp.headers.get('X-Yutian-Cluster') || '-',
    pool: resp.headers.get('X-Yutian-Pool') || '-',
    endpoint: resp.headers.get('X-Yutian-Endpoint') || '-',
    engine: resp.headers.get('X-Yutian-Engine') || '-',
    fallback: resp.headers.get('X-Yutian-Fallback') === 'true',
    policy: resp.headers.get('X-Yutian-Policy') || params.policy,
    ttftMs: 0,
    totalMs: 0,
    promptTokens: 0,
    cachedTokens: 0,
    completionTokens: 0,
  }
  params.onHeaders?.(telemetry)

  const reader = resp.body?.getReader()
  if (!reader) throw new Error('浏览器不支持流式响应读取')
  const decoder = new TextDecoder('utf-8')
  let buf = ''

  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buf += decoder.decode(value, { stream: true })
    const lines = buf.split('\n')
    buf = lines.pop() || ''

    for (const raw of lines) {
      const line = raw.trim()
      if (!line.startsWith('data:')) continue
      const dataStr = line.slice(5).trim()
      if (dataStr === '[DONE]') continue
      try {
        const obj = JSON.parse(dataStr)
        if (obj.error?.message) throw new Error(obj.error.message)
        if (obj.usage) {
          telemetry.promptTokens = obj.usage.prompt_tokens || telemetry.promptTokens
          telemetry.completionTokens = obj.usage.completion_tokens || telemetry.completionTokens
          telemetry.cachedTokens = obj.usage.prompt_tokens_details?.cached_tokens || telemetry.cachedTokens
        }
        const delta = obj.choices?.[0]?.delta
        if (delta) {
          const piece = delta.content || delta.reasoning_content || ''
          if (piece && tFirst === null) {
            tFirst = performance.now()
            telemetry.ttftMs = Math.round(tFirst - t0)
          }
          if (delta.content || delta.reasoning_content) {
            params.onDelta({ content: delta.content, reasoning: delta.reasoning_content })
          }
        }
      } catch (e) {
        if (e instanceof Error && e.message && !e.message.includes('JSON')) throw e
      }
    }
  }

  telemetry.totalMs = Math.round(performance.now() - t0)
  if (!telemetry.ttftMs) telemetry.ttftMs = telemetry.totalMs
  params.onDone(telemetry)
}
