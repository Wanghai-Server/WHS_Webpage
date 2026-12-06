/**
 * 极简 HTML 白名单消毒器（用于 mammoth 解析 docx 后的输出）。
 *
 * 为什么不引入 DOMPurify：项目要尽量少依赖，而 docx 预览只需要一组固定的
 * 排版标签。这里用 DOMParser 解析后按标签/属性白名单重建，未知标签展开为文本、
 * 未知属性全部丢弃，链接与图片校验协议（阻断 javascript:/data:text/html 等）。
 */

const ALLOWED_TAGS = {
  P: [],
  H1: [], H2: [], H3: [], H4: [], H5: [], H6: [],
  UL: [], OL: [], LI: [],
  STRONG: [], EM: [], B: [], I: [], U: [], S: [], BR: [],
  BLOCKQUOTE: [], PRE: [], CODE: [],
  TABLE: [], THEAD: [], TBODY: [], TFOOT: [], TR: [], TD: [], TH: [],
  IMG: ['src', 'alt', 'width', 'height'],
  A: ['href'],
  SPAN: [],
  SUP: [], SUB: [],
}

const SAFE_URL_RE = /^(https?:|mailto:|tel:|#|\/(?!\/))/i
const SAFE_IMG_RE = /^(https?:|data:image\/(png|jpe?g|gif|webp)|blob:|\/(?!\/))/i

function sanitizeNode(node) {
  for (const child of Array.from(node.children)) {
    const tag = (child.tagName || '').toUpperCase()
    if (!Object.prototype.hasOwnProperty.call(ALLOWED_TAGS, tag)) {
      // 未知标签：保留其文本/子节点，去掉标签本身
      child.replaceWith(...Array.from(child.childNodes))
      continue
    }
    const allowedAttrs = ALLOWED_TAGS[tag]
    for (const attr of Array.from(child.attributes)) {
      if (!allowedAttrs.includes(attr.name.toLowerCase())) {
        child.removeAttribute(attr.name)
      }
    }
    if (tag === 'A') {
      const href = child.getAttribute('href') || ''
      if (!SAFE_URL_RE.test(href)) child.removeAttribute('href')
      child.setAttribute('rel', 'noopener noreferrer')
      child.setAttribute('target', '_blank')
    }
    if (tag === 'IMG') {
      const src = child.getAttribute('src') || ''
      if (!SAFE_IMG_RE.test(src)) child.removeAttribute('src')
      child.setAttribute('referrerpolicy', 'no-referrer')
    }
    sanitizeNode(child)
  }
}

export function sanitizeHtml(html) {
  if (!html) return ''
  const parsed = new DOMParser().parseFromString(`<div>${html}</div>`, 'text/html')
  const root = parsed.body.firstElementChild
  if (!root) return ''
  sanitizeNode(root)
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
