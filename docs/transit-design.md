# 轨交路线图设计

## 范围

- 公开只读页 `/map/transit`：SVG 示意图、图例过滤、站名搜索、站点卡、跳 BlueMap
- 编辑器 `/map/transit/edit`（permission ≥ 3）：线路/站点增删改、站序、版本历史与回退
- 数据层 `data/transit.py`：`data/transit.yml` 追加式多文档 YAML 版本库
- 接口 `backend/api/transit.py`：当前数据、校验、提交、历史、单版本、diff、回退

## 数据模型

```yaml
note: { zh: ..., en: ... }
lines:
  - id: l1
    name: { zh: 1号线, en: Line 1 }
    color: '#e04f5f'
    type: rail            # 固定铁路；历史 metro/bus 读取时迁移为 rail
    status: open          # open / building / planned
    note: { zh: ..., en: ... }
    stations: [s_a, s_hub, s_c]
    loop: true            # 可选，环线：首尾相连（至少 3 站，站 id 不重复）
stations:
  - id: s_a
    name: { zh: 甲站, en: A }
    pos: [x, z]           # 世界坐标，整数
    y: 64                 # 可选，缺省用 map.start_y
    label_offset: [20, -10]  # 可选，示意图站名相对自动位置的偏移（编辑器拖动产生）
    tags: [换乘]
    note: { zh: ..., en: ... }
```

`type` 固定为 `rail`，编辑器不再提供选择。

## 分段运营

现状 `line.status` 只能整条线设置，无法表达「一段已开通、一段建设中」。方案：

```yaml
lines:
  - id: l1
    status: open                    # 整线默认状态，兼容旧数据
    segments:                       # 可选，仅覆盖指定相邻区间
      - { from: s_hub, to: s_c, status: building }
```

- `from`/`to` 必须是 `stations` 中相邻的一对（顺序不限），同一对只出现一次；环线的「尾站 → 首站」也算相邻区间
- 未列出的区间沿用 `status`
- 校验：区间必须相邻、站必须存在、状态枚举合法、不得重复；错误码仍为 `transit_invalid`（`data/transit.py` 已实现）
- 渲染：按区间拆 path，`open` 实线、`building` 长虚线、`planned` 点线；图例按整线状态
- 编辑：线路详情里按相邻站对列出状态下拉，默认「跟随整线」
- 三方合并：`segments` 作为线路字段整体合并；同一线路同时修改分段会报 `lines[id].segments` 冲突，需人工处理
- 渲染：每对相邻站一条独立 path，即使没有 `segments` 也按段绘制

## 环线

```yaml
lines:
  - id: ring
    loop: true                    # 环线
    stations: [s_a, s_b, s_c, s_d]
```

- `loop: true` 时首尾相连：渲染在最后一段之后自动补「尾站 → 首站」的收尾段，方向和普通区段一样量化到 15° 网格，必要时插入拐点；
- 环线至少需要 3 个车站；站 id 仍不可重复（闭合靠 `loop` 标记，不是重复首站）；
- 分段运营中「尾站 → 首站」视为相邻区间，可以单独设置状态；
- 编辑器：线路详情勾选「环线」；保存、校验、三方合并都按普通线路字段处理。

## 换乘站

- 同一车站被 N 条线路经过时，站点位置画 N 支顺时针弧形箭头，不画中心圆点；
- 箭头颜色分别取各线路的颜色，顺序按线路在数据里的顺序；
- 箭头为细弧线 + 燕尾式箭头（箭尾带浅凹口），长宽接近 1:1；
- 整圆按线路数等分（`360°/N`），每个等分里两端留出等宽缝隙（目前约每等分的 16%，即弧占 84%），箭头之间不连成整圆：2 条线、3 条线、4 条及以上同样处理。
- 多条线路共用同一相邻站对（共线）时，各线区段在中间向两侧错开画（两端仍交汇于同一个换乘站），避免两条线完全重合、画面上只剩一条线。

## 版本库

- 每次写入只追加一个 YAML 文档，历史字节不动
- 版本 ID = `sha256(canonical({parent, data}))[:6]`
- 提交带 `base_version`，落后时三方合并；冲突 409 `transit_conflict` 带 `current`
- 200 个版本或 8 MiB 时压实并留 `.bak`；损坏尾巴启动时备份为 `transit.yml.corrupt-<时间>`
- `force` 仅 permission ≥ 4

## 权限

- 读公开；提交/回退 permission ≥ 3；`force` ≥ 4
