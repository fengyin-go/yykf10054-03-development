# 故障诊断台

本地分类模型根据设备运行参数和历史检修记录判断故障类型，展示判断依据并将低置信度预测交给人工研判。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 设备台账 | `device` | 设备 | 设备编号、设备名称、设备类型 |
| 运行参数 | `parameter` | 参数 | 参数编号、参数名称、当前数值 |
| 诊断模型 | `model` | 模型 | 模型版本、部署状态、运行状态、故障判定规则 |
| 诊断预测 | `prediction` | 预测 | 预测编号、故障现象、预测故障、模型版本、置信度值 |
| 人工研判 | `review` | 研判 | 研判编号、原预测项、关联模型版本、研判意见 |
| 维修记录 | `repair_log` | 维修记录 | 记录编号、故障类型、报修时间 |
| 传感器校准 | `sensor` | 传感器 | 传感器编号、安装位置、校准日期 |
| 趋势分析 | `trend` | 趋势 | 趋势编号、参数编号、变化方向 |
| 振动监测 | `vibration` | 振动 | 监测编号、振动频率、振幅数值 |
| 温度热像 | `thermal` | 温度 | 热像编号、最高温度、异常区域 |
| 润滑油分析 | `lubrication` | 润滑油 | 油样编号、采样日期、粘度数值 |
| 部件关联 | `component` | 部件 | 部件编号、部件名称、适用设备 |
| 训练样本 | `training` | 样本 | 样本编号、故障现象、标注类型 |
| 纠错记录 | `feedback` | 纠错 | 纠错编号、错误预测、正确故障 |
| 停机记录 | `downtime` | 停机 | 停机编号、设备编号、停机时长 |
| 诊断规则 | `rule` | 规则 | 规则编号、规则条件、故障类型 |
| 告警策略 | `alarm` | 告警 | 策略编号、告警级别、通知方式 |
| 检修计划 | `plan` | 计划 | 计划编号、设备编号、计划日期 |
| 可靠性指标 | `mtbf` | 可靠性 | 指标编号、MTBF值、MTTR值 |
| 诊断审计 | `audit` | 审计 | 审计编号、诊断时间、模型版本 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 模型版本发布、回退与带版本推断

诊断模型不再只是登记表，而是可运行版本的部署来源（`app/engine.py` 中的
`DeploymentRegistry` 与 `ModelVariantSpec`）。

- 每个模型版本登记自己的「故障判定规则」（每行 `故障类别=关键词1,关键词2`），
  故障类别与置信度由该版本的规则计算，结论和版本严格绑定。
- 模型动作：`发布模型`（任一时刻仅一个「服务中」版本，原版本转「待机」）、
  `回退版本`（停用当前服务版本，重新发布最近可用的待机版本）、
  `标记失败`/`恢复运行`（登记短时运行失败）。
- 诊断预测两阶段：`受理诊断`时固化一个模型版本快照（推断中发布/回退不影响它），
  `完成推断`时按该版本输出故障类别与置信度；置信度低于 0.6 自动转「待人工研判」。
- 服务版本短时失败时，新受理的推断自动改派到最近健康的待机版本，保证值班员始终
  能取到可用结果；一次已完成推断只记录一个实际执行的模型版本。
- 人工研判按预测编号回查并快照「关联模型版本/原预测故障」，回退后诊断预测详情与
  研判历史两处仍可核对当时的部署版本，不会出现版本号与故障结论错配。

模型、推断、研判的版本切换场景由 `backend/tests/test_model_deployment.py` 覆盖。
