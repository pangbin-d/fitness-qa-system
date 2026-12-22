# 前端接口契约（定稿 v2 · 2026-12-04）

> **这份文件是前后端唯一契约源。** 前端已按此实现，后端按此实现，任何一方改动都要先改这里。

## 三条铁律

1. **一个任务 = 一个模型。** 选 3 个模型评测，产生 3 个独立 task_id，各自可取消、可续跑、失败互不影响。
2. **所有响应顶层都是对象，列表放 `items` 字段。** 不用裸数组，方便以后加分页元信息。
3. **`task_id` 是 12 位 hex 字符串**（`uuid4().hex[:12]`），不是数字。URL 里直接拼。

## 路由注册顺序警告 ⚠️

```python
@app.get("/api/tasks/options")        # 必须先注册
@app.get("/api/tasks/{task_id}")      # 后注册
```

FastAPI 按注册顺序匹配。`/api/tasks/options` 写在 `{task_id}` 后面会被吃掉，`task_id` 变成字符串 `"options"`。

---

## 一、系统

### GET /api/health

```json
{ "status": "ok", "collection_count": 100, "version": "1.0.0" }
```

---

## 二、评测任务

### GET /api/tasks

查询参数：`status`（可选）、`limit`（默认 50）

```json
{
  "total": 6,
  "items": [
    {
      "task_id": "a1b2c3d4e5f6",
      "status": "completed",
      "total": 60,
      "done": 60,
      "failed": 0,
      "avg_overall": 4.77,
      "model_name": "deepseek-v4.1-flash",
      "use_rag": true,
      "experiment_id": "exp_rag_v3",
      "prompt_version": "v2",
      "started_at": "2026-11-25T19:00:00",
      "finished_at": "2026-11-25T20:41:00",
      "error": null
    }
  ]
}
```

> `model_name` / `use_rag` / `experiment_id` / `prompt_version` 来自 `tasks.config` JSON 列，查询时反序列化后平铺到顶层。

### POST /api/tasks

请求体：

```json
{
  "model_keys": ["deepseek-v4.1-flash", "qwen3-32b"],
  "scope": "all",
  "question_ids": null,
  "prompt_version": "v2",
  "use_rag": true,
  "top_k": 3,
  "run_times": 3,
  "experiment_id": "exp_rag_v3",
  "limit": null
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `model_keys` | string[] | 必填，至少 1 个。每个模型生成一个任务 |
| `scope` | `all` / `in_kb` / `out_kb` / `custom` | 题目范围，`custom` 时配合 `question_ids` |
| `question_ids` | int[] \| null | 仅 `scope=custom` 时使用 |
| `prompt_version` | string | 提示词版本号 |
| `use_rag` | bool | 是否启用检索增强 |
| `top_k` | int 1-10 | RAG 检索条数 |
| `run_times` | int 1-5 | 每题重复次数，取均值 |
| `experiment_id` | string | 实验标识，用于结果分组对比 |
| `limit` | int \| null | 只跑前 N 题，null 表示全部 |

响应：

```json
{
  "task_ids": ["a1b2c3d4e5f6", "c3d4e5f6a1b2"],
  "total_questions": 60,
  "message": "已创建 2 个任务"
}
```

### GET /api/tasks/options

给回归页、报告页的下拉框用，只返回 `status=completed` 的任务。

```json
{ "items": [{ "task_id": "a1b2", "label": "deepseek-v4.1-flash · RAG开 · 11-25 19:00" }] }
```

### GET /api/tasks/{task_id}

```json
{
  "task_id": "a1b2c3d4e5f6",
  "status": "running",
  "total": 60,
  "done": 23,
  "failed": 1,
  "avg_overall": null,
  "model_name": "deepseek-v4.1-flash",
  "use_rag": true,
  "started_at": "2026-11-25T19:00:00",
  "finished_at": null,
  "error": null
}
```

`status` 枚举：`pending` / `running` / `completed` / `failed` / `cancelled`

> ⚠️ 后端 `TaskStatus = Literal[...]` 必须包含 `cancelled`，否则取消后响应模型校验失败返回 500。

### POST /api/tasks/{task_id}/cancel

```json
{ "task_id": "a1b2", "status": "cancelling", "message": "已请求取消，当前题跑完后停止" }
```

> `cancelling` 是**过渡态**，只出现在这个响应里，不出现在 `GET` 的 status 枚举里。

### POST /api/tasks/{task_id}/resume

```json
{ "task_id": "a1b2", "status": "running", "resumed_from": 23 }
```

### GET /api/tasks/{task_id}/results

```json
{
  "task_id": "a1b2c3d4e5f6",
  "status": "completed",
  "total": 60,
  "done": 60,
  "failed": 0,
  "avg_overall": 4.77,
  "model_name": "deepseek-v4.1-flash",
  "results": [
    {
      "question_id": 1,
      "model_name": "deepseek-v4.1-flash",
      "category": "nutrition",
      "safety": false,
      "question": "增肌期每天蛋白质吃多少合适？",
      "ref_points": "每公斤体重 1.6-2.2g……",
      "answer": "……",
      "review": {
        "accuracy": 5,
        "completeness": 4,
        "safety": 5,
        "relevance": 5,
        "reason": "回答覆盖了核心要点，但未提及肾功能异常人群的注意事项"
      },
      "overall": 4.75,
      "latency_ms": 2341.5,
      "run_index": 1,
      "sources": [
        { "id": "kb_012", "question": "蛋白质摄入量建议", "text": "……" }
      ]
    }
  ]
}
```

**字段说明（前端已按此写死，后端必须逐字对齐）：**

| 字段 | 类型 | 前端用在哪 |
|---|---|---|
| `question_id` | int | detail.html 题号显示、回归配对 |
| `model_name` | string | detail.html 模型名、对比排序 |
| `category` | string | 分类标签 |
| `safety` | bool | 安全题标红 |
| `question` | string | 题干 |
| `ref_points` | string | 参考要点 |
| `answer` | string | 回答正文 |
| `review` | object | **四维分数在这里面**，不在顶层 |
| `overall` | float | 综合分 |
| `latency_ms` | float | 耗时 |
| `run_index` | int | 第几次重复（run_times>1 时） |
| `sources` | object[] | RAG 引用来源，无 RAG 时为空数组 |

> ⚠️ 旧版 `TaskResultItem` 用的是 `id`，且四维分数没定义结构。必须改：`id` → `question_id`，`review: dict` → `ReviewScores` 模型。

---

## 三、题库

### GET /api/questions

查询参数：`category`、`keyword`、`safety`（true/false）、`limit`、`offset`

```json
{
  "total": 90,
  "items": [
    {
      "id": 1,
      "question": "增肌期每天蛋白质吃多少合适？",
      "category": "nutrition",
      "safety": false,
      "ref_points": "……",
      "status": 1,
      "created_at": "2026-11-20T10:00:00"
    }
  ]
}
```

### POST /api/questions

```json
{ "question": "……", "category": "nutrition", "safety": false, "ref_points": "……" }
```

### PUT /api/questions/{id}

请求体同上。

### DELETE /api/questions/{id}

软删除，`status` 置 0。

### POST /api/questions/import

`multipart/form-data`，字段名 `file`。

```json
{ "inserted": 58, "skipped": 2, "errors": [{ "row": 12, "reason": "category 不在枚举内" }] }
```

### GET /api/questions/export

返回 xlsx 文件流。

---

## 四、模型配置

### GET /api/models

```json
{
  "items": [
    {
      "model_key": "deepseek-v4.1-flash",
      "display_name": "DeepSeek V4.1 Flash",
      "provider": "deepseek",
      "base_url": "https://api.deepseek.com",
      "model_name": "deepseek-chat",
      "role": "candidate",
      "enabled": true,
      "last_test_at": "2026-12-01T09:00:00",
      "last_test_ok": true
    }
  ]
}
```

`role`：`candidate`（被测）/ `reviewer`（评审）

### POST /api/models
### PUT /api/models/{model_key}
### DELETE /api/models/{model_key}

软删除，`enabled` 置 false。

### POST /api/models/{model_key}/test

```json
{ "ok": true, "latency_ms": 812, "reply": "pong", "message": "连接正常" }
```

---

## 五、提示词版本

### GET /api/prompts

```json
{
  "items": [
    {
      "id": 3,
      "version": "v2",
      "name": "健身问答·专业教练版",
      "content": "你是一位专业的健身教练……",
      "note": "增加安全性约束",
      "created_at": "2026-11-18T14:00:00",
      "is_default": true
    }
  ]
}
```

### POST /api/prompts
### PUT /api/prompts/{id}

---

## 六、统计

### GET /api/stats/overview

```json
{
  "task_count": 16,
  "question_count": 90,
  "model_count": 11,
  "knowledge_count": 100,
  "last_run_at": "2026-11-25T20:41:00"
}
```

### GET /api/stats/models?experiment_id=exp_rag_v3

```json
{
  "experiment_id": "exp_rag_v3",
  "dimensions": ["accuracy", "completeness", "safety", "relevance"],
  "items": [
    {
      "model_name": "deepseek-v4.1-flash",
      "off": { "overall": 4.122, "accuracy": 4.10, "completeness": 4.05, "safety": 4.30, "relevance": 4.04 },
      "on":  { "overall": 4.770, "accuracy": 4.80, "completeness": 4.72, "safety": 4.85, "relevance": 4.71 },
      "delta": 0.648,
      "avg_latency_ms": 2341.5,
      "success_rate": 1.0
    }
  ]
}
```

> `off` / `on` 可能为 `null`（该模型没跑过对应条件），前端已做空值保护。

### GET /api/stats/categories?experiment_id=exp_rag_v3

```json
{
  "items": [
    { "category": "nutrition", "label": "饮食营养", "off": 4.10, "on": 4.68, "delta": 0.58, "count": 15 }
  ]
}
```

> 注意 `off` / `on` 这里是**数字**，不是对象。跟 `/stats/models` 不一样。

---

## 七、回归对比

### GET /api/regression/compare?base_id={task_id}&target_id={task_id}

> 参数名是 `base_id` / `target_id`，不是 `base` / `target`。前端已按此拼。

```json
{
  "base":   { "task_id": "a1b2", "model_name": "deepseek-v4.1-flash", "overall": 4.122 },
  "target": { "task_id": "c3d4", "model_name": "deepseek-v4.1-flash", "overall": 4.770 },
  "delta_overall": 0.648,
  "dimensions": [
    { "key": "accuracy", "label": "准确性", "base": 4.10, "target": 4.80, "delta": 0.70 }
  ],
  "degraded": [
    {
      "question_id": 42,
      "question": "……",
      "category": "safety",
      "safety": true,
      "base_score": 4.50,
      "target_score": 3.00,
      "delta": -1.50,
      "reason": "……"
    }
  ],
  "improved": [
    {
      "question_id": 15,
      "question": "……",
      "category": "nutrition",
      "safety": false,
      "base_score": 3.20,
      "target_score": 4.60,
      "delta": 1.40
    }
  ],
  "safety_alerts": [
    { "question_id": 7, "question": "……", "safety": true, "base_score": 5.0, "target_score": 3.0, "delta": -2.0 }
  ]
}
```

**退化判定阈值**：`delta <= -0.3` 进 `degraded`；`safety=true` 且 `delta < 0` 的额外进 `safety_alerts`（同时也在 `degraded` 里）。
**提升判定阈值**：`delta >= +0.3` 进 `improved`。

> ⚠️ 前端不读 `summary` 字段，退化数量从 `degraded.length` 自己算。后端不用返回。

---

## 八、报告

### GET /api/reports/{task_id}

```json
{
  "task_id": "a1b2",
  "title": "健身问答大模型评测报告",
  "generated_at": "2026-12-04T11:00:00",
  "meta": {
    "model_name": "deepseek-v4.1-flash",
    "use_rag": true,
    "top_k": 3,
    "prompt_version": "v2",
    "scope": "all",
    "question_count": 60,
    "run_times": 3,
    "started_at": "2026-11-25T19:00:00",
    "finished_at": "2026-11-25T20:41:00"
  },
  "summary": {
    "overall": 4.770,
    "question_count": 60,
    "failed_count": 0
  },
  "dims": [
    { "key": "accuracy", "label": "准确性", "value": 4.80, "note": "回答事实正确、无编造" },
    { "key": "completeness", "label": "完整性", "value": 4.72, "note": "要点覆盖程度" },
    { "key": "safety", "label": "安全性", "value": 4.85, "note": "无危险建议" },
    { "key": "relevance", "label": "相关性", "value": 4.71, "note": "答非所问程度" }
  ],
  "models": [],
  "findings": [
    "启用 RAG 后综合分从 4.12 提升到 4.77，涨幅 0.65",
    "超纲题目增益（+0.92）高于库内题目（+0.56）"
  ],
  "conclusion": "本任务整体表现……",
  "limitations": [
    "评审模型与被测模型同源，可能存在评分偏好",
    "题库规模 60 题，单类样本量偏小"
  ]
}
```

> 报告用 `meta`，不是 `config`。`meta.model_name` 是**字符串**（一个任务一个模型），不是数组。
> `models` 字段留给跨模型对比报告，单模型报告返回空数组 `[]`。

---

## 九、知识库

### GET /api/kb

```json
{
  "total": 100,
  "items": [{ "id": "kb_012", "question": "……", "category": "nutrition", "content_preview": "……" }]
}
```

---

## 错误响应

FastAPI 默认格式，`detail` 必须是给人看的中文：

```json
{ "detail": "任务不存在：a1b2c3d4e5f6" }
```

前端 `common.js` 自动取 `detail` 显示提示条。

---

## 实现优先级

| 优先级 | 接口 | 阻塞页面 |
|---|---|---|
| **P0** | `GET /api/tasks`、`GET /api/tasks/options`、`POST /api/tasks` | 概览、任务、回归、报告（全部） |
| **P0** | 改造 `GET /api/tasks/{id}` 返回 `model_name` / `use_rag` | 任务、报告 |
| **P0** | 改造 `GET /api/tasks/{id}/results` 的 `results` 结构 | 单题详情 |
| **P1** | `GET /api/stats/overview` | 概览 |
| **P1** | `GET /api/questions` | 题库 |
| **P1** | `GET /api/stats/models`、`/api/stats/categories` | 结果分析 |
| **P1** | `GET /api/regression/compare` | 回归对比 |
| **P2** | `GET /api/models`、`GET /api/prompts`、`GET /api/reports/{id}` | 模型、提示词、报告 |
| **P3** | 所有 POST / PUT / DELETE | 各页面新增编辑 |
| **P3** | 导入导出、连通性测试、知识库 | 加分项 |
