<script setup>
import { ref, computed } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { Eye, EyeOff } from 'lucide-vue-next'
import ForgotPassword from './forgot_password.vue'
import HcaptchaBox from './hcaptcha_box.vue'
import { useAuth } from '../composables/useAuth'
import { sha256 } from '../composables/sha256'
import { useHcaptchaSiteKey } from '../composables/useHcaptchaSiteKey'
import { useTips } from '../composables/useTips'
import { EMAIL_RE, useEmailCode } from '../composables/useEmailCode'
import { safeRedirect } from '../composables/loginRedirect'

const emit = defineEmits(['switch-register'])

const { t, locale } = useI18n()
const router = useRouter()
const route = useRoute()
const { setAuth, fetchMe } = useAuth()
const { showTip } = useTips()

const PASSWORD_ASCII_RE = /^[\x00-\x7F]+$/

// 'account'：账密登录；'email'：邮箱验证码登录
const mode = ref('account')
const identifier = ref('')
const password = ref('')
const showPassword = ref(false)
const email = ref('')
const code = ref('')
const loading = ref(false)
const hcaptchaToken = ref('')
const hcaptchaSiteKey = useHcaptchaSiteKey()
const captchaRef = ref(null)
const showForgot = ref(false)
const challenge = ref(null)
const challengeCode = ref('')
const challengeLoading = ref(false)
const { sending: sendingCode, cooldown: sendCooldown, send: sendEmailCode } = useEmailCode()

const captchaTheme = computed(() => {
  const html = document.documentElement
  if (html.classList.contains('dark')) return 'dark'
  if (html.classList.contains('light')) return 'light'
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
})

function onVerify(token) {
  hcaptchaToken.value = token
}

function onCaptchaExpired() {
  hcaptchaToken.value = ''
  showTip('warning', t('auth.captcha_expired'))
}

function onCaptchaError(err) {
  // hCaptcha 的 error 事件常为瞬时（如网络抖动），组件随后仍可正常使用，
  // 因此这里只清空 token 并记录日志，不弹出误导性的“加载失败”提示。
  hcaptchaToken.value = ''
  console.warn('hCaptcha error:', err)
}

function localMessage(data) {
  const m = data && data.message
  if (!m) return t('auth.request_failed')
  return m[locale.value] || m.zh || m.en || ''
}

function completeLogin(data) {
  setAuth(data.user || { uid: data.uid })
  fetchMe() // 登录成功：刷新公共用户数据（操作变更后统一重新拉取）
  // 权限 < 2（guest/user，尚未通过入服考试）：跳转"加入我们"（考试入口）
  const permission = data.user?.permission ?? 0
  const fallback = permission >= 2 ? `/user/${data.user.uid}` : '/joinus'
  // 从哪里被要求登录，就回哪里；直接访问 /login 时仍回个人主页
  router.push(permission >= 2 ? safeRedirect(route.query.redirect, fallback) : fallback)
}

async function submit() {
  loading.value = true
  try {
    let body
    if (mode.value === 'account') {
      if (!identifier.value.trim()) { showTip('warning', t('auth.identifier_required')); return }
      if (!password.value) { showTip('warning', t('auth.password_required')); return }
      if (!PASSWORD_ASCII_RE.test(password.value)) { showTip('warning', t('auth.password_ascii')); return }
      const passwordHash = await sha256(password.value)
      body = { identifier: identifier.value.trim(), password: passwordHash }
    } else {
      if (!EMAIL_RE.test(email.value.trim())) { showTip('warning', t('auth.email_invalid')); return }
      if (!code.value.trim()) { showTip('warning', t('auth.code_required')); return }
      body = { identifier: email.value.trim(), code: code.value.trim() }
    }

    // 人机验证仅"发送验证码"时需要，登录提交不再要求

    const res = await fetch('/api/user/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
    const data = await res.json().catch(() => ({}))

    if (res.ok) {
      completeLogin(data)
      return
    }
    if (data.code === 'login_ip_challenge') {
      challenge.value = data
      challengeCode.value = ''
      showTip('info', localMessage(data) || t('auth.ip_challenge'))
      return
    }

    // 统一错误提示（不区分账号不存在 / 密码错误，避免账号枚举）
    showTip('error', localMessage(data))
  } catch(e) {
    showTip('error', t('auth.request_failed'))
    console.warn(e)
  } finally {
    loading.value = false
  }
}

async function submitChallenge() {
  if (!challenge.value || !challengeCode.value.trim()) {
    showTip('warning', t('auth.code_required'))
    return
  }
  challengeLoading.value = true
  try {
    const res = await fetch('/api/user/login/verify_ip', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        challenge_id: challenge.value.challenge_id,
        code: challengeCode.value.trim(),
      }),
    })
    const data = await res.json().catch(() => ({}))
    if (res.ok) {
      challenge.value = null
      completeLogin(data)
      return
    }
    showTip('error', localMessage(data))
  } catch (e) {
    showTip('error', t('auth.request_failed'))
    console.warn(e)
  } finally {
    challengeLoading.value = false
  }
}

async function sendCode() {
  await sendEmailCode(email.value, {
    hcaptchaToken: hcaptchaToken.value,
    resetCaptcha: () => {
      hcaptchaToken.value = ''
      captchaRef.value?.reset()
    },
  })
}
</script>

<template>
  <div class="login-form">
    <h1 class="form-title">{{ t('auth.title') }}</h1>

    <div class="mode-tabs">
      <button
        type="button"
        :class="{ active: mode === 'account' }"
        @click="mode = 'account'"
      >{{ t('auth.account_mode') }}</button>
      <button
        type="button"
        :class="{ active: mode === 'email' }"
        @click="mode = 'email'"
      >{{ t('auth.email_mode') }}</button>
    </div>

    <form class="form" novalidate @submit.prevent="submit">
      <!-- 账密登录 -->
      <template v-if="mode === 'account'">
        <label class="float-field">
          <input v-model="identifier" type="text" placeholder=" " autocomplete="username" />
          <span class="float-label">{{ t('auth.identifier') }}</span>
        </label>
        <div class="pwd-field">
          <label class="float-field">
            <input
              v-model="password"
              :type="showPassword ? 'text' : 'password'"
              placeholder=" "
              autocomplete="current-password"
            />
            <span class="float-label">{{ t('auth.password') }}</span>
          </label>
          <button
            type="button"
            class="pwd-toggle"
            :aria-label="showPassword ? t('auth.hide_password') : t('auth.show_password')"
            :title="showPassword ? t('auth.hide_password') : t('auth.show_password')"
            :aria-pressed="showPassword"
            @click="showPassword = !showPassword"
          >
            <EyeOff v-if="showPassword" :size="18" />
            <Eye v-else :size="18" />
          </button>
        </div>
      </template>

      <!-- 邮箱验证码登录 -->
      <template v-else>
        <label class="float-field">
          <input v-model="email" type="email" placeholder=" " autocomplete="email" />
          <span class="float-label">{{ t('auth.email') }}</span>
        </label>
        <div class="code-row">
          <label class="float-field">
            <input v-model="code" type="text" placeholder=" " autocomplete="one-time-code" />
            <span class="float-label">{{ t('auth.code') }}</span>
          </label>
          <button type="button" class="send-code" :disabled="sendCooldown > 0 || sendingCode" @click="sendCode">
            <span v-if="sendingCode" class="spinner"></span>
            {{ sendCooldown > 0 ? `${sendCooldown}s` : t('auth.send_code') }}
          </button>
        </div>
      </template>

      <!-- 人机验证码（hCaptcha）：仅邮箱验证码登录模式需要（用于发送验证码） -->
      <div v-if="mode === 'email'" class="h-captcha">
        <HcaptchaBox
          v-if="hcaptchaSiteKey"
          ref="captchaRef"
          :sitekey="hcaptchaSiteKey"
          :theme="captchaTheme"
          @verify="onVerify"
          @expired="onCaptchaExpired"
          @error="onCaptchaError"
        />
      </div>

      <button type="submit" class="submit" :disabled="loading">
        <span v-if="loading" class="spinner"></span>
        {{ t('auth.login') }}
      </button>
    </form>

    <div v-if="challenge" class="ip-challenge">
      <p class="ip-challenge-title">{{ t('auth.ip_challenge') }}</p>
      <p class="ip-challenge-text">{{ localMessage(challenge) }}</p>
      <div class="code-row">
        <label class="float-field">
          <input v-model="challengeCode" type="text" placeholder=" " autocomplete="one-time-code" @keydown.enter.prevent="submitChallenge" />
          <span class="float-label">{{ t('auth.code') }}</span>
        </label>
        <button type="button" class="send-code" :disabled="challengeLoading" @click="submitChallenge">
          <span v-if="challengeLoading" class="spinner"></span>
          {{ t('auth.verify_and_login') }}
        </button>
      </div>
    </div>

    <div class="form-foot" :class="{ centered: mode !== 'account' }">
      <!-- 忘记密码：仅在账密登录模式显示（验证码登录无需密码） -->
      <button v-if="mode === 'account'" type="button" class="forgot-link" @click="showForgot = true">
        {{ t('auth.forgot_password') }}
      </button>
      <button type="button" class="switch-link" @click="emit('switch-register', {})">
        {{ t('auth.go_register') }}
      </button>
    </div>
  </div>

  <ForgotPassword v-if="showForgot" @close="showForgot = false" />
</template>

<style scoped>
.login-form {
  width: min(420px, 92%);
  margin: 120px auto 40px;
  padding: 32px;
  box-sizing: border-box;
  background: var(--card-color);
  border: 1px solid rgba(148, 163, 184, 0.15);
  border-radius: 20px;
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.12);
}

.form-title {
  margin: 0 0 20px;
  font-size: 24px;
  font-weight: 700;
  color: var(--text-color);
  text-align: center;
}

.mode-tabs {
  display: flex;
  margin-bottom: 20px;
  border-radius: 999px;
  padding: 4px;
  background: var(--float-bg);
}

.mode-tabs button {
  flex: 1;
  border: none;
  background: transparent;
  color: var(--links-color);
  padding: 8px 0;
  border-radius: 999px;
  cursor: pointer;
  font: inherit;
  transition: all 0.2s ease;
}

.mode-tabs button.active {
  background: var(--card-color);
  color: var(--text-color);
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.15);
}

.form {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.code-row {
  display: flex;
  gap: 10px;
}

.send-code {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  flex-shrink: 0;
  padding: 0 16px;
  border-radius: 12px;
  border: 1px solid rgba(148, 163, 184, 0.25);
  background: transparent;
  color: var(--links-color);
  cursor: pointer;
  font: inherit;
  transition: color 0.2s ease;
}

.send-code:hover {
  color: var(--text-color);
}

.send-code:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.submit {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 12px;
  border-radius: 12px;
  border: none;
  background: var(--text-color);
  color: var(--bg-color);
  font: inherit;
  font-weight: 600;
  cursor: pointer;
  transition: opacity 0.2s ease;
}

.submit:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.ip-challenge {
  margin-top: 16px;
  padding: 14px;
  border: 1px solid rgba(235, 170, 40, 0.35);
  border-radius: 14px;
  background: var(--float-bg);
}

.ip-challenge-title {
  margin: 0 0 6px;
  font-size: 13px;
  font-weight: 700;
  color: var(--links-color);
}

.ip-challenge-text {
  margin: 0 0 10px;
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-color);
}

/* 底部并排：忘记密码（左）与 去注册（右） */
.form-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-top: 16px;
}

/* 仅剩“去注册”时（邮箱登录模式）居中 */
.form-foot.centered {
  justify-content: center;
}

.switch-link,
.forgot-link {
  border: none;
  background: none;
  color: var(--links-color);
  cursor: pointer;
  font: inherit;
  transition: color 0.2s ease;
}

.forgot-link {
  padding: 0;
}

.switch-link:hover,
.forgot-link:hover {
  color: var(--text-color);
}
</style>
