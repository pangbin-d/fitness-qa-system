# web/ 前端说明

Vue 3 + Element Plus + ECharts，全部走 CDN 文件本地化，**不需要 node / npm / vite**。
双击 html 打不开（会走 file:// 导致 fetch 失败），必须通过后端起服务访问。

## 怎么跑

```bash
cd "pythonProject AI"
uvicorn api.main:app --reload --port 8000
```

然后浏览器打开 **http://localhost:8000/**，会直接进入概览页。

`api/main.py` 末尾已经挂了静态托管：

```python
app.mount("/", StaticFiles(directory="web", html=True), name="web")
```

⚠️ 这行必须放在所有 API 路由**之后**。FastAPI 按注册顺序匹配，写前面会吞掉 `/api/*`，接口全 404。

接口文档还在 `http://localhost:8000/docs`（路由已统一加 `/api` 前缀）。

## 文件清单

| 文件 | 说明 |
|---|---|
| `index.html` | 概览：统计卡 + 快捷入口 + 最近任务 |
| `tasks.html` | 评测任务：列表、发起评测、进度轮询、详情抽屉 |
| `questions.html` | 题库：筛选、分页、新增编辑、批量导入、导出 |
| `models.html` | 模型配置：列表、编辑弹窗、连通性测试 |
| `prompts.html` | 提示词版本：左列表右内容，新建版本 |
| `results.html` | 结果分析：四张 ECharts 图 + 明细表 |
| `regression.html` | 回归对比：双任务选择、四维变化、退化/提升列表 |
| `report.html` | 报告：结构化排版 + 打印样式 |
| `detail.html` | 单题详情（二级页）：`?task_id=1&question_id=42` |
| `common.js` | fetch 封装 + 导航渲染 + 格式化函数 |
| `common.css` | 全站样式 |
| `API.md` | 接口契约，标出了哪些还没实现 |
| `vendor/` | Vue 3.5.13 / Element Plus 2.9.1 / ECharts 5.5.1，共 2.5MB |

## 为什么 vendor 要下载到本地

答辩现场如果断网，引 unpkg / jsdelivr 的 CDN 链接会直接白屏。下载到本地后，`<script src="./vendor/...">` 走相对路径，离线也能跑。

## 后端接口现状

已实现（5 个）：
```
GET  /api/health
POST /api/chat
POST /api/evaluate
GET  /api/tasks/{task_id}
GET  /api/tasks/{task_id}/results
```

前端调用的其余接口还没写，详见 `API.md` 的【待实现】标记。
**页面不会因此白屏** —— 所有请求都包了 try/catch，接口 404 时显示空态而不是报错。

## 一个必须知道的坑：in-DOM 模板不能用自闭合标签

```html
<!-- ❌ 错：浏览器会把后面的内容全吞进这个标签 -->
<el-table-column prop="name" label="名称" />

<!-- ✅ 对 -->
<el-table-column prop="name" label="名称"></el-table-column>
```

原因：Vue 的 in-DOM 模板（直接写在 `#app` 里的 HTML）是**浏览器先解析、Vue 再编译**。HTML 解析器只认 `br`、`img`、`input` 这类少数自闭合元素，遇到 `<el-option />` 会忽略 `/`，当成开标签，导致后续兄弟节点全变成它的子节点，页面结构错乱。

如果是 `.vue` 单文件组件或 `<template>` 字符串就没这个问题（Vue 自己的编译器支持），但这里是直接写 HTML，必须显式闭合。

本目录 9 个页面共修了 62 处。

## 后端跑不起来时

`api/services.py` 依赖 `chromadb`。如果报 `ModuleNotFoundError: No module named 'chromadb'`：

```bash
pip install chromadb fastapi uvicorn
```

向量库初始化在 `lifespan` 里，启动时会加载 `chroma_db/`，第一次启动会慢几秒。
