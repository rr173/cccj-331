# 弦乐器修复工坊业务服务

Python 3.11 + FastAPI + SQLite 实现。登记实物与位置、登记带清单和位置的
里程碑、按里程碑预览复原所需的拆装与阻碍、执行复原并留下证书；在此之上
管理**修复工序的排程与开工**：登记工匠与工位、按工单试排/确认/重新安排
预约、跟踪开工到放行的实作全过程。**不含运输与计费功能**，也不存在相关
数据表或端点；不接外部日历或通知服务。

启动：

```bash
PYTHONPATH=/workspace/.pydeps:/workspace uvicorn workshop.main:app --reload
```

测试：

```bash
PYTHONPATH=/workspace/.pydeps:/workspace python3 -m pytest tests -q
```

数据库默认写入 `workshop.sqlite3`，可用 `WORKSHOP_DB` 环境变量指定。
排程相关表在旧库上首次打开时自动创建（`CREATE TABLE IF NOT EXISTS`），
上一版数据可直接打开继续使用；所有排程事实落库，服务重启后照常继续。

## 核心模型

| 概念 | 说明 |
| --- | --- |
| 实物 part | 一件带型号的实物；可有自己的子件，构成总成。所有权是森林：每个子件最多一个父件，禁止成环。 |
| 槽位 slot | 属于唯一一把琴，有稳定编号（`<琴>/S<n>`）；槽位可以嵌套。一个槽位只容纳一件实物；子件必须位于父件槽位或其子槽位内。 |
| 盒子 box | 不设容量上限。盒内实物仍属工坊库存，可取回复原。 |
| 位置 placement | 每件实物**至多一行**：琴上某槽位，或某盒，或（已交还/报废时）没有位置。物理账本永远以它为准。 |
| 里程碑 milestone | 冻结某琴的“琴上组成（实物→槽位）”＋完整交付清单（琴上、盒中、已离库）。不可变历史。 |
| 委托人确认 authorization | 委托人确认的实物身份清单＋允许的步骤类型（remove/install/replace_assembly/transfer）。确认后不可改。 |
| 复原申请 request | 绑定一把琴、一个里程碑、执行人、存放盒；创建时冻结计划及计划哈希。 |
| 执行 execution | 每次执行一条不可变记录；成功时生成带签名的复原证书。 |

## 关键业务规则

- **一个实体只能在一处。** `placements.part_id` 为主键，CHECK 约束要求
  “琴上（instrument+slot）”或“盒中”二选一；离库实物没有行，因此无法被
  当作仍在库。
- **拆总成整体入盒。** 把总成放进盒子会连同所有子件一起移动；任何会让子件
  单独留在琴上的移动都会被拒绝（“不许它的孩子同时还留在琴上”）。
- **父子所有关系成环**在加子件和遍历时都会被拒绝。
- **不兼容部件不入槽。** 槽位可声明 `accepted_models`（否则不限）；父件可声明
  `component_models`，子件型号不在其中即拒绝。
- **步骤绑定明确琴状态。** 授权持有 `base_state_id`；确认时校验步骤里的实物
  都在清单内、步骤形状完整、目标槽位属于该琴。
- **复原按组成比对。** 完成标准是琴上“实物→槽位”映射与里程碑完全一致，而
  不是顶层编号集合相同：把同型号的两个琴桥互换会被识别并纠正。
- **不涉及的现存件留在工坊。** 计划不会丢弃任何现存实物；复原结束后未参与
  的实物仍在原盒/原槽位，并写入证书的 `uninvolved_units_kept`。
- **被拆散的总成可重装。** 只要组成件都取回且兼容关系成立，计划会重新安装
  父件与子件，而不是一概判定不可复原。
- **单次上限 30 件。** 状态、里程碑、复原计划涉及超过 30 件实物即拒绝。
- **中途错件即停。** 每一步在 SAVEPOINT 中执行；某步与实际实物不符时只回滚
  该步，之前的步骤保留，申请状态变为 `stopped`，可从实际状态重新规划续跑。
- **执行前重新校验。** 执行人、授权状态、授权琴、授权清单、步骤类型、全部
  涉及实物（存在性、状态、位置）都会重新检查；已交还/报废的实物不能被假装
  仍在库。
- **历史证书保留。** `GET /restore-requests/{id}/certificates` 返回全部成功
  执行证书；每次执行（含停住）也有日志可查。

## 主要端点

```text
POST /instruments                              登记琴
POST /instruments/{id}/slots                   登记带编号槽位（可嵌套）
POST /boxes                                    登记盒（不限容量）
POST /parts                                    登记实物（默认入默认盒）
POST /parts/{id}/components                    设置子件（森林、无环）
POST /parts/{id}/place                         放槽位或盒；入盒带动总成
POST /placements/batch                         批量原子放置
POST /parts/{id}/status                        交还/报废（连带子件，清位置）

POST /instruments/{id}/states                  冻结琴上组成
POST /instruments/{id}/milestones              登记里程碑（组成+清单）
GET  /milestones/{id}

POST /authorizations                           创建委托确认
POST /authorizations/{id}/parts                追加清单实物
POST /authorizations/{id}/steps                追加允许步骤
POST /authorizations/{id}/confirm              委托人确认（冻结）
POST /authorizations/{id}/revoke               撤销

POST /instruments/{id}/restore-plan            预览：所需拆装、阻碍、可执行次序
POST /instruments/{id}/restore-requests        提交复原申请
GET  /restore-requests/{id}                    申请、冻结计划、执行历史
POST /restore-requests/{id}/execute            执行（可给合法次序 / replan 续跑）
GET  /restore-requests/{id}/certificates       历史证书
GET  /executions/{id}                          单次执行日志与证书

POST /craftsmen                                登记工匠（含技能）
PUT  /craftsmen/{id}/skills                    整体替换技能（与未开工预约冲突则 409）
POST /craftsmen/{id}/windows                   增加可工作时段
DELETE /craftsmen/{id}/windows/{wid}           删除时段（使未开工预约失去覆盖则 409）
POST /workstations                             登记工位（含能力）
PUT  /workstations/{id}/capabilities           整体替换能力（冲突则 409）
POST /workstations/{id}/downtimes              增加停用时段（与未开工预约重叠则 409）
DELETE /workstations/{id}/downtimes/{did}      删除停用时段

POST /work-orders                              登记工单（琴+时间窗+带依赖的工序）
GET  /work-orders[?instrument_id=]             工单列表（含各工序状态）
GET  /work-orders/{id}
POST /work-orders/{id}/cancel                  取消工单（有未放行实作则 409）

POST /schedule/preview                         试排一组工单的未开工工序（不占资源）
POST /schedule/confirm                         确认整份方案（事务内重核，冲突整组不生效）

GET  /operations[?status=&instrument_id=]      工序总览（可按状态/琴过滤）
GET  /operations/{id}                          状态、预约、实作、阻碍明细
POST /operations/{id}/start                    按预约开工
POST /operations/{id}/finish                   人工确认操作结束（起算静置）
POST /operations/{id}/release                  静置结束后显式放行
POST /operations/{id}/cancel                   取消未开工工序（已开工不可取消）
```

## 复原计划结构

`restore-plan` / 申请返回：

```json
{
  "blocked": false,
  "issues": [],
  "steps": [
    {"id": "s1", "kind": "remove",  "parts": ["BR-2"], "box_id": "STORAGE", "from_slots": {...}, "requires": []},
    {"id": "s2", "kind": "install", "parts": ["BR-1"], "to_slot": "BRIDGE", "from": {...}, "requires": ["s1"]}
  ],
  "involved_parts": ["BR-1", "BR-2", "..."],
  "target": {"mounted": [...], "boxed": [...], "out": [...]}
}
```

计划由模拟器生成：每一步都先作用在内存账本上并通过完整布局校验后才输出，
因此返回的次序一定可执行。`steps[].requires` 是依赖边，执行时可用
`order` 给出任意满足依赖的次序；不满足依赖的次序会被拒绝（包括运行时才暴露
的占用冲突）。

## 排程与开工管理

### 模型

| 概念 | 说明 |
| --- | --- |
| 工匠 craftsman | 技能集合 + 若干可工作时段（半开区间）。一道工序的操作必须完整落在**同一段**可工作时段内。 |
| 工位 workstation | 能力集合 + 若干停用时段。停用与工序的“操作+静置”整段都不能重叠。 |
| 工单 work order | 属于一把已登记的琴；带最早开工、交付截止，以及若干有前后依赖的工序。 |
| 工序 operation | 声明所需技能、工位能力、正整数分钟操作时长、非负静置时长。 |
| 预约 reservation | 一次确认产生一整组（group）；每道工序至多一条 active 预约。 |
| 实作 run | 一道工序一生至多一条；从开工到放行，琴与工位一直被占用。 |

### 排程规则

- 操作由一名具备技能的工匠在一个具备能力的工位**连续**完成，随后仍在
  **同一工位**连续静置；静置不占工匠，但继续占工位和琴。
- 任一时刻：同一工匠至多操作一道工序；同一工位、同一把琴至多被一道
  工序占用。所有时段按**半开区间** `[start, end)` 比较——首尾相接不冲突。
- 全部时间使用带时区的绝对时间（ISO 8601），内部统一为 UTC 并**精确到
  分钟**；无时区的时间串一律拒绝。
- 排程上后继工序不早于前序的计划静置结束；实作上后继开工还要求前序
  已**显式放行**。
- 一次至多排 **12** 道工序；整份方案跨度（最早操作开始到最晚静置结束）
  不超过 **7 天**。
- `preview` 只试排不落库；返回任一完整可行方案（不要求最优），不可行
  时给出机器可读的 `issues`（缺技能、缺能力、时间窗内无位置、跨度超限、
  资源竞争），绝不只交付部分预约。
- `confirm` 把用户看到的整份方案（`preview` 的 `reservations` 可直接回
  传）在一个事务里**按当前条件重新核对**：技能/能力、时间窗、工匠时段、
  工位停用、外部占用（其他组的已确认预约 + 进行中的实作）、组内互斥、
  依赖与跨度。任何冲突整组不生效；通过则本组工单的旧预约被**整体替换**
  （重新安排），新预约以同一 `group_id` 落库。

### 实作规则

- 状态机：`pending`（待排）→ `scheduled`（已预约）→ `operating`（操作
  中）→ `resting`（静置中）→ `awaiting_release`（待放行）→
  `completed`（已放行）；另有 `cancelled` 与派生的 `blocked`（受阻，
  附具体资源/依赖阻碍）。
- 开工：须不早于预约的操作起点、前序全部放行、琴/工匠/工位当前无冲突
  实作；否则 409 并给出 `blockers`。
- 确认结束：`finish` 不得早于约定操作时长；迟报按实报时间起算静置，
  静置结束相应推迟。
- 放行：`release` 须等静置结束；放行才释放琴与工位。**只让时间过去不
  会推进任何状态**——完工必须依次经过开工、确认结束、放行三个显式动作。
- 已开工的工序不可当成未发生：不能取消、不参与重新排程、不受配置修改
  影响、不能通过取消工单释放。未开工工序可取消（有未取消后继时需先取
  消后继）；取消即释放其预约产能。
- 实作延误侵占后续预约时，后续工序查询显示 `blocked` 及具体阻碍
  （`craftsman_busy` / `workstation_busy` / `instrument_busy` /
  `dependency`）并禁止开工；进行中的实作保留，受影响的工单可重新安排。
- 工匠技能、可工作时段、工位能力、工位停用的修改若与**未开工**预约冲
  突，一律 409 拒绝；已开工实作不受这些修改影响。
- 开工到放行期间琴被锁定：直接放置、批量放置、交还、报废、组成修改、
  复原执行都不能改变该琴的琴上组成（其他琴不受影响）。
- 所有校验（确认、开工、配置修改、实物写入口）都在 `BEGIN IMMEDIATE`
  事务内完成，并发请求被串行化：同一段产能只会承诺给一方。
