<script setup>
/**
 * 独立 AI 页：只做外壳，聊天逻辑全部复用 AiChat 组件。
 */
import Top_navbar from '../components/top_navbar.vue'
import AiChat from '../components/ai/ai_chat.vue'
</script>

<template>
  <div class="ai-page">
    <Top_navbar />
    <main class="ai-main">
      <AiChat mode="page" />
    </main>
  </div>
</template>

<style scoped>
.ai-page {
  height: 100vh;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.ai-main {
  flex: 1;
  min-height: 0;
  width: 100%;
  padding-top: 72px;
  box-sizing: border-box;
  display: flex;
}
</style>
