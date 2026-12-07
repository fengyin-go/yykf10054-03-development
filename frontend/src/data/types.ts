/** 工作台的记录、分页结果与操作回执。 */

export type EntryRow = {
  id: number
  status: string
  pending: boolean
  abnormal: boolean
  [field: string]: string | number | boolean
}

export type ActionGuard = (row: EntryRow) => boolean

export type ModuleMeta = {
  key: string
  name: string
  entity: string
  desc: string
  fields: string[]
  statuses: string[]
  actions: string[]
  actionTargets: Record<string, string>
  /** 动作可用性判断：不满足时按钮置灰并提示原因；缺省表示始终可点。 */
  actionGuards?: Record<string, ActionGuard>
  /** 这些字段在登记表单里用多行文本框录入（如模型的故障判定规则）。 */
  multilineFields?: string[]
  /** 登记时必填的字段；缺省时取字段列表前三个。 */
  requiredFields?: string[]
  /** 登记表单里可填写的字段；系统自动生成的字段不展示。缺省时展示全部字段。 */
  createFields?: string[]
  /** 三项指标各自的命中规则（与 metrics 对齐）；缺省时按状态列表第 2、3 项统计。 */
  metricPredicates?: ((row: EntryRow) => boolean)[]
  hold?: { action: string; source: string; match_field: string; source_status: string; message: string } | null
  metrics: string[]
}

export type PageResult = {
  items: EntryRow[]
  total: number
  page: number
  size: number
}

export type ActionResult = {
  ok: boolean
  message: string
}

export type OverviewResult = {
  cards: { label: string; value: number }[]
  modules: { name: string; created: number; pending: number; abnormal: number }[]
}
