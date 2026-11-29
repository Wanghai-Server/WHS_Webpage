/**
 * 轨交路线图布局：把版本数据排成示意图坐标并生成 SVG path。
 *
 * 约定：
 * - 相邻两站的真实坐标差只用来决定**方向**，量化到 15° 网格（0 / 15 / 30 / 45 / 60 / 75 / 90 …）；
 * - 站间距固定，所以图上的距离 ≠ 实际距离，示意图只表达拓扑与换乘关系；
 * - 转角用二次贝塞尔削圆：非站点拐点半径 28，站点处用小半径（10），保证站点圆点仍压在线上；
 * - 换乘处需要跳到别的线路已占用的坐标时，枚举方向找一个「两段都落网格」的拐点。
 */

const STEP = 76
const CORNER_RADIUS = 28
const STATION_RADIUS = 16
const LABEL_SIZE = 13
const GRID = 15 // 方向量化粒度（度）

const DIRS = Array.from({ length: 360 / GRID }, (_, index) => {
  const angle = (index * GRID * Math.PI) / 180
  return [Math.cos(angle), Math.sin(angle)]
})

function keyOf([x, y]) {
  return `${Math.round(x)},${Math.round(y)}`
}

function snapVector(dx, dy) {
  if (!dx && !dy) return [1, 0]
  const index = Math.round(Math.atan2(dy, dx) / ((GRID * Math.PI) / 180))
  return DIRS[((index % DIRS.length) + DIRS.length) % DIRS.length]
}

function distance(a, b) {
  return Math.hypot(b[0] - a[0], b[1] - a[1])
}

/** 两段走线：从 a 到 b，找一个方向都为 15° 网格的拐点；找不到返回 []。 */
function snappedBridge(a, b) {
  if (!a || !b) return []
  let best = null
  for (const [ux, uy] of DIRS) {
    const t = (b[0] - a[0]) * ux + (b[1] - a[1]) * uy
    if (t <= 0) continue
    const corner = [a[0] + ux * t, a[1] + uy * t]
    const rest = distance(corner, b)
    if (rest < 1) continue
    const [vx, vy] = snapVector(b[0] - corner[0], b[1] - corner[1])
    const aligned = Math.abs((b[0] - corner[0]) * vy - (b[1] - corner[1]) * vx) < 2
    if (!aligned) continue
    const total = t + rest
    if (!best || total < best.total) best = { corner, total }
  }
  return best ? [best.corner] : []
}

/** a → b 是否已经落在 15° 网格方向上：是就不需要再补拐点（否则会给相邻站补出小折角）。 */
function alignedSegment(a, b) {
  if (!a || !b) return true
  const dx = b[0] - a[0]
  const dy = b[1] - a[1]
  if (Math.hypot(dx, dy) < 0.01) return true
  const [ux, uy] = snapVector(dx, dy)
  return Math.abs(dx * uy - dy * ux) < 2
}

/** 把折线点转成带圆角的 SVG path。`stationIndexes` 里的拐点用更小的半径。 */
function roundedPath(points, stationIndexes) {
  if (!points.length) return ''
  const commands = [`M ${round(points[0][0])} ${round(points[0][1])}`]
  for (let index = 1; index < points.length; index += 1) {
    const previous = points[index - 1]
    const corner = points[index]
    const next = points[index + 1]
    if (!next) {
      commands.push(`L ${round(corner[0])} ${round(corner[1])}`)
      continue
    }
    const inLength = distance(previous, corner)
    const outLength = distance(corner, next)
    if (inLength < 0.5 || outLength < 0.5) {
      commands.push(`L ${round(corner[0])} ${round(corner[1])}`)
      continue
    }
    const inDir = [(corner[0] - previous[0]) / inLength, (corner[1] - previous[1]) / inLength]
    const outDir = [(next[0] - corner[0]) / outLength, (next[1] - corner[1]) / outLength]
    const cross = inDir[0] * outDir[1] - inDir[1] * outDir[0]
    if (Math.abs(cross) < 1e-3) {
      commands.push(`L ${round(corner[0])} ${round(corner[1])}`)
      continue
    }
    const isStation = stationIndexes.has(index)
    const radius = Math.min(isStation ? STATION_RADIUS : CORNER_RADIUS, inLength / 2, outLength / 2)
    const enter = [corner[0] - inDir[0] * radius, corner[1] - inDir[1] * radius]
    const leave = [corner[0] + outDir[0] * radius, corner[1] + outDir[1] * radius]
    commands.push(`L ${round(enter[0])} ${round(enter[1])}`)
    commands.push(`Q ${round(corner[0])} ${round(corner[1])} ${round(leave[0])} ${round(leave[1])}`)
  }
  return commands.join(' ')
}

function round(value) {
  return Math.round(value * 10) / 10
}

/** 换乘站：两条反向弧形箭头（不画中心圆），箭头为沿切线方向的尖三角。 */
export function transferArcs(station, lines = []) {
  const colors = (station.lines || [])
    .map((id) => lines.find((item) => item.id === id)?.color)
    .filter(Boolean)
  // 半径 12：上弧 210°→330°，下弧 30°→150°；三角底边沿切线，尖端向外
  return [
    {
      color: colors[0] || station.color || '#888888',
      path: 'M -6 -4 Q 0 -10 6 -4',
      head: 'M 12 -4 L 6 -7.5 L 6 -0.5 Z',
    },
    {
      color: colors[1] || colors[0] || station.color || '#888888',
      path: 'M 6 4 Q 0 10 -6 4',
      head: 'M -12 4 L -6 7.5 L -6 0.5 Z',
    },
  ]
}

function pairKey(a, b) {
  return [a, b].sort().join('|')
}

function textWidth(text) {
  let width = 0
  for (const char of String(text || '')) {
    width += /[\u2e80-\u9fff\uff00-\uffef]/.test(char) ? LABEL_SIZE : LABEL_SIZE * 0.55
  }
  return width
}

function overlap(a, b) {
  return a[0] < b[0] + b[2] && b[0] < a[0] + a[2] && a[1] < b[1] + b[3] && b[1] < a[1] + a[3]
}

/** 按当前语言取站名（缺一种回退另一种）。 */
export function stationName(station, locale) {
  return station?.name?.[locale] || station?.name?.zh || station?.name?.en || station?.id || ''
}

export function lineName(line, locale) {
  return line?.name?.[locale] || line?.name?.zh || line?.name?.en || line?.id || ''
}

/** 站名 / 线路名检索（中英 + id）。 */
export function matchStations(stations, keyword) {
  const query = String(keyword || '').trim().toLowerCase()
  if (!query) return []
  return stations.filter((station) => [station.name?.zh, station.name?.en, station.id]
    .some((name) => String(name || '').toLowerCase().includes(query)))
}

/**
 * 计算示意图。
 * @param {object} data `/api/map/transit` 的 data 段（lines / stations）
 * @param {{ locale?: string, step?: number }} options
 */
export function buildSchematic(data, options = {}) {
  const locale = options.locale || 'zh'
  const step = options.step || STEP
  const sourceStations = (data?.stations || []).map((item) => ({ ...item }))
  const byId = new Map(sourceStations.map((item) => [item.id, item]))
  const placed = new Map()
  const occupied = new Map()
  const stationLines = new Map()
  const lines = []

  for (const line of data?.lines || []) {
    const points = []
    const stationIndexes = new Set()
    let previous = null

    // 只保留数据里真实存在的站，保持 line.stations 的顺序
    const entries = []
    for (const stationId of line.stations) {
      const station = byId.get(stationId)
      if (station) entries.push({ stationId, station })
    }

    // 换乘锚点：线路前面的站还没放置、后面的站却已由别的线路放置时（典型：
    // 两条线共用终点站），从锚点沿真实方向把前面的站反推出来。否则整条线会从
    // 原点另起、最后再用折线桥接回合，同一方向的连续站就被画成折线。
    const anchorIndex = entries.findIndex((item) => placed.has(item.stationId))
    const backPoints = new Map()
    if (anchorIndex > 0) {
      let next = [...placed.get(entries[anchorIndex].stationId)]
      for (let i = anchorIndex - 1; i >= 0; i -= 1) {
        const from = entries[i].station
        const to = entries[i + 1].station
        const dir = snapVector(to.pos[0] - from.pos[0], to.pos[1] - from.pos[1])
        let point = [next[0] - dir[0] * step, next[1] - dir[1] * step]
        let guard = 0
        // 反推的格位若已被别的线路占用，继续沿反方向跨格，保持同一直线
        while (occupied.has(keyOf(point)) && guard < 12) {
          point = [point[0] - dir[0] * step, point[1] - dir[1] * step]
          guard += 1
        }
        backPoints.set(entries[i].stationId, point)
        occupied.set(keyOf(point), entries[i].stationId)
        next = point
      }
    }

    for (const { stationId, station } of entries) {
      if (!stationLines.has(stationId)) stationLines.set(stationId, [])
      stationLines.get(stationId).push(line.id)

      let point = placed.get(stationId)
      if (!point && backPoints.has(stationId)) {
        point = backPoints.get(stationId)
        placed.set(stationId, point)
      } else if (!point) {
        const dir = previous ? snapVector(station.pos[0] - previous.pos[0], station.pos[1] - previous.pos[1]) : [1, 0]
        const base = points.length ? points[points.length - 1] : [0, 0]
        // 沿当前方向找空位：遇到别的线路已占用的站时继续向前跨一格，
        // 不横向偏移，避免同一直线被挤成 S 形折线
        let advance = 1
        point = [base[0] + dir[0] * step * advance, base[1] + dir[1] * step * advance]
        while (occupied.has(keyOf(point)) && occupied.get(keyOf(point)) !== stationId && advance < 12) {
          advance += 1
          point = [base[0] + dir[0] * step * advance, base[1] + dir[1] * step * advance]
        }
        if (occupied.has(keyOf(point)) && occupied.get(keyOf(point)) !== stationId) {
          point = [base[0] + dir[1] * step, base[1] - dir[0] * step]
        }
        placed.set(stationId, point)
        occupied.set(keyOf(point), stationId)
      } else if (points.length && !alignedSegment(points[points.length - 1], point)) {
        // 只有直接连线不在 15° 网格上时才补拐点；相邻 / 共线的换乘站不再补出小折角
        points.push(...snappedBridge(points[points.length - 1], point))
      }

      points.push([...point])
      stationIndexes.add(points.length - 1)
      previous = station
    }

    // 去掉连续重复点（换乘补角可能产生重合点）
    const clean = points.filter((point, index) => {
      if (!index) return true
      const prev = points[index - 1]
      return Math.abs(point[0] - prev[0]) > 0.01 || Math.abs(point[1] - prev[1]) > 0.01
    })
    const path = roundedPath(clean, stationIndexes)
    if (!path) continue

    // 分段运营：按相邻站对拆 path，未设置的区段沿用整线 status
    const segmentPaths = []
    const overrides = new Map((line.segments || []).map((seg) => [pairKey(seg.from, seg.to), seg.status]))
    const pointIndex = new Map(clean.map((point, index) => [keyOf(point), index]))
    for (let pos = 0; pos + 1 < line.stations.length; pos += 1) {
      const from = line.stations[pos]
      const to = line.stations[pos + 1]
      const a = placed.get(from)
      const b = placed.get(to)
      if (!a || !b) continue
      let start = pointIndex.get(keyOf(a))
      let end = pointIndex.get(keyOf(b))
      if (start == null || end == null) continue
      if (start > end) [start, end] = [end, start]
      const slice = clean.slice(start, end + 1)
      segmentPaths.push({
        from,
        to,
        status: overrides.get(pairKey(from, to)) || line.status,
        path: roundedPath(slice, new Set([0, slice.length - 1])),
      })
    }
    lines.push({ ...line, path, points: clean, segmentPaths })
  }

  const used = sourceStations.filter((station) => placed.has(station.id) && stationLines.get(station.id)?.length)
  const labels = []
  const labelRects = []

  for (const station of used) {
    const [x, y] = placed.get(station.id)
    const text = stationName(station, locale)
    const width = textWidth(text)
    const candidates = [
      { anchor: 'start', x: x + 14, y: y + 5, rect: [x + 12, y - 8, width + 6, 18] },
      { anchor: 'end', x: x - 14, y: y + 5, rect: [x - 14 - width - 6, y - 8, width + 6, 18] },
      { anchor: 'middle', x, y: y - 15, rect: [x - width / 2 - 3, y - 27, width + 6, 18] },
      { anchor: 'middle', x, y: y + 21, rect: [x - width / 2 - 3, y + 9, width + 6, 18] },
    ]
    const pick = candidates.find((item) => !labelRects.some((rect) => overlap(rect, item.rect))) || candidates[0]
    const rawOffset = Array.isArray(station.label_offset) ? station.label_offset : []
    const offsetX = Number(rawOffset[0]) || 0
    const offsetY = Number(rawOffset[1]) || 0
    const hit = [pick.rect[0] + offsetX, pick.rect[1] + offsetY, pick.rect[2], pick.rect[3]]
    labelRects.push(hit)
    labels.push({
      id: station.id,
      text,
      autoX: pick.x,
      autoY: pick.y,
      offsetX,
      offsetY,
      x: pick.x + offsetX,
      y: pick.y + offsetY,
      anchor: pick.anchor,
      hit,
    })
  }

  const labelById = new Map(labels.map((item) => [item.id, item]))
  const stations = used.map((station) => {
    const [x, y] = placed.get(station.id)
    const ids = stationLines.get(station.id) || []
    const first = lines.find((line) => line.id === ids[0])
    return {
      ...station,
      // sx/sy 是示意图坐标；x/z 与 y（世界高度）保持真实数据不变
      sx: x,
      sy: y,
      lines: ids,
      transfer: ids.length > 1,
      color: first?.color || '#888888',
      label: labelById.get(station.id),
    }
  })

  const routePoints = [...lines.flatMap((line) => line.points), ...stations.map((item) => [item.sx, item.sy])]
  return {
    lines,
    stations,
    // 路线本身的包围盒：站名拖动不触发自动重新适配视野
    routeBounds: measure(routePoints, []),
    bounds: measure(routePoints, labelRects),
    note: data?.note || null,
  }
}

function measure(points, rects) {
  const xs = []
  const ys = []
  for (const [x, y] of points) {
    xs.push(x)
    ys.push(y)
  }
  for (const rect of rects) {
    xs.push(rect[0], rect[0] + rect[2])
    ys.push(rect[1], rect[1] + rect[3])
  }
  if (!xs.length) return { x: 0, y: 0, width: 480, height: 280 }
  const minX = Math.min(...xs)
  const minY = Math.min(...ys)
  return {
    x: minX - 32,
    y: minY - 32,
    width: Math.max(...xs) - minX + 64,
    height: Math.max(...ys) - minY + 64,
  }
}
