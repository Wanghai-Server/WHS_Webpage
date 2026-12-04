import test from 'node:test'
import assert from 'node:assert/strict'
import { buildSchematic, transferArcs } from '../src/composables/transitLayout.js'

const data = {
  lines: [
    { id: 'l1', name: { zh: '1号线', en: 'Line 1' }, color: '#e04f5f', type: 'rail', status: 'open', stations: ['a', 'hub', 'c'] },
    { id: 'l2', name: { zh: '2号线', en: 'Line 2' }, color: '#2f7fe0', type: 'rail', status: 'open', stations: ['b', 'hub', 'd'] },
  ],
  stations: [
    { id: 'a', name: { zh: '甲站', en: 'A' }, pos: [0, 0] },
    { id: 'hub', name: { zh: '枢纽站', en: 'Hub' }, pos: [100, 0] },
    { id: 'b', name: { zh: '乙站', en: 'B' }, pos: [100, -100] },
    { id: 'c', name: { zh: '丙站', en: 'C' }, pos: [200, 0] },
    { id: 'd', name: { zh: '丁站', en: 'D' }, pos: [100, 100] },
  ],
}

const schematic = buildSchematic(data, { locale: 'zh' })

test('站名标签带覆盖文字的热区矩形（点击站名能命中站点）', () => {
  for (const station of schematic.stations) {
    const label = station.label
    assert.ok(label, `${station.id} 应有站名`)
    assert.ok(Array.isArray(label.hit) && label.hit.length === 4, `${station.id} 热区应是矩形`)
    const [x, y, w, h] = label.hit
    assert.ok(w >= label.text.length * 13, '热区宽度至少覆盖文字宽度')
    assert.ok(h >= 18, '热区高度覆盖文字')
    // 文字锚点落在热区内
    const left = label.anchor === 'end' ? label.x - w : label.anchor === 'middle' ? label.x - w / 2 : label.x
    assert.ok(label.x >= left - 1 && label.x <= left + w + 1, '文字锚点落在热区内')
    assert.ok(y + h >= 0 || y < 0, '热区有有效纵坐标')
  }
})

test('多线路经过的车站标记为换乘站，单线车站不是', () => {
  const hub = schematic.stations.find((item) => item.id === 'hub')
  const a = schematic.stations.find((item) => item.id === 'a')
  assert.equal(hub.transfer, true)
  assert.deepEqual(hub.lines.sort(), ['l1', 'l2'])
  assert.equal(a.transfer, false)
})

test('分段运营：相邻区段按段拆 path，未设置区段沿用整线状态', () => {
  const segmented = JSON.parse(JSON.stringify(data))
  segmented.lines[0].segments = [{ from: 'a', to: 'hub', status: 'building' }]
  const result = buildSchematic(segmented, { locale: 'zh' })
  const line = result.lines.find((item) => item.id === 'l1')
  assert.equal(line.segmentPaths.length, 2)
  assert.equal(line.segmentPaths[0].status, 'building')
  assert.equal(line.segmentPaths[1].status, 'open')
  for (const segment of line.segmentPaths) {
    assert.ok(segment.path.startsWith('M '), '每段都有独立 path')
  }
  const line2 = result.lines.find((item) => item.id === 'l2')
  assert.equal(line2.segmentPaths.length, 2, '没有分段设置也按站间拆 path')
})

/** 解析弧线 path：起止角度（度）与扫过的角度。 */
function arcGeometry(arcPath) {
  const nums = (arcPath.match(/-?\d+(?:\.\d+)?/g) || []).map(Number)
  // M x0 y0 A rx ry rot largeArc sweep x1 y1
  const start = (Math.atan2(nums[1], nums[0]) * 180) / Math.PI
  const end = (Math.atan2(nums[8], nums[7]) * 180) / Math.PI
  let sweep = end - start
  while (sweep <= 0) sweep += 360
  return {
    start: ((start % 360) + 360) % 360,
    end: ((end % 360) + 360) % 360,
    sweep,
  }
}

/** 每条弧等长、箭头之间留等宽缝隙。 */
function assertEqualArcsWithGaps(arcs, count) {
  const slot = 360 / count
  const geometry = arcs.map((arc) => arcGeometry(arc.path)).sort((a, b) => a.start - b.start)
  for (const item of geometry) {
    assert.ok(Math.abs(item.sweep - slot * 0.84) < 1.5, `${count} 线时每段弧约占 ${(slot * 0.84).toFixed(1)}°`)
    assert.ok(item.sweep < slot - 1, '弧长必须小于等分角，给箭头之间留出缝隙')
  }
  for (let index = 0; index < geometry.length; index += 1) {
    const current = geometry[index]
    const next = geometry[(index + 1) % geometry.length]
    const gap = (next.start - current.end + 360) % 360
    assert.ok(gap > 2, '相邻箭头之间要有可见缝隙')
    assert.ok(Math.abs(gap - slot * 0.16) < 1.5, `${count} 线时缝隙约占 ${(slot * 0.16).toFixed(1)}°`)
  }
  for (const arc of arcs) {
    assert.ok(arc.path.startsWith('M '), '弧线是 path')
    assert.ok(arc.head.endsWith('Z'), '箭头是闭合多边形')
    const nums = (arc.head.match(/-?\d+(?:\.\d+)?/g) || []).map(Number)
    assert.equal(nums.length, 8, '燕尾箭头由 4 个点组成（尖 + 两翼 + 凹口）')
    const tip = [nums[0], nums[1]]
    const barbMid = [(nums[2] + nums[6]) / 2, (nums[3] + nums[7]) / 2]
    assert.ok(Math.hypot(tip[0] - barbMid[0], tip[1] - barbMid[1]) >= 3, '箭头头部要足够醒目')
  }
}

test('换乘站弧形箭头：两条弧线带箭头，颜色取线路色', () => {
  const arcs = transferArcs(schematic.stations.find((item) => item.id === 'hub'), schematic.lines)
  assert.equal(arcs.length, 2)
  assert.deepEqual(arcs.map((arc) => arc.color).sort(), ['#2f7fe0', '#e04f5f'])
  assertEqualArcsWithGaps(arcs, 2)
})

test('换乘箭头按线路数等分并留缝：三线、四线、五线', () => {
  const makeCase = (colors) => ({
    lines: colors.map((color, index) => ({
      id: `l${index}`,
      name: { zh: `${index}号线` },
      color,
      status: 'open',
      stations: ['h'],
    })),
    stations: [{ id: 'h', name: { zh: '枢纽' }, pos: [0, 0] }],
  })

  for (const colors of [
    ['#111111', '#222222', '#333333'],
    ['#111111', '#222222', '#333333', '#444444'],
    ['#111111', '#222222', '#333333', '#444444', '#555555'],
  ]) {
    const result = buildSchematic(makeCase(colors), { locale: 'zh' })
    const hub = result.stations.find((item) => item.id === 'h')
    assert.equal(hub.transfer, true)
    const arcs = transferArcs(hub, result.lines)
    assert.equal(arcs.length, colors.length)
    assert.deepEqual(arcs.map((arc) => arc.color), colors)
    assertEqualArcsWithGaps(arcs, colors.length)
  }
})


test('站名偏移会移动文字和热区，自动位置保留', () => {
  const shifted = JSON.parse(JSON.stringify(data))
  shifted.stations[0].label_offset = [25, -12]
  const result = buildSchematic(shifted, { locale: 'zh' })
  const auto = schematic.stations.find((item) => item.id === 'a').label
  const moved = result.stations.find((item) => item.id === 'a').label
  assert.equal(moved.x, auto.x + 25)
  assert.equal(moved.y, auto.y - 12)
  assert.equal(moved.hit[0], auto.hit[0] + 25)
  assert.equal(moved.hit[1], auto.hit[1] - 12)
  assert.equal(moved.autoX, auto.autoX)
})

test('相邻站格位被别的线路占用时沿线跨格，不横向拐成 S 形', () => {
  const crowded = {
    lines: [
      { id: 'l0', name: { zh: '0' }, color: '#111111', status: 'open', stations: ['a1', 'a2'] },
      { id: 'l1', name: { zh: '1' }, color: '#222222', status: 'open', stations: ['a1', 'b2'] },
    ],
    stations: [
      { id: 'a1', name: { zh: 'A1' }, pos: [0, 0] },
      { id: 'a2', name: { zh: 'A2' }, pos: [0, 100] },
      { id: 'b2', name: { zh: 'B2' }, pos: [0, 100] },
    ],
  }
  const result = buildSchematic(crowded, { locale: 'zh' })
  const a1 = result.stations.find((item) => item.id === 'a1')
  const b2 = result.stations.find((item) => item.id === 'b2')
  assert.ok(Math.abs(b2.sx - a1.sx) < 0.01, '同一竖直方向的站保持同一 X')
  assert.ok(b2.sy > a1.sy)
})

test('拖站名只改 label_offset，不改变路线包围盒', () => {
  const shifted = JSON.parse(JSON.stringify(data))
  shifted.stations[0].label_offset = [200, 200]
  const before = buildSchematic(data, { locale: 'zh' })
  const after = buildSchematic(shifted, { locale: 'zh' })
  assert.deepEqual(after.routeBounds, before.routeBounds)
  assert.notDeepEqual(after.bounds, before.bounds)
})

test('共用终点站的线路从换乘锚点反推，不把同向站画成折线', () => {
  // 线上真实数据形状：S1 的 5 站同向排列，末站「合欢半岛」同时是 1号线的首站，
  // 先被 1号线放在 (76, 0)。旧逻辑让 S1 前四站从原点另起、再用折线桥接回合。
  const shared = {
    lines: [
      { id: 'l2', name: { zh: '1号线' }, color: '#8b5cf6', status: 'open', stations: ['hub', 'm1', 'm2'] },
      { id: 's1', name: { zh: 'S1号线' }, color: '#ef4444', status: 'open', stations: ['a', 'b', 'c', 'hub'] },
    ],
    stations: [
      { id: 'hub', name: { zh: '合欢半岛' }, pos: [0, 0] },
      { id: 'm1', name: { zh: '南一' }, pos: [0, 500] },
      { id: 'm2', name: { zh: '南二' }, pos: [0, 900] },
      { id: 'a', name: { zh: '北一' }, pos: [0, -1500] },
      { id: 'b', name: { zh: '北二' }, pos: [0, -1000] },
      { id: 'c', name: { zh: '北三' }, pos: [0, -500] },
    ],
  }
  const result = buildSchematic(shared, { locale: 'zh' })
  const s1 = ['a', 'b', 'c', 'hub'].map((id) => result.stations.find((item) => item.id === id))
  assert.ok(s1.every((item) => Math.abs(item.sx - s1[0].sx) < 0.01), '同向的连续站保持同一 X')
  assert.deepEqual(s1.map((item) => item.sy), [s1[0].sy, s1[0].sy + 76, s1[0].sy + 152, s1[0].sy + 228])
  const line = result.lines.find((item) => item.id === 's1')
  assert.ok(!line.path.includes('Q'), '共线站之间不再补拐点')
  const hub = result.stations.find((item) => item.id === 'hub')
  assert.equal(hub.transfer, true, '换乘站仍由先处理的线路定位')
  assert.deepEqual(hub.lines.sort(), ['l2', 's1'])
})

test('换乘站与前一站相邻共线时不再补桥接拐点', () => {
  const adjacent = {
    lines: [
      { id: 'l0', name: { zh: '0' }, color: '#111111', status: 'open', stations: ['a', 'hub'] },
      { id: 'l1', name: { zh: '1' }, color: '#222222', status: 'open', stations: ['x', 'hub'] },
    ],
    stations: [
      { id: 'a', name: { zh: 'A' }, pos: [0, 0] },
      { id: 'hub', name: { zh: 'H' }, pos: [100, 0] },
      { id: 'x', name: { zh: 'X' }, pos: [100, -100] },
    ],
  }
  const result = buildSchematic(adjacent, { locale: 'zh' })
  const line = result.lines.find((item) => item.id === 'l1')
  assert.ok(!line.path.includes('Q'), '相邻共线的换乘站之间不应出现补角')
  const x = result.stations.find((item) => item.id === 'x')
  const hub = result.stations.find((item) => item.id === 'hub')
  assert.equal(x.sx, hub.sx)
  assert.equal(x.sy + 76, hub.sy)
})

test('接到别的线路已放置的换乘站时直接连直线，不强行补网格拐点', () => {
  const crossed = {
    lines: [
      { id: 'l0', name: { zh: '0' }, color: '#111111', status: 'open', stations: ['a', 'z'] },
      { id: 'l2', name: { zh: '2' }, color: '#333333', status: 'open', stations: ['c', 'hub'] },
      { id: 'l1', name: { zh: '1' }, color: '#222222', status: 'open', stations: ['a', 'p', 'hub'] },
    ],
    stations: [
      { id: 'a', name: { zh: 'A' }, pos: [0, 0] },
      { id: 'z', name: { zh: 'Z' }, pos: [100, 0] },
      { id: 'c', name: { zh: 'C' }, pos: [-1000, 0] },
      { id: 'hub', name: { zh: 'H' }, pos: [0, 0] },
      { id: 'p', name: { zh: 'P' }, pos: [0, 1000] },
    ],
  }
  const result = buildSchematic(crossed, { locale: 'zh' })
  const line = result.lines.find((item) => item.id === 'l1')
  assert.equal(line.points.length, 3, 'a / p / hub 之间不应插入额外拐点')
  const seg = line.segmentPaths.find((item) => item.from === 'p' && item.to === 'hub')
  assert.ok(seg, 'p → hub 区段存在')
  assert.ok(!seg.path.includes('Q'), 'p → hub 应是一条直线')
})

test('多条线路共用同一相邻站对时，区段弯开避免完全重合', () => {
  const shared = {
    lines: [
      { id: 'blue', name: { zh: '蓝' }, color: '#2f7fe0', status: 'open', stations: ['n', 's'] },
      { id: 'olive', name: { zh: '橄榄' }, color: '#8ba32a', status: 'open', stations: ['w', 'n', 's'] },
    ],
    stations: [
      { id: 'w', name: { zh: '西' }, pos: [-1000, 0] },
      { id: 'n', name: { zh: '北' }, pos: [0, 0] },
      { id: 's', name: { zh: '南' }, pos: [0, 1000] },
    ],
  }
  const result = buildSchematic(shared, { locale: 'zh' })
  const segments = []
  for (const line of result.lines) {
    const seg = line.segmentPaths.find((item) => [item.from, item.to].sort().join('|') === 'n|s')
    if (seg) segments.push({ line: line.id, path: seg.path })
  }
  assert.equal(segments.length, 2, '两条线都有这一段')
  assert.ok(segments.every((seg) => seg.path.includes('Q')), '共用区段应弯开')
  const nums = segments.map((seg) => (seg.path.match(/-?\d+(?:\.\d+)?/g) || []).map(Number))
  assert.deepEqual([nums[0][0], nums[0][1]], [nums[1][0], nums[1][1]], '起点仍是同一个换乘站')
  assert.deepEqual([nums[0][4], nums[0][5]], [nums[1][4], nums[1][5]], '终点仍是同一个换乘站')
  const gap = Math.hypot(nums[0][2] - nums[1][2], nums[0][3] - nums[1][3])
  assert.ok(gap > 5, '两条线中段应拉开可见间距')
})
test('环线：首尾闭合补收尾段，分段包含尾站 → 首站', () => {
  const loop = {
    lines: [
      {
        id: 'r1',
        name: { zh: '环线', en: 'Loop' },
        color: '#2f7fe0',
        status: 'open',
        loop: true,
        stations: ['a', 'b', 'c', 'd'],
        segments: [{ from: 'd', to: 'a', status: 'building' }],
      },
    ],
    stations: [
      { id: 'a', name: { zh: '甲', en: 'A' }, pos: [0, 0] },
      { id: 'b', name: { zh: '乙', en: 'B' }, pos: [1000, 0] },
      { id: 'c', name: { zh: '丙', en: 'C' }, pos: [1000, 1000] },
      { id: 'd', name: { zh: '丁', en: 'D' }, pos: [0, 1000] },
    ],
  }
  const result = buildSchematic(loop, { locale: 'zh' })
  const line = result.lines.find((item) => item.id === 'r1')
  assert.equal(result.stations.length, 4, '环线不重复站点')
  assert.equal(line.segmentPaths.length, 4, '多出尾站 → 首站的收尾段')
  assert.deepEqual(line.segmentPaths.map((seg) => `${seg.from}>${seg.to}`), ['a>b', 'b>c', 'c>d', 'd>a'])
  assert.equal(line.segmentPaths[3].status, 'building', '收尾段可单独设置运营状态')
  assert.ok(line.segmentPaths[3].path.startsWith('M '), '收尾段有独立 path')
  assert.equal(line.points.length, 5, '末尾多一个闭合点')
  assert.deepEqual(line.points[line.points.length - 1], line.points[0], '路径首尾闭合')

  // 非环线不闭合
  const open = JSON.parse(JSON.stringify(loop))
  open.lines[0].loop = false
  const openLine = buildSchematic(open, { locale: 'zh' }).lines[0]
  assert.equal(openLine.segmentPaths.length, 3)
  assert.equal(openLine.points.length, 4)
})
