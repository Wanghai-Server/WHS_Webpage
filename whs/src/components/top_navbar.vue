<script setup>
import { ref, computed, watch, onMounted, onUnmounted, defineAsyncComponent } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { animate, stagger } from 'animejs'
import { User, Mail, Search, Bot } from 'lucide-vue-next'
import MessageBox from './message_box.vue'
import MessageDetail from './message_detail.vue'
import UserDropdown from './user_dropdown.vue'
import GlobalSearch from './global_search.vue'
// 悬浮助手按需加载：聊天组件较大，不进入首屏主包
const AiChat = defineAsyncComponent(() => import('./ai/ai_chat.vue'))
import { useAuth } from '../composables/useAuth'
import { loginLocation } from '../composables/loginRedirect'

const props = defineProps({
  navRoutes: { type: Object, default: null },
})

const { t, locale } = useI18n()
const router = useRouter()
const route = useRoute()
const { state: authState } = useAuth()

// 首页首屏（路由为 / 且导航栏未滚动）时导航栏透明：浅色主题下需要额外对比保护（见样式）
const isHome = computed(() => route.path === '/')

// 移动端搜索按钮：直接跳转到全量搜索页（桌面端仍使用 GlobalSearch 的小面板）
function goSearch() {
  router.push('/search')
}

// 登录态与头像
const isLoggedIn = computed(() => !!authState.token)
const avatarSrc = computed(() => (authState.user && authState.user.avatar ? `/api/user/${authState.user.uid}/avatar` : ''))
const userLink = computed(() => (authState.user ? `/user/${authState.user.uid}` : loginLocation(route)))

// 导航链接：默认 /forum + /wiki + /about，可被 navRoutes 覆盖。
// navRoutes 值支持两种：字符串（路由，标签用 i18n key）或 {label, route, action?} 对象
// （route 可为空字符串=纯文本；action 为点击回调时渲染为按钮）。
const links = computed(() => {
  if (props.navRoutes) {
    return Object.entries(props.navRoutes).map(([key, value]) => {
      if (value && typeof value === 'object') {
        return { key, label: value.label, route: value.route || '', action: value.action || null }
      }
      return { key, label: t(key), route: value }
    })
  }
  return [
    { key: 'nav.forum', label: t('nav.forum'), route: '/forum' },
    { key: 'nav.map', label: t('nav.map'), route: '/map' },
    { key: 'nav.wiki', label: t('nav.wiki'), route: '/wiki' },
    { key: 'nav.about', label: t('nav.about'), route: '/about' },
  ]
})

// 导航栏高度（px），与下方 <style> 中的 height 保持一致，用于计算滚动阈值
const NAVBAR_HEIGHT = 48
// 与 <style> 中 @media (max-width: 768px) 保持一致
const MOBILE_BREAKPOINT = 768

const scrolled = ref(window.scrollY > NAVBAR_HEIGHT * 1.5)
const menuOpen = ref(false)
const navbarRef = ref(null)
const showMessages = ref(false)
const messageBoxRef = ref(null)
const showAi = ref(false)
const userMenuOpen = ref(false)
let userMenuTimer = null

// 消息详情窗口（点击消息盒内消息时打开；activeMessage 非空即显示）
const activeMessage = ref(null)
// 从详情返回消息盒时跳过打开动画
const messageBoxSkipAnim = ref(false)

function onOpenDetail(message) {
  showMessages.value = false
  messageBoxSkipAnim.value = true
  activeMessage.value = message
  fetchUnreadCount()
}

// 详情页返回消息盒
function onBackToMessages() {
  activeMessage.value = null
  showMessages.value = true
  fetchUnreadCount()
}

// 关闭详情（不返回消息盒）
function onCloseDetail() {
  activeMessage.value = null
  fetchUnreadCount()
}

// 悬浮打开用户菜单；带关闭延迟，避免鼠标穿过触发按钮与菜单之间的空隙时误关
function openUserMenu() {
  if (userMenuTimer) {
    clearTimeout(userMenuTimer)
    userMenuTimer = null
  }
  userMenuOpen.value = true
}

function closeUserMenu() {
  userMenuTimer = setTimeout(() => {
    userMenuOpen.value = false
  }, 150)
}

// 点击消息图标：打开消息盒（图标固定为「消息」，关闭交给消息盒右上角的 ×）
function openMessages() {
  messageBoxSkipAnim.value = false
  showMessages.value = true
  fetchUnreadCount()
}

// AI 悬浮助手（与独立 AI 页共用同一个 AiChat 组件）；再次点击可收起
function toggleAi() {
  showAi.value = !showAi.value
}

// 悬浮窗右上角的全屏按钮：跳转到独立 AI 页
function openAiPage() {
  showAi.value = false
  router.push('/ai')
}

// 独立 AI 页不再显示悬浮入口
const isAiPage = computed(() => route.path === '/ai')

// 未读系统消息数（红点）
const unreadCount = ref(0)

async function fetchUnreadCount() {
  if (!authState.token) {
    unreadCount.value = 0
    return
  }
  try {
    const res = await fetch('/api/message/unread_count', {
      headers: { Authorization: `Bearer ${authState.token}` },
    })
    const data = await res.json().catch(() => ({}))
    if (res.ok) {
      unreadCount.value = data.count || 0
    }
  } catch (e) {
    console.warn(e)
  }
}

// 登录 / 登出时刷新未读数
watch(
  () => authState.token,
  (token) => {
    if (token) fetchUnreadCount()
    else unreadCount.value = 0
  }
)

// 进入独立 AI 页时收起悬浮助手，避免同时出现两个对话窗口
watch(
  () => route.path,
  (path) => {
    if (path === '/ai') showAi.value = false
  }
)

// 语言 / 登录态变化后：清掉滚动动画留下的固定内联宽度，避免右侧用户标被挤出导航栏
// （语言切换会改变按钮文字宽度；若继续沿用旧宽度，展开时布局就会错位，F5 才会恢复）
watch([locale, isLoggedIn], () => {
  requestAnimationFrame(() => {
    if (scrolled.value) return
    const btn = navbarRef.value && navbarRef.value.querySelector('.login-btn')
    if (!btn) return
    btn.style.width = ''
    btn.style.marginLeft = ''
    btn.style.opacity = '1'
  })
})
let isMobile = false
let mediaQuery = null
let ready = false

function handleScroll() {
  const nowScrolled = window.scrollY > NAVBAR_HEIGHT * 1.5
  if (nowScrolled !== scrolled.value) {
    scrolled.value = nowScrolled
    if (ready) {
      animateLoginTransition(nowScrolled)
    } else {
      setLoginState(nowScrolled)
    }
  }
}

// 直接设置登录按钮的脱离/吸附状态（不播放动画，用于初始化）
function setLoginState(isScrolled) {
  const root = navbarRef.value
  if (!root) return
  const btn = root.querySelector('.login-btn')
  const fab = root.querySelector('.user-fab')
  const fabWrap = root.querySelector('.user-fab-wrap')
  if (!btn || !fab || !fabWrap) return

  if (isScrolled) {
    btn.style.pointerEvents = 'none'
    btn.style.opacity = '0'
    btn.style.width = '0px'
    btn.style.marginLeft = '0px'
    fabWrap.style.pointerEvents = 'auto'
    fab.style.pointerEvents = 'auto'
    fab.style.opacity = '1'
  } else {
    btn.style.pointerEvents = 'auto'
    btn.style.opacity = '1'
    btn.style.width = ''
    btn.style.marginLeft = ''
    fabWrap.style.pointerEvents = 'none'
    fab.style.pointerEvents = 'none'
    fab.style.opacity = '0'
  }
}

// 登录按钮的脱离/吸附动画（带弹性，像被胶水黏住一样）
function animateLoginTransition(isScrolled) {
  const root = navbarRef.value
  if (!root) return
  const btn = root.querySelector('.login-btn')
  const fab = root.querySelector('.user-fab')
  const fabWrap = root.querySelector('.user-fab-wrap')
  if (!btn || !fab || !fabWrap) return

  if (isScrolled) {
    // 脱离：文字按钮淡出并收起（宽度/间距归零），圆形带弹性弹出
    btn.style.pointerEvents = 'none'
    fabWrap.style.pointerEvents = 'auto'
    fab.style.pointerEvents = 'auto'
    animate(btn, { opacity: 0, width: 0, marginLeft: 0, duration: 250, ease: 'outQuad' })
    animate(fab, { opacity: [0, 1], scale: [0.5, 1], duration: 500, ease: 'outBack' })
  } else {
    // 吸附：先按当前语言 / 登录态重新测量自然宽度，避免沿用旧语言宽度把右侧挤出
    btn.style.pointerEvents = 'auto'
    btn.style.width = ''
    btn.style.marginLeft = ''
    btn.style.opacity = '0'
    const naturalWidth = btn.offsetWidth
    btn.style.width = '0px'
    btn.style.marginLeft = '0px'
    fabWrap.style.pointerEvents = 'none'
    fab.style.pointerEvents = 'none'
    animate(btn, { opacity: 1, width: naturalWidth, marginLeft: 28, duration: 300, ease: 'outQuad' })
    animate(fab, { opacity: [1, 0], scale: [1, 0.5], duration: 180, ease: 'outQuad' })
  }
}

function toggleMenu() {
  menuOpen.value = !menuOpen.value
}

function closeMenu() {
  menuOpen.value = false
}

function handleClickOutside(event) {
  if (navbarRef.value && !navbarRef.value.contains(event.target)) {
    closeMenu()
  }
}

// 断点切换动画：对「刚出现」的元素做淡入 + 下滑
function animateBreakpointSwitch() {
  const root = navbarRef.value
  if (!root) return

  const itemsSelector = isMobile
    ? '.menu-toggle, .logo, .mobile-actions'
    : scrolled.value
      ? '.logo-text, .links a, .gs-toggle, .nav-right .message-entry'
      : '.logo-text, .links a, .gs-toggle, .nav-right .message-entry, .login-btn'

  animate(root.querySelectorAll(itemsSelector), {
    opacity: [0, 1],
    translateY: [-8, 0],
    duration: 250,
    delay: stagger(50),
    ease: 'outQuad'
  })
}

// 跨越 768px 断点时触发：更新状态、收起菜单、播放切换动画
function onMediaChange(event) {
  const nowMobile = event.matches
  if (nowMobile === isMobile) return
  isMobile = nowMobile
  if (!nowMobile) closeMenu()
  // 等下一帧布局/样式生效后再处理，确保目标元素已可见
  requestAnimationFrame(() => {
    // 先重置登录按钮状态，清除跨断点时残留的内联样式（如 width:0 / opacity:0）
    setLoginState(scrolled.value)
    // 再播放断点切换动画
    animateBreakpointSwitch()
  })
}

// 入场动画：容器淡入 + 所有子元素交错淡入下滑（参考旧版使用 anime.js）
function playEntranceAnimation() {
  if (!navbarRef.value) return

  // 根据当前断点只选取可见元素，保证交错节奏整齐
  const itemsSelector = isMobile
    ? '.menu-toggle, .logo, .mobile-actions'
    : scrolled.value
      ? '.logo, .links a, .gs-toggle, .nav-right .message-entry'
      : '.logo, .links a, .gs-toggle, .nav-right .message-entry, .login-btn'

  // 导航栏容器整体淡入
  animate(navbarRef.value, {
    opacity: [0, 1],
    duration: 400,
    ease: 'outQuad'
  })

  // 各子元素依次淡入 + 下滑
  animate(navbarRef.value.querySelectorAll(itemsSelector), {
    opacity: [0, 1],
    translateY: [-16, 0],
    duration: 600,
    delay: stagger(70),
    ease: 'outQuad'
  })
}

onMounted(() => {
  fetchUnreadCount()
  handleScroll() // 初始化滚动状态与登录按钮状态（不播放动画）
  ready = true

  window.addEventListener('scroll', handleScroll, { passive: true })
  document.addEventListener('click', handleClickOutside)

  // 监听 768px 断点，跨越时触发切换动画
  mediaQuery = window.matchMedia(`(max-width: ${MOBILE_BREAKPOINT}px)`)
  isMobile = mediaQuery.matches
  mediaQuery.addEventListener('change', onMediaChange)

  // 预取 AI chunk，避免首次打开悬浮窗时异步组件挂载错过入场动画
  import('./ai/ai_chat.vue').catch(() => {})

  playEntranceAnimation()
})

onUnmounted(() => {
  window.removeEventListener('scroll', handleScroll)
  document.removeEventListener('click', handleClickOutside)
  if (userMenuTimer) {
    clearTimeout(userMenuTimer)
    userMenuTimer = null
  }
  if (mediaQuery) {
    mediaQuery.removeEventListener('change', onMediaChange)
  }
})
</script>

<template>
  <header class="navbar" :class="{ scrolled, 'home-hero': isHome && !scrolled }" ref="navbarRef">
    <!-- 移动端左侧：折叠按钮（桌面端隐藏） -->
    <button class="menu-toggle" :aria-label="t('nav.menu')" @click="toggleMenu">
      <span>{{ menuOpen ? '✕' : '☰' }}</span>
    </button>

    <!-- 中间：LOGO（移动端只显示图标） -->
    <RouterLink to="/" class="logo">
      <img src="/icons.png" alt="WHS" />
      <span class="logo-text">{{ t('nav.title') }}</span>
    </RouterLink>

    <!-- 桌面端右侧：导航链接 + 登录按钮 -->
    <div class="nav-right">
      <nav class="links">
        <template v-for="l in links" :key="l.key">
          <button v-if="l.action" type="button" class="nav-action" @click="l.action">{{ l.label }}</button>
          <RouterLink v-else-if="l.route" :to="l.route">{{ l.label }}</RouterLink>
          <span v-else class="nav-label">{{ l.label }}</span>
        </template>
      </nav>
      <GlobalSearch />
      <button
        type="button"
        class="message-entry"
        :aria-label="t('message.title')"
        :title="t('message.title')"
        @click="openMessages"
      >
        <Mail :size="17" />
        <span
          v-if="unreadCount > 0 && !showMessages && !activeMessage"
          class="message-badge"
        >{{ unreadCount > 99 ? '99+' : unreadCount }}</span>
      </button>
      <div class="user-menu" @mouseenter="openUserMenu" @mouseleave="closeUserMenu">
        <RouterLink :to="userLink" class="login-btn">
          <template v-if="isLoggedIn">
            <img v-if="avatarSrc" :src="avatarSrc" class="avatar-img" alt="avatar" />
            <User v-else :size="20" />
          </template>
          <template v-else>{{ t('nav.login') }}</template>
        </RouterLink>
        <Transition name="dropdown">
          <div
            v-if="isLoggedIn && userMenuOpen && !scrolled"
            class="user-dropdown-anchor"
            @mouseenter="openUserMenu"
            @mouseleave="closeUserMenu"
          >
            <UserDropdown />
          </div>
        </Transition>
      </div>
    </div>

    <!-- 移动端右侧：搜索 + 登录/头像（桌面端隐藏） -->
    <div class="mobile-actions">
      <button
        type="button"
        class="search-mobile"
        :aria-label="t('search.title')"
        :title="t('search.title')"
        @click="goSearch"
      >
        <Search :size="20" />
      </button>
      <button
        type="button"
        class="message-entry message-mobile"
        :aria-label="t('message.title')"
        :title="t('message.title')"
        @click="openMessages"
      >
        <Mail :size="20" />
        <span
          v-if="unreadCount > 0 && !showMessages && !activeMessage"
          class="message-badge"
        >{{ unreadCount > 99 ? '99+' : unreadCount }}</span>
      </button>
      <RouterLink
        :to="userLink"
        class="login-mobile"
        :aria-label="t('nav.login')"
        :title="t('nav.login')"
      >
        <template v-if="isLoggedIn">
          <img v-if="avatarSrc" :src="avatarSrc" class="avatar-img" alt="avatar" />
          <User v-else :size="20" />
        </template>
        <User v-else :size="20" />
      </RouterLink>
    </div>

    <!-- 桌面端脱离后的圆形登录按钮 -->
    <div class="user-fab-wrap" @mouseenter="openUserMenu" @mouseleave="closeUserMenu">
      <RouterLink :to="userLink" class="user-fab" :aria-label="t('nav.login')">
        <img v-if="isLoggedIn && avatarSrc" :src="avatarSrc" class="avatar-img" alt="avatar" />
        <User v-else :size="22" />
      </RouterLink>
      <Transition name="dropdown">
        <div
          v-if="isLoggedIn && userMenuOpen && scrolled"
          class="user-dropdown-anchor"
          @mouseenter="openUserMenu"
          @mouseleave="closeUserMenu"
        >
          <UserDropdown />
        </div>
      </Transition>
    </div>

    <!-- 移动端折叠菜单：除登录/注册外的导航目标 -->
    <Transition name="slide">
      <nav v-if="menuOpen" class="mobile-menu">
        <template v-for="l in links" :key="l.key">
          <button v-if="l.action" type="button" class="nav-action" @click="l.action; closeMenu()">{{ l.label }}</button>
          <RouterLink v-else-if="l.route" :to="l.route" @click="closeMenu">{{ l.label }}</RouterLink>
          <span v-else class="nav-label">{{ l.label }}</span>
        </template>
      </nav>
    </Transition>
  </header>

  <!-- AI 悬浮入口：页首/移动端在屏幕左下角，桌面端滚动后吸附到导航栏左侧；独立 AI 页不显示 -->
  <button
    v-if="!isAiPage"
    class="ai-fab"
    :class="{ attached: scrolled }"
    :aria-label="t('nav.ai')"
    :title="t('nav.ai')"
    :aria-pressed="showAi"
    @click="toggleAi"
  >
    <Bot :size="22" />
  </button>

  <!-- AI 悬浮助手：内部直接复用独立 AI 页的同一个组件 -->
  <Transition name="dialog-fade">
    <div v-if="showAi && !isAiPage" class="ai-popup-layer">
      <AiChat
        mode="popup"
        @close="showAi = false"
        @fullscreen="openAiPage"
      />
    </div>
  </Transition>

  <!-- 消息弹窗 -->
  <MessageBox
    ref="messageBoxRef"
    v-if="showMessages"
    :skip-open-animation="messageBoxSkipAnim"
    @close="showMessages = false"
    @open-detail="onOpenDetail"
    @read-changed="fetchUnreadCount"
  />

  <!-- 消息详情窗口（点击消息后替代消息盒显示） -->
  <MessageDetail
    v-if="activeMessage"
    :message="activeMessage"
    @close="onCloseDetail"
    @back="onBackToMessages"
  />
</template>

<style scoped>
.navbar {
  /* 布局：固定顶部居中，胶囊（两端全圆）形状 */
  position: fixed;
  top: 16px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 1000;

  /* 细长尺寸：高度 48px，铺开时宽度占屏幕 90% */
  height: 48px;
  width: 90%;
  border-radius: 999px;
  box-sizing: border-box;

  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 28px;

  /* 顶部状态：完全透明 */
  background-color: transparent;
  border: 1px solid transparent;
  box-shadow: none;
  -webkit-backdrop-filter: blur(0px);
  backdrop-filter: blur(0px);

  transition:
    width 0.4s ease,
    background-color 0.4s ease,
    border-color 0.4s ease,
    box-shadow 0.4s ease,
    backdrop-filter 0.4s ease,
    -webkit-backdrop-filter 0.4s ease;
}

/* 脱离状态：半透明 + 毛玻璃，长度变短（收缩为屏幕 70%） */
.navbar.scrolled {
  width: 70%;
  background-color: var(--navbar-bg);
  border-color: rgba(148, 163, 184, 0.15);
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.12);
  -webkit-backdrop-filter: blur(12px);
  backdrop-filter: blur(12px);
}

.logo {
  display: flex;
  align-items: center;
  gap: 10px;
  color: var(--text-color);
  text-decoration: none;
  font-size: 20px;
  font-weight: 700;
  white-space: nowrap;
}

.logo img {
  width: 30px;
  height: 30px;
  object-fit: contain;
}

/* 桌面端右侧：链接组 + 登录按钮 */
.nav-right {
  display: flex;
  align-items: center;
}

.links {
  display: flex;
  align-items: center;
  gap: 28px;
}

.links a {
  color: var(--links-color);
  text-decoration: none;
  font-size: 16px;
  white-space: nowrap;
  transition: color 0.2s ease;
}

/* 带点击回调的导航项（如考试最后一题的"提交"） */
.nav-action {
  border: none;
  background: transparent;
  color: var(--links-color);
  font: inherit;
  font-size: 16px;
  font-weight: 700;
  white-space: nowrap;
  padding: 0;
  cursor: pointer;
  transition: color 0.2s ease;
}

.nav-action:hover {
  color: var(--text-color);
}

/* 纯文本导航项（如考试页的"当前题号"） */
.nav-label {
  color: var(--links-color);
  font-size: 16px;
  white-space: nowrap;
  font-weight: 700;
}

.links a:hover {
  color: var(--text-color);
}

.login-btn {
  /* 与左侧链接之间的间距；JS 脱离动画里的 marginLeft: 28 与此保持一致 */
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-left: 28px;
  overflow: hidden;
  color: var(--links-color);
  text-decoration: none;
  font-size: 16px;
  white-space: nowrap;
  transition: color 0.2s ease;
}

.login-btn:hover {
  color: var(--text-color);
}

/* 桌面端行内登录按钮的悬浮菜单容器 */
.user-menu {
  position: relative;
  display: flex;
  align-items: center;
}

/* 桌面端脱离后的圆形登录按钮容器：承载绝对定位与悬浮菜单锚点 */
.user-fab-wrap {
  position: absolute;
  top: 0;
  right: -60px; /* 48px 圆 + 12px 间距 */
  z-index: 1002;
  width: 48px;
  height: 48px;
}

/* 悬浮菜单定位锚点：绝对定位到触发按钮正下方（右对齐） */
.user-dropdown-anchor {
  position: absolute;
  top: calc(100% + 8px);
  right: 0;
  z-index: 1003;
  transform-origin: top right; /* 弹出动画以触发按钮为原点 */
}

/* 用户悬浮菜单弹出/收起动画（参考导航栏 slide 动画，加入轻微缩放） */
.dropdown-enter-active,
.dropdown-leave-active {
  transition: opacity 0.18s ease, transform 0.18s ease;
}

.dropdown-enter-from,
.dropdown-leave-to {
  opacity: 0;
  transform: translateY(-6px) scale(0.96);
}

/* 桌面端脱离后的圆形登录按钮 */
.user-fab {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 48px;
  height: 48px;
  border-radius: 999px;

  background: var(--navbar-bg);
  border: 1px solid rgba(148, 163, 184, 0.15);
  -webkit-backdrop-filter: blur(12px);
  backdrop-filter: blur(12px);
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.12);
  color: var(--text-color);

  opacity: 0;
  pointer-events: none;
}

.user-fab:hover {
  color: var(--text-color);
}

/* AI 悬浮入口：页首/移动端在屏幕左下角，桌面端滚动后吸附到导航栏左侧。
   层级低于消息盒 / 消息详情遮罩（z-index 3000），打开时不会浮在弹层之上 */
.ai-fab {
  position: fixed;
  top: calc(100vh - 72px); /* 24px 下边距 + 48px 高度 */
  left: 24px;
  z-index: 2600;

  display: flex;
  align-items: center;
  justify-content: center;
  width: 48px;
  height: 48px;
  border-radius: 999px;

  background: var(--navbar-bg);
  border: 1px solid rgba(148, 163, 184, 0.15);
  -webkit-backdrop-filter: blur(12px);
  backdrop-filter: blur(12px);
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.12);
  color: var(--text-color);
  cursor: pointer;

  /* 位置过渡：平滑缓动、无过冲，稳稳吸附在导航栏左侧 */
  transition:
    top 0.5s cubic-bezier(0.22, 1, 0.36, 1),
    left 0.5s cubic-bezier(0.22, 1, 0.36, 1);
}

/* 悬浮助手的半透明遮罩：与消息盒子一致，但不拦截页面点击 */
.ai-popup-layer {
  position: fixed;
  inset: 0;
  z-index: 2599;
  background: rgba(0, 0, 0, 0.4);
  -webkit-backdrop-filter: blur(2px);
  backdrop-filter: blur(2px);
  pointer-events: none;
}

.ai-fab:hover {
  color: var(--text-color);
}

/* 未读小红点（消息按钮右上角） */
.message-badge {
  position: absolute;
  top: -4px;
  right: -4px;
  z-index: 5;
  min-width: 18px;
  height: 18px;
  padding: 0 5px;
  box-sizing: border-box;
  border-radius: 999px;
  background: #e5484d;
  color: #ffffff;
  font-size: 11px;
  font-weight: 700;
  line-height: 18px;
  text-align: center;
}

/* 桌面端滚动后：吸附到导航栏左侧（镜像右侧用户圆，12px 间距） */
.ai-fab.attached {
  top: 16px;
  /* 收缩后导航为屏幕 70%：胶囊左缘在 15% 处，消息圆贴其左侧 12px（48px 圆 + 12px 间隔） */
  left: calc(15% - 60px);
}

/* 头像图 */
.avatar-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  border-radius: 999px;
}

.login-btn .avatar-img,
.login-mobile .avatar-img {
  width: 24px;
  height: 24px;
  vertical-align: middle;
}

/* 移动端折叠按钮（桌面端隐藏） */
.menu-toggle {
  display: none;
  align-items: center;
  justify-content: center;
  background: none;
  border: none;
  cursor: pointer;
  padding: 8px;
  color: var(--links-color);
  font-size: 22px;
  line-height: 1;
  transition: color 0.2s ease;
}

.menu-toggle:hover {
  color: var(--text-color);
}

/* 移动端右侧登录/注册（桌面端隐藏） */
.login-mobile {
  display: none;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
  gap: 6px;
  box-sizing: border-box;
  min-width: 44px;
  height: 44px;
  min-height: 44px;
  padding: 0;
  color: var(--links-color);
  text-decoration: none;
  font-size: 16px;
  line-height: 1;
  white-space: nowrap;
  transition: color 0.2s ease;
}

.login-mobile:hover {
  color: var(--text-color);
}

/* P2 对比保护：浅色主题 + 首页首屏（导航栏未滚动、透明状态）。
   首页 hero 背景 = 随机截图 × 55% 黑色遮罩，实测 44 张随机素材在该状态的等效背景
   亮度恒为深色（相对亮度 ≤0.09），此时再把文字「加深」反而会不可读；因此将导航前景
   改为近白色并加轻微深色投影，保证压在任意随机背景图上清晰可读。深色主题 / 其他页面 /
   滚动后均不命中这些规则，保持原样；只改颜色与阴影，不影响布局与尺寸。 */
.navbar.home-hero .links a,
.navbar.home-hero .login-btn,
.navbar.home-hero .menu-toggle,
.navbar.home-hero .search-mobile,
.navbar.home-hero .login-mobile {
  color: var(--hero-fg, var(--links-color));
  text-shadow: var(--hero-shadow, none);
}

.navbar.home-hero .links a:hover,
.navbar.home-hero .login-btn:hover,
.navbar.home-hero .menu-toggle:hover,
.navbar.home-hero .search-mobile:hover,
.navbar.home-hero .login-mobile:hover {
  color: var(--hero-fg-hover, var(--text-color));
}

/* LOGO 文字与顶部搜索图标同属导航前景，一并做对比保护（图标视觉尺寸不变） */
.navbar.home-hero .logo,
.navbar.home-hero :deep(.gs-toggle) {
  color: var(--hero-fg-nav, var(--text-color));
  text-shadow: var(--hero-shadow, none);
}

/* 显式选择「浅色」主题（html.light） */
:global(html.light .navbar.home-hero) {
  --hero-fg: #f8fafc;
  --hero-fg-hover: #ffffff;
  --hero-fg-nav: #f8fafc;
  --hero-shadow: 0 1px 2px rgba(0, 0, 0, 0.6), 0 0 3px rgba(0, 0, 0, 0.4);
}

/* 「跟随系统」且系统为亮色时（html 上没有 light/dark 类）同样需要对比保护 */
@media (prefers-color-scheme: light) {
  :global(html:not(.light):not(.dark) .navbar.home-hero) {
    --hero-fg: #f8fafc;
    --hero-fg-hover: #ffffff;
    --hero-fg-nav: #f8fafc;
    --hero-shadow: 0 1px 2px rgba(0, 0, 0, 0.6), 0 0 3px rgba(0, 0, 0, 0.4);
  }
}

/* 移动端右侧操作区：搜索按钮 + 登录/头像（桌面端隐藏） */
.mobile-actions {
  display: none;
  align-items: center;
  gap: 6px;
  justify-self: end;
}

.search-mobile {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
  width: 40px;
  height: 40px;
  padding: 0;
  border: none;
  border-radius: 999px;
  background: transparent;
  color: var(--links-color);
  line-height: 0;
  cursor: pointer;
  transition: color 0.2s ease, background-color 0.2s ease;
}

.search-mobile:hover {
  color: var(--text-color);
  background: var(--float-bg);
}

.search-mobile:focus-visible {
  outline: 2px solid #ebaa28;
  outline-offset: 1px;
}

/* 导航栏消息入口（桌面端在搜索图标旁，移动端在搜索旁） */
.message-entry {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  margin-left: 10px;
  padding: 0;
  border: none;
  border-radius: 999px;
  background: transparent;
  color: var(--links-color);
  line-height: 0;
  flex: 0 0 auto;
  cursor: pointer;
  transition: color 0.2s ease, background-color 0.2s ease;
}

.message-entry:hover {
  color: var(--text-color);
  background: var(--float-bg);
}

.message-entry:focus-visible {
  outline: 2px solid #ebaa28;
  outline-offset: 1px;
}

.message-mobile {
  margin-left: 0;
}

/* 移动端折叠菜单 */
.mobile-menu {
  position: absolute;
  top: calc(100% + 8px);
  left: 0;
  right: 0;
  z-index: 1001;

  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 8px;

  background: var(--navbar-bg);
  border: 1px solid rgba(148, 163, 184, 0.15);
  -webkit-backdrop-filter: blur(12px);
  backdrop-filter: blur(12px);
  border-radius: 16px;
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.2);
}

.mobile-menu a {
  padding: 12px 16px;
  border-radius: 10px;
  color: var(--links-color);
  text-decoration: none;
  font-size: 16px;
  transition: all 0.15s ease;
}

.mobile-menu a:hover {
  background: var(--float-bg);
  color: var(--text-color);
}

.mobile-menu .nav-label {
  display: block;
  padding: 12px 16px;
  border-radius: 10px;
  color: var(--links-color);
  font-size: 16px;
  font-weight: 700;
}

/* 移动端菜单里的动作按钮（如"提交"） */
.mobile-menu .nav-action {
  display: block;
  width: 100%;
  text-align: left;
  padding: 12px 16px;
  border-radius: 10px;
  color: var(--links-color);
  font-size: 16px;
  font-weight: 700;
}

.mobile-menu .nav-action:hover {
  background: var(--float-bg);
  color: var(--text-color);
}

/* 折叠菜单展开/收起过渡 */
.slide-enter-active,
.slide-leave-active {
  transition: opacity 0.2s ease, transform 0.2s ease;
}

.slide-enter-from,
.slide-leave-to {
  opacity: 0;
  transform: translateY(-8px);
}

/* 移动端：三段式布局（左折叠 / 中 LOGO / 右登录注册） */
@media (max-width: 768px) {
  .navbar {
    display: grid;
    grid-template-columns: 1fr auto 1fr;
    align-items: center;
    padding: 0 16px;
  }

  /* 手机端保持与顶部一致，不收缩；否则右侧操作区会把 LOGO 挤偏 */
  .navbar.scrolled {
    width: 90%;
  }

  .menu-toggle {
    display: flex;
    justify-self: start;
  }

  .logo {
    justify-self: center;
  }

  /* 移动端 LOGO 不带文字 */
  .logo-text {
    display: none;
  }

  .nav-right {
    display: none;
  }

  .user-fab-wrap,
  .user-fab {
    display: none;
  }

  .mobile-actions {
    display: flex;
  }

  .login-mobile {
    display: inline-flex;
  }

  /* P2：搜索按钮与登录/注册（含已登录头像）可点热区 ≥44×44px。
     只扩展命中区域（min-size + padding + 居中），图标与文字视觉大小不变；
     桌面端位于媒体查询外，保持原热区。 */
  .search-mobile {
    width: 44px;
    height: 44px;
    min-width: 44px;
    min-height: 44px;
  }

  .login-mobile {
    justify-content: center;
    box-sizing: border-box;
    min-width: 44px;
    min-height: 44px;
    padding: 0 2px;
  }

  .message-mobile {
    width: 44px;
    height: 44px;
    min-width: 44px;
    min-height: 44px;
  }

  /* 移动端 AI 悬浮入口始终固定在左下角，不吸附 */
  .ai-fab.attached {
    top: calc(100vh - 72px);
    left: 24px;
  }
}

/* 窄屏：缩紧右侧操作区，左右两侧等宽后 LOGO 才能保持在视口中心 */
@media (max-width: 399px) {
  .mobile-actions {
    gap: 2px;
  }

  .search-mobile,
  .message-mobile {
    width: 42px;
    height: 42px;
    min-width: 42px;
    min-height: 42px;
  }

  .login-mobile {
    min-width: 42px;
    min-height: 42px;
    height: 42px;
    padding: 0;
  }
}

@media (max-width: 359px) {
  .search-mobile,
  .message-mobile {
    width: 36px;
    height: 36px;
    min-width: 36px;
    min-height: 36px;
  }

  .login-mobile {
    min-width: 36px;
    min-height: 36px;
    height: 36px;
    padding: 0;
  }
}
</style>
