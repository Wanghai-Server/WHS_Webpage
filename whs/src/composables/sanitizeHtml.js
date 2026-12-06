/**
 * docx 预览 HTML 消毒器：使用 DOMPurify，不再维护手写白名单。
 *
 * 只允许 mammoth 输出中常见的排版标签；未知标签/属性、SVG/Math/template
 * 子树、脚本 URL 都由 DOMPurify 处理。链接与图片在消毒后再做协议二次校验。
 */
import DOMPurify from 'dompurify'

const ALLOWED_TAGS = [
  'div', 'p',
  'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
  'ul', 'ol', 'li',
  'strong', 'em', 'b', 'i', 'u', 's', 'br',
  'blockquote', 'pre', 'code',
  'table', 'thead', 'tbody', 'tfoot', 'tr', 'td', 'th',
  'img', 'a', 'span', 'sup', 'sub',
]

const ALLOWED_ATTR = ['src', 'alt', 'width', 'height', 'href']

const SAFE_URL_RE = /^(https?:|mailto:|tel:|#|\/(?!\/))/i
const SAFE_IMG_RE = /^(https?:|data:image\/(png|jpe?g|gif|webp)|blob:|\/(?!\/))/i

export function sanitizeHtml(html) {
  if (!html) return ''
  const clean = DOMPurify.sanitize(html, {
    ALLOWED_TAGS,
    ALLOWED_ATTR,
    ALLOW_DATA_ATTR: false,
    FORBID_TAGS: ['svg', 'math', 'template'],
    KEEP_CONTENT: true,
  })
  const template = document.createElement('template')
  template.innerHTML = clean
  const root = template.content.firstElementChild
  if (!root) return ''

  root.querySelectorAll('a').forEach((anchor) => {
    const href = anchor.getAttribute('href') || ''
    if (!SAFE_URL_RE.test(href)) anchor.removeAttribute('href')
    anchor.setAttribute('rel', 'noopener noreferrer')
    anchor.setAttribute('target', '_blank')
  })
  root.querySelectorAll('img').forEach((image) => {
    const src = image.getAttribute('src') || ''
    if (!SAFE_IMG_RE.test(src)) image.removeAttribute('src')
    image.setAttribute('referrerpolicy', 'no-referrer')
  })
  return root.innerHTML
}

/**
 * 校验后台配置里下发的文档地址：只允许同源相对路径或 https 链接。
 * 非法（如 javascript:）返回空串，调用方应视为“无文档”。
 */
export function safeDocumentUrl(value) {
  const url = String(value || '').trim()
  if (!url) return ''
  if (/^https:\/\//i.test(url)) return url
  if (url.startsWith('/') && !url.startsWith('//')) return url
  return ''
}
