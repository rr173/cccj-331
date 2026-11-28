# 弦乐器修复工坊业务服务

Python 3.11 + FastAPI + SQLite 实现。只做四件事：登记实物与位置、登记带清单和
位置的里程碑、按里程碑预览复原所需的拆装与阻碍、执行复原并留下证书。**不含
运输与计费功能**，也不存在相关数据表或端点。

启动：

```bash
PYTHONPATH=/workspace/.pydeps:/workspace uvicorn workshop.main:app --reload
```

测试：

```bash
PYTHONPATH=/workspace/.pydeps:/workspace python3 -m pytest tests -q
```

数据库默认写入 `workshop.sqlite3`，可用 `WORKSHOP_DB` 环境变量指定。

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
