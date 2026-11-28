# 茶庄园品控溯源系统

制茶师、品控员和庄园主协作管理茶园地块、制茶工序与溯源链条，确保每一批次茶叶从鲜叶到成品全程可追溯。

这是一个前后端分离的管理平台：前端 Vue 3 + Vite + TypeScript，后端 FastAPI（Python）。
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

## 复工办理（不合格处置 → 复工筛选 → 复工回执 → 工序推进）

不合格处置可以查到被冻结的工序记录，但冻结明细只是只读视图，不再作为放行入口。
复工必须走独立链路（前端 `frontend/src/views/ResumeWorkbench.vue`，路由 `/resume`）：

1. **缺陷登记即占位**：缺陷一登记（草稿/待确认）就锁定发现节点所在的实际工序记录与支路，
   该记录上未办理的复工申请与回执立即失效，后续推进在写草稿前会被拦住。
2. **关闭缺陷按支路冻结**：只冻结发现节点所在支路的下游记录；同批次因其他缺陷冻结的
   独立支路继续停工，互不接管。
3. **复工筛选**：只列出当前申请中“已关闭 + 复查通过”的实际工序记录，且以支路入口为准；
   记录上有其他待处置缺陷、或旧放行已经办过草稿的，不再作为可复工结果。
4. **复工申请与回执**：筛选结果一键发起申请并开回执；回执绑定缺陷与支路，可重复重开核对。
5. **回执推进**：按回执推进只会生成一张真实工序草稿；同一 `request_id` / 同一回执重复提交
   返回原结果。读回执之后、写草稿之前若正式登记了新缺陷，恢复原请求会被拦住并提示新缺陷编号。

对应接口（均挂在 `/api/pipeline`）：

| 方法与路径 | 说明 |
| --- | --- |
| `GET /{batch_no}/frozen` | 冻结明细（只读，供不合格处置核对） |
| `GET /resume-screening?batch_no=&recheck_conclusion=&request_id=` | 复工筛选 |
| `POST /resume-applications` | 从筛选结果发起复工申请 |
| `POST /resume-applications/{id}/receipt` | 开复工回执（重复开单返回原回执） |
| `GET /resume-receipts/{id}` | 重开旧回执，返回回执、已生成草稿与待处置新缺陷 |
| `POST /resume-receipts/{id}/advance` | 按回执推进工序（最多一张草稿） |
| `POST /defect/{id}/recheck` | 品控登记缺陷复查结论 |

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 茶园地块 | `tea_garden` | 地块 | 海拔高度、种植面积、茶树品种 |
| 鲜叶采摘 | `picking` | 采摘批次 | 采摘日期、采摘人员、芽叶标准 |
| 萎凋工序 | `withering` | 萎凋记录 | 摊晾厚度、翻动次数、失水率 |
| 杀青工序 | `fixing` | 杀青记录 | 锅温设定、杀青时长、投叶量 |
| 揉捻工序 | `rolling` | 揉捻记录 | 压力档位、揉捻时长、成条率 |
| 发酵工序 | `fermentation` | 发酵记录 | 环境温度、环境湿度、堆高尺寸 |
| 干燥工序 | `drying` | 干燥记录 | 起始温度、终止温度、干燥时长 |
| 精制分级 | `grading` | 分级结果 | 筛号规格、碎末比例、等级判定 |
| 拼配配方 | `blending` | 拼配批次 | 原料比例、拼配日期、口感评分 |
| 包装规格 | `packing` | 包装批 | 包装形式、净含量、标签文案 |
| 仓储养护 | `storage` | 养护记录 | 入库温度、入库湿度、陈化周期 |
| 检测报告 | `testing` | 检测报告 | 农残项目、检测机构、报告编号 |
| 认证资质 | `certification` | 资质证书 | 证书类型、发证机构、有效期至 |
| 溯源码段 | `trace_code` | 码段 | 起始码号、结束码号、激活日期 |
| 发运交接 | `shipment` | 发运单 | 收货方、物流单号、发运日期 |
| 样品留样 | `sample` | 留样记录 | 留样编号、取样节点、样品形态 |
| 不合格处置 | `defect` | 缺陷记录 | 缺陷类型、发现节点、处置方式 |
| 内审巡查 | `audit` | 巡查记录 | 巡查日期、巡查要点、整改期限 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 每个模块仍保留独立`backend/app/services/<模块>.py`；纯前端保留
  `frontend/src/domain/<模块>.ts`，用于承载真实业务差异并维持36题位容量。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

领域：应用开发
子方向：web前端/全栈开发
