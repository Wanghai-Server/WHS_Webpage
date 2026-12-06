<script setup>
import { ref, computed, watch, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { FileText, TriangleAlert } from 'lucide-vue-next'
import Top_navbar from '../components/top_navbar.vue'
import Page_footer from '../components/page_footer.vue'
import ExamQuestion from '../components/exam_question.vue'
import DocViewer from '../components/doc_viewer.vue'
import MarkdownView from '../components/markdown_view.vue'
import { useAuth } from '../composables/useAuth'
import { useTips } from '../composables/useTips'
import { Copy } from 'lucide-vue-next'
import { copyText } from '../composables/clipboard.js'

const route = useRoute()
const router = useRouter()
const { t, locale } = useI18n()
const { state: authState, fetchMe } = useAuth()
const { showTip } = useTips()

// 阶段：notice（试卷说明）-> profile（个人信息）-> answering（答题）-> done（完成）
const stage = ref('notice')
const loading = ref(true)

// Minecraft Java 官方玩家名：3–16 位，仅英文字母、数字、下划线
const MC_NAME_RE = /^[a-zA-Z0-9_]{3,16}$/

// 试卷说明文档悬浮窗
const showDocViewer = ref(false)

// 个人信息
const profile = ref({
  player_name: '',
  is_premium: '',
  attempts: 0,
  passed: false,
  can_answer: true,
  submitted: false,
  verify_status: '',
  verify_note: '',
})
const playerName = ref('')
// 正版状态：'premium'（正版）/ 'offline'（离线），必选，望海不强制要求正版
const premium = ref('')
// 保存个人信息 / 触发账号复核中（H-9：点「开始答题」时才保存与验证）
const profileSaving = ref(false)

// 重审申请（防连点）：本答卷周期内只允许申请一次；重做（新答卷周期）后重置
const reviewRequested = ref(false)
const reviewing = ref(false)
// 提交/重考进行中（按钮禁用 + 圆环）
const submitting = ref(false)
const retaking = ref(false)

// 考试数据
const examConfig = ref(null)   // {total_score, questions}
const progress = ref(null)     // {answered, answered_count, all_answered}
// 每题答案（本地维护，回显 + 组件 v-model 双向绑定）
const answers = ref({})
// 每题已上传附件文件名（从服务器进度回显，供重新进入题目时展示）
const attachments = ref({})
// 当前题目组件实例（切题/提交前调用其 saveNow 保存答案）
const questionRef = ref(null)

const questionIds = computed(() => (examConfig.value ? examConfig.value.questions.map((q) => q.id) : []))
const currentId = ref(null)
const currentQuestion = computed(
  () => examConfig.value?.questions.find((q) => q.id === currentId.value) || null
)
const currentAnswer = computed(() => answers.value[currentId.value] ?? null)

// 阶段：notice（试卷说明）-> profile（个人信息）-> answering（答题）-> done（完成）

const playerNameValid = computed(() => MC_NAME_RE.test(playerName.value.trim()))
const playerNameTouched = ref(false)
const profileComplete = computed(() => playerNameValid.value && premium.value !== '')

function onPlayerNameInput(event) {
  const el = event.target
  const cleaned = String(el.value || '').replace(/[^a-zA-Z0-9_]/g, '').slice(0, 16)
  if (el.value !== cleaned) el.value = cleaned
  playerName.value = cleaned
  playerNameTouched.value = true
}

function localMessage(data) {
  const m = data && data.message
  if (!m) return t('auth.request_failed')
  return m[locale.value] || m.zh || m.en || ''
}

function authHeaders(extra = {}) {
  return {
    ...(authState.token ? { Authorization: `Bearer ${authState.token}` } : {}),
    ...extra,
  }
}

async function fetchExam() {
  const res = await fetch('/api/exam', { headers: authHeaders() })
  const data = await res.json().catch(() => ({}))
  if (res.ok) examConfig.value = data
  else showTip('error', localMessage(data))
}

async function fetchProgress() {
  const res = await fetch('/api/exam/progress', { headers: authHeaders() })
  const data = await res.json().catch(() => ({}))
  if (res.ok) {
    progress.value = data
    // 用已答内容回显每题答案与附件（附件为文件名数组，兼容旧字符串）
    for (const [qid, rec] of Object.entries(data.answered || {})) {
      answers.value[qid] = rec.answer
      attachments.value[qid] = Array.isArray(rec.attachment)
        ? rec.attachment
        : rec.attachment
          ? [rec.attachment]
          : []
    }
  }
  return data
}

async function fetchAll() {
  loading.value = true
  try {
    const res = await fetch('/api/exam/profile', { headers: authHeaders() })
    const data = await res.json().catch(() => ({}))
    if (!res.ok) {
      showTip('error', localMessage(data))
      return
    }
    profile.value = data
    playerName.value = data.player_name || ''
    premium.value = data.is_premium || ''
    // 从后端同步本答卷周期的重审申请状态（刷新页面后仍保持禁用）
    reviewRequested.value = !!data.review_requested
    await fetchExam()
    await fetchProgress()
    if (examConfig.value && questionIds.value.length) {
      currentId.value = Number(route.query.question) || questionIds.value[0]
    }
    // 复核状态优先：等待 / 被拒绝时显示复核提示，不允许进入答题
    if (profile.value.verify_status === 'pending' || profile.value.verify_status === 'rejected') {
      stage.value = 'verify'
    } else if (profile.value.passed || profile.value.submitted || profile.value.attempts >= 2) {
      // 已通过 / 当前答卷已交卷 / 次数用完 -> 完成页；重做后 submitted=0 可继续答题
      stage.value = 'done'
    } else {
      stage.value = 'notice'
    }
  } finally {
    loading.value = false
  }
}

// 保存个人信息并触发玩家名归属复核；返回后端响应（失败返回 null）。
// 只在点「开始答题」时调用，避免 premium 校验（Mojang 查询）被输入防抖反复触发。
async function saveProfile() {
  if (profileSaving.value) return null
  profileSaving.value = true
  try {
    const res = await fetch('/api/exam/profile', {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        player_name: playerName.value.trim(),
        is_premium: premium.value,
      }),
    })
    const data = await res.json().catch(() => ({}))
    if (!res.ok) {
      showTip('error', localMessage(data))
      return null
    }
    profile.value = {
      ...profile.value,
      player_name: playerName.value.trim(),
      is_premium: premium.value,
      verify_status: data.verify_status || '',
      verify_note: data.verify_note || '',
    }
    return data
  } finally {
    profileSaving.value = false
  }
}

async function startAnswer() {
  if (profileSaving.value) return
  playerNameTouched.value = true
  if (!playerNameValid.value) {
    showTip('warning', t('exam.playerNameRule'))
    return
  }
  if (!profileComplete.value) {
    showTip('warning', t('exam.profileRequired'))
    return
  }
  // 开始答题前保存资料并做归属复核（player_name 全局查重也在后端完成）
  const data = await saveProfile()
  if (!data) return
  if (data.verify_status === 'pending') {
    stage.value = 'verify'
    showTip('info', t('exam.verifySubmitted'))
    return
  }
  if (data.verify_status === 'rejected') {
    stage.value = 'verify'
    return
  }
  stage.value = 'answering'
}

// 顶部导航栏：考试期间只显示纯文本题号（上一题/下一题/提交移到题目下方）
const navRoutes = computed(() => {
  if (stage.value !== 'answering') return null
  return {
    current: { label: `${currentId.value} / ${questionIds.value.length}`, route: '' },
  }
})

// 题目下方的答题导航
const currentIndex = computed(() => questionIds.value.indexOf(currentId.value))
const isFirst = computed(() => currentIndex.value <= 0)
const isLast = computed(() => currentIndex.value === questionIds.value.length - 1)
const prevId = computed(() =>
  currentIndex.value > 0 ? questionIds.value[currentIndex.value - 1] : null
)
const nextId = computed(() =>
  currentIndex.value < questionIds.value.length - 1 ? questionIds.value[currentIndex.value + 1] : null
)

function goQuestion(id) {
  if (id == null) return
  router.replace({ query: { ...route.query, question: id } })
}

// 某题已保存：刷新进度（不自动交卷，由考生点击"提交"完成）
async function onAnswerSaved() {
  await fetchProgress()
}

async function finishExam() {
  if (submitting.value) return
  submitting.value = true
  try {
    // 交卷前保存当前题（避免最后一题的答案未入库）
    if (questionRef.value) {
      await questionRef.value.saveNow()
    }
    const res = await fetch('/api/exam/finish', { method: 'POST', headers: authHeaders() })
    const data = await res.json().catch(() => ({}))
    if (res.ok) {
      profile.value.attempts = data.attempts
      profile.value.passed = data.passed
      profile.value.can_answer = data.can_answer
      profile.value.submitted = true
      // 交卷进入新的答卷周期：后端已重置重审标记
      reviewRequested.value = false
      stage.value = 'done'
      // 交卷后才从进度接口取回每题得分（H-1：交卷前不展示分数）
      await fetchProgress()
      // 交卷（及格后权限升级为 player=2）：刷新公共用户数据，
      // 使首页等处的"正式成员"判断立即生效
      fetchMe()
    } else {
      if (data.code === 'exam_verify_pending' || data.code === 'exam_verify_rejected') {
        profile.value.verify_status = data.code === 'exam_verify_pending' ? 'pending' : 'rejected'
        stage.value = 'verify'
      }
      showTip('error', localMessage(data))
    }
  } finally {
    submitting.value = false
  }
}

// 完成页得分（从进度汇总）
const obtainedScore = computed(() => {
  const answered = progress.value?.answered || {}
  return Object.values(answered).reduce((sum, r) => sum + (r.obtained_score || 0), 0)
})

async function retake() {
  if (retaking.value) return
  retaking.value = true
  try {
    const res = await fetch('/api/exam/reset', { method: 'POST', headers: authHeaders() })
    const data = await res.json().catch(() => ({}))
    if (res.ok) {
      answers.value = {}
      attachments.value = {}
      profile.value.submitted = false
      reviewRequested.value = false
      await fetchProgress()
      currentId.value = questionIds.value[0]
      router.replace('/joinus/exam?question=' + questionIds.value[0])
      stage.value = 'answering'
      showTip('info', t('exam.retakeStarted'))
    } else {
      showTip('error', localMessage(data))
    }
  } finally {
    retaking.value = false
  }
}

async function requestReview() {
  // 防连点：本答卷周期已申请过 / 请求进行中时忽略重复点击
  if (reviewRequested.value || reviewing.value) return
  reviewing.value = true
  try {
    const res = await fetch('/api/exam/review', { method: 'POST', headers: authHeaders() })
    const data = await res.json().catch(() => ({}))
    if (res.ok) {
      reviewRequested.value = true
      showTip('info', t('exam.reviewSent'))
    } else {
      showTip('error', localMessage(data))
    }
  } finally {
    reviewing.value = false
  }
}

// 复制服务器IP
const copied = ref(false)
let copyTimer = null
async function copyIP() {
  try {
    const res = await fetch('/api/exam/get_ip', { headers: authHeaders() })
    const data = await res.json().catch(() => ({}))
    if (res.ok) {
      const ok = await copyText(data.ip)
      if (ok) {
        copied.value = true
        clearTimeout(copyTimer)
        copyTimer = setTimeout(() => (copied.value = false), 2000)
        showTip('info', t('exam.copiedIP'))
      }
    } else {
      showTip('error', localMessage(data))
    }
  } finally {
    copied.value = false
  }
}

// 路由切换（上一题/下一题/提交均通过路由变化触发）：
// 先保存当前题的答案，再切换题目（输入不再实时保存，避免快速作答丢失）。
// 注意：首次进入答题页时 URL 可能没有 ?question 参数（startAnswer 不写 URL），
// 因此不能用 oldQ != null 作为保存条件——否则第 1 题的答案会在第一次切题时被跳过。
// saveNow 对空答案/无附件/从未作答的题会自行跳过，不会产生无意义记录。
watch(
  () => route.query.question,
  async (q, oldQ) => {
    if (stage.value !== 'answering' || !questionIds.value.length) return
    if (questionRef.value) {
      await questionRef.value.saveNow()
    }
    const id = Number(q)
    if (questionIds.value.includes(id)) currentId.value = id
  }
)

onMounted(fetchAll)
</script>

<template>
  <Top_navbar :nav-routes="navRoutes" />

  <main class="exam-page">
    <div v-if="loading" class="placeholder"><span class="spinner"></span>{{ t('admin.loading') }}</div>

    <!-- 试卷说明（看完后才能填写个人信息并开始答题） -->
    <template v-else-if="stage === 'notice'">
      <section class="exam-card load-in">
        <h1 class="exam-title">{{ t('exam.noticeTitle') }}</h1>
        <div v-if="examConfig?.tips" class="notice-content">
          <MarkdownView :content="examConfig.tips" />
        </div>
        <p v-else class="notice-empty">{{ t('exam.noticeEmpty') }}</p>
        <button
          v-if="examConfig?.tips_doc"
          type="button"
          class="doc-view-btn"
          @click="showDocViewer = true"
        >
          <FileText :size="16" /> {{ t('exam.docView') }}
        </button>
        <button type="button" class="start-btn" @click="stage = 'profile'">
          {{ t('exam.noticeNext') }}
        </button>
      </section>

      <!-- 试卷文档悬浮窗 -->
      <DocViewer
        v-if="showDocViewer"
        :url="examConfig.tips_doc"
        @close="showDocViewer = false"
      />
    </template>

    <!-- 个人信息 -->
    <template v-else-if="stage === 'profile'">
      <section class="exam-card load-in">
        <h1 class="exam-title">{{ t('exam.profileTitle') }}</h1>
        <div class="player-field">
          <label class="float-field">
            <input
              v-model="playerName"
              type="text"
              placeholder=" "
              maxlength="16"
              autocomplete="off"
              spellcheck="false"
              @input="onPlayerNameInput"
              @blur="playerNameTouched = true"
            />
            <span class="float-label">{{ t('exam.playerName') }}</span>
          </label>
          <p class="name-rule" :class="{ invalid: playerNameTouched && !playerNameValid }">
            {{ t('exam.playerNameRule') }}
          </p>
          <div class="name-lock-warning">
            <TriangleAlert :size="16" />
            <span>{{ t('exam.playerNameLockWarning') }}</span>
          </div>
        </div>
        <div class="field">
          <label class="label">{{ t('exam.premiumLabel') }}</label>
          <div class="premium-options">
            <label class="premium-option">
              <input v-model="premium" type="radio" value="premium" />
              <span>{{ t('exam.premiumYes') }}</span>
            </label>
            <label class="premium-option">
              <input v-model="premium" type="radio" value="offline" />
              <span>{{ t('exam.premiumNo') }}</span>
            </label>
          </div>
          <p class="field-hint">{{ t('exam.premiumHint') }}</p>
        </div>
        <p v-if="profile.verify_status === 'rejected' && profile.verify_note" class="verify-note">
          {{ profile.verify_note }}
        </p>
        <button type="button" class="start-btn" :disabled="!profileComplete || profileSaving" @click="startAnswer">
          <span v-if="profileSaving" class="spinner"></span>
          {{ profileSaving ? t('exam.profileVerifying') : t('exam.startAnswer') }}
        </button>
      </section>
    </template>

    <!-- 游戏账号复核：等待管理员 / 被拒绝（H-9） -->
    <template v-else-if="stage === 'verify'">
      <section class="exam-card load-in verify-card">
        <h1 class="exam-title">{{ t('exam.verifyTitle') }}</h1>
        <div class="verify-state" :class="profile.verify_status">
          <p class="verify-message">
            {{ profile.verify_status === 'rejected' ? t('exam.verifyRejected') : t('exam.verifyPending') }}
          </p>
          <p v-if="profile.player_name" class="verify-player">
            {{ t('exam.playerName') }}：{{ profile.player_name }}
          </p>
          <p v-if="profile.verify_note" class="verify-note">{{ profile.verify_note }}</p>
        </div>
        <button type="button" class="start-btn" @click="stage = 'profile'">
          {{ t('exam.verifyEdit') }}
        </button>
      </section>
    </template>

    <!-- 答题 -->
    <template v-else-if="stage === 'answering'">
      <ExamQuestion
        v-if="currentQuestion"
        ref="questionRef"
        :key="currentId"
        :question="currentQuestion"
        :model-value="currentAnswer"
        :attachment="attachments[currentId] || []"
        :mode="'answer'"
        :locked="!!progress?.answered?.[currentId]"
        @update:model-value="(v) => { answers[currentId] = v }"
        @saved="onAnswerSaved"
      />

      <!-- 题目下方的答题导航：上一题 / 下一题，最后一题为提交 -->
      <div class="answer-nav load-in" style="--load-delay: 80ms">
        <button
          v-if="!isFirst"
          type="button"
          class="nav-btn"
          @click="goQuestion(prevId)"
        >
          ← {{ t('exam.prev') }}
        </button>
        <span class="nav-spacer"></span>
        <button
          v-if="!isLast"
          type="button"
          class="nav-btn primary"
          @click="goQuestion(nextId)"
        >
          {{ t('exam.next') }} →
        </button>
        <button v-else type="button" class="nav-btn submit" :disabled="submitting" @click="finishExam">
          <span v-if="submitting" class="spinner"></span>
          {{ t('exam.submit') }}
        </button>
      </div>

      <div class="answer-hint">{{ t('exam.answerLockHint') }}</div>
    </template>

    <!-- 完成 -->
    <template v-else>
      <section class="exam-card load-in done-card">
        <h1 class="exam-title">{{ t('exam.doneTitle') }}</h1>
        <div class="score-box" :class="{ passed: profile.passed }">
          <p class="score-line">{{ t('exam.totalScore', { total: examConfig?.total_score ?? 0, obtained: obtainedScore }) }}</p>
          <p class="verdict">
            {{ profile.passed ? t('exam.passed') : t('exam.failed') }}
          </p>
        </div>

        <!-- 及格后：提示白名单已加入（考试通过时后端已自动加入游戏服务器白名单） -->
        <button v-if="profile.passed" class="start-btn" @click="copyIP">
          <copy :size="18"></copy>
          <span>{{ t('exam.getIP') }}</span>
        </button>
        <p v-if="profile.passed" class="whitelist-hint">{{ t('exam.whitelistHint') }}</p>

        <!-- 仅不及格时显示操作区；及格后成绩单只展示成绩 -->
        <div v-if="!profile.passed" class="done-actions">
          <button v-if="profile.attempts < 2" type="button" class="btn retake" :disabled="retaking" @click="retake">
            <span v-if="retaking" class="spinner"></span>
            {{ t('exam.retake') }}
          </button>
          <button
            type="button"
            class="btn review"
            :disabled="reviewRequested || reviewing"
            @click="requestReview"
          >
            <span v-if="reviewing" class="spinner"></span>
            {{ reviewRequested ? t('exam.reviewRequested') : t('exam.reviewRequest') }}
          </button>
        </div>
        <p v-if="!profile.passed && profile.attempts >= 2" class="exhausted-hint">{{ t('exam.exhausted') }}</p>
      </section>
    </template>
  </main>

  <Page_footer />
</template>

<style scoped>
.exam-page {
  max-width: 720px;
  margin: 0 auto;
  padding: 100px 24px 40px;
  box-sizing: border-box;
  min-height: 60vh;
}

.placeholder {
  padding: 120px 0;
  text-align: center;
  color: var(--links-color);
}

.exam-card {
  padding: 28px;
  border-radius: 20px;
  background: var(--card-color);
  border: 1px solid rgba(148, 163, 184, 0.15);
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.12);
}

.exam-title {
  margin: 0 0 20px;
  font-size: 24px;
  font-weight: 700;
  color: var(--text-color);
  text-align: center;
}

/* 账号复核状态（H-9） */
.verify-state {
  padding: 16px 18px;
  border-radius: 14px;
  border: 1px solid rgba(245, 158, 11, 0.35);
  background: rgba(245, 158, 11, 0.08);
  margin-bottom: 18px;
}

.verify-state.rejected {
  border-color: rgba(229, 72, 77, 0.35);
  background: rgba(229, 72, 77, 0.08);
}

.verify-message {
  margin: 0 0 8px;
  font-size: 15px;
  line-height: 1.6;
  color: var(--text-color);
}

.verify-player {
  margin: 0;
  font-size: 14px;
  color: var(--links-color);
}

.verify-note {
  margin: 8px 0 0;
  font-size: 13px;
  line-height: 1.5;
  color: var(--links-color);
  white-space: pre-wrap;
  word-break: break-word;
}

/* 试卷说明（Markdown 渲染） */
.notice-content {
  margin-bottom: 20px;
  text-align: left;
  font-size: 15px;
  line-height: 1.8;
  color: var(--text-color);
  word-break: break-word;
}

.notice-content :deep(p) {
  margin: 0 0 12px;
}

.notice-content :deep(h1),
.notice-content :deep(h2),
.notice-content :deep(h3) {
  margin: 16px 0 10px;
  color: var(--text-color);
}

.notice-content :deep(ul),
.notice-content :deep(ol) {
  margin: 0 0 12px;
  padding-left: 22px;
}

.notice-content :deep(li) {
  margin-bottom: 4px;
}

.notice-content :deep(img) {
  max-width: 100%;
  border-radius: 10px;
  margin: 8px 0;
}

.notice-content :deep(a) {
  color: var(--links-color);
  text-decoration: none;
}

.notice-content :deep(code) {
  background: var(--float-bg);
  padding: 2px 6px;
  border-radius: 6px;
  font-size: 13px;
}

.notice-content :deep(pre) {
  background: var(--float-bg);
  padding: 12px;
  border-radius: 10px;
  overflow-x: auto;
}

.notice-empty {
  margin: 0 0 20px;
  text-align: center;
  color: var(--links-color);
}

/* 查看试卷文档按钮 */
.doc-view-btn {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 12px 28px;
  border-radius: 12px;
  border: 1px solid rgba(148, 163, 184, 0.35);
  background: transparent;
  color: var(--links-color);
  font: inherit;
  font-weight: 600;
  cursor: pointer;
  margin-bottom: 14px;
  transition: all 0.15s ease;
}

.doc-view-btn:hover {
  color: var(--text-color);
  background: var(--float-bg);
}

.field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 14px;
}

.label {
  font-size: 14px;
  color: var(--links-color);
}

.field input {
  width: 100%;
  box-sizing: border-box;
  padding: 12px 14px;
  border-radius: 12px;
  border: 1px solid rgba(148, 163, 184, 0.25);
  background: transparent;
  color: var(--text-color);
  font: inherit;
  outline: none;
  transition: border-color 0.2s ease;
}

.field input:focus {
  border-color: var(--text-color);
}

/* 玩家名：浮动标签 + 规则提示 + 锁定警告 */
.player-field {
  margin-bottom: 18px;
}

.name-rule {
  margin: 6px 0 0;
  font-size: 12px;
  line-height: 1.4;
  color: var(--links-color);
}

.name-rule.invalid {
  color: #e5484d;
}

.name-lock-warning {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  margin-top: 8px;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid rgba(245, 158, 11, 0.35);
  background: rgba(245, 158, 11, 0.12);
  color: var(--notice-color);
  font-size: 13px;
  line-height: 1.5;
}

.name-lock-warning svg {
  flex-shrink: 0;
  margin-top: 1px;
}

/* 正版状态单选：横向排列的选项胶囊 */
.premium-options {
  display: flex;
  gap: 10px;
}

.premium-option {
  flex: 1;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px 14px;
  border-radius: 12px;
  border: 1px solid rgba(148, 163, 184, 0.25);
  background: transparent;
  color: var(--text-color);
  font-size: 14px;
  font-weight: 600;
  cursor: pointer;
  transition:
    border-color 0.2s ease,
    background-color 0.2s ease;
}

.premium-option:has(input:checked) {
  border-color: rgba(235, 170, 40, 0.6);
  background: rgba(235, 170, 40, 0.1);
}

.premium-option input {
  width: auto;
  padding: 0;
  accent-color: #ebaa28;
}

.field-hint {
  margin: 0;
  font-size: 12.5px;
  color: var(--links-color);
}

.start-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  width: 100%;
  padding: 14px;
  border: none;
  border-radius: 12px;
  background: #ebaa28;
  color: #1f2937;
  font: inherit;
  font-weight: 700;
  cursor: pointer;
  transition: background-color 0.2s ease, opacity 0.2s ease;
}

.start-btn:hover {
  background: #d99a1f;
}

.start-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.answer-hint {
  margin-top: 14px;
  text-align: center;
  font-size: 13px;
  color: var(--links-color);
}

/* 题目下方的答题导航 */
.answer-nav {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-top: 18px;
}

.nav-spacer {
  flex: 1;
}

.nav-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 12px 26px;
  border-radius: 12px;
  border: 1px solid rgba(148, 163, 184, 0.35);
  background: transparent;
  color: var(--links-color);
  font: inherit;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.15s ease;
}

.nav-btn:hover {
  color: var(--text-color);
  background: var(--float-bg);
}

.nav-btn.primary {
  border: none;
  background: var(--text-color);
  color: var(--bg-color);
}

.nav-btn.primary:hover {
  opacity: 0.85;
  background: var(--text-color);
}

/* 提交按钮：醒目强调色 */
.nav-btn.submit {
  border: none;
  background: #ebaa28;
  color: #1f2937;
  font-weight: 700;
}

.nav-btn.submit:hover {
  background: #d99a1f;
  opacity: 1;
}

@media (max-width: 768px) {
  .answer-nav {
    flex-wrap: wrap;
  }

  .nav-btn {
    flex: 1;
    text-align: center;
    padding: 12px 10px;
  }

  .nav-spacer {
    display: none;
  }
}

.done-card {
  text-align: center;
}

.score-box {
  padding: 20px;
  border-radius: 16px;
  background: var(--float-bg);
  margin-bottom: 20px;
}

.score-box.passed {
  background: rgba(46, 158, 91, 0.12);
}

.score-line {
  margin: 0 0 8px;
  font-size: 20px;
  font-weight: 700;
  color: var(--text-color);
}

.verdict {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  color: var(--text-color);
}

.exhausted-hint {
  margin: 0 0 16px;
  color: #e5484d;
  font-size: 14px;
}

/* 及格后的白名单提示（小字） */
.whitelist-hint {
  margin-top: 16px;
  font-size: 12.5px;
  color: var(--links-color);
}

.done-actions {
  display: flex;
  justify-content: center;
  gap: 12px;
  margin-bottom: 14px;
}

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 12px 24px;
  border-radius: 12px;
  font: inherit;
  font-weight: 600;
  cursor: pointer;
  border: none;
}

.btn.retake {
  background: var(--text-color);
  color: var(--bg-color);
}

.btn.review {
  background: transparent;
  border: 1px solid rgba(148, 163, 184, 0.35);
  color: var(--links-color);
}

.btn.review:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
</style>
