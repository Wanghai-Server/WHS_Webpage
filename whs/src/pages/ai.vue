<script setup>
/**
 * 独立 AI 页：只做外壳，聊天逻辑全部复用 AiChat 组件。
 */
import Top_navbar from '../components/top_navbar.vue'
import Page_footer from '../components/page_footer.vue'
import AiChat from '../components/ai/ai_chat.vue'
</script>

<template>
  <div class="ai-page">
    <Top_navbar />
    <main class="ai-main">
      <AiChat mode="page" />
    </main>
    <Page_footer />
  </div>
</template>

<style scoped>
.ai-page {
  min-height: 100vh;
  display: flex;
  flex-direction: column;
}

.ai-main {
  flex: 1;
  width: 100%;
  padding: 88px 24px 48px;
  box-sizing: border-box;
}

@media (max-width: 768px) {
  .ai-main {
    padding: 72px 12px 32px;
  }
}
</style>
