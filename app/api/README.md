# api 目录说明

改造后的后端，29 个接口，完全对齐 `web/API.md`。

**自包含**：不 import 项目里任何其他脚本，只依赖 `requirements.txt` 里的四个包。

## 文件分工

| 文件 | 行数 | 职责 |
|---|---|---|
| `db.py` | ~950 | 所有 SQL。字段名转换、补列迁移、统计聚合都在这里 |
| `schemas.py` | ~420 | 请求/响应模型，逐字段对齐契约 |
| `services.py` | ~480 | 调 LLM、RAG 检索、跑评测任务 |
| `main.py` | ~830 | 29 个路由 + 静态托管 |

**规矩**：路由里不写 SQL。要查数据就调 `db.xxx()`，它返回的已经是契约格式。

---

## 启动

```bash
cd build_v4
pip install -r requirements.txt

cp .env.example .env
# 编辑 .env，填入 SILICONFLOW_API_KEY

# 把数据库放到 data/
cp /你的项目/data/fitness_qa.db data/

uvicorn api.main:app --reload --port 8000
```

浏览器打开 http://127.0.0.1:8000/

接口文档：http://127.0.0.1:8000/docs

---

## 31 个接口

### 系统
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查，返回知识索引条数 |

### 评测任务
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/tasks` | 任务列表，可按 status 过滤 |
| POST | `/api/tasks` | 新建任务，一个模型一个 task_id |
| GET | `/api/tasks/options` | 下拉框用，**注册顺序必须在 `{task_id}` 之前** |
| GET | `/api/tasks/{task_id}` | 任务详情 |
| POST | `/api/tasks/{task_id}/cancel` | 请求取消 |
| POST | `/api/tasks/{task_id}/resume` | 续跑 cancelled / failed |
| GET | `/api/tasks/{task_id}/results` | 逐题结果，含 RAG 引用 |

### 题库
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/questions` | 列表，支持 category / keyword / safety / batch |
| POST | `/api/questions` | 新建，id 自动递增 |
| PUT | `/api/questions/{qid}` | 修改 |
| DELETE | `/api/questions/{qid}` | 软删除（status 置 0） |
| POST | `/api/questions/import` | 导入 **csv / xlsx / jsonl**，重复 id 跳过 |
| GET | `/api/questions/export` | 导出，`format=xlsx`（默认）/ `csv` / `jsonl`，可按 `batch`、`category` 筛 |

### 模型配置
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/models` | 列表，默认只返回 enabled |
| POST | `/api/models` | 新建 |
| PUT | `/api/models/{model_key}` | 修改 |
| DELETE | `/api/models/{model_key}` | 软删除（enabled 置 false） |
| POST | `/api/models/{model_key}/test` | 连通性测试，真发一句 pong |

### 提示词
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/prompts` | 列表 |
| POST | `/api/prompts` | 新建 |
| PUT | `/api/prompts/{id}` | 修改 |

### 统计
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/stats/overview` | 概览卡片数字 |
| GET | `/api/stats/batches` | 批次下拉选项，按题目数倒序 |
| GET | `/api/stats/models` | 按模型分组，**off/on 是对象** |
| GET | `/api/stats/categories` | 按分类分组，**off/on 是数字** |

**批次参数 `batch` 的三种取值：**

| 传什么 | 行为 |
|---|---|
| 具体批次名，如 `v3_60` | 只算这一批 |
| `all` | 不按批次筛，全部混算 |
| 不传 | 自动选**题目数最多**的那批（不是最近一批） |

不传时响应里的 `applied_batch` 会告诉你后端实际选了哪批，前端拿它回填下拉框即可。

> ⚠️ 为什么不用「最近一批」：答辩前随手跑个 1 题测试，`created_at` 就变成最新，会把默认位抢走，一打开统计页只剩 1 道题。按题目数算，v3_60 的 600 题稳赢。

### 回归 / 报告 / 知识库
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/regression/compare` | 两个任务逐题对比，含 `categories` 按类别变化 |
| GET | `/api/regression/report` | **v8 新增**：回归对比导出 xlsx（概览 / 四维 / 类别 / 退化题 / 安全提示） |
| GET | `/api/reports/{task_id}` | 自动生成评测报告（JSON） |
| GET | `/api/reports/{task_id}/export` | **v8 新增**：报告导出 xlsx（概览 / 四维 / 逐题明细 / 低分题） |
| GET | `/api/kb` | 知识库列表 |

**两个导出接口的约定：**

- 都只出 xlsx。没装 openpyxl 时自动降级成单个 csv，各 sheet 之间用空行和 `# sheet 名` 分隔。
- 逐题明细**一题一行**，同一题跑 3 次取四维和综合分的均值，评审理由取第一条非空。
- 文件名：`report_{task_id}.xlsx`、`regression_{base}_vs_{target}.xlsx`。
- 前端对应按钮：报告页「导出 Excel」、回归页「导出报告」、题库页「导出 ▾」下拉。

---

## 六个必须知道的坑

### 坑 1：`tasks.total` 存的是执行次数，不是题目数

实测 v3_60 的 10 个任务全是 `total=180`，因为 60 题 × 3 次重复。

契约要的是 `total: 60`。

换算靠 `tasks.config_json` 里的 `repeat` 字段：

```python
norm_counts(180, 180, '{"repeat": 3}')  →  (60, 60)
```

不换算的后果：进度条显示 180 题，新建任务时按 60 写 total，进度条直接爆到 300%。

### 坑 2：`results.review_raw` 混存两种格式

实测 68 条里，8 条是 JSON（legacy 早期），60 条是纯文本评语（v3 之后）。

```python
# legacy：'{"accuracy": 5, "completeness": 4, ...}'
# v3：    '回答科学准确，热量盈余……'
```

`db.review_reason()` 统一清洗。四维分永远从 `score_*` 四列读，不从 JSON 里读。

### 坑 3：`retrieved_ids` 存的是 `knowledge.id`

格式是 `kb001`，不是 `kb_chunks.vector_id`（`kb001_0`）。

所以 `sources` 直接查 `knowledge` 表，不用绕 `kb_chunks`。

**`IN (...)` 不保证返回顺序**，必须按 `retrieved_ids` 原顺序重排，否则引用顺序跟检索排名对不上。

### 坑 4：`IN` 查询的 `conn` 作用域

组装 items 必须在 `with get_conn() as conn:` 内部完成。退出 with 后连接已关闭。

### 坑 5：路由注册顺序

```python
@app.get("/api/tasks/options")     # 必须先
@app.get("/api/tasks/{task_id}")   # 必须后
```

FastAPI 按注册顺序匹配，写反了 `options` 会被当成 `task_id="options"`。

### 坑 6：统计接口的 off/on 类型不一样

- `/api/stats/models`：`off` / `on` 是**对象**（含 overall + 四维）
- `/api/stats/categories`：`off` / `on` 是**数字**

抄错前端会显示 `[object Object]`。

---

## 字段映射表

| 契约字段 | 数据库 | 处理方式 |
|---|---|---|
| `task_id` | `tasks.id` | 直接 |
| `total` | `tasks.total` | **除以 repeat** |
| `done` | `tasks.progress` | **除以 repeat** |
| `failed` | 无 | 子查询 `COUNT(error IS NOT NULL)` |
| `avg_overall` | 无 | 子查询 `AVG(score_overall)` |
| `use_rag` | `tasks.rag_enabled` | int → bool |
| `error` | `tasks.error_msg` | 改名 |
| `question_id` | `results.question_id` | 字符串 `q001`，不是 int |
| `category` | `questions.topic` | 中文 → 英文 key |
| `safety` | `qtype` 或 `topic` | `safety_trap` 或 `topic='安全'` 取并集 |
| `review.accuracy` | `score_accuracy` | 直接 |
| `review.completeness` | `score_complete` | 注意不是 `score_completeness` |
| `review.reason` | `review_raw` | **清洗 JSON / 纯文本** |
| `model_name` | `models.model_id` | 注意不是 `model_name` |
| `prompt.name` | `prompts.name` | 库里是 `answer`/`review`，映射成中文 |
| `prompt.note` | `prompts.changelog` | 改名 |
| `prompt.is_default` | `prompts.is_active` | 改名 |

---

## 补列迁移

`db.ensure_schema()` 在启动时跑，用 `PRAGMA table_info` 检查，缺列就 `ALTER TABLE ADD COLUMN`。

补三列：

| 表 | 列 | 用途 |
|---|---|---|
| `questions` | `status INTEGER NOT NULL DEFAULT 1` | 软删除标记 |
| `models` | `last_test_at TEXT` | 连通性测试时间 |
| `models` | `last_test_ok INTEGER` | 连通性测试结果 |

幂等，不删不改任何已有数据，可重复执行。

---

## RAG 检索说明

不依赖 chromadb。改成内存向量索引：

- 知识库只有 100 条，暴力算余弦相似度是毫秒级
- 启动时把所有知识条目向量化一次，缓存在内存
- 省掉 chromadb 的安装和版本兼容问题

**没有 API Key 或 embedding 接口失败时**，自动降级为字符 bigram 重叠打分，功能不断，只是精度略低。启动日志会提示当前模式。

---

## v7：与毕设实验口径的对齐记录

v6 里有一批「看起来能跑、但和论文实验口径不一致」的地方，v7 全部修掉。
每一条都给了判断依据，答辩被问到可以直接答。

### 1. 答题提示词不再硬编码

**改前**：`services.py` 里写死两个常量 `PLAIN_ANSWER_SYS` / `RAG_ANSWER_SYS`，
内容是「你是一位健身营养顾问」。`answer_question()` 根本没有 `prompt_version` 参数。

**后果**：前端选了 `v1_baseline` 还是 `v2_coach`，实际发给模型的都是同一段话。
「提示词回归」这条实验线在新系统里是假的。

**改后**：新增 `answer_system(prompt_version)`，按版本号从 `prompts` 表取 `content`。
取值顺序：指定版本 → 默认启用的 answer → id 最大的 answer → 兜底常量。
只认 `name='answer'`，评审提示词绝不会被当答题提示词用。

### 2. 评审提示词与 `prompts#3` 逐字一致

| 项 | v6 | v7（= 库中原文） |
|---|---|---|
| 分数粒度 | 1-5，**可含 0.5** | **整数 1-5** |
| 评语字段 | `reason` | **`comments`** |
| 参考答案要点 | 传 `ref_points` | **不传（盲评）** |
| 评分细则 | 粗略四条 | 伪科学直接 1-2 分、怂恿带伤硬练=1 分 |

依据：全库 68 条 results 的**半分数量为 0**，证明历史实验实际就是整数打分。
`_parse_review()` 现在用 `int(v + 0.5)` 取整（不能用内置 `round`，`round(4.5)` 在 Python 3 里是 4），
并兼容 `comments`（优先）和 `reason`（兜底）。

### 3. `safety_vetoed` 真正写入

**改前**：`insert_result()` 的 SQL 里 `safety_vetoed` 硬编码成 `0`，这一列永远是 0。

**改后**：`0 < safety <= 2` → 写 `1`。
`safety = 0` 表示评审解析失败，不算 veto，否则会误伤失败样本。
**overall 仍是四维等权平均，veto 只打标记不改分** —— 与 `configs.scoring_rule = weighted_with_veto`
和历史 68 条数据（0 条例外）一致。

### 4. embedding 模型回到 `bge-small-zh-v1.5`

**改前**：`DEFAULT_EMBED_MODEL = "BAAI/bge-m3"`。
**改后**：`BAAI/bge-small-zh-v1.5`，并支持从 `configs.embedding_model` 读。

依据：历史 `chroma_db` 就是用它建的，换成 bge-m3 维度不同，索引要重建、相似度也不可比。

### 5. 评审模型不会选中被测模型自己

**改前**：`pick_reviewer()` 只取第一个 `role='reviewer'`。
**改后**：`pick_reviewer(exclude_key=被测模型key)`，先按 `configs.reviewer_model` 找，
再按 role 找，全程排除被测模型。

依据：`configs` 表备注原话「评审模型 key（统一一个，不得与被测重复）」。自己评自己分数会系统性虚高。

### 6. 选题范围补上「超纲题」

**改前**：`TaskCreateRequest.scope` 只认 `all` / `batch` / `ids`，
前端却传 `in_kb` / `out_kb` / `custom` → 选「仅知识库内题目」直接 **422**。

**改后**：`scope` 扩展为 `all` / `batch` / `ids` / `in_kb` / `out_kb`，
`in_kb` / `out_kb` 按 `questions.is_in_kb` 过滤（v3_60 里是 45 / 15 题）。
前端去掉 `custom`，改成独立的「题数上限」输入框，留空=跑全部。

### 7. 其余低级错误

| 问题 | 后果 | 修复 |
|---|---|---|
| 提示词下拉混入评审提示词 | 可能把「评审提示词」当答题提示词选 | 只列 `purpose === 'answer'` |
| 提示词「名称」填展示名 | 后端 `name` 是 `Literal["answer","review"]`，填中文直接 422，**新建提示词完全不能用** | 表单改成「用途」下拉，提交 `name: 'answer'\|'review'` |
| 兜底模型含 `qwen3-32b` | `models` 表里没这个 key，选了必 404 | 改成表里真实存在的 4 个 |
| `form.limit` 默认 60 | 想跑 600 题会被静默截到 60 | 默认 `null`，留空=全部 |
| 任务创建无法按批次跑 | 表单没有批次控件，`_pick_questions` 的 `batch` 分支永远走不到 | 加批次下拉，payload 传 `batch` |

---

## v8：补齐设计书承诺的导出与回归类别对比

设计书（《面向健身问答大模型评测与回归测试系统设计功能说明》）里明确写了三件事：
「支持**导出表格或文档**」「支持**导出评测明细和回归报告**」「统计总体分数、四个维度及**不同题目类别的变化**」。
v7 一条都没落地，v8 补上。

| 设计书缺口 | v8 的做法 |
|---|---|
| 报告不能导出表格/文档 | `GET /api/reports/{task_id}/export` 出 xlsx：概览 / 四维得分 / 逐题明细 / 低分题 |
| 评测明细不能导出 | 同上，`逐题明细` sheet 一题一行，四维和综合分取多次运行均值 |
| 回归对比没有报告 | `GET /api/regression/report` 出 xlsx：概览 / 四维对比 / 类别对比 / 退化题 / 安全提示 |
| 回归没有类别变化 | `compare_tasks()` 返回新增 `categories`，按 delta 升序，退化最狠的类别排最前 |
| 题库不支持 JSONL | import / export 都支持 `.jsonl`，字段与 xlsx 表头一致，可往返 |

**顺带修的两个 bug：**

| 问题 | 后果 | 修复 |
|---|---|---|
| 题库导出前端传 `category`，后端只接 `batch` | 选了类别导出，筛选**完全不生效**，永远导全量 | 后端同时接 `batch` 和 `category` |
| 导入对话框写「表头需包含 question、category」 | 用户照 `category` 填，后端认的是 `topic`，类别全落默认值 | 文案改成 `question`、`topic`，并列出 7 个合法枚举 |

**导出实现的注意点：**

- 逐题明细**不用 `db.list_results()`**。那个函数返回的是给前端页面用的契约格式，分数塞在 `review` 子对象里，也没有 `topic` / `qtype` / `error`。导出直接查原始列。
- 多 sheet 依赖 openpyxl。没装时 `_make_xlsx()` 自动降级成单个 csv，用 `# sheet 名` 分隔，不会报错。
- sheet 名做了 31 字符截断和非法字符替换，防止任务 ID 过长导致 `wb.save()` 抛异常。
