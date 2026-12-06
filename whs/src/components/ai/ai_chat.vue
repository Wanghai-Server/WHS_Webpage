<script setup>
/**
 * 可复用 AI 聊天组件。
 *
 * - 独立 AI 页与悬浮助手都只使用本组件，不重复实现聊天逻辑；
 * - 浏览器只调用本站 /api/ai/*，不直连 GamesAI；
 * - 账号选择复用工程管理的 McAccountPicker 与 preferredPlayer，不区分正版 / 离线。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, RouterLink } from 'vue-router'
import { Bot, Send, Square, ChevronDown, User, X, Maximize2, MoreVertical, History } from 'lucide-vue-next'
import MarkdownView from '../markdown_view.vue'
import McAccountPicker from '../mc_account_picker.vue'
import { preferredPlayer, rememberPlayer } from '../../composables/useProjectPlayer'
import { useAuth } from '../../composables/useAuth'
import { loginLocation } from '../../composables/loginRedirect'
import {
  AiApiError,
  fetchAiSession,
  cancelAiChat,
  fetchAiAccounts,
  fetchAiStatus,
  localMessage,
  streamAiChat,
} from '../../composables/ai/api'

const props = defineProps({
  // page：独立页面；popup：悬浮助手
  mode: { type: String, default: 'page' },
})
const emit = defineEmits(['close', 'fullscreen'])

const { t } = useI18n()
const route = useRoute()
const { state: authState } = useAuth()

const status = ref(null)
const accounts = ref([])
const account = ref('')
const loadingAccounts = ref(false)
const input = ref('')
const messages = ref([])
const sending = ref(false)
const error = ref('')
const scrollRef = ref(null)
const inputRef = ref(null)
const activeChatId = ref('')
const settingsOpen = ref(false)
const settingsRef = ref(null)
const historyRounds = ref([])
const historySummary = ref(null)
const sessionLoading = ref(false)
const visibleRoundStart = ref(0)
const drawerOpen = ref(false)
let controller = null
let statusTimer = null
let sessionSeq = 0

const isLoggedIn = computed(() => !!authState.token)
const permission = computed(() => authState.user?.permission ?? 0)
// 会话历史加载期间暂时禁用发送，避免历史快照与新消息重复
const canUse = computed(() => isLoggedIn.value && permission.value >= 2 && !sessionLoading.value)
const aiReady = computed(() => status.value?.available === true)
const loginTo = computed(() => loginLocation(route))

const visibleRounds = computed(() => historyRounds.value.slice(visibleRoundStart.value))
// 历史轮次（当前显示的部分）+ 本次打开后新产生的消息
const displayMessages = computed(() => {
  const output = []
  for (const round of visibleRounds.value) {
    for (const message of round.messages || []) {
      output.push({ ...message, roundIndex: round.index })
    }
  }
  output.push(...messages.value)
  return output
})
// 左侧抽屉按最新轮次在前展示（预览已由后端截断）
const drawerRounds = computed(() => [...historyRounds.value].reverse())
const hasOlderRounds = computed(() => visibleRoundStart.value > 0)

const statusText = computed(() => {
  if (!status.value) return t('pages.ai.statusChecking')
  if (status.value.available) return t('pages.ai.statusReady')
  if (!status.value.enabled) return t('pages.ai.statusDisabled')
  if (status.value.connected) return t('pages.ai.statusUnsupported')
  return t('pages.ai.statusOffline')
})

// 后端错误码 -> 文案 key
const ERROR_KEYS = {
  ai_unavailable: 'unavailable',
  ai_unsupported: 'unsupported',
  ai_disabled: 'disabled',
  ai_forbidden: 'forbidden',
  ai_no_account: 'noAccount',
  ai_account_invalid: 'accountInvalid',
  ai_no_session: 'noSession',
  ai_content_empty: 'empty',
  ai_content_too_long: 'tooLong',
  ai_request_invalid: 'invalid',
  ai_busy: 'busy',
  ai_timeout: 'timeout',
  ai_stream_too_large: 'tooLongAnswer',
  ai_cancel_failed: 'cancelFailed',
  ai_cancelled: 'cancelled',
  ai_internal: 'internal',
  ai_failed: 'failed',
}

function errorText(code, fallback = '') {
  const key = ERROR_KEYS[code]
  if (key) return t(`pages.ai.errors.${key}`)
  // SSE message 是固定双语文案；后端错误响应也是 {zh, en}
  return localMessage(fallback) || t('pages.ai.errors.failed')
}

async function loadStatus() {
  try {
    // 登录后带 token 才能拿到完整状态；匿名只返回 {enabled, available}
    status.value = await fetchAiStatus(authState.token)
  } catch (e) {
    if (e instanceof AiApiError && (e.status === 401 || e.status === 403)) {
      // 令牌失效 / 账号被封禁：状态按未登录处理，不把 401/403 当错误展示
      try {
        status.value = await fetchAiStatus('')
      } catch {
        status.value = { enabled: false, available: false }
      }
      return
    }
    status.value = { enabled: false, connected: false, available: false, error: e.message }
  }
}

async function loadAccounts() {
  if (!authState.token) {
    accounts.value = []
    account.value = ''
    return
  }
  loadingAccounts.value = true
  try {
    const data = await fetchAiAccounts(authState.token)
    accounts.value = data.accounts
    const keep = account.value
    const valid = data.accounts.some((item) => item.name === keep)
    account.value = valid ? keep : preferredPlayer(data.accounts, data.default)
  } catch {
    accounts.value = []
    account.value = ''
  } finally {
    loadingAccounts.value = false
  }
}

async function loadSession() {
  const seq = ++sessionSeq
  historyRounds.value = []
  historySummary.value = null
  visibleRoundStart.value = 0
  if (!authState.token || !account.value || permission.value < 2) {
    // 取消/失效时也要清掉加载态，避免旧请求的 finally 被 seq 丢弃后卡在禁用状态
    sessionLoading.value = false
    return
  }
  sessionLoading.value = true
  try {
    const data = await fetchAiSession(authState.token, account.value)
    if (seq !== sessionSeq) return
    if (data && data.available) {
      historyRounds.value = Array.isArray(data.rounds) ? data.rounds : []
      historySummary.value = data.summary || null
      // 默认只显示最近 3 轮，其余通过「加载更多」/左侧抽屉查看
      visibleRoundStart.value = Math.max(0, historyRounds.value.length - 3)
    }
  } catch (e) {
    if (seq === sessionSeq) {
      historyRounds.value = []
      historySummary.value = null
      visibleRoundStart.value = 0
    }
  } finally {
    if (seq === sessionSeq) {
      sessionLoading.value = false
      if (historyRounds.value.length) scrollToBottom()
    }
  }
}

onMounted(() => {
  refreshStatus()
  loadAccounts()
  document.addEventListener('click', closeSettingsOnOutside)
})

function closeSettingsOnOutside(event) {
  if (!settingsOpen.value) return
  if (settingsRef.value && settingsRef.value.contains(event.target)) return
  settingsOpen.value = false
}

// 与工程管理保持一致：切换账号后写入本地记忆，并重新加载该账号的会话
watch(account, (name) => {
  if (name) rememberPlayer(name)
  if (controller) {
    controller.abort()
    controller = null
  }
  activeChatId.value = ''
  sending.value = false
  messages.value = []
  error.value = ''
  drawerOpen.value = false
  loadSession()
})

function onAccountPicked(name) {
  account.value = name
  settingsOpen.value = false
}

// 从左侧抽屉选择某一轮：加载该轮及之后的记录，并滚动定位
function showRound(round) {
  if (!round) return
  const position = historyRounds.value.findIndex((item) => item.index === round.index)
  if (position < 0) return
  if (position < visibleRoundStart.value) visibleRoundStart.value = position
  drawerOpen.value = false
  nextTick(() => {
    const el = scrollRef.value?.querySelector(`[data-round-index="${round.index}"]`)
    el?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  })
}

// 聊天区滚动到顶部时出现的「加载更多」：每次向前补 3 轮，并保持视口位置
function loadMoreRounds() {
  if (visibleRoundStart.value <= 0) return
  const el = scrollRef.value
  const before = el ? el.scrollHeight : 0
  visibleRoundStart.value = Math.max(0, visibleRoundStart.value - 3)
  nextTick(() => {
    if (el) el.scrollTop += el.scrollHeight - before
  })
}

// peer 是后台异步连接的：未就绪时每 10 秒重查一次，连上后停止
async function refreshStatus() {
  await loadStatus()
  if (status.value?.available || statusTimer) return
  statusTimer = setInterval(async () => {
    await loadStatus()
    if (status.value?.available) {
      clearInterval(statusTimer)
      statusTimer = null
    }
  }, 10000)
}

onBeforeUnmount(() => {
  sessionSeq += 1
  if (statusTimer) {
    clearInterval(statusTimer)
    statusTimer = null
  }
  document.removeEventListener('click', closeSettingsOnOutside)
  if (controller) controller.abort()
})

watch(
  () => authState.token,
  (token) => {
    messages.value = []
    error.value = ''
    historyRounds.value = []
    historySummary.value = null
    visibleRoundStart.value = 0
    drawerOpen.value = false
    if (token) {
      loadAccounts()
      loadSession()
    } else {
      accounts.value = []
      account.value = ''
    }
    loadStatus()
  }
)

// 权限可能在 fetchMe 后更新（例如从缓存里的低权限变为正式成员），重新加载会话
watch(permission, () => {
  if (authState.token && account.value) loadSession()
})

function scrollToBottom() {
  nextTick(() => {
    const el = scrollRef.value
    if (el) el.scrollTop = el.scrollHeight
  })
}

function genChatId() {
  const cryptoObj = globalThis.crypto
  if (cryptoObj && cryptoObj.randomUUID) return cryptoObj.randomUUID().replace(/-/g, '')
  return `ai${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`
}

async function send() {
  const content = input.value.trim()
  if (!content || sending.value) return
  if (!canUse.value) return
  if (!account.value) {
    error.value = t('pages.ai.noAccount')
    return
  }
  if (!aiReady.value) {
    error.value = t('pages.ai.errors.unavailable')
    return
  }

  error.value = ''
  messages.value.push({ role: 'user', content })
  messages.value.push({
    role: 'assistant',
    content: '',
    thinking: '',
    tools: [],
    notice: '',
    model: '',
    streaming: true,
    stopped: false,
    error: '',
  })
  const chatId = genChatId()
  activeChatId.value = chatId
  input.value = ''
  sending.value = true
  controller = new AbortController()
  scrollToBottom()

  try {
    await streamAiChat({
      token: authState.token,
      chatId,
      account: account.value,
      content,
      signal: controller.signal,
      onEvent: (event, data) => {
        const item = messages.value[messages.value.length - 1]
        if (!item || item.role !== 'assistant') return
        if (event === 'delta') {
          item.content += data.text || ''
          scrollToBottom()
        } else if (event === 'thinking') {
          item.thinking += data.text || ''
          scrollToBottom()
        } else if (event === 'tool') {
          item.tools.push({
            id: data.id || '',
            name: data.name || '',
            arguments: data.arguments || '',
          })
          scrollToBottom()
        } else if (event === 'notice') {
          item.notice = data.text || ''
        } else if (event === 'start') {
          item.model = data.model || ''
        } else if (event === 'error') {
          item.error = errorText(data.code, data.message)
          error.value = item.error
        } else if (event === 'done') {
          item.streaming = false
          item.stopped = !!data.stopped
        }
      },
    })
  } catch (e) {
    const item = messages.value[messages.value.length - 1]
    if (e && e.name === 'AbortError') {
      if (item) {
        item.streaming = false
        item.stopped = true
      }
    } else {
      const message = e instanceof AiApiError && e.message
        ? e.message
        : errorText(e?.code, e?.message || t('pages.ai.errors.failed'))
      if (item) {
        item.streaming = false
        item.error = message
      }
      error.value = message
    }
  } finally {
    const item = messages.value[messages.value.length - 1]
    if (item && item.role === 'assistant') item.streaming = false
    sending.value = false
    activeChatId.value = ''
    controller = null
    scrollToBottom()
  }
}

async function stop() {
  if (!sending.value) return
  const chatId = activeChatId.value
  try {
    await cancelAiChat(authState.token, chatId)
  } catch (e) {
    // 取消失败时明确告诉用户，而不是静默当作已取消
    const message = e instanceof AiApiError && e.message
      ? e.message
      : errorText('ai_cancel_failed')
    const item = messages.value[messages.value.length - 1]
    if (item && item.role === 'assistant') item.notice = message
    error.value = message
  }
  if (controller) controller.abort()
}

function onKeydown(event) {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault()
    send()
  }
}
</script>

<template>
  <section class="ai-chat" :class="`mode-${mode}`">
    <header class="ai-head">
      <div class="ai-head-main">
        <span class="ai-avatar"><Bot :size="20" /></span>
        <div class="ai-head-text">
          <h2>{{ t('pages.ai.title') }}</h2>
          <span class="ai-status" :class="{ ready: aiReady }">
            <span class="ai-dot"></span>{{ statusText }}
          </span>
        </div>
      </div>
      <div class="ai-actions">
        <button
          type="button"
          class="ai-icon-btn"
          :aria-label="t('pages.ai.history')"
          :title="t('pages.ai.history')"
          :aria-expanded="drawerOpen"
          @click.stop="drawerOpen = !drawerOpen; settingsOpen = false"
        >
          <History :size="18" />
        </button>
        <div v-if="accounts.length > 0" ref="settingsRef" class="ai-settings-wrap">
          <button
            type="button"
            class="ai-icon-btn"
            :aria-label="t('pages.ai.settings')"
            :title="t('pages.ai.settings')"
            @click.stop="settingsOpen = !settingsOpen"
          >
            <MoreVertical :size="18" />
          </button>
          <Transition name="dropdown">
            <div v-if="settingsOpen" class="ai-settings" @click.stop>
              <span class="ai-settings-title">{{ t('pages.ai.settings') }}</span>
              <McAccountPicker
                v-if="accounts.length > 1"
                :accounts="accounts"
                :model-value="account"
                :show-remember="false"
                @update:model-value="onAccountPicked"
              />
              <span v-else class="ai-account-name">
                <User :size="14" />{{ account }}
              </span>
            </div>
          </Transition>
        </div>
        <button
          v-if="mode === 'popup'"
          type="button"
          class="ai-icon-btn"
          :aria-label="t('pages.ai.fullscreen')"
          :title="t('pages.ai.fullscreen')"
          @click="emit('fullscreen')"
        >
          <Maximize2 :size="18" />
        </button>
        <button
          v-if="mode === 'popup'"
          type="button"
          class="ai-icon-btn"
          :aria-label="t('pages.ai.close')"
          :title="t('pages.ai.close')"
          @click="emit('close')"
        >
          <X :size="18" />
        </button>
      </div>
    </header>

    <!-- 左侧会话抽屉：列出当前账号的全部轮次（预览截断） -->
    <Transition name="drawer">
      <div v-if="drawerOpen" class="ai-drawer-layer" @click.self="drawerOpen = false">
      <aside class="ai-drawer" role="dialog" :aria-label="t('pages.ai.history')">
        <header class="ai-drawer-head">
          <h3>{{ t('pages.ai.history') }}</h3>
          <button
            type="button"
            class="ai-icon-btn"
            :aria-label="t('pages.ai.close')"
            :title="t('pages.ai.close')"
            @click="drawerOpen = false"
          >
            <X :size="16" />
          </button>
        </header>
        <div class="ai-drawer-body">
          <p v-if="sessionLoading" class="ai-drawer-empty">{{ t('pages.ai.sessionLoading') }}</p>
          <p v-else-if="!historyRounds.length" class="ai-drawer-empty">{{ t('pages.ai.noHistory') }}</p>
          <template v-else>
            <button
              v-for="round in drawerRounds"
              :key="round.index"
              type="button"
              class="ai-drawer-item"
              @click="showRound(round)"
            >
              <span class="ai-drawer-index">#{{ round.index }}</span>
              <span class="ai-drawer-preview">{{ round.preview || '…' }}</span>
            </button>
          </template>
        </div>
      </aside>
      </div>
    </Transition>

    <!-- 未登录 / 权限不足 / 未绑定账号 -->
    <div v-if="!isLoggedIn" class="ai-gate">
      <p>{{ t('pages.ai.loginRequired') }}</p>
      <RouterLink :to="loginTo" class="ai-btn primary">{{ t('pages.ai.login') }}</RouterLink>
    </div>
    <div v-else-if="permission < 2" class="ai-gate">
      <p>{{ t('pages.ai.permissionRequired') }}</p>
      <RouterLink to="/joinus" class="ai-btn primary">{{ t('pageTitle.joinus') }}</RouterLink>
    </div>
    <div v-else-if="loadingAccounts" class="ai-gate">
      <p>{{ t('pages.ai.statusChecking') }}</p>
    </div>
    <div v-else-if="accounts.length === 0" class="ai-gate">
      <p>{{ t('pages.ai.noAccount') }}</p>
    </div>

    <template v-else>
      <div ref="scrollRef" class="ai-messages">
        <button
          v-if="hasOlderRounds"
          type="button"
          class="ai-load-more"
          :disabled="sessionLoading"
          @click="loadMoreRounds"
        >
          {{ t('pages.ai.loadMore') }}
        </button>
        <p v-if="displayMessages.length === 0" class="ai-empty">
          {{ sessionLoading ? t('pages.ai.sessionLoading') : t('pages.ai.empty') }}
        </p>

        <div
          v-for="(msg, index) in displayMessages"
          :key="index"
          class="ai-message"
          :class="msg.role"
          :data-round-index="msg.roundIndex ?? null"
        >
          <template v-if="msg.role === 'user'">
            <div class="ai-bubble user-bubble">{{ msg.content }}</div>
          </template>

          <template v-else>
            <div class="ai-bubble assistant-bubble">
              <details v-if="msg.thinking" class="ai-thinking">
                <summary>
                  <ChevronDown :size="14" />
                  {{ t('pages.ai.thinking') }}
                </summary>
                <pre>{{ msg.thinking }}</pre>
              </details>

              <div v-if="msg.tools && msg.tools.length" class="ai-tools">
                <span class="ai-tools-title">{{ t('pages.ai.tools') }}</span>
                <div v-for="tool in msg.tools" :key="tool.id || tool.name" class="ai-tool">
                  <span class="ai-tool-name">{{ tool.name }}</span>
                  <code v-if="tool.arguments" class="ai-tool-args">{{ tool.arguments }}</code>
                </div>
              </div>

              <MarkdownView v-if="msg.content" :content="msg.content" />
              <span v-else-if="msg.streaming" class="ai-typing" aria-hidden="true">
                <span></span><span></span><span></span>
              </span>

              <p v-if="msg.notice" class="ai-notice">{{ msg.notice }}</p>
              <p v-if="msg.error" class="ai-error">{{ msg.error }}</p>
              <p v-else-if="msg.stopped" class="ai-stopped">{{ t('pages.ai.errors.cancelled') }}</p>
            </div>
          </template>
        </div>
      </div>

      <p v-if="error" class="ai-error ai-error-bar">{{ error }}</p>

      <footer class="ai-composer">
        <textarea
          ref="inputRef"
          v-model="input"
          class="ai-input"
          rows="2"
          :placeholder="t('pages.ai.placeholder')"
          :disabled="!canUse"
          @keydown="onKeydown"
        ></textarea>
        <button
          v-if="sending"
          type="button"
          class="ai-send stop"
          :aria-label="t('pages.ai.stop')"
          @click="stop"
        >
          <Square :size="18" />
        </button>
        <button
          v-else
          type="button"
          class="ai-send"
          :disabled="!input.trim() || !canUse || !aiReady"
          :aria-label="t('pages.ai.send')"
          @click="send"
        >
          <Send :size="18" />
        </button>
      </footer>
    </template>
  </section>
</template>

<style scoped>
.ai-chat {
  position: relative;
  display: flex;
  flex-direction: column;
  min-height: 0;
  background: var(--card-color);
  border: 1px solid rgba(148, 163, 184, 0.18);
  border-radius: 20px;
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.08);
  overflow: hidden;
}

.ai-chat.mode-page {
  flex: none;
  width: 80%;
  max-width: none;
  height: calc(100vh - 72px);
  min-height: 0;
  margin: 0 auto;
  border: none;
  border-radius: 0;
  background: transparent;
  box-shadow: none;
}

.ai-chat.mode-popup {
  position: fixed;
  left: 24px;
  bottom: 88px;
  z-index: 2600;
  width: min(420px, calc(100vw - 48px));
  height: min(640px, calc(100vh - 140px));
  border-radius: 16px;
  background: var(--navbar-bg);
  border: 1px solid rgba(148, 163, 184, 0.15);
  -webkit-backdrop-filter: blur(12px);
  backdrop-filter: blur(12px);
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.12);
  pointer-events: auto;
  animation: ai-popup-in 0.25s cubic-bezier(0.22, 1, 0.36, 1);
}

@keyframes ai-popup-in {
  from {
    opacity: 0;
    transform: translateY(12px) scale(0.96);
  }
  to {
    opacity: 1;
    transform: none;
  }
}

.ai-head {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 18px;
  border-bottom: 1px solid rgba(148, 163, 184, 0.15);
}

.ai-head-main {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.ai-avatar {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 36px;
  height: 36px;
  border-radius: 12px;
  background: rgba(235, 170, 40, 0.14);
  color: #ebaa28;
  flex-shrink: 0;
}

.ai-head-text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.ai-head-text h2 {
  margin: 0;
  font-size: 16px;
  font-weight: 700;
  color: var(--text-color);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.ai-status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--links-color);
}

.ai-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #94a3b8;
}

.ai-status.ready .ai-dot {
  background: #22c55e;
  box-shadow: 0 0 8px rgba(34, 197, 94, 0.7);
}

.ai-actions {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}

.ai-settings-wrap {
  position: relative;
}

.ai-icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  padding: 0;
  border: none;
  border-radius: 999px;
  background: transparent;
  color: var(--links-color);
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease;
}

.ai-icon-btn:hover {
  background: var(--float-bg);
  color: var(--text-color);
}

.ai-settings {
  position: absolute;
  top: 40px;
  right: 0;
  z-index: 10;
  width: min(300px, calc(100vw - 48px));
  padding: 14px;
  border-radius: 14px;
  /* 与导航栏用户菜单一致的毛玻璃背景 */
  background: var(--navbar-bg);
  border: 1px solid rgba(148, 163, 184, 0.15);
  -webkit-backdrop-filter: blur(12px);
  backdrop-filter: blur(12px);
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.12);
  transform-origin: top right;
}

.ai-settings-title {
  display: block;
  margin-bottom: 8px;
  font-size: 13px;
  font-weight: 700;
  color: var(--links-color);
}

/* 聊天区顶部：还有更早轮次时出现 */
.ai-load-more {
  align-self: center;
  margin: 4px auto 10px;
  padding: 6px 14px;
  border: 1px solid rgba(148, 163, 184, 0.22);
  border-radius: 999px;
  background: var(--float-bg);
  color: var(--links-color);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  transition: color 0.15s ease, border-color 0.15s ease;
}

.ai-load-more:hover:not(:disabled) {
  color: var(--text-color);
  border-color: rgba(148, 163, 184, 0.4);
}

.ai-load-more:disabled {
  opacity: 0.6;
  cursor: default;
}

/* 左侧会话抽屉 */
.ai-drawer-layer {
  position: absolute;
  inset: 0;
  z-index: 40;
  display: flex;
  background: rgba(15, 23, 42, 0.28);
  -webkit-backdrop-filter: blur(2px);
  backdrop-filter: blur(2px);
}

.ai-drawer {
  display: flex;
  flex-direction: column;
  width: min(280px, 84%);
  height: 100%;
  background: var(--navbar-bg);
  border-right: 1px solid rgba(148, 163, 184, 0.15);
  -webkit-backdrop-filter: blur(12px);
  backdrop-filter: blur(12px);
  box-shadow: 8px 0 32px rgba(0, 0, 0, 0.12);
}

/* 左侧会话抽屉：打开/关闭共用同一组过渡（Vue <Transition name="drawer">） */
.drawer-enter-active,
.drawer-leave-active {
  transition: opacity 0.2s ease;
}

.drawer-enter-from,
.drawer-leave-to {
  opacity: 0;
}

.drawer-enter-active .ai-drawer,
.drawer-leave-active .ai-drawer {
  transition: transform 0.2s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.2s ease;
}

.drawer-enter-from .ai-drawer,
.drawer-leave-to .ai-drawer {
  opacity: 0;
  transform: translateX(-12px);
}

@media (prefers-reduced-motion: reduce) {
  .drawer-enter-active,
  .drawer-leave-active,
  .drawer-enter-active .ai-drawer,
  .drawer-leave-active .ai-drawer {
    transition: none;
  }
}

.ai-drawer-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 12px 14px;
  border-bottom: 1px solid rgba(148, 163, 184, 0.15);
}

.ai-drawer-head h3 {
  margin: 0;
  font-size: 15px;
  color: var(--text-color);
}

.ai-drawer-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 8px;
}

.ai-drawer-empty {
  margin: 12px 8px;
  font-size: 13px;
  color: var(--links-color);
}

.ai-drawer-item {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  width: 100%;
  padding: 8px 10px;
  border: none;
  border-radius: 10px;
  background: transparent;
  color: var(--text-color);
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.ai-drawer-item:hover {
  background: var(--float-bg);
}

.ai-drawer-index {
  flex: none;
  font-size: 12px;
  color: var(--links-color);
}

.ai-drawer-preview {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 13px;
}

.ai-gate {
  padding: 48px 24px;
  text-align: center;
  color: var(--links-color);
  font-size: 14px;
  line-height: 1.7;
}

.ai-gate p {
  margin: 0 0 16px;
}

.ai-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 9px 22px;
  border-radius: 999px;
  border: none;
  background: #ebaa28;
  color: #1f2937;
  font: inherit;
  font-size: 14px;
  font-weight: 700;
  text-decoration: none;
  cursor: pointer;
}

.ai-account-name {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  color: var(--text-color);
}

.ai-messages {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 18px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.ai-empty {
  margin: auto 0;
  padding: 24px 12px;
  text-align: center;
  color: var(--links-color);
  font-size: 13.5px;
  line-height: 1.8;
}

.ai-message {
  display: flex;
}

.ai-message.user {
  justify-content: flex-end;
}

.ai-bubble {
  max-width: 92%;
  border-radius: 16px;
  padding: 12px 14px;
  font-size: 14px;
  line-height: 1.7;
  word-break: break-word;
}

.user-bubble {
  background: #ebaa28;
  color: #1f2937;
  white-space: pre-wrap;
  border-bottom-right-radius: 6px;
}

.assistant-bubble {
  width: 100%;
  background: var(--float-bg);
  color: var(--text-color);
  border-bottom-left-radius: 6px;
}

.ai-thinking {
  margin-bottom: 10px;
  font-size: 12.5px;
  color: var(--links-color);
}

.ai-thinking summary {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  cursor: pointer;
  user-select: none;
}

.ai-thinking pre {
  margin: 8px 0 0;
  padding: 10px;
  border-radius: 10px;
  background: rgba(148, 163, 184, 0.1);
  white-space: pre-wrap;
  word-break: break-word;
  font-family: inherit;
  max-height: 220px;
  overflow-y: auto;
}

.ai-tools {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 10px;
}

.ai-tools-title {
  font-size: 12px;
  font-weight: 700;
  color: var(--links-color);
}

.ai-tool {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 8px 10px;
  border-radius: 10px;
  border: 1px solid rgba(235, 170, 40, 0.35);
  background: rgba(235, 170, 40, 0.06);
}

.ai-tool-name {
  font-size: 12.5px;
  font-weight: 700;
  color: #ebaa28;
}

.ai-tool-args {
  font-size: 12px;
  color: var(--links-color);
  word-break: break-all;
  white-space: pre-wrap;
}

.ai-typing {
  display: inline-flex;
  gap: 4px;
  padding: 4px 0;
}

.ai-typing span {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--links-color);
  animation: ai-bounce 1.2s infinite ease-in-out;
}

.ai-typing span:nth-child(2) {
  animation-delay: 0.15s;
}

.ai-typing span:nth-child(3) {
  animation-delay: 0.3s;
}

@keyframes ai-bounce {
  0%, 80%, 100% { transform: translateY(0); opacity: 0.5; }
  40% { transform: translateY(-4px); opacity: 1; }
}

.ai-notice {
  margin: 8px 0 0;
  font-size: 12.5px;
  color: var(--links-color);
}

.ai-error {
  margin: 8px 0 0;
  font-size: 12.5px;
  color: #ef4444;
}

.ai-error-bar {
  margin: 0;
  padding: 8px 18px;
  border-top: 1px solid rgba(239, 68, 68, 0.25);
  background: rgba(239, 68, 68, 0.08);
}

.ai-stopped {
  margin: 8px 0 0;
  font-size: 12.5px;
  color: var(--links-color);
}

.ai-composer {
  display: flex;
  align-items: flex-end;
  gap: 10px;
  padding: 12px 14px;
  border-top: 1px solid rgba(148, 163, 184, 0.15);
}

.ai-input {
  flex: 1;
  resize: none;
  max-height: 140px;
  padding: 10px 12px;
  border-radius: 12px;
  border: 1px solid rgba(148, 163, 184, 0.28);
  background: var(--bg-color);
  color: var(--text-color);
  font: inherit;
  font-size: 14px;
  line-height: 1.6;
  outline: none;
}

.ai-input:focus {
  border-color: rgba(235, 170, 40, 0.6);
}

.ai-send {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 42px;
  height: 42px;
  flex-shrink: 0;
  border: none;
  border-radius: 999px;
  background: #ebaa28;
  color: #1f2937;
  cursor: pointer;
  transition: background-color 0.15s ease, opacity 0.15s ease;
}

.ai-send:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.ai-send.stop {
  background: #ef4444;
  color: #ffffff;
}

@media (max-width: 768px) {
  .ai-chat.mode-page {
    width: 100%;
    height: calc(100vh - 72px);
    min-height: 0;
    border-radius: 0;
  }

  .ai-chat.mode-popup {
    left: 12px;
    right: 12px;
    width: auto;
    bottom: 84px;
    height: min(68vh, 560px);
  }

  .ai-messages {
    padding: 14px;
  }
}
</style>
