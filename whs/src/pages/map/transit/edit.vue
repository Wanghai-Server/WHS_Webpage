<script setup>
/**
 * 轨交路线图编辑器（/map/transit/edit，permission ≥ 3）。
 *
 * - 桌面 ≥768px：左元素面板 / 中预览 / 右详情，未选中隐藏右栏，新建就地内联；
 * - 手机 <768px：顶部元素面板 + 预览，选中或新建时底部抽屉；
 * - 提交带 base_version：落后时自动合并，冲突 409 进冲突面板；
 * - 「强制并入」仅 can_force（permission ≥ 4）；
 * - 车站坐标可「从地图取点」：内嵌 BlueMap iframe，读相机 hash。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { onBeforeRouteLeave } from 'vue-router'
import {
  ArrowDown, ArrowLeft, ArrowUp, ChevronDown, ChevronLeft, ChevronRight, History, MapPin, Plus, RotateCcw, Save, Search, Trash2, X,
} from 'lucide-vue-next'
import Top_navbar from '../../../components/top_navbar.vue'
import Page_footer from '../../../components/page_footer.vue'
import TransitDiagram from '../../../components/transit_diagram.vue'
import TransitPicker from '../../../components/transit_picker.vue'
import Markdown_editer from '../../../components/markdown_editer.vue'
import Status_dropdown from '../../../components/status_dropdown.vue'
import Tabs from '../../../components/tabs.vue'
import { useAuth } from '../../../composables/useAuth'
import { useDialogBox } from '../../../composables/useDialogBox'
import { useTips } from '../../../composables/useTips'
import { buildSchematic, lineName, stationName } from '../../../composables/transitLayout'
import { applyIncoming, mergeThreeWay } from '../../../composables/transitMerge'
import { PALETTE_FAMILIES, dyeLabel, familyLabel } from '../../../constants/mcPalette'

const { t, locale } = useI18n()
const { state: authState } = useAuth()
const dialog = useDialogBox()
const { showTip } = useTips()

const loading = ref(true)
const saving = ref(false)
const error = ref('')
const gate = ref('')
const payload = ref(null)
const doc = ref(null)
const baseVersion = ref('')
const savedSnapshot = ref('')
const baseDoc = ref(null)
const summary = ref('')
const selection = ref(null)
const activeTab = ref('lines')
const creating = ref('')
const draft = ref(null)
const conflict = ref(null)
const conflictBackup = ref(null)
const resolved = ref([])
const resolvedChoices = ref([])
const showHistory = ref(false)
const versions = ref([])
const historyLoading = ref(false)
// 当前线上版本 id：该行不提供回退（回退它会原地生成一个无意义的新版本）
const historyCurrentId = ref('')
// 版本历史表格分页（与管理端用户列表一致：每页 10 条，本地切页，接口一次返回全部版本）
const historyPage = ref(1)
const HISTORY_PAGE_SIZE = 10
const historyTotalPages = computed(() => Math.max(1, Math.ceil(versions.value.length / HISTORY_PAGE_SIZE)))
const historyPageItems = computed(() => versions.value.slice(
  (historyPage.value - 1) * HISTORY_PAGE_SIZE,
  historyPage.value * HISTORY_PAGE_SIZE,
))
const pickerOpen = ref(false)
const pickTarget = ref('station')
const addStationOpen = ref(false)
const addStationQuery = ref('')
const addStationPicked = ref([])
const addStationSearchRef = ref(null)
const isMobile = ref(false)
const colorFamily = ref(0)

const canForce = computed(() => !!payload.value?.can_force)
const statusOptions = computed(() => [
  { value: 'open', label: t('transit.edit.statusOpen') },
  { value: 'building', label: t('transit.edit.statusBuilding') },
  { value: 'planned', label: t('transit.edit.statusPlanned') },
])
const lines = computed(() => doc.value?.lines || [])
const stations = computed(() => doc.value?.stations || [])
// 线路 / 站点切换：复用站内通用 Tabs 导航（下划线 + 数量徽章）
const listTabs = computed(() => [
  { key: 'lines', label: t('transit.edit.lines'), count: lines.value.length },
  { key: 'stations', label: t('transit.edit.stations'), count: stations.value.length },
])
const schematic = computed(() => (doc.value ? buildSchematic(doc.value, { locale: locale.value }) : null))
const selectedLine = computed(() => (selection.value?.kind === 'line'
  ? lines.value.find((item) => item.id === selection.value.id) || null
  : null))
const segmentsExpanded = ref(false)
watch(selectedLine, () => {
  segmentsExpanded.value = false
}, { immediate: true })
const selectedStation = computed(() => (selection.value?.kind === 'station'
  ? stations.value.find((item) => item.id === selection.value.id) || null
  : null))
const showPanel = computed(() => !!(selectedLine.value || selectedStation.value || creating.value))
const dirty = computed(() => (doc.value ? snapshot(doc.value) !== savedSnapshot.value : false))
const addableStations = computed(() => (selectedLine.value
  ? stations.value.filter((station) => !selectedLine.value.stations.includes(station.id))
  : []))
const filteredAddable = computed(() => addableStations.value.filter((station) => {
  const needle = addStationQuery.value.trim().toLowerCase()
  if (!needle) return true
  return `${station.id} ${stationName(station, locale.value)}`.toLowerCase().includes(needle)
}))
const activeColor = computed(() => selectedLine.value?.color || draft.value?.color || '#2f7fe0')
const allResolved = computed(() => (conflict.value?.conflicts || []).length === 0
  || resolved.value.every(Boolean))
const pickerInitial = computed(() => {
  if (pickTarget.value === 'new') {
    return { x: draft.value?.pos?.[0] || 0, z: draft.value?.pos?.[1] || 0, y: draft.value?.y || 80 }
  }
  return { x: selectedStation.value?.pos?.[0] || 0, z: selectedStation.value?.pos?.[1] || 0, y: selectedStation.value?.y || 80 }
})

function fitMedia() {
  isMobile.value = window.matchMedia('(max-width: 767px)').matches
}

// 手机编辑抽屉打开时隐藏左下角消息悬浮按钮，避免压住备注编辑区
function syncSheetClass() {
  document.body.classList.toggle('transit-sheet-open', isMobile.value && showPanel.value)
}

watch([isMobile, showPanel], syncSheetClass)

function authHeaders() {
  return authState.token ? { Authorization: `Bearer ${authState.token}` } : {}
}

/** 只保留落盘字段：去掉回填的 lines、来源为 default 的 y。 */
function toSendable(value) {
  const clone = JSON.parse(JSON.stringify(value))
  clone.stations = (clone.stations || []).map((station) => {
    const out = { id: station.id, name: station.name || {}, pos: [...(station.pos || [0, 0])] }
    if (station.tags?.length) out.tags = [...station.tags]
    if (station.note?.zh || station.note?.en) out.note = station.note
    if (station.y_source && station.y_source !== 'default' && station.y != null) {
      out.y = station.y
      out.y_source = station.y_source
    }
    if (Array.isArray(station.label_offset) && station.label_offset.length === 2) {
      out.label_offset = [...station.label_offset]
    }
    return out
  })
  clone.lines = (clone.lines || []).map((line) => {
    const ids = [...(line.stations || [])]
    const loop = line.loop === true
    const pairs = ids.slice(0, -1).map((id, index) => [id, ids[index + 1]])
    if (loop && ids.length >= 3) pairs.push([ids[ids.length - 1], ids[0]])
    const adjacent = new Set(pairs.map((pair) => [...pair].sort().join('|')))
    const segments = (line.segments || [])
      .filter((seg) => seg.from && seg.to && adjacent.has([seg.from, seg.to].sort().join('|')))
      .map((seg) => ({ from: seg.from, to: seg.to, status: seg.status || 'open' }))
    return {
      id: line.id,
      name: line.name || {},
      color: line.color,
      type: 'rail',
      status: line.status || 'open',
      stations: ids,
      ...(loop ? { loop: true } : {}),
      ...(segments.length ? { segments } : {}),
      ...(line.note?.zh || line.note?.en ? { note: line.note } : {}),
    }
  })
  if (!(clone.note?.zh || clone.note?.en)) delete clone.note
  return { ...(clone.note ? { note: clone.note } : {}), lines: clone.lines, stations: clone.stations }
}

function snapshot(value) {
  return JSON.stringify(toSendable(value))
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const res = await fetch('/api/map/transit', { headers: authHeaders() })
    const body = await res.json().catch(() => ({}))
    payload.value = body
    if (!body.available) {
      error.value = body.error || t('transit.unavailable')
      return
    }
    if (!body.can_edit) {
      gate.value = authState.user ? 'permission' : 'login'
      return
    }
    doc.value = normalizeDoc(toSendable(body.data))
    baseDoc.value = toSendable(body.data)
    baseVersion.value = body.version
    savedSnapshot.value = snapshot(doc.value)
  } catch {
    error.value = t('transit.loadFailed')
  } finally {
    loading.value = false
  }
}

function normalizeDoc(value) {
  const clone = JSON.parse(JSON.stringify(value))
  for (const key of ['lines', 'stations']) {
    clone[key] = (clone[key] || []).map((item) => ({
      ...item,
      note: { zh: item.note?.zh || '', en: item.note?.en || '' },
    }))
  }
  return clone
}

function onDiagramSelect({ kind, id }) {
  select(kind, id)
}

function select(kind, id) {
  selection.value = { kind, id }
  creating.value = ''
  const target = kind === 'line'
    ? lines.value.find((item) => item.id === id)
    : stations.value.find((item) => item.id === id)
  if (target && !target.note) target.note = { zh: '', en: '' }
}

function startCreate(kind) {
  creating.value = kind
  selection.value = null
  colorFamily.value = 0
  if (kind === 'line') {
    draft.value = { id: `l${lines.value.length + 1}`, name: { zh: '', en: '' }, color: '#2f7fe0', type: 'rail', status: 'open', note: { zh: '', en: '' } }
  } else {
    draft.value = {
      id: `s_${Math.random().toString(36).slice(2, 6)}`,
      name: { zh: '', en: '' },
      pos: [0, 0],
      y: null,
      y_source: null,
      tags: '',
      note: { zh: '', en: '' },
    }
  }
}

function cancelCreate() {
  creating.value = ''
  draft.value = null
}

function confirmCreate() {
  if (!draft.value) return
  if (!draft.value.name.zh && !draft.value.name.en) {
    showTip('warning', t('transit.edit.nameRequired'))
    return
  }
  if (creating.value === 'line') {
    if (doc.value.lines.some((line) => line.id === draft.value.id)) {
      showTip('error', t('transit.edit.idTaken'))
      return
    }
    doc.value.lines.push({ ...draft.value, stations: [] })
    selection.value = { kind: 'line', id: draft.value.id }
  } else {
    if (doc.value.stations.some((station) => station.id === draft.value.id)) {
      showTip('error', t('transit.edit.idTaken'))
      return
    }
    const station = {
      id: draft.value.id,
      name: { ...draft.value.name },
      pos: [...draft.value.pos],
      note: { zh: draft.value.note?.zh || '', en: draft.value.note?.en || '' },
    }
    const tags = String(draft.value.tags || '').split(',').map((item) => item.trim()).filter(Boolean)
    if (tags.length) station.tags = tags
    if (draft.value.y != null) {
      station.y = Number(draft.value.y)
      station.y_source = draft.value.y_source || 'explicit'
    }
    doc.value.stations.push(station)
    selection.value = { kind: 'station', id: station.id }
  }
  creating.value = ''
  draft.value = null
}

async function deleteLine(line) {
  const ok = await dialog.confirm({
    title: t('transit.edit.deleteLineTitle'),
    message: t('transit.edit.deleteLineMessage', { name: lineName(line, locale.value) }),
    danger: true,
    confirmText: t('transit.edit.delete'),
  })
  if (!ok) return
  doc.value.lines = doc.value.lines.filter((item) => item.id !== line.id)
  selection.value = null
}

async function deleteStation(station) {
  if (lines.value.some((line) => line.stations.includes(station.id))) {
    showTip('warning', t('transit.edit.stationInUse'))
    return
  }
  const ok = await dialog.confirm({
    title: t('transit.edit.deleteStationTitle'),
    message: t('transit.edit.deleteStationMessage', { name: stationName(station, locale.value) }),
    danger: true,
    confirmText: t('transit.edit.delete'),
  })
  if (!ok) return
  doc.value.stations = doc.value.stations.filter((item) => item.id !== station.id)
  selection.value = null
}

function moveLine(line, delta) {
  const list = doc.value.lines
  const index = list.findIndex((item) => item.id === line.id)
  const next = index + delta
  if (index < 0 || next < 0 || next >= list.length) return
  const [item] = list.splice(index, 1)
  list.splice(next, 0, item)
}

function moveStationInLine(line, index, delta) {
  const next = index + delta
  if (next < 0 || next >= line.stations.length) return
  const [id] = line.stations.splice(index, 1)
  line.stations.splice(next, 0, id)
}

function openAddStation() {
  addStationQuery.value = ''
  addStationPicked.value = []
  addStationOpen.value = true
  // 弹窗打开后直接把焦点放到搜索框，方便直接输入筛选
  nextTick(() => addStationSearchRef.value?.focus())
}

function toggleAddStation(id) {
  const index = addStationPicked.value.indexOf(id)
  if (index >= 0) addStationPicked.value.splice(index, 1)
  else addStationPicked.value.push(id)
}

function confirmAddStations() {
  const line = selectedLine.value
  if (!line || !addStationPicked.value.length) return
  for (const id of addStationPicked.value) {
    if (!line.stations.includes(id)) line.stations.push(id)
  }
  addStationOpen.value = false
  addStationPicked.value = []
}

function removeStationFromLine(line, id) {
  line.stations = line.stations.filter((item) => item !== id)
}

function setColor(hex) {
  if (selectedLine.value) selectedLine.value.color = hex
  else if (draft.value) draft.value.color = hex
}

function setY(station, raw) {
  const value = raw === '' || raw == null ? null : Number(raw)
  if (value == null || !Number.isFinite(value)) {
    delete station.y
    delete station.y_source
    return
  }
  station.y = Math.round(value)
  station.y_source = 'explicit'
}

function clearY(station) {
  delete station.y
  delete station.y_source
}

function tagsValue(station) {
  return (station.tags || []).join(', ')
}

function setTags(station, value) {
  const tags = String(value || '').split(',').map((item) => item.trim()).filter(Boolean)
  if (tags.length) station.tags = tags
  else delete station.tags
}

const segmentOptions = computed(() => [
  { value: '', label: t('transit.edit.statusInherit') },
  ...statusOptions.value,
])

// 线路的分段（相邻站对）：环线额外包含「尾站 → 首站」的收尾段
const lineSegmentPairs = computed(() => {
  const line = selectedLine.value
  const ids = line?.stations || []
  if (ids.length < 2) return []
  const pairs = ids.slice(0, -1).map((id, index) => ({ from: id, to: ids[index + 1] }))
  if (line?.loop === true && ids.length >= 3) pairs.push({ from: ids[ids.length - 1], to: ids[0] })
  return pairs
})

function segmentStatus(from, to) {
  const line = selectedLine.value
  const key = [from, to].sort().join('|')
  const seg = (line?.segments || []).find((item) => [item.from, item.to].sort().join('|') === key)
  return seg?.status || ''
}

function setSegmentStatus(from, to, value) {
  const line = selectedLine.value
  if (!line) return
  const key = [from, to].sort().join('|')
  const list = (line.segments || []).filter((item) => [item.from, item.to].sort().join('|') !== key)
  if (value) list.push({ from, to, status: value })
  line.segments = list
}

function openPicker(target) {
  pickTarget.value = target
  pickerOpen.value = true
}

function onLabelMove({ id, dx, dy }) {
  const station = stations.value.find((item) => item.id === id)
  if (!station) return
  station.label_offset = [Math.round(dx), Math.round(dy)]
}

function resetLabelOffset(id) {
  const station = stations.value.find((item) => item.id === id)
  if (station) delete station.label_offset
}

function onPicked(coords) {
  pickerOpen.value = false
  if (pickTarget.value === 'new' && draft.value) {
    draft.value.pos = [coords.x, coords.z]
    draft.value.y = coords.y
    draft.value.y_source = 'picked'
    return
  }
  if (selectedStation.value) {
    selectedStation.value.pos = [coords.x, coords.z]
    selectedStation.value.y = coords.y
    selectedStation.value.y_source = 'picked'
  }
}

function validateLocal() {
  for (const line of doc.value.lines) {
    if (!line.name?.zh && !line.name?.en) return t('transit.edit.nameRequired')
    if (!/^#[0-9a-fA-F]{6}$/.test(line.color || '')) return t('transit.edit.errColor')
    if ((line.stations || []).length < 2) return t('transit.edit.errStations')
    if (line.loop === true && (line.stations || []).length < 3) return t('transit.edit.errLoopStations')
  }
  for (const station of doc.value.stations) {
    if (!Array.isArray(station.pos) || station.pos.length !== 2 || !station.pos.every(Number.isInteger)) {
      return t('transit.edit.errPos')
    }
  }
  return ''
}

async function save(options = {}) {
  if (!doc.value || saving.value) return
  if (!options.skipValidate) {
    const message = validateLocal()
    if (message) {
      showTip('warning', message)
      return
    }
  }
  saving.value = true
  error.value = ''
  try {
    const res = await fetch('/api/map/transit', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...authHeaders() },
      body: JSON.stringify({
        base_version: options.base || baseVersion.value,
        summary: summary.value,
        data: options.data || toSendable(doc.value),
        force: options.force === true,
      }),
    })
    const body = await res.json().catch(() => ({}))
    if (res.status === 409) {
      const detail = body.detail || {}
      conflictBackup.value = JSON.parse(JSON.stringify(doc.value))
      conflict.value = {
        ...detail,
        current: detail.current ? normalizeDoc(toSendable(detail.current)) : null,
      }
      resolved.value = (conflict.value.conflicts || []).map(() => false)
      resolvedChoices.value = []
      return
    }
    if (!res.ok) {
      error.value = body.message?.[locale.value] || body.detail || t('transit.edit.saveFailed')
      return
    }
    await reload(body.version)
    conflict.value = null
    conflictBackup.value = null
    showTip('info', t('transit.edit.saved'))
  } catch {
    error.value = t('transit.edit.saveFailed')
  } finally {
    saving.value = false
  }
}

async function reload(version) {
  const res = await fetch('/api/map/transit', { headers: authHeaders() })
  const body = await res.json().catch(() => ({}))
  if (!body.available) return
  payload.value = body
  doc.value = normalizeDoc(toSendable(body.data))
  baseDoc.value = toSendable(body.data)
  baseVersion.value = version || body.version
  savedSnapshot.value = snapshot(doc.value)
  summary.value = ''
}

function applyTheirValue(item) {
  if (item.path.startsWith('note.')) {
    if (!doc.value.note) doc.value.note = { zh: '', en: '' }
    doc.value.note[item.path.slice(5)] = item.current == null ? '' : item.current
    return
  }
  const match = /^(lines|stations)\[([^\]]+)\](?:\.(.+))?$/.exec(item.path)
  if (!match) return
  const [, kind, id, rest] = match
  if (rest === undefined) {
    if (item.current == null) {
      if (kind === 'lines') doc.value.lines = doc.value.lines.filter((entry) => entry.id !== id)
      else doc.value.stations = doc.value.stations.filter((entry) => entry.id !== id)
    }
    return
  }
  const list = kind === 'lines' ? doc.value.lines : doc.value.stations
  const target = list.find((entry) => entry.id === id)
  if (!target) {
    if (item.current && typeof item.current === 'object') list.push(JSON.parse(JSON.stringify(item.current)))
    return
  }
  const parts = rest.split('.')
  let node = target
  for (const part of parts.slice(0, -1)) {
    if (!node[part] || typeof node[part] !== 'object') node[part] = {}
    node = node[part]
  }
  node[parts[parts.length - 1]] = item.current == null ? '' : item.current
}

function resolveConflict(index, keepMine) {
  resolvedChoices.value[index] = keepMine ? 'mine' : 'theirs'
  if (!keepMine) applyTheirValue(conflict.value.conflicts[index])
  resolved.value[index] = true
}

async function submitResolved() {
  if (!conflict.value) return
  const current = conflict.value.current ? toSendable(conflict.value.current) : null
  if (!current) {
    await save({ base: conflict.value.current_version || baseVersion.value })
    return
  }
  const local = toSendable(doc.value)
  const base = baseDoc.value || local
  const { data } = mergeThreeWay(base, current, local)
  conflict.value.conflicts.forEach((item, index) => {
    if (resolvedChoices.value[index] === 'mine') applyIncoming(data, item.path, item.incoming)
  })
  await save({ data, base: conflict.value.current_version, skipValidate: true })
}

function closeConflict() {
  // 取消冲突面板时，把已经点过「用线上」而应用的改动回滚掉
  if (conflictBackup.value && resolved.value.some(Boolean)) {
    doc.value = JSON.parse(JSON.stringify(conflictBackup.value))
  }
  conflict.value = null
  conflictBackup.value = null
  resolved.value = []
  resolvedChoices.value = []
}

async function forceMerge() {
  const ok = await dialog.confirm({
    title: t('transit.edit.forceTitle'),
    message: t('transit.edit.forceMessage'),
    danger: true,
    confirmText: t('transit.edit.forceConfirm'),
  })
  if (!ok) return
  await save({ base: conflict.value?.current_version || baseVersion.value, force: true })
}

async function openHistory() {
  showHistory.value = true
  historyLoading.value = true
  historyPage.value = 1
  try {
    const res = await fetch('/api/map/transit/versions')
    const body = await res.json().catch(() => ({}))
    versions.value = body.versions || []
    historyCurrentId.value = body.current || versions.value[0]?.id || ''
  } finally {
    historyLoading.value = false
  }
}

function historyGoPage(next) {
  historyPage.value = Math.min(Math.max(1, next), historyTotalPages.value)
}

async function resetDoc() {
  if (!dirty.value) return
  const ok = await dialog.confirm({
    title: t('transit.edit.resetTitle'),
    message: t('transit.edit.resetMessage'),
    danger: true,
    confirmText: t('transit.edit.reset'),
  })
  if (!ok) return
  const res = await fetch('/api/map/transit', { headers: authHeaders() })
  const body = await res.json().catch(() => ({}))
  if (!body.available) return
  payload.value = body
  doc.value = normalizeDoc(toSendable(body.data))
  baseDoc.value = toSendable(body.data)
  baseVersion.value = body.version
  savedSnapshot.value = snapshot(doc.value)
  summary.value = ''
}

async function rollback(version) {
  // 当前版本不允许回退：没有意义，且会生成一个完全相同的新版本
  if (!version || version.id === historyCurrentId.value) return
  if (dirty.value) {
    const keep = await dialog.confirm({
      title: t('transit.edit.unsavedTitle'),
      message: t('transit.edit.rollbackDirty'),
      confirmText: t('transit.edit.rollback'),
      danger: true,
    })
    if (!keep) return
  }
  const ok = await dialog.confirm({
    title: t('transit.edit.rollbackTitle'),
    message: t('transit.edit.rollbackMessage', { id: version.id }),
    confirmText: t('transit.edit.rollback'),
  })
  if (!ok) return
  saving.value = true
  try {
    const res = await fetch('/api/map/transit/rollback', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...authHeaders() },
      body: JSON.stringify({ version_id: version.id }),
    })
    const body = await res.json().catch(() => ({}))
    if (!res.ok) {
      showTip('error', body.detail || t('transit.edit.saveFailed'))
      return
    }
    await reload(body.version)
    showHistory.value = false
    showTip('info', t('transit.edit.rolledBack'))
  } finally {
    saving.value = false
  }
}

function beforeUnload(event) {
  if (!dirty.value) return
  event.preventDefault()
  event.returnValue = ''
}

onBeforeRouteLeave(async () => {
  if (!dirty.value) return true
  return dialog.confirm({
    title: t('transit.edit.unsavedTitle'),
    message: t('transit.edit.unsaved'),
    confirmText: t('transit.edit.unsavedLeave'),
    danger: true,
  })
})

onMounted(() => {
  fitMedia()
  window.addEventListener('resize', fitMedia)
  window.addEventListener('beforeunload', beforeUnload)
  load()
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', fitMedia)
  window.removeEventListener('beforeunload', beforeUnload)
  document.body.classList.remove('transit-sheet-open')
})
</script>

<template>
  <!-- 保存请求期间整页只读：inert 会同时阻止点击、拖拽、输入与键盘聚焦 -->
  <!-- Top_navbar 是多根节点组件，属性不会自动落到 <header>，所以外面包一层 -->
  <div class="edit-nav-inert" :inert="saving || undefined">
    <Top_navbar />
  </div>

  <main class="edit-page" :inert="saving || undefined">
    <header class="edit-head">
      <div class="head-left">
        <RouterLink to="/map/transit" class="btn-ghost back-btn">
          <ArrowLeft :size="14" /> {{ t('transit.edit.back') }}
        </RouterLink>
        <h1>{{ t('transit.edit.title') }}</h1>
        <span v-if="baseVersion" class="version-badge">v{{ baseVersion }}</span>
      </div>
      <div class="head-actions">
        <input
          v-model="summary"
          class="summary-input"
          type="text"
          :placeholder="t('transit.edit.summaryPlaceholder')"
          :aria-label="t('transit.edit.summary')"
        />
        <button type="button" class="btn-ghost" @click="openHistory">
          <History :size="15" /> {{ t('transit.edit.history') }}
        </button>
        <button type="button" class="btn-ghost" :disabled="saving || !dirty" @click="resetDoc">
          <RotateCcw :size="15" /> {{ t('transit.edit.reset') }}
        </button>
        <button
          type="button"
          class="btn-primary"
          :disabled="saving || !dirty"
          :aria-busy="saving"
          @click="save()"
        >
          <span v-if="saving" class="spinner save-spinner" aria-hidden="true"></span>
          <Save v-else :size="15" />
          {{ t('transit.edit.save') }}
        </button>
      </div>
    </header>

    <p v-if="error" class="edit-error">{{ error }}</p>
    <div v-if="loading" class="edit-state">{{ t('transit.loading') }}</div>

    <div v-else-if="gate" class="edit-gate">
      <h2>{{ t('transit.edit.needPermission') }}</h2>
      <RouterLink v-if="gate === 'login'" to="/login" class="btn-primary">{{ t('transit.edit.goLogin') }}</RouterLink>
      <RouterLink v-else to="/joinus" class="btn-primary">{{ t('transit.edit.goExam') }}</RouterLink>
    </div>

    <div v-else-if="doc" class="edit-grid" :class="{ 'no-detail': !showPanel }">
      <aside class="panel panel-list">
        <div class="panel-tabs">
          <Tabs v-model="activeTab" :items="listTabs" />
        </div>

        <div v-if="activeTab === 'lines'" class="list-body">
          <button type="button" class="add-btn" @click="startCreate('line')">
            <Plus :size="14" /> {{ t('transit.edit.newLine') }}
          </button>
          <ul class="element-list">
            <li
              v-for="line in lines"
              :key="line.id"
              :class="{ active: selection?.kind === 'line' && selection.id === line.id }"
              @click="select('line', line.id)"
            >
              <span class="line-swatch" :style="{ background: line.color }"></span>
              <span class="element-name">{{ lineName(line, locale) }}</span>
              <span class="element-meta">{{ line.status }}</span>
            </li>
          </ul>
        </div>

        <div v-else class="list-body">
          <button type="button" class="add-btn" @click="startCreate('station')">
            <Plus :size="14" /> {{ t('transit.edit.newStation') }}
          </button>
          <ul class="element-list">
            <li
              v-for="station in stations"
              :key="station.id"
              :class="{ active: selection?.kind === 'station' && selection.id === station.id }"
              @click="select('station', station.id)"
            >
              <span class="station-dot-mini"></span>
              <span class="element-name">{{ stationName(station, locale) }}</span>
              <span class="element-meta">{{ station.pos[0] }}, {{ station.pos[1] }}</span>
            </li>
          </ul>
        </div>
      </aside>

      <section class="panel panel-preview">
        <TransitDiagram
          :schematic="schematic"
          :selected-id="selection?.id || ''"
          :locale="locale"
          editable-labels
          @select="onDiagramSelect"
          @label-move="onLabelMove"
          @label-reset="resetLabelOffset"
        />
        <p class="preview-hint">{{ t('transit.edit.previewHint') }}</p>
      </section>

      <Transition name="sheet">
      <aside v-if="showPanel" class="panel panel-detail" :class="{ 'is-sheet': isMobile }">
        <header class="detail-head">
          <h2>{{ selectedLine ? t('transit.edit.line') : selectedStation ? t('transit.edit.station') : t('transit.edit.create') }}</h2>
          <button type="button" class="icon-btn" @click="selection = null; cancelCreate()"><X :size="16" /></button>
        </header>

        <div v-if="creating" class="detail-body">
          <label class="field"><span>{{ t('transit.edit.id') }}</span><input v-model="draft.id" class="input" /></label>
          <label class="field"><span>{{ t('transit.edit.nameZh') }}</span><input v-model="draft.name.zh" class="input" /></label>
          <label class="field"><span>{{ t('transit.edit.nameEn') }}</span><input v-model="draft.name.en" class="input" /></label>
          <template v-if="creating === 'line'">
            <div class="field-row">
              <label class="field"><span>{{ t('transit.edit.status') }}</span>
                <Status_dropdown v-model="draft.status" :options="statusOptions" variant="select" />
              </label>
            </div>
            <div class="field"><span>{{ t('transit.edit.color') }}</span>
              <div class="palette">
                <div class="palette-tabs">
                  <button
                    v-for="(family, index) in PALETTE_FAMILIES"
                    :key="family.key"
                    type="button"
                    class="palette-tab"
                    :class="{ active: colorFamily === index }"
                    @click="colorFamily = index"
                  >{{ familyLabel(family, locale) }}</button>
                </div>
                <div class="palette-colors">
                  <button
                    v-for="(color, index) in PALETTE_FAMILIES[colorFamily].colors"
                    :key="color"
                    type="button"
                    class="swatch"
                    :class="{ active: activeColor.toLowerCase() === color.toLowerCase() }"
                    :style="{ background: color }"
                    :title="dyeLabel(index, locale)"
                    @click="setColor(color)"
                  ></button>
                </div>
                <input v-model="draft.color" class="input input-color" :placeholder="t('transit.edit.customColor')" />
              </div>
            </div>
            <div class="field note-field">
              <span>{{ t('transit.edit.note') }}</span>
              <Markdown_editer v-model="draft.note" multilingual :min-height="120" :placeholder="t('transit.edit.notePlaceholder')" />
            </div>
          </template>
          <template v-else>
            <div class="field-row">
              <label class="field"><span>{{ t('transit.edit.posX') }}</span><input v-model.number="draft.pos[0]" class="input" type="number" /></label>
              <label class="field"><span>{{ t('transit.edit.posZ') }}</span><input v-model.number="draft.pos[1]" class="input" type="number" /></label>
            </div>
            <button type="button" class="btn-ghost full" @click="openPicker('new')"><MapPin :size="14" /> {{ t('transit.edit.pick') }}</button>
            <div class="field-row">
              <label class="field"><span>{{ t('transit.edit.y') }}</span>
                <input v-model.number="draft.y" class="input" type="number" :placeholder="t('transit.edit.yAuto')" />
              </label>
              <button type="button" class="btn-ghost self-end" @click="draft.y = null">{{ t('transit.edit.yClear') }}</button>
            </div>
            <label class="field"><span>{{ t('transit.edit.tags') }}</span><input v-model="draft.tags" class="input" :placeholder="t('transit.edit.tagHint')" /></label>
            <div class="field note-field">
              <span>{{ t('transit.edit.note') }}</span>
              <Markdown_editer v-model="draft.note" multilingual :min-height="120" :placeholder="t('transit.edit.notePlaceholder')" />
            </div>
          </template>
        </div>

        <div v-else-if="selectedLine" class="detail-body">
          <label class="field"><span>{{ t('transit.edit.nameZh') }}</span><input v-model="selectedLine.name.zh" class="input" /></label>
          <label class="field"><span>{{ t('transit.edit.nameEn') }}</span><input v-model="selectedLine.name.en" class="input" /></label>
          <div class="field-row">
            <label class="field"><span>{{ t('transit.edit.status') }}</span>
              <Status_dropdown v-model="selectedLine.status" :options="statusOptions" variant="select" />
            </label>
          </div>
          <label class="field loop-field">
            <input v-model="selectedLine.loop" type="checkbox" />
            <span>{{ t('transit.edit.loop') }}</span>
            <span class="loop-hint">{{ t('transit.edit.loopHint') }}</span>
          </label>
          <div v-if="lineSegmentPairs.length" class="field segments-field">
            <button type="button" class="segment-toggle" :aria-expanded="segmentsExpanded" @click="segmentsExpanded = !segmentsExpanded">
              <span>{{ t('transit.edit.segments') }}</span>
              <span v-if="selectedLine.segments?.length" class="segment-count">{{ selectedLine.segments.length }}</span>
              <ChevronDown :size="14" class="segment-caret" :class="{ open: segmentsExpanded }" />
            </button>
            <div v-show="segmentsExpanded" class="segment-list">
              <div
                v-for="pair in lineSegmentPairs"
                :key="`${pair.from}-${pair.to}`"
                class="segment-row"
              >
                <span class="segment-label">{{ stationName(stations.find((item) => item.id === pair.from) || {}, locale) || pair.from }} — {{ stationName(stations.find((item) => item.id === pair.to) || {}, locale) || pair.to }}</span>
                <Status_dropdown
                  class="segment-select"
                  :model-value="segmentStatus(pair.from, pair.to)"
                  :options="segmentOptions"
                  variant="select"
                  @update:model-value="setSegmentStatus(pair.from, pair.to, $event)"
                />
              </div>
            </div>
          </div>
          <div class="field"><span>{{ t('transit.edit.color') }}</span>
            <div class="palette">
              <div class="palette-tabs">
                <button
                  v-for="(family, index) in PALETTE_FAMILIES"
                  :key="family.key"
                  type="button"
                  class="palette-tab"
                  :class="{ active: colorFamily === index }"
                  @click="colorFamily = index"
                >{{ familyLabel(family, locale) }}</button>
              </div>
              <div class="palette-colors">
                <button
                  v-for="(color, index) in PALETTE_FAMILIES[colorFamily].colors"
                  :key="color"
                  type="button"
                  class="swatch"
                  :class="{ active: activeColor.toLowerCase() === color.toLowerCase() }"
                  :style="{ background: color }"
                  :title="dyeLabel(index, locale)"
                  @click="setColor(color)"
                ></button>
              </div>
              <input v-model="selectedLine.color" class="input input-color" :placeholder="t('transit.edit.customColor')" />
            </div>
          </div>
          <div class="field"><span>{{ t('transit.edit.stationsOfLine') }}</span>
            <ol class="station-seq">
              <li v-for="(id, index) in selectedLine.stations" :key="id">
                <span class="seq-index">{{ index + 1 }}</span>
                <span class="seq-name">{{ stationName(stations.find((item) => item.id === id) || {}, locale) || id }}</span>
                <button type="button" class="icon-btn" title="站序上移" aria-label="站序上移" :disabled="index === 0" @click="moveStationInLine(selectedLine, index, -1)"><ArrowUp :size="13" /></button>
                <button type="button" class="icon-btn" title="站序下移" aria-label="站序下移" :disabled="index === selectedLine.stations.length - 1" @click="moveStationInLine(selectedLine, index, 1)"><ArrowDown :size="13" /></button>
                <button type="button" class="icon-btn danger" @click="removeStationFromLine(selectedLine, id)"><Trash2 :size="13" /></button>
              </li>
            </ol>
            <button type="button" class="btn-ghost full" :disabled="!addableStations.length" @click="openAddStation">
              <Plus :size="14" /> {{ addableStations.length ? t('transit.edit.addStationBtn') : t('transit.edit.noStationLeft') }}
            </button>
          </div>
          <div class="field note-field">
            <span>{{ t('transit.edit.note') }}</span>
            <Markdown_editer v-model="selectedLine.note" multilingual :min-height="150" :placeholder="t('transit.edit.notePlaceholder')" />
          </div>
        </div>

        <div v-else-if="selectedStation" class="detail-body">
          <label class="field"><span>{{ t('transit.edit.nameZh') }}</span><input v-model="selectedStation.name.zh" class="input" /></label>
          <label class="field"><span>{{ t('transit.edit.nameEn') }}</span><input v-model="selectedStation.name.en" class="input" /></label>
          <div class="field-row">
            <label class="field"><span>{{ t('transit.edit.posX') }}</span><input v-model.number="selectedStation.pos[0]" class="input" type="number" /></label>
            <label class="field"><span>{{ t('transit.edit.posZ') }}</span><input v-model.number="selectedStation.pos[1]" class="input" type="number" /></label>
          </div>
          <button type="button" class="btn-ghost full" @click="openPicker('station')"><MapPin :size="14" /> {{ t('transit.edit.pick') }}</button>
          <button v-if="selectedStation.label_offset?.length" type="button" class="btn-ghost full" @click="resetLabelOffset(selectedStation.id)">{{ t('transit.edit.labelReset') }}</button>
          <div class="field-row">
            <label class="field"><span>{{ t('transit.edit.y') }}</span>
              <input :value="selectedStation.y ?? ''" class="input" type="number" :placeholder="t('transit.edit.yAuto')" @input="setY(selectedStation, $event.target.value)" />
            </label>
            <button type="button" class="btn-ghost self-end" @click="clearY(selectedStation)">{{ t('transit.edit.yClear') }}</button>
          </div>
          <p class="hint-text">
            {{ selectedStation.y_source === 'picked' ? t('transit.edit.yPicked') : selectedStation.y_source === 'explicit' ? t('transit.edit.yManual') : t('transit.edit.yAutoHint') }}
          </p>
          <label class="field"><span>{{ t('transit.edit.tags') }}</span>
            <input :value="tagsValue(selectedStation)" class="input" @change="setTags(selectedStation, $event.target.value)" />
          </label>
          <div class="field note-field">
            <span>{{ t('transit.edit.note') }}</span>
            <Markdown_editer v-model="selectedStation.note" multilingual :min-height="150" :placeholder="t('transit.edit.notePlaceholder')" />
          </div>
        </div>

        <footer v-if="creating || selectedLine || selectedStation" class="detail-actions">
          <template v-if="creating">
            <button type="button" class="btn-ghost" @click="cancelCreate">{{ t('transit.edit.cancel') }}</button>
            <button type="button" class="btn-primary" @click="confirmCreate">{{ t('transit.edit.create') }}</button>
          </template>
          <template v-else-if="selectedLine">
            <button type="button" class="btn-ghost" :disabled="lines[0]?.id === selectedLine.id" @click="moveLine(selectedLine, -1)"><ArrowUp :size="14" /> {{ t('transit.edit.moveUp') }}</button>
            <button type="button" class="btn-ghost" :disabled="lines[lines.length - 1]?.id === selectedLine.id" @click="moveLine(selectedLine, 1)"><ArrowDown :size="14" /> {{ t('transit.edit.moveDown') }}</button>
            <button type="button" class="btn-danger" @click="deleteLine(selectedLine)"><Trash2 :size="14" /> {{ t('transit.edit.delete') }}</button>
          </template>
          <template v-else>
            <button type="button" class="btn-danger" @click="deleteStation(selectedStation)"><Trash2 :size="14" /> {{ t('transit.edit.delete') }}</button>
          </template>
        </footer>
      </aside>
      </Transition>
    </div>

    <Transition name="dialog-fade">
    <div v-if="showHistory" class="history-overlay" @click.self="showHistory = false">
      <section class="history-panel">
        <header class="history-panel-head">
          <h2 class="history-panel-title">{{ t('transit.edit.historyTitle') }}</h2>
          <div class="history-panel-tools">
            <span v-if="!historyLoading && versions.length" class="history-panel-count">
              {{ t('transit.edit.historyCount', { count: versions.length }) }}
            </span>
            <button type="button" class="history-panel-close" :aria-label="t('transit.close')" @click="showHistory = false">
              <X :size="18" />
            </button>
          </div>
        </header>
        <div class="history-panel-body">
          <div v-if="historyLoading" class="history-table-empty">{{ t('transit.loading') }}</div>
          <div v-else-if="!versions.length" class="history-table-empty">{{ t('transit.edit.historyEmpty') }}</div>
          <div v-else class="history-table-scroll">
            <table class="history-table">
              <thead>
                <tr>
                  <th>{{ t('transit.edit.version') }}</th>
                  <th>{{ t('transit.edit.summary') }}</th>
                  <th>{{ t('transit.edit.time') }}</th>
                  <th>{{ t('transit.edit.author') }}</th>
                  <th class="num">{{ t('transit.edit.lines') }}</th>
                  <th class="num">{{ t('transit.edit.stations') }}</th>
                  <th class="th-actions">{{ t('transit.edit.actions') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="version in historyPageItems" :key="version.id">
                  <td class="version-cell">
                    <code class="version-id">{{ version.id }}</code>
                    <span v-if="version.id === historyCurrentId" class="version-current">{{ t('transit.edit.currentVersion') }}</span>
                  </td>
                  <td class="version-summary" :title="version.summary || ''">{{ version.summary || '—' }}</td>
                  <td class="version-time">{{ (version.created_at || '').slice(0, 19).replace('T', ' ') }}</td>
                  <td class="version-author">{{ version.author?.name || '—' }}</td>
                  <td class="num">{{ version.stats?.lines ?? '—' }}</td>
                  <td class="num">{{ version.stats?.stations ?? '—' }}</td>
                  <td>
                    <div class="history-actions">
                      <button
                        type="button"
                        class="history-action-btn"
                        :disabled="saving || version.id === historyCurrentId"
                        :title="version.id === historyCurrentId ? t('transit.edit.rollbackCurrent') : t('transit.edit.rollback')"
                        :aria-label="version.id === historyCurrentId ? t('transit.edit.rollbackCurrent') : t('transit.edit.rollback')"
                        @click="rollback(version)"
                      >
                        <RotateCcw :size="18" />
                      </button>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
        <div v-if="!historyLoading && versions.length" class="history-panel-foot">
          <div class="history-pagination">
            <button
              type="button"
              class="history-page-btn"
              :aria-label="t('transit.edit.prevPage')"
              :title="t('transit.edit.prevPage')"
              :disabled="historyPage <= 1"
              @click="historyGoPage(historyPage - 1)"
            >
              <ChevronLeft :size="18" />
            </button>
            <span class="history-page-info">{{ t('transit.edit.pageInfo', { page: historyPage, total: historyTotalPages }) }}</span>
            <button
              type="button"
              class="history-page-btn"
              :aria-label="t('transit.edit.nextPage')"
              :title="t('transit.edit.nextPage')"
              :disabled="historyPage >= historyTotalPages"
              @click="historyGoPage(historyPage + 1)"
            >
              <ChevronRight :size="18" />
            </button>
          </div>
        </div>
      </section>
    </div>
    </Transition>

    <Transition name="dialog-fade">
    <div v-if="conflict" class="modal-overlay is-glass">
      <section class="modal dialog">
        <header class="modal-head">
          <h2>{{ t('transit.edit.conflictTitle') }}</h2>
          <button type="button" class="icon-btn" :aria-label="t('transit.edit.cancel')" @click="closeConflict"><X :size="16" /></button>
        </header>
        <p class="hint-text">{{ t('transit.edit.conflictHint', { base: conflict.base_version, current: conflict.current_version }) }}</p>
        <p v-if="!conflict.conflicts.length" class="hint-text">{{ t('transit.edit.conflictEmpty') }}</p>
        <ul v-else class="conflict-list">
          <li v-for="(item, index) in conflict.conflicts" :key="item.path" :class="{ resolved: resolved[index] }">
            <code>{{ item.path }}</code>
            <div class="conflict-values">
              <span>{{ t('transit.edit.conflictTheirs') }}: {{ JSON.stringify(item.current) }}</span>
              <span>{{ t('transit.edit.conflictMine') }}: {{ JSON.stringify(item.incoming) }}</span>
            </div>
            <div class="conflict-actions">
              <button type="button" class="btn-ghost" :disabled="resolved[index]" @click="resolveConflict(index, true)">{{ t('transit.edit.conflictKeepMine') }}</button>
              <button type="button" class="btn-ghost" :disabled="resolved[index]" @click="resolveConflict(index, false)">{{ t('transit.edit.conflictKeepTheirs') }}</button>
            </div>
          </li>
        </ul>
        <footer class="modal-actions">
          <button type="button" class="btn-ghost" @click="closeConflict">{{ t('transit.edit.cancel') }}</button>
          <button v-if="canForce" type="button" class="btn-danger" @click="forceMerge">{{ t('transit.edit.forceMerge') }}</button>
          <button type="button" class="btn-primary" :disabled="!allResolved || saving" @click="submitResolved">{{ t('transit.edit.conflictResubmit') }}</button>
        </footer>
      </section>
    </div>
    </Transition>

    <Transition name="dialog-fade">
    <div v-if="addStationOpen" class="modal-overlay is-glass" @click.self="addStationOpen = false">
      <section class="modal dialog">
        <header class="modal-head">
          <h2>{{ t('transit.edit.addStationTitle') }}</h2>
          <button type="button" class="icon-btn" :aria-label="t('transit.edit.cancel')" @click="addStationOpen = false"><X :size="16" /></button>
        </header>
        <p class="hint-text">{{ t('transit.edit.addStationHint') }}</p>
        <label class="search-field">
          <Search :size="14" aria-hidden="true" />
          <input
            ref="addStationSearchRef"
            v-model="addStationQuery"
            :placeholder="t('transit.edit.addStationSearch')"
          />
        </label>
        <ul v-if="filteredAddable.length" class="add-station-list">
          <li v-for="station in filteredAddable" :key="station.id">
            <label>
              <input
                type="checkbox"
                :checked="addStationPicked.includes(station.id)"
                @change="toggleAddStation(station.id)"
              />
              <span>{{ stationName(station, locale) }}</span>
              <code>{{ station.id }}</code>
            </label>
          </li>
        </ul>
        <p v-else class="hint-text">{{ t('transit.edit.noStationLeft') }}</p>
        <footer class="modal-actions">
          <button type="button" class="btn-ghost" @click="addStationOpen = false">{{ t('transit.edit.cancel') }}</button>
          <button type="button" class="btn-primary" :disabled="!addStationPicked.length" @click="confirmAddStations">
            {{ t('transit.edit.addStationConfirm', { count: addStationPicked.length }) }}
          </button>
        </footer>
      </section>
    </div>
    </Transition>

    <TransitPicker
      :open="pickerOpen"
      :initial="pickerInitial"
      @close="pickerOpen = false"
      @pick="onPicked"
    />
  </main>

  <Page_footer :inert="saving || undefined" />
</template>

<style scoped>
.edit-page {
  max-width: 1440px;
  margin: 0 auto;
  /* 顶部留出固定导航胶囊的高度 */
  padding: 84px 20px 48px;
}

/* 保存请求进行中：整页（导航 / 编辑器 / 页脚）不可交互，指针显示忙碌状态 */
.edit-page[inert],
.edit-nav-inert[inert],
.footer[inert] {
  cursor: progress;
}

.edit-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
  margin-bottom: 14px;
}

.head-left {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.back-link {
  font-size: 13px;
  color: var(--links-color);
  text-decoration: none;
}

.back-btn {
  display: inline-flex;
  align-items: center;
  height: 34px;
  padding: 0 12px;
  font-size: 12px;
  line-height: 1;
  text-decoration: none;
}

.head-actions .btn-ghost,
.head-actions .btn-primary {
  display: inline-flex;
  align-items: center;
  height: 34px;
  padding: 0 12px;
  font-size: 13px;
  line-height: 1;
}

.summary-input {
  height: 34px;
  box-sizing: border-box;
}

.edit-head h1 {
  display: flex;
  align-items: center;
  margin: 0;
  font-size: 22px;
  font-weight: 800;
  line-height: 1.15;
}

.version-badge {
  display: inline-flex;
  align-items: center;
  height: 22px;
  padding: 0 8px;
  font-size: 12px;
  line-height: 1;
  font-family: ui-monospace, Menlo, monospace;
  background: var(--float-bg);
  border-radius: 999px;
}

.head-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.summary-input {
  min-width: 210px;
  padding: 8px 11px;
  font-size: 13px;
  color: var(--text-color);
  background: var(--card-color);
  border: 1px solid rgba(var(--text-color-rgb), 0.14);
  border-radius: 9px;
  outline: none;
}

/* 保存中：用全局 spinner 替换保存图标，尺寸与图标一致；间距交给按钮的 flex gap */
.head-actions .save-spinner {
  width: 15px;
  height: 15px;
  margin-right: 0;
}

.edit-error {
  margin: 0 0 12px;
  padding: 9px 12px;
  font-size: 13px;
  color: #b91c1c;
  background: rgba(185, 28, 28, 0.08);
  border-radius: 9px;
}

.edit-state,
.edit-gate {
  padding: 40px 0;
  text-align: center;
  color: var(--links-color);
}

.edit-grid {
  display: grid;
  grid-template-columns: minmax(230px, 300px) 1fr minmax(280px, 360px);
  gap: 14px;
  /* 三块面板等高：网格行高固定，子元素拉伸填满 */
  align-items: stretch;
  height: min(74vh, 760px);
}

.edit-grid.no-detail {
  grid-template-columns: minmax(230px, 300px) 1fr;
}

.panel {
  display: flex;
  flex-direction: column;
  min-height: 0;
  height: 100%;
  box-sizing: border-box;
  overflow: hidden;
  /* 与全站导航/弹窗同款毛玻璃 */
  background: rgba(var(--card-color-rgb), 0.72);
  -webkit-backdrop-filter: blur(18px) saturate(1.15);
  backdrop-filter: blur(18px) saturate(1.15);
  border: 1px solid rgba(var(--text-color-rgb), 0.12);
  border-radius: 14px;
}

.panel-list {
  display: flex;
  flex-direction: column;
}

.panel-preview {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px;
  min-height: 420px;
}

.panel-preview :deep(.transit-diagram) {
  flex: 1;
}

.preview-hint {
  margin: 0;
  font-size: 11px;
  color: var(--links-color);
  text-align: center;
}

/* 线路 / 站点切换：复用通用 Tabs 组件，这里只把它铺满列表面板、缩到面板字号 */
.panel-tabs :deep(.tabs) {
  display: flex;
  width: 100%;
}

.panel-tabs :deep(.tabs-item) {
  flex: 1;
  justify-content: center;
  padding: 10px 6px;
  font-size: 13px;
}

.list-body {
  flex: 1;
  min-height: 0;
  padding: 10px;
  overflow-y: auto;
}

.add-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  width: 100%;
  padding: 8px;
  margin-bottom: 8px;
  font-size: 13px;
  color: var(--text-color);
  cursor: pointer;
  background: var(--float-bg);
  border: 0;
  border-radius: 9px;
}

.inline-form {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 9px;
  margin-bottom: 8px;
  background: var(--float-bg);
  border-radius: 10px;
}

.inline-row {
  display: flex;
  gap: 6px;
}

.inline-actions {
  display: flex;
  justify-content: flex-end;
  gap: 6px;
}

.element-list {
  margin: 0;
  padding: 0;
  list-style: none;
}

.element-list li {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px;
  font-size: 13px;
  cursor: pointer;
  border-radius: 9px;
}

.element-list li:hover {
  background: var(--float-bg);
}

.element-list li.active {
  background: var(--float-bg);
  box-shadow: inset 2px 0 0 var(--notice-color);
}

.element-name {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.element-meta {
  font-size: 11px;
  color: var(--links-color);
}

.line-swatch {
  width: 14px;
  height: 6px;
  border-radius: 3px;
}

.station-dot-mini {
  width: 9px;
  height: 9px;
  background: var(--text-color);
  border-radius: 50%;
}

.panel-detail {
  display: flex;
  flex-direction: column;
}

.detail-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 12px;
  border-bottom: 1px solid rgba(var(--text-color-rgb), 0.1);
}

.detail-head h2 {
  margin: 0;
  font-size: 14px;
}

.detail-body {
  flex: 1;
  padding: 10px 12px 14px;
  overflow-y: auto;
}

.segment-toggle {
  display: flex;
  gap: 6px;
  align-items: center;
  width: 100%;
  padding: 6px 2px;
  color: var(--text-color);
  font-size: 13px;
  text-align: left;
  background: none;
  border: 0;
  cursor: pointer;
}

.segment-toggle .segment-count {
  padding: 0 6px;
  color: var(--links-color);
  font-size: 11px;
  background: rgba(var(--text-color-rgb), 0.08);
  border-radius: 999px;
}

.segment-caret {
  margin-left: auto;
  transition: transform 0.18s ease;
}

.segment-caret.open {
  transform: rotate(180deg);
}

.segment-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.segment-row {
  display: flex;
  gap: 8px;
  align-items: center;
}

.segment-label {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  font-size: 12px;
  color: var(--links-color);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.segment-select {
  flex: 0 0 150px;
  width: 150px;
}

.segment-select :deep(.sd-btn) {
  box-sizing: border-box;
  width: 100%;
  height: 32px;
  font-size: 12px;
}

.field-fixed {
  display: flex;
  align-items: center;
  height: 34px;
  padding: 0 10px;
  color: var(--links-color);
  background: rgba(var(--text-color-rgb), 0.05);
  border: 1px solid rgba(var(--text-color-rgb), 0.12);
  border-radius: 8px;
  font-size: 13px;
}

.field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-bottom: 9px;
  font-size: 12px;
  color: var(--links-color);
}

.field-row {
  display: flex;
  gap: 8px;
}

.field-row .field {
  flex: 1;
}

/* 环线开关：复选框 + 标题 + 说明同一行 */
.loop-field {
  flex-direction: row;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  cursor: pointer;
}

.loop-field input[type='checkbox'] {
  width: 16px;
  height: 16px;
  margin: 0;
  cursor: pointer;
  accent-color: var(--notice-color);
}

.loop-hint {
  font-size: 11px;
  color: var(--links-color);
  opacity: 0.8;
}

.input {
  width: 100%;
  padding: 7px 9px;
  font-size: 13px;
  color: var(--text-color);
  background: var(--bg-color);
  border: 1px solid rgba(var(--text-color-rgb), 0.14);
  border-radius: 8px;
  outline: none;
  box-sizing: border-box;
}

.input-color {
  font-family: ui-monospace, Menlo, monospace;
}

.palette {
  padding: 8px;
  background: var(--bg-color);
  border-radius: 10px;
}

.palette-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-bottom: 6px;
}

.palette-tab {
  padding: 3px 8px;
  font-size: 11px;
  color: var(--links-color);
  cursor: pointer;
  background: transparent;
  border: 1px solid transparent;
  border-radius: 999px;
}

.palette-tab.active {
  color: var(--text-color);
  border-color: rgba(var(--text-color-rgb), 0.2);
}

.palette-colors {
  display: grid;
  grid-template-columns: repeat(8, 1fr);
  gap: 5px;
  margin-bottom: 6px;
}

.swatch {
  width: 100%;
  aspect-ratio: 1;
  cursor: pointer;
  border: 2px solid transparent;
  border-radius: 5px;
}

.swatch.active {
  border-color: var(--text-color);
}

.station-seq {
  margin: 0 0 6px;
  padding: 0;
  list-style: none;
}

.station-seq li {
  display: flex;
  align-items: center;
  gap: 5px;
  padding: 3px 0;
  font-size: 12px;
}

.seq-index {
  width: 18px;
  font-family: ui-monospace, Menlo, monospace;
  color: var(--links-color);
}

.seq-name {
  flex: 1;
}

.icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  color: inherit;
  cursor: pointer;
  background: transparent;
  border: 0;
  border-radius: 6px;
}

.icon-btn:hover {
  background: var(--float-bg);
}

.icon-btn:disabled {
  cursor: not-allowed;
  opacity: 0.35;
}

.icon-btn.danger:hover {
  color: #b91c1c;
  background: rgba(185, 28, 28, 0.12);
}

.btn-primary,
.btn-ghost,
.btn-danger {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  min-height: 32px;
  padding: 0 12px;
  box-sizing: border-box;
  font-size: 13px;
  cursor: pointer;
  border-radius: 9px;
}

.btn-primary {
  font-weight: 700;
  color: #1f2937;
  background: #ebaa28;
  border: 0;
}

.btn-primary:disabled {
  cursor: not-allowed;
  opacity: 0.5;
}

.btn-ghost {
  color: inherit;
  background: transparent;
  border: 1px solid rgba(var(--text-color-rgb), 0.18);
}

.btn-ghost:disabled {
  cursor: not-allowed;
  opacity: 0.45;
}

.btn-danger {
  color: #b91c1c;
  background: rgba(185, 28, 28, 0.08);
  border: 1px solid rgba(185, 28, 28, 0.25);
}

.full {
  width: 100%;
  margin-bottom: 9px;
}

.self-end {
  align-self: flex-end;
}

.hint-text {
  margin: 4px 0 10px;
  font-size: 11px;
  line-height: 1.5;
  color: var(--links-color);
}

.detail-actions {
  display: flex;
  flex: 0 0 auto;
  gap: 6px;
  align-items: center;
  padding: 9px 12px;
  border-top: 1px solid rgba(var(--text-color-rgb), 0.1);
  background: rgba(var(--card-color-rgb), 0.55);
}

.detail-actions .btn-danger {
  margin-left: auto;
}

.modal-overlay {
  position: fixed;
  inset: 0;
  z-index: 75;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  background: rgba(0, 0, 0, 0.45);
}

.modal {
  display: flex;
  flex-direction: column;
  width: min(680px, 100%);
  max-height: 84vh;
  padding: 16px;
  overflow: auto;
  /* 与全站 dialog_box 同款背景 / 毛玻璃 */
  background: var(--navbar-bg);
  -webkit-backdrop-filter: blur(12px);
  backdrop-filter: blur(12px);
  border: 1px solid rgba(148, 163, 184, 0.15);
  border-radius: 14px;
  box-shadow: 0 24px 60px rgba(0, 0, 0, 0.28);
}

.modal-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}

.modal-head h2 {
  margin: 0;
  font-size: 16px;
}

.modal-state {
  padding: 20px;
  text-align: center;
  color: var(--links-color);
}

/* 版本历史：复刻管理端「用户管理」面板（overlay / panel-head / panel-body / panel-foot）
   的结构与尺寸，表格与翻页栏也照搬管理端样式 */
.history-overlay {
  position: fixed;
  inset: 0;
  z-index: 9500;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  box-sizing: border-box;
  background: rgba(0, 0, 0, 0.5);
  -webkit-backdrop-filter: blur(2px);
  backdrop-filter: blur(2px);
}

.history-panel {
  width: min(960px, 100%);
  max-height: calc(100vh - 48px);
  display: flex;
  flex-direction: column;
  overflow-y: auto;
  overflow-x: hidden;
  overscroll-behavior: contain;
  color: var(--text-color);
  background: var(--navbar-bg);
  border: 1px solid rgba(148, 163, 184, 0.15);
  border-radius: 16px;
  -webkit-backdrop-filter: blur(12px);
  backdrop-filter: blur(12px);
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.2);
}

.history-panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 12px;
  padding: 16px 20px;
  border-bottom: 1px solid var(--links-color);
}

.history-panel-title {
  margin: 0;
  flex-shrink: 0;
  font-size: 18px;
  font-weight: 700;
}

.history-panel-tools {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  flex: 1 1 auto;
  min-width: 0;
}

.history-panel-count {
  font-size: 13px;
  white-space: nowrap;
  color: var(--links-color);
}

.history-panel-close {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  color: var(--links-color);
  cursor: pointer;
  background: transparent;
  border: none;
  border-radius: 8px;
}

.history-panel-close:hover {
  color: var(--text-color);
  background: var(--float-bg);
}

.history-panel-body {
  flex: 0 0 auto;
  padding: 16px 20px;
}

.history-table-empty {
  padding: 32px 0;
  text-align: center;
  color: var(--links-color);
}

.history-table-scroll {
  overflow-x: auto;
}

.history-table {
  width: 100%;
  border-collapse: collapse;
  min-width: 820px;
}

.history-table th {
  padding: 10px 12px;
  font-size: 13px;
  font-weight: 600;
  text-align: left;
  white-space: nowrap;
  color: var(--links-color);
  border-bottom: 1px solid rgba(148, 163, 184, 0.2);
}

.history-table td {
  padding: 10px 12px;
  font-size: 13px;
  vertical-align: middle;
  border-bottom: 1px solid rgba(148, 163, 184, 0.12);
}

.history-table .num {
  text-align: right;
  white-space: nowrap;
}

.history-table .th-actions {
  text-align: right;
}

.version-cell {
  white-space: nowrap;
}

.version-id {
  font-family: ui-monospace, Menlo, monospace;
  font-size: 12px;
}

.version-current {
  margin-left: 6px;
  padding: 1px 6px;
  font-size: 10px;
  white-space: nowrap;
  color: var(--notice-color);
  border: 1px solid var(--notice-color);
  border-radius: 999px;
}

.version-summary {
  max-width: 300px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.version-time,
.version-author {
  white-space: nowrap;
}

.history-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
}

.history-action-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  color: var(--links-color);
  cursor: pointer;
  background: transparent;
  border: none;
  border-radius: 8px;
  transition: background-color 0.15s ease, color 0.15s ease;
}

.history-action-btn:hover {
  color: var(--text-color);
  background: var(--float-bg);
}

.history-action-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}

.history-panel-foot {
  flex-shrink: 0;
  padding: 10px 20px;
  border-top: 1px solid var(--links-color);
}

.history-pagination {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 16px;
}

.history-page-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 36px;
  height: 36px;
  color: var(--links-color);
  cursor: pointer;
  background: transparent;
  border: 1px solid rgba(148, 163, 184, 0.25);
  border-radius: 10px;
}

.history-page-btn:hover:not(:disabled) {
  background: var(--float-bg);
}

.history-page-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.history-page-info {
  font-size: 14px;
  color: var(--links-color);
}

.conflict-list {
  margin: 0;
  padding: 0;
  list-style: none;
}

.conflict-list li {
  padding: 9px;
  margin-bottom: 8px;
  border: 1px solid rgba(var(--text-color-rgb), 0.12);
  border-radius: 9px;
}

.conflict-list li.resolved {
  opacity: 0.55;
}

.conflict-list code {
  font-size: 12px;
}

.conflict-values {
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin: 6px 0;
  font-size: 12px;
  color: var(--links-color);
  word-break: break-all;
}

.conflict-actions {
  display: flex;
  gap: 6px;
}

.modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 10px;
}

.search-field {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 7px 10px;
  margin-bottom: 8px;
  color: var(--links-color);
  background: var(--bg-color);
  border: 1px solid rgba(var(--text-color-rgb), 0.14);
  border-radius: 9px;
}

.search-field input {
  flex: 1;
  min-width: 0;
  font-size: 13px;
  color: var(--text-color);
  background: transparent;
  border: 0;
  outline: none;
}

.add-station-list {
  max-height: 46vh;
  margin: 0;
  padding: 0;
  overflow-y: auto;
  list-style: none;
}

.add-station-list li label {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 8px;
  font-size: 13px;
  cursor: pointer;
  border-radius: 8px;
}

.add-station-list li label:hover {
  background: var(--float-bg);
}

.add-station-list code {
  margin-left: auto;
  font-size: 11px;
  color: var(--links-color);
}

/* 通用弹窗的毛玻璃版本 */
.modal-overlay.is-glass {
  background: rgba(0, 0, 0, 0.4);
  -webkit-backdrop-filter: blur(2px);
  backdrop-filter: blur(2px);
}

.is-glass .modal {
  background: rgba(var(--card-color-rgb, 255, 255, 255), 0.78);
  -webkit-backdrop-filter: blur(18px);
  backdrop-filter: blur(18px);
  border: 1px solid rgba(var(--text-color-rgb), 0.14);
  box-shadow: 0 24px 60px rgba(0, 0, 0, 0.28);
}

.note-field {
  margin-top: 10px;
}

.note-field :deep(.md-editor) {
  margin-top: 6px;
}

@media (max-width: 767px) {
  .edit-page {
    padding: 84px 12px 90px;
  }

  .edit-head h1 {
    font-size: 18px;
  }

  .summary-input {
    flex: 1;
    min-width: 0;
  }

  .edit-grid,
  .edit-grid.no-detail {
    display: flex;
    flex-direction: column;
    height: auto;
  }

  .panel-preview {
    min-height: 380px;
  }

  .panel-list {
    max-height: none;
  }

  .panel-list .list-body {
    max-height: 190px;
  }

  .element-list {
    display: flex;
    gap: 6px;
    overflow-x: auto;
  }

  .element-list li {
    flex: 0 0 auto;
    padding: 6px 10px;
    border: 1px solid rgba(var(--text-color-rgb), 0.12);
    border-radius: 999px;
  }

  .element-meta {
    display: none;
  }

  .panel-detail.is-sheet .detail-body {
    /* 底部留出悬浮邮件按钮的高度，避免压住备注编辑区 */
    padding-bottom: 72px;
  }

  .panel-detail.is-sheet {
    position: fixed;
    right: 0;
    bottom: 0;
    left: 0;
    z-index: 65;
    max-height: 80vh;
    overflow: hidden;
    overscroll-behavior: contain;
    /* 与全站弹窗 / 导航同款背景与毛玻璃 */
    background: var(--navbar-bg);
    -webkit-backdrop-filter: blur(12px);
    backdrop-filter: blur(12px);
    border-radius: 20px 20px 0 0;
    box-shadow: 0 -12px 40px rgba(0, 0, 0, 0.3);
  }

  /* 底部抽屉滑入 / 滑出（曲线与时长对齐全站 dialog-fade） */
  .sheet-enter-active,
  .sheet-leave-active {
    transition:
      transform 0.25s cubic-bezier(0.22, 1, 0.36, 1),
      opacity 0.2s ease;
  }

  .sheet-enter-from,
  .sheet-leave-to {
    opacity: 0;
    transform: translateY(100%);
  }

  @media (prefers-reduced-motion: reduce) {
    .sheet-enter-active,
    .sheet-leave-active {
      transition: none;
    }
  }
}
</style>


<style>
/* 手机编辑抽屉打开时隐藏左下角消息悬浮按钮 */
@media (max-width: 767px) {
  body.transit-sheet-open .message-fab {
    display: none;
  }
}
</style>
