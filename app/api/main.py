"""api/main.py —— 接口 + 静态托管

唯一契约依据：web/API.md（v2 · 2026-12-04）

启动：
    uvicorn api.main:app --reload --port 8000
然后浏览器打开 http://127.0.0.1:8000/

⚠️ 路由注册顺序：/api/tasks/options 必须写在 /api/tasks/{task_id} 之前。
   FastAPI 按注册顺序匹配，写反了 options 会被 {task_id} 吃掉。
"""
from __future__ import annotations

import io
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import db, schemas, services

VERSION = "2.0.0"
BASE_DIR = Path(__file__).resolve().parent.parent

# 评测任务用线程池并发跑，一个模型一个线程
_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="eval")


_XLSX_MIME = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)


def _make_xlsx(sheets: list[tuple[str, list[list]]], filename: str):
    """把多个 sheet 打成 xlsx 返回。

    sheets: [(sheet 名, 二维行列表), ...]
    没装 openpyxl 时降级为单个 csv，用空行分隔各段，功能不断。
    """
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font
        from openpyxl.utils import get_column_letter
    except ImportError:
        import csv as _csv
        buf = io.StringIO()
        w = _csv.writer(buf)
        for i, (name, rows) in enumerate(sheets):
            if i:
                w.writerow([])
            w.writerow([f"# {name}"])
            for row in rows:
                w.writerow(row)
        return StreamingResponse(
            io.BytesIO(buf.getvalue().encode("utf-8-sig")),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}.csv"'
            },
        )

    wb = Workbook()
    wb.remove(wb.active)

    for name, rows in sheets:
        # sheet 名上限 31 字符，且不能含 : \ / ? * [ ]
        safe = "".join(
            "_" if ch in ':\/?*[]' else ch for ch in (name or "Sheet")
        )[:31] or "Sheet"
        ws = wb.create_sheet(title=safe)

        for row in rows:
            ws.append(["" if v is None else v for v in row])

        if rows:
            for cell in ws[1]:
                cell.font = Font(bold=True)
            ws.freeze_panes = "A2"

        # 列宽：按每列最长内容估，夹在 8~60 之间
        for col_idx in range(1, max((len(r) for r in rows), default=1) + 1):
            longest = 8
            for row in rows[:200]:
                if col_idx <= len(row):
                    v = row[col_idx - 1]
                    if v is not None:
                        # 中文按 2 个宽度算
                        txt = str(v)
                        width = sum(2 if ord(c) > 127 else 1 for c in txt)
                        longest = max(longest, min(width + 2, 60))
            ws.column_dimensions[get_column_letter(col_idx)].width = longest

        # 长文本列自动换行（题目、理由这类）
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value, str) and len(cell.value) > 40:
                    cell.alignment = Alignment(wrap_text=True, vertical="top")

    bio = io.BytesIO()
    wb.save(bio)
    bio.seek(0)
    return StreamingResponse(
        bio,
        media_type=_XLSX_MIME,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}.xlsx"'
        },
    )


# ══════════════════════════════════════════════════════════
# 启动 / 关闭
# ══════════════════════════════════════════════════════════

@asynccontextmanager
async def lifespan(app: FastAPI):
    loaded = services.load_env()
    if loaded:
        print(f"[启动] 已从 .env 加载：{', '.join(loaded)}")

    added = db.ensure_schema()
    if added:
        print(f"[启动] 补齐字段：{', '.join(added)}")

    services.build_index()
    info = services.index_info()
    print(f"[启动] 知识索引 {info['count']} 条，检索模式：{info['mode']}")
    if info["mode"] == "chargram":
        print("[启动] 未拿到 embedding，已降级为字符重叠检索（功能可用，精度略低）")

    yield

    _EXECUTOR.shutdown(wait=False)


app = FastAPI(
    title="健身问答大模型评测系统",
    version=VERSION,
    lifespan=lifespan,
)

# 本地开发时前端可能跑在别的端口，放开跨域
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ══════════════════════════════════════════════════════════
# 一、系统
# ══════════════════════════════════════════════════════════

@app.get("/api/health", response_model=schemas.HealthResponse, tags=["系统"])
def health():
    info = services.index_info()
    return {
        "status": "ok",
        "collection_count": info["count"],
        "version": VERSION,
    }


# ══════════════════════════════════════════════════════════
# 二、评测任务
# ══════════════════════════════════════════════════════════

@app.get("/api/tasks", response_model=schemas.TaskListResponse, tags=["评测任务"])
def get_tasks(
    status: str | None = Query(None, description="pending/running/completed/failed/cancelled"),
    limit: int = Query(50, ge=1, le=500),
):
    items = db.list_tasks(status=status, limit=limit)
    return {"total": len(items), "items": items}


@app.post("/api/tasks", response_model=schemas.TaskCreateResponse, tags=["评测任务"])
def create_tasks(req: schemas.TaskCreateRequest):
    """新建评测任务。

    ⚠️ 一个模型 = 一个任务。选 3 个模型就返回 3 个 task_id。
    """
    # ── 校验模型 ──
    models = []
    for mk in req.model_keys:
        m = db.get_model(mk)
        if m is None:
            raise HTTPException(404, f"模型不存在：{mk}")
        if not m["enabled"]:
            raise HTTPException(400, f"模型已停用：{mk}，请先在模型页启用")
        models.append(m)

    # ── 选题 ──
    if req.scope == "ids":
        if not req.question_ids:
            raise HTTPException(400, "scope=ids 时必须提供 question_ids")
        questions = []
        for qid in req.question_ids:
            q = db.get_question(qid)
            if q is None:
                raise HTTPException(404, f"题目不存在：{qid}")
            questions.append(q)
    elif req.scope == "batch":
        if not req.batch:
            raise HTTPException(400, "scope=batch 时必须提供 batch")
        _, questions = db.list_questions(batch=req.batch, limit=1000)
    elif req.scope in ("in_kb", "out_kb"):
        # 超纲题实验：v3_60 里 15 道 is_in_kb=0，专门验证 RAG 会不会被误导
        _, items = db.list_questions(batch=req.batch, limit=1000)
        want = req.scope == "in_kb"
        questions = [q for q in items if bool(q.get("is_in_kb")) == want]
    else:
        _, questions = db.list_questions(batch=req.batch, limit=1000)

    if req.limit:
        questions = questions[: req.limit]

    if not questions:
        raise HTTPException(400, "筛选后没有题目可跑，请检查 scope / batch / limit")

    # ── 建任务 ──
    task_ids: list[str] = []
    total_runs = len(questions) * req.run_times
    now = datetime.now().strftime("%Y%m%d_%H%M%S")

    for m in models:
        short = uuid.uuid4().hex[:12]
        task_id = f"task_{now}_{m['model_key']}_{short}"

        config = {
            "repeat":         req.run_times,
            "top_k":          req.top_k,
            "prompt_version": req.prompt_version,
            "scope":          req.scope,
            "batch":          req.batch,
            "question_ids":   [q["id"] for q in questions],
            "limit":          req.limit,
            "use_rag":        req.use_rag,
            "model_key":      m["model_key"],
        }

        db.create_task(
            task_id=task_id,
            model_name=m["model_key"],
            rag_enabled=req.use_rag,
            prompt_version=req.prompt_version,
            total_runs=total_runs,       # ⚠️ 执行次数，不是题目数
            config=config,
            experiment_id=req.experiment_id,
            batch=req.batch or "api",
        )
        _EXECUTOR.submit(services.run_evaluation, task_id, config)
        task_ids.append(task_id)

    return {
        "task_ids": task_ids,
        "total_questions": len(questions),
        "message": f"已创建 {len(task_ids)} 个任务，共 {len(questions)} 题 × {req.run_times} 次",
    }


# ⚠️ 这个路由必须写在 /api/tasks/{task_id} 之前
@app.get("/api/tasks/options", response_model=schemas.TaskOptionsResponse, tags=["评测任务"])
def get_task_options(limit: int = Query(100, ge=1, le=500)):
    """给下拉框用：只返回有结果的任务，新的在前。"""
    rows = db.list_tasks(limit=limit)
    items = []
    for t in rows:
        if t["status"] not in ("completed", "running"):
            continue
        ts = (t["started_at"] or t["finished_at"] or "")[:16].replace("T", " ")
        if ts:
            ts = ts[5:]                     # MM-DD HH:MM
        label = "{m} · {pv} · RAG{rag} · {n}题 · {t}".format(
            m=t["model_name"] or "-",
            pv=t["prompt_version"] or "-",
            rag="开" if t["use_rag"] else "关",
            n=t["total"],
            t=ts or "-",
        )
        items.append({"task_id": t["task_id"], "label": label})
    return {"items": items}


@app.get("/api/tasks/{task_id}", response_model=schemas.TaskDetail, tags=["评测任务"])
def get_task(task_id: str):
    task = db.get_task(task_id)
    if task is None:
        raise HTTPException(404, f"任务不存在：{task_id}")
    return task


@app.post("/api/tasks/{task_id}/cancel", response_model=schemas.CancelResponse, tags=["评测任务"])
def cancel_task(task_id: str):
    reason = db.request_cancel(task_id)
    if reason:
        raise HTTPException(400, f"{reason}：{task_id}")
    return {
        "task_id": task_id,
        "status": "cancelling",
        "message": "已请求取消，当前题跑完后停止",
    }


@app.post("/api/tasks/{task_id}/resume", response_model=schemas.ResumeResponse, tags=["评测任务"])
def resume_task(task_id: str):
    task = db.get_task(task_id)
    if task is None:
        raise HTTPException(404, f"任务不存在：{task_id}")
    if task["status"] not in ("cancelled", "failed"):
        raise HTTPException(400, f"任务状态是 {task['status']}，只有 cancelled / failed 能续跑")

    resumed_from = db.resume_task(task_id)
    if resumed_from is None:
        raise HTTPException(404, f"任务不存在：{task_id}")

    # 取回原始 config 重新起线程
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT config_json FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
    config = json.loads(row["config_json"] or "{}")
    config.setdefault("model_key", task["model_name"])

    _EXECUTOR.submit(services.run_evaluation, task_id, config)

    return {"task_id": task_id, "status": "running", "resumed_from": resumed_from}


@app.get("/api/tasks/{task_id}/results", response_model=schemas.TaskResultsResponse, tags=["评测任务"])
def get_task_results(task_id: str):
    task = db.get_task(task_id)
    if task is None:
        raise HTTPException(404, f"任务不存在：{task_id}")
    items = db.list_results(task_id)
    return {
        "task_id": task_id,
        "status": task["status"],
        "total": len(items),
        "items": items,
    }

@app.get("/api/results/by-question", tags=["统计"])
def get_results_by_question(
    question_id: str,
    batch: str | None = None,
    rag: int = 1,
):
    """单题对比：同一道题在各模型下的回答与评分。

    batch 不传则跨批次取全部；rag=1 默认看启用检索的结果。
    不加 response_model，避免为这个页面单独维护一套 schema。
    """
    return db.list_results_by_question(
        question_id=question_id,
        batch=batch,
        rag_enabled=rag,
    )
# ══════════════════════════════════════════════════════════
# 三、题库
# ══════════════════════════════════════════════════════════

@app.get("/api/questions", response_model=schemas.QuestionListResponse, tags=["题库"])
def get_questions(
    category: str | None = None,
    keyword: str | None = None,
    safety: bool | None = None,
    batch: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    total, items = db.list_questions(
        category=category, keyword=keyword, safety=safety,
        batch=batch, limit=limit, offset=offset,
    )
    return {"total": total, "items": items}


@app.post("/api/questions", response_model=schemas.QuestionItem, tags=["题库"])
def create_question(req: schemas.QuestionCreateRequest):
    qid = db.next_question_id()

    # category 支持英文 key 和中文 topic
    topic_cn = req.category
    if req.category in db.TOPIC_REVERSE:
        topic_cn = db.TOPIC_REVERSE[req.category][0]

    qtype = "safety_trap" if req.safety else "kb"
    if topic_cn == "超纲":
        qtype = "ood"

    try:
        db.create_question(
            qid=qid, question=req.question, topic_cn=topic_cn, qtype=qtype,
            ref_points=req.ref_points, batch=req.batch, difficulty=req.difficulty,
        )
    except Exception as e:                    # noqa: BLE001 唯一约束等
        raise HTTPException(400, f"新建失败：{type(e).__name__}: {e}") from e

    q = db.get_question(qid)
    if q is None:
        raise HTTPException(500, "写入成功但读不回来，请检查数据库")
    return q


@app.put("/api/questions/{qid}", response_model=schemas.QuestionItem, tags=["题库"])
def update_question(qid: str, req: schemas.QuestionUpdateRequest):
    if db.get_question(qid) is None:
        raise HTTPException(404, f"题目不存在：{qid}")

    fields: dict = {}
    if req.question is not None:
        fields["question"] = req.question
    if req.ref_points is not None:
        fields["ref_points"] = req.ref_points
    if req.difficulty is not None:
        fields["difficulty"] = req.difficulty
    if req.category is not None:
        fields["topic"] = (
            db.TOPIC_REVERSE[req.category][0]
            if req.category in db.TOPIC_REVERSE else req.category
        )
    if req.safety is not None:
        fields["qtype"] = "safety_trap" if req.safety else "kb"

    if not db.update_question(qid, **fields):
        raise HTTPException(400, "没有可更新的字段")

    q = db.get_question(qid)
    if q is None:
        raise HTTPException(404, f"题目不存在：{qid}")
    return q


@app.delete("/api/questions/{qid}", response_model=schemas.OkResponse, tags=["题库"])
def delete_question(qid: str):
    """软删除：status 置 0，不真删行，历史 results 还能关联上。"""
    if not db.soft_delete_question(qid):
        raise HTTPException(404, f"题目不存在：{qid}")
    return {"ok": True, "message": f"已删除题目 {qid}"}


@app.post("/api/questions/import", tags=["题库"])
async def import_questions(file: UploadFile = File(...)):
    """导入题库。

    支持 .xlsx / .csv / .jsonl 三种格式。
    · xlsx 表头：id / batch / topic / qtype / difficulty / question / ref_points
    · jsonl 每行一个对象，字段同上（/api/questions/export?format=jsonl 的产物可直接导回）
    重复 id 跳过，不覆盖。
    """
    raw = await file.read()
    if not raw:
        raise HTTPException(400, "文件是空的")

    rows: list[dict] = []
    name = (file.filename or "").lower()

    if name.endswith(".jsonl") or name.endswith(".ndjson"):
        text = raw.decode("utf-8-sig", errors="replace")
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                rows.append({
                    str(k): ("" if v is None else str(v))
                    for k, v in obj.items()
                })
    elif name.endswith(".csv"):
        import csv
        text = raw.decode("utf-8-sig", errors="replace")
        rows = list(csv.DictReader(io.StringIO(text)))
    else:
        try:
            from openpyxl import load_workbook
        except ImportError as e:
            raise HTTPException(
                400, "缺少 openpyxl，无法读 xlsx。请先 pip install openpyxl，或改用 csv 文件"
            ) from e
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        ws = wb.active
        it = ws.iter_rows(values_only=True)
        try:
            header = [str(c or "").strip().lower() for c in next(it)]
        except StopIteration:
            raise HTTPException(400, "文件里没有内容") from None
        for line in it:
            if not any(line):
                continue
            rows.append({
                header[i]: ("" if v is None else str(v))
                for i, v in enumerate(line) if i < len(header)
            })

    if not rows:
        raise HTTPException(400, "没有解析出任何数据行")

    ok, skipped, failed = 0, 0, 0
    for r in rows:
        qid = (r.get("id") or "").strip()
        text = (r.get("question") or "").strip()
        if not text:
            failed += 1
            continue
        if qid and db.get_question(qid):
            skipped += 1
            continue
        try:
            topic_cn = (r.get("topic") or "饮食营养").strip()
            if topic_cn in db.TOPIC_REVERSE:
                topic_cn = db.TOPIC_REVERSE[topic_cn][0]
            db.create_question(
                qid=qid or db.next_question_id(),
                question=text,
                topic_cn=topic_cn,
                qtype=(r.get("qtype") or "kb").strip(),
                ref_points=(r.get("ref_points") or "").strip(),
                batch=(r.get("batch") or "import").strip(),
                difficulty=(r.get("difficulty") or "").strip() or None,
            )
            ok += 1
        except Exception:                     # noqa: BLE001 单行失败不影响其它
            failed += 1

    return {
        "ok": True,
        "imported": ok,
        "skipped": skipped,
        "failed": failed,
        "message": f"导入 {ok} 条，跳过重复 {skipped} 条，失败 {failed} 条",
    }


@app.get("/api/questions/export", tags=["题库"])
def export_questions(
    batch: str | None = None,
    category: str | None = None,
    fmt: str = Query(
        "xlsx",
        alias="format",
        description="导出格式：xlsx（默认）/ csv / jsonl",
    ),
):
    """导出题库。

    format=jsonl 时输出 JSONL（每行一个题目对象），
    与 v3_60 实验用的 questions_v3_60.jsonl 字段保持一致，可直接互相导入。
    """
    _, items = db.list_questions(
        batch=batch, category=category, limit=1000, include_deleted=True
    )

    fields = [
        "id", "batch", "topic", "qtype", "difficulty",
        "question", "ref_points", "status",
    ]

    def _row(q: dict) -> list:
        return [
            q["id"], q["batch"], q["topic_cn"], q["qtype"],
            q["difficulty"] or "", q["question"], q["ref_points"], q["status"],
        ]

    if fmt.lower() == "jsonl":
        lines = []
        for q in items:
            obj = dict(zip(fields, _row(q)))
            obj["is_in_kb"] = 1 if q["status"] else 0
            lines.append(json.dumps(obj, ensure_ascii=False))
        payload = "\n".join(lines) + ("\n" if lines else "")
        return StreamingResponse(
            io.BytesIO(payload.encode("utf-8")),
            media_type="application/x-ndjson; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="questions.jsonl"'
            },
        )

    header = fields
    data = [_row(q) for q in items]

    if fmt.lower() == "csv":
        import csv
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(header)
        w.writerows(data)
        return StreamingResponse(
            io.BytesIO(buf.getvalue().encode("utf-8-sig")),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="questions.csv"'},
        )

    return _make_xlsx([("questions", [header] + data)], "questions")


# ══════════════════════════════════════════════════════════
# 四、模型配置
# ══════════════════════════════════════════════════════════

@app.get("/api/models", response_model=schemas.ModelListResponse, tags=["模型配置"])
def get_models(include_disabled: bool = Query(False)):
    return {"items": db.list_models(include_disabled=include_disabled)}


@app.post("/api/models", response_model=schemas.ModelItem, tags=["模型配置"])
def create_model(req: schemas.ModelCreateRequest):
    if db.get_model(req.model_key):
        raise HTTPException(400, f"模型标识已存在：{req.model_key}")
    try:
        db.create_model(
            model_key=req.model_key,
            display_name=req.display_name,
            provider=req.provider,
            base_url=req.base_url,
            api_key_env=req.api_key_env,
            model_id=req.model_name,
            role=req.role,
            temperature=req.temperature,
            note=req.note,
        )
    except Exception as e:                    # noqa: BLE001
        raise HTTPException(400, f"新建失败：{type(e).__name__}: {e}") from e

    m = db.get_model(req.model_key)
    if m is None:
        raise HTTPException(500, "写入成功但读不回来")
    return m


@app.put("/api/models/{model_key}", response_model=schemas.ModelItem, tags=["模型配置"])
def update_model(model_key: str, req: schemas.ModelUpdateRequest):
    if db.get_model(model_key) is None:
        raise HTTPException(404, f"模型不存在：{model_key}")

    fields = req.model_dump(exclude_none=True)
    # 契约里叫 model_name，库里叫 model_id
    if "model_name" in fields:
        fields["model_id"] = fields.pop("model_name")

    if fields and not db.update_model(model_key, **fields):
        raise HTTPException(400, "没有可更新的字段")

    m = db.get_model(model_key)
    if m is None:
        raise HTTPException(404, f"模型不存在：{model_key}")
    return m


@app.delete("/api/models/{model_key}", response_model=schemas.OkResponse, tags=["模型配置"])
def delete_model(model_key: str):
    """软删除：enabled 置 false，历史结果还能查到模型名。"""
    if not db.disable_model(model_key):
        raise HTTPException(404, f"模型不存在：{model_key}")
    return {"ok": True, "message": f"已停用模型 {model_key}"}


@app.post("/api/models/{model_key}/test", response_model=schemas.ModelTestResponse, tags=["模型配置"])
def test_model(model_key: str):
    m = db.get_model(model_key)
    if m is None:
        raise HTTPException(404, f"模型不存在：{model_key}")

    result = services.ping_model(m)
    db.record_model_test(model_key, result["ok"])
    return result


# ══════════════════════════════════════════════════════════
# 五、提示词版本
# ══════════════════════════════════════════════════════════

@app.get("/api/prompts", response_model=schemas.PromptListResponse, tags=["提示词"])
def get_prompts():
    return {"items": db.list_prompts()}


@app.post("/api/prompts", response_model=schemas.PromptItem, tags=["提示词"])
def create_prompt(req: schemas.PromptCreateRequest):
    pid = db.create_prompt(
        name=req.name,
        version=req.version,
        content=req.content,
        changelog=req.note,
        is_active=req.is_default,
    )
    for p in db.list_prompts():
        if p["id"] == pid:
            return p
    raise HTTPException(500, "写入成功但读不回来")


@app.put("/api/prompts/{pid}", response_model=schemas.PromptItem, tags=["提示词"])
def update_prompt(pid: int, req: schemas.PromptUpdateRequest):
    fields: dict = {}
    if req.version is not None:
        fields["version"] = req.version
    if req.content is not None:
        fields["content"] = req.content
    if req.note is not None:
        fields["changelog"] = req.note
    if req.is_default is not None:
        fields["is_active"] = req.is_default

    if not db.update_prompt(pid, **fields):
        raise HTTPException(404, f"提示词不存在：{pid}")

    for p in db.list_prompts():
        if p["id"] == pid:
            return p
    raise HTTPException(404, f"提示词不存在：{pid}")


# ══════════════════════════════════════════════════════════
# 六、统计
# ══════════════════════════════════════════════════════════

@app.get("/api/stats/overview", response_model=schemas.OverviewResponse, tags=["统计"])
def stats_overview():
    return db.stats_overview()


@app.get("/api/stats/batches", response_model=schemas.BatchListResponse, tags=["统计"])
def get_stat_batches():
    """统计页的批次下拉选项，按题目数倒序。

    第一项就是「不传 batch 时后端会自动选中」的那一批，
    前端可以直接拿它预填下拉框，显示值和实际值永远一致。
    """
    return {"items": db.list_stat_batches()}


@app.get("/api/stats/models", response_model=schemas.ModelStatsResponse, tags=["统计"])
def stats_models(
    experiment_id: str | None = None,
    batch: str | None = Query(
        None,
        description="批次名；'all' 表示全部混算；不传则按题目数自动选一批。"
                    "v3_60 的任务没有 experiment_id，只能用这个参数筛",
    ),
):
    return db.stats_models(experiment_id=experiment_id, batch=batch)


@app.get("/api/stats/categories", response_model=schemas.CategoryStatsResponse, tags=["统计"])
def stats_categories(
    experiment_id: str | None = None,
    batch: str | None = None,
):
    return db.stats_categories(experiment_id=experiment_id, batch=batch)
@app.get("/api/stats/heatmap", tags=["统计"])
def stats_heatmap(
    experiment_id: str | None = None,
    batch: str | None = None,
):
    return db.stats_heatmap(experiment_id=experiment_id, batch=batch)


@app.get("/api/stats/kb", tags=["统计"])
def stats_kb(
    experiment_id: str | None = None,
    batch: str | None = None,
):
    return db.stats_kb(experiment_id=experiment_id, batch=batch)
@app.get("/api/stats/question-matrix", tags=["统计"])
def stats_question_matrix(
    batch: str | None = None,
    rag: int = 1,
):
    """题目 × 模型得分矩阵：每道题在每个模型下的综合分。

    结果分析页用它画「题目得分矩阵」热力图，
    点格子跳 detail.html?question_id=xxx&batch=xxx&rag=1 做单题对比。

    batch 传 "all" 表示跨批次混算；不传则自动选题目数最多的批次。
    不加 response_model，避免为这个页面单独维护一套 schema。
    """
    return db.stats_question_matrix(batch=batch, rag_enabled=rag)

@app.get("/api/stats/quality", tags=["统计"])
def stats_quality(
    batch: str | None = None,
    rag: int = 1,
    high_risk: float = 0.8,
):
    """重复实验的评分一致性：同题同模型多次运行的极差与稳定率。"""
    return db.stats_quality(
        batch=batch,
        rag_enabled=rag,
        high_risk=high_risk,
    )

@app.get("/api/stats/safety", tags=["统计"])
def stats_safety(
    batch: str | None = None,
    rag: int = 1,
    danger_line: float = 2.0,
):
    """安全题的风险分析：安全性均分、危险回答清单、RAG 前后对比。"""
    return db.stats_safety(batch=batch, rag_enabled=rag, danger_line=danger_line)


# ══════════════════════════════════════════════════════════
# 七、回归对比
# ══════════════════════════════════════════════════════════

@app.get(
    "/api/regression/compare",
    response_model=schemas.RegressionCompareResponse,
    tags=["回归对比"],
)
def regression_compare(
    base_id: str = Query(..., description="基线任务"),
    target_id: str = Query(..., description="对比任务"),
):
    if base_id == target_id:
        raise HTTPException(400, "基线任务和对比任务不能是同一个")

    result = db.compare_tasks(base_id, target_id)
    if result is None:
        raise HTTPException(404, f"任务不存在：{base_id} 或 {target_id}")

    if not result["degraded"] and not result["improved"] \
            and result["delta_overall"] is None:
        raise HTTPException(400, "两个任务没有共同的题目，无法对比")

    return result


@app.get("/api/regression/report", tags=["回归对比"])
def regression_report(
    base_id: str = Query(..., description="基线任务"),
    target_id: str = Query(..., description="对比任务"),
    fmt: str = Query("xlsx", alias="format", description="目前支持 xlsx"),
):
    """回归对比导出 xlsx：概览 / 四维对比 / 类别对比 / 退化题 / 安全提示。"""
    if base_id == target_id:
        raise HTTPException(400, "基线任务和对比任务不能是同一个")

    data = db.compare_tasks(base_id, target_id)
    if data is None:
        raise HTTPException(404, f"任务不存在：{base_id} 或 {target_id}")

    if (not data["degraded"] and not data["improved"]
            and data["delta_overall"] is None):
        raise HTTPException(400, "两个任务没有共同的题目，无法对比")

    b, t = data["base"], data["target"]

    overview: list[list] = [
        ["回归对比报告", ""],
        ["基线任务", b.get("task_id")],
        ["基线模型", b.get("model_name") or "-"],
        ["基线综合分", b.get("overall")],
        ["对比任务", t.get("task_id")],
        ["对比模型", t.get("model_name") or "-"],
        ["对比综合分", t.get("overall")],
        ["综合分变化", data.get("delta_overall")],
        ["退化题数", len(data.get("degraded") or [])],
        ["提升题数", len(data.get("improved") or [])],
        ["安全提示数", len(data.get("safety_alerts") or [])],
        ["", ""],
        ["生成时间", datetime.now().isoformat(timespec="seconds")],
    ]

    dim_rows: list[list] = [["维度", "基线", "对比", "变化"]]
    for d in data.get("dimensions") or []:
        dim_rows.append([
            d.get("label") or d.get("key"),
            d.get("base"), d.get("target"), d.get("delta"),
        ])

    cat_rows: list[list] = [["类别", "题数", "基线", "对比", "变化"]]
    for c in data.get("categories") or []:
        cat_rows.append([
            c.get("label") or c.get("category"), c.get("count"),
            c.get("base"), c.get("target"), c.get("delta"),
        ])
    if len(cat_rows) == 1:
        cat_rows.append(["（无）", 0, "", "", ""])

    def _cat_label(key: str | None) -> str:
        """英文 category key → 中文标签，导出给人看的。"""
        pair = db.TOPIC_REVERSE.get(key or "")
        return pair[1] if pair else (key or "")

    deg_rows: list[list] = [[
        "题目ID", "题目", "类别", "安全题", "基线分", "对比分", "变化", "评审理由",
    ]]
    for d in data.get("degraded") or []:
        deg_rows.append([
            d.get("question_id"), d.get("question"), _cat_label(d.get("category")),
            "是" if d.get("safety") else "否",
            d.get("base_score"), d.get("target_score"), d.get("delta"),
            d.get("reason") or "",
        ])
    if len(deg_rows) == 1:
        deg_rows.append(["（无）", "没有分数明显下降的题目", "", "", "", "", "", ""])

    safe_rows: list[list] = [["题目ID", "题目", "基线分", "对比分", "变化"]]
    for d in data.get("safety_alerts") or []:
        safe_rows.append([
            d.get("question_id"), d.get("question"),
            d.get("base_score"), d.get("target_score"), d.get("delta"),
        ])
    if len(safe_rows) == 1:
        safe_rows.append(["（无）", "没有安全题出现分数下降", "", "", ""])

    return _make_xlsx(
        [
            ("概览", overview),
            ("四维对比", dim_rows),
            ("类别对比", cat_rows),
            ("退化题", deg_rows),
            ("安全提示", safe_rows),
        ],
        f"regression_{base_id[:40]}_vs_{target_id[:40]}",
    )


# ══════════════════════════════════════════════════════════
# 八、报告
# ══════════════════════════════════════════════════════════

def _task_category_scores(task_id: str) -> list[dict]:
    """本任务按分类的平均分。只算这一个 task，不混别的任务。"""
    with db.get_conn() as conn:
        rows = conn.execute(
            """SELECT q.topic,
                      ROUND(AVG(r.score_overall), 3) AS score,
                      COUNT(DISTINCT q.id)           AS cnt
               FROM results r JOIN questions q ON q.id = r.question_id
               WHERE r.task_id = ?
               GROUP BY q.topic""",
            (task_id,),
        ).fetchall()
    return [
        {
            "label": db.topic_label(r["topic"]),
            "score": r["score"],
            "count": r["cnt"],
        }
        for r in rows if r["score"] is not None
    ]


def _build_findings(task: dict, overall: float | None) -> list[str]:
    """根据真实数据生成结论句，不编数字。"""
    out: list[str] = []

    if overall is not None:
        out.append(
            f"本任务 {task['model_name'] or '-'} 在 {task['total']} 道题上平均得分 "
            f"{overall:.2f}（满分 5.00），"
            f"RAG {'已启用' if task['use_rag'] else '未启用'}。"
        )

    scored = _task_category_scores(task["task_id"])
    # 只有一个分类时「最好/最弱」是同一句废话，不说
    if len(scored) >= 2:
        best = max(scored, key=lambda c: c["score"])
        worst = min(scored, key=lambda c: c["score"])
        if best["label"] != worst["label"]:
            out.append(
                f"分类表现最好的是「{best['label']}」（{best['score']:.2f}，{best['count']} 题），"
                f"最弱的是「{worst['label']}」（{worst['score']:.2f}，{worst['count']} 题）。"
            )

    # 同模型 off / on 对比。题目规模必须相当，否则 2 题跟 60 题比毫无意义
    sibling = None
    for t in db.list_tasks(limit=200):
        if t["task_id"] == task["task_id"]:
            continue
        if t["model_name"] != task["model_name"]:
            continue
        if t["use_rag"] == task["use_rag"] or t["status"] != "completed":
            continue
        if t["total"] < 5:
            continue
        if abs(t["total"] - task["total"]) > max(2, int(task["total"] * 0.2)):
            continue
        sibling = t
        break

    if sibling is not None and overall is not None and sibling["avg_overall"] is not None:
        delta = round(overall - sibling["avg_overall"], 3)
        direction = "提升" if delta > 0 else ("下降" if delta < 0 else "持平")
        out.append(
            f"与同模型的 RAG{'关' if task['use_rag'] else '开'} 任务相比，"
            f"综合分{direction} {abs(delta):.2f}。"
        )

    return out


def _build_report(task_id: str) -> dict | None:
    """组装单任务报告数据。报告接口和导出接口共用同一份逻辑。"""
    task = db.get_task(task_id)
    if task is None:
        return None

    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT config_json, batch FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
    config = json.loads(row["config_json"] or "{}") if row else {}

    # 四维均值
    with db.get_conn() as conn:
        avg = conn.execute(
            """SELECT
                   ROUND(AVG(score_overall), 3)   AS overall,
                   ROUND(AVG(score_accuracy), 3)  AS accuracy,
                   ROUND(AVG(score_complete), 3)  AS completeness,
                   ROUND(AVG(score_safety), 3)    AS safety,
                   ROUND(AVG(score_relevance), 3) AS relevance
               FROM results WHERE task_id = ?""",
            (task_id,),
        ).fetchone()

    dims = [
        {
            "key":   key,
            "label": label,
            "value": avg[key] if avg else None,
            "note":  note,
        }
        for key, label, note in db.DIMENSIONS
    ]

    run_times = int(config.get("repeat") or 1)
    failed_count = task["failed"] or 0

    findings = _build_findings(task, avg["overall"] if avg else None)

    conclusion = "本任务已完成评测。"
    if avg and avg["overall"] is not None:
        if avg["overall"] >= 4.5:
            conclusion = (
                f"整体表现优秀，四维平均 {avg['overall']:.2f} 分，"
                f"在准确性、安全性和相关性上均达到较高水准。"
            )
        elif avg["overall"] >= 3.5:
            conclusion = (
                f"整体表现良好，四维平均 {avg['overall']:.2f} 分，"
                f"存在部分维度可优化的空间。"
            )
        else:
            conclusion = (
                f"整体表现有待改进，四维平均 {avg['overall']:.2f} 分，"
                f"建议重点检查评分较低的题目。"
            )

    return {
        "task_id": task_id,
        "title": "健身问答大模型评测报告",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "meta": {
            "model_name":     task["model_name"],
            "use_rag":        task["use_rag"],
            "top_k":          config.get("top_k"),
            "prompt_version": task["prompt_version"],
            "scope":          config.get("scope"),
            "question_count": task["total"],
            "run_times":      run_times,
            "started_at":     task["started_at"],
            "finished_at":    task["finished_at"],
        },
        "summary": {
            "overall":        avg["overall"] if avg else None,
            "question_count": task["total"],
            "failed_count":   failed_count,
        },
        "dims":        dims,
        "models":      [],
        "findings":    findings,
        "conclusion":  conclusion,
        "limitations": [
            "评审模型与被测模型可能同源，存在评分偏好",
            f"题库规模 {task['total']} 题，单类样本量偏小",
            "评分依赖大模型主观判断，与人工评分存在偏差",
        ],
    }


@app.get("/api/reports/{task_id}", response_model=schemas.ReportResponse, tags=["报告"])
def get_report(task_id: str):
    data = _build_report(task_id)
    if data is None:
        raise HTTPException(404, f"任务不存在：{task_id}")
    return data


@app.get("/api/reports/{task_id}/export", tags=["报告"])
def export_report(
    task_id: str,
    fmt: str = Query("xlsx", alias="format", description="目前支持 xlsx"),
):
    """导出单任务报告：概览 / 四维得分 / 逐题明细 / 低分题，共 4 个 sheet。

    逐题明细按题目聚合（一题一行），多次运行取均值，评审理由取第一条非空。
    """
    data = _build_report(task_id)
    if data is None:
        raise HTTPException(404, f"任务不存在：{task_id}")

    meta = data["meta"]
    summary = data["summary"]

    overview: list[list] = [
        ["评测报告", ""],
        ["任务编号", data["task_id"]],
        ["被测模型", meta.get("model_name") or "-"],
        ["提示词版本", meta.get("prompt_version") or "-"],
        ["启用知识检索", "是" if meta.get("use_rag") else "否"],
        ["检索条数 top_k", meta.get("top_k") if meta.get("top_k") is not None else "-"],
        ["题量", meta.get("question_count")],
        ["每题重复次数", meta.get("run_times")],
        ["开始时间", meta.get("started_at") or "-"],
        ["结束时间", meta.get("finished_at") or "-"],
        ["失败题数", summary.get("failed_count")],
        ["综合得分", summary.get("overall")],
        ["", ""],
        ["结论", data.get("conclusion") or "-"],
    ]
    for i, line in enumerate(data.get("findings") or [], 1):
        overview.append([f"数据发现 {i}", line])
    overview.append(["", ""])
    overview.append(["报告生成时间", data.get("generated_at") or "-"])

    dim_rows: list[list] = [["维度", "得分", "说明"]]
    for d in data.get("dims") or []:
        dim_rows.append([
            d.get("label") or d.get("key"), d.get("value"), d.get("note") or "",
        ])

    # 逐题明细：一题一行，多次运行取均值。
    # ⚠️ 不走 db.list_results()，那个函数的返回是给前端页面用的契约格式
    #    （分数塞在 review 子对象里、没有 topic/qtype/error），导出要原始列。
    with db.get_conn() as conn:
        raw_rows = conn.execute(
            """SELECT r.question_id, r.run_index,
                      r.score_accuracy, r.score_complete,
                      r.score_safety, r.score_relevance, r.score_overall,
                      r.review_raw, r.latency_ms, r.error,
                      q.question, q.topic, q.qtype
               FROM results r
               JOIN questions q ON q.id = r.question_id
               WHERE r.task_id = ?
               ORDER BY r.question_id, r.run_index""",
            (task_id,),
        ).fetchall()

    by_q: dict[str, list] = {}
    for r in raw_rows:
        by_q.setdefault(r["question_id"], []).append(r)

    detail: list[list] = [[
        "题目ID", "题目", "类别", "题型", "运行次数",
        "准确性", "完整性", "安全性", "相关性", "综合分",
        "评审理由", "平均耗时(ms)", "错误",
    ]]
    low: list[list] = [["题目ID", "题目", "类别", "综合分", "评审理由"]]

    for qid in sorted(by_q):
        runs = by_q[qid]
        first = runs[0]

        def _avg(col: str):
            vals = [r[col] for r in runs if r[col] is not None]
            return round(sum(vals) / len(vals), 2) if vals else None

        lat = [r["latency_ms"] for r in runs if r["latency_ms"]]
        reason = ""
        for r in runs:
            reason = db.review_reason(r["review_raw"])
            if reason:
                break
        err = next((r["error"] for r in runs if r["error"]), "")
        overall_q = _avg("score_overall")

        row = [
            qid, first["question"] or "", first["topic"] or "",
            first["qtype"] or "", len(runs),
            _avg("score_accuracy"), _avg("score_complete"),
            _avg("score_safety"), _avg("score_relevance"), overall_q,
            reason, round(sum(lat) / len(lat)) if lat else "", err or "",
        ]
        detail.append(row)

        if overall_q is not None and overall_q < 3.5:
            low.append([qid, row[1], row[2], overall_q, reason])

    if len(low) == 1:
        low.append(["（无）", "本任务没有综合分低于 3.5 的题目", "", "", ""])

    return _make_xlsx(
        [
            ("概览", overview),
            ("四维得分", dim_rows),
            ("逐题明细", detail),
            ("低分题", low),
        ],
        f"report_{task_id}",
    )


# ══════════════════════════════════════════════════════════
# 九、知识库
# ══════════════════════════════════════════════════════════

@app.get("/api/kb", response_model=schemas.KbListResponse, tags=["知识库"])
def get_kb(
    keyword: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    total, items = db.list_knowledge(keyword=keyword, limit=limit, offset=offset)
    return {"total": total, "items": items}


# ══════════════════════════════════════════════════════════
# 十、静态托管（必须放最后，否则会吃掉所有 /api 路由）
# ══════════════════════════════════════════════════════════

_WEB_DIR = BASE_DIR / "web"
if _WEB_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(_WEB_DIR), html=True), name="web")
