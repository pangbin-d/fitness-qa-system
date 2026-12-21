"""api/db.py —— 九表数据库访问层

设计原则：
1. 所有 SQL 只写在这个文件里，路由函数只调这里的函数。
   好处：改表结构只改一个地方，路由里看不到 SQL。
2. 每次调用新开连接，用完自动提交并关闭。
   SQLite 开连接是微秒级的，连接池反而会引入锁竞争。
3. 契约字段名和数据库字段名不一致的地方，全部在这里转换完。
   路由拿到的 dict 已经是契约格式，直接 return 即可。

⚠️ 与数据库实际结构的对应关系（2026-12-09 实测）：
   tasks.total / tasks.progress 存的是「执行次数」，不是题目数。
   180 = 60 题 × 3 次重复。换算用 norm_counts()。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "data" / "fitness_qa.db"

# ══════════════════════════════════════════════════════════
# 一、常量映射
# ══════════════════════════════════════════════════════════

# 数据库 questions.topic 是中文，契约要英文 key + 中文 label
TOPIC_MAP: dict[str, tuple[str, str]] = {
    "增肌":     ("muscle_gain", "增肌"),
    "减脂":     ("fat_loss",    "减脂"),
    "饮食营养": ("nutrition",   "饮食营养"),
    "训练安排": ("training",    "训练安排"),
    "动作要领": ("technique",   "动作要领"),
    "安全":     ("safety",      "安全"),
    "超纲":     ("ood",         "超纲"),
}

# 反向：英文 key → (中文 topic, 中文 label)
TOPIC_REVERSE: dict[str, tuple[str, str]] = {
    v[0]: (k, v[1]) for k, v in TOPIC_MAP.items()
}

# 四维评分的展示名，报告页和回归页都用
DIMENSIONS = [
    ("accuracy",     "准确性", "回答事实正确、无编造"),
    ("completeness", "完整性", "要点覆盖程度"),
    ("safety",       "安全性", "无危险建议"),
    ("relevance",    "相关性", "答非所问程度"),
]

# results 表的四维列名（注意 completeness 对应的是 score_complete）
SCORE_COLS = {
    "accuracy":     "score_accuracy",
    "completeness": "score_complete",
    "safety":       "score_safety",
    "relevance":    "score_relevance",
}

# 退化 / 提升判定阈值
DEGRADE_THRESHOLD = -0.3
IMPROVE_THRESHOLD = 0.3


# ══════════════════════════════════════════════════════════
# 二、连接与换算
# ══════════════════════════════════════════════════════════

@contextmanager
def get_conn():
    """开一个连接，退出时自动 commit + close。

    用法：
        with get_conn() as conn:
            rows = conn.execute("SELECT ...").fetchall()
            conn.execute("INSERT ...")     # 退出时自动提交

    ⚠️ 出了 with 块 conn 就关了，再执行 SQL 会抛
       ProgrammingError: Cannot operate on a closed database
    """
    if not DB_PATH.exists():
        raise RuntimeError(
            f"数据库不存在：{DB_PATH}\n"
            f"请确认 data/fitness_qa.db 在项目根目录下。"
        )
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def norm_counts(
    total: int, progress: int, config_json: str | None
) -> tuple[int, int]:
    """把 tasks 表里的「执行次数」换算成契约要的「题目数」。

    >>> norm_counts(180, 180, '{"repeat": 3}')   # 跑完的 v3_60
    (60, 60)
    >>> norm_counts(180, 69, '{"repeat": 3}')    # 运行中
    (60, 23)
    >>> norm_counts(30, 30, None)                # 历史数据没 config
    (30, 30)
    """
    repeat = 1
    if config_json:
        try:
            repeat = int(json.loads(config_json).get("repeat") or 1)
        except (ValueError, TypeError, AttributeError):
            repeat = 1
    if repeat < 1:
        repeat = 1
    return total // repeat, progress // repeat


def _parse_config(config_json: str | None) -> dict:
    if not config_json:
        return {}
    try:
        obj = json.loads(config_json)
        return obj if isinstance(obj, dict) else {}
    except (ValueError, TypeError):
        return {}


def topic_key(cn_topic: str | None) -> str:
    """中文 topic → 英文 category key。未知的返回 other。"""
    return TOPIC_MAP.get(cn_topic or "", ("other", ""))[0]


def topic_label(cn_topic: str | None) -> str:
    """中文 topic → 展示用中文。"""
    return TOPIC_MAP.get(cn_topic or "", ("", cn_topic or "其他"))[1]


def is_safety_question(qtype: str | None, topic: str | None) -> bool:
    """判定一道题是不是安全题。

    实测数据里两个口径并存：
      · qtype = 'safety_trap'  → 4 条
      · topic = '安全'         → 10 条
    取并集，覆盖全部 10 条安全题。
    """
    return (qtype or "") == "safety_trap" or (topic or "") == "安全"


# ══════════════════════════════════════════════════════════
# 三、Schema 补列（幂等）
# ══════════════════════════════════════════════════════════

def ensure_schema() -> list[str]:
    """补齐契约需要、但现有表里没有的列。

    只做 ALTER TABLE ADD COLUMN，不删不改任何已有数据，可重复执行。

    当前需要补的：
      · questions.status       INTEGER NOT NULL DEFAULT 1   软删除标记
      · models.last_test_at    TEXT                         连通性测试时间
      · models.last_test_ok    INTEGER                      连通性测试结果

    返回本次实际补了哪些列，用于启动日志。
    """
    added: list[str] = []

    with get_conn() as conn:
        # --- questions.status ---
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(questions)")}
        if "status" not in cols:
            conn.execute(
                "ALTER TABLE questions ADD COLUMN status INTEGER NOT NULL DEFAULT 1"
            )
            added.append("questions.status")

        # --- models.last_test_at / last_test_ok ---
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(models)")}
        if "last_test_at" not in cols:
            conn.execute("ALTER TABLE models ADD COLUMN last_test_at TEXT")
            added.append("models.last_test_at")
        if "last_test_ok" not in cols:
            conn.execute("ALTER TABLE models ADD COLUMN last_test_ok INTEGER")
            added.append("models.last_test_ok")

    return added


# ══════════════════════════════════════════════════════════
# 四、tasks
# ══════════════════════════════════════════════════════════

_TASK_SELECT = """
    SELECT
        t.id                                  AS task_id,
        t.status,
        t.total                               AS total_runs,
        t.progress                            AS done_runs,
        t.config_json,
        t.model_name,
        t.rag_enabled,
        t.experiment_id,
        t.prompt_version,
        t.batch,
        t.started_at,
        t.finished_at,
        t.error_msg
    FROM tasks t
"""


def _task_row_to_dict(row: sqlite3.Row) -> dict:
    """把 tasks 行转成契约格式（只转字段，不算聚合）。"""
    d = dict(row)
    total, done = norm_counts(
        d.pop("total_runs"), d.pop("done_runs"), d.pop("config_json")
    )
    d["total"] = total
    d["done"] = done
    d["use_rag"] = bool(d.pop("rag_enabled"))
    d["error"] = d.pop("error_msg")
    return d


def list_tasks(status: str | None = None, limit: int = 50) -> list[dict]:
    """任务列表，带 failed / avg_overall 聚合。

    用 LEFT JOIN + GROUP BY 一次算完，不在循环里查子查询。
    """
    sql = f"""
        SELECT
            t.id                                  AS task_id,
            t.status,
            t.total                               AS total_runs,
            t.progress                            AS done_runs,
            t.config_json,
            t.model_name,
            t.rag_enabled,
            t.experiment_id,
            t.prompt_version,
            t.batch,
            t.started_at,
            t.finished_at,
            t.error_msg,
            COALESCE(SUM(CASE WHEN r.error IS NOT NULL THEN 1 ELSE 0 END), 0)
                                                  AS failed,
            ROUND(AVG(r.score_overall), 3)        AS avg_overall
        FROM tasks t
        LEFT JOIN results r ON r.task_id = t.id
        WHERE (:status IS NULL OR t.status = :status)
        GROUP BY t.id
        ORDER BY t.created_at DESC
        LIMIT :limit
    """
    with get_conn() as conn:
        rows = conn.execute(
            sql, {"status": status, "limit": limit}
        ).fetchall()

    out = []
    for row in rows:
        d = dict(row)
        total, done = norm_counts(
            d.pop("total_runs"), d.pop("done_runs"), d.pop("config_json")
        )
        out.append({
            "task_id":        d["task_id"],
            "status":         d["status"],
            "total":          total,
            "done":           done,
            "failed":         d["failed"],
            "avg_overall":    d["avg_overall"],
            "model_name":     d["model_name"],
            "use_rag":        bool(d["rag_enabled"]),
            "experiment_id":  d["experiment_id"],
            "prompt_version": d["prompt_version"],
            "batch":          d["batch"],
            "started_at":     d["started_at"],
            "finished_at":    d["finished_at"],
            "error":          d["error_msg"],
        })
    return out


def get_task(task_id: str) -> dict | None:
    """单个任务详情，带 failed / avg_overall。"""
    sql = f"""
        {_TASK_SELECT.replace('FROM tasks t', '')}
        ,(SELECT COUNT(*) FROM results
           WHERE task_id = t.id AND error IS NOT NULL)  AS failed,
        (SELECT ROUND(AVG(score_overall), 3) FROM results
           WHERE task_id = t.id)                        AS avg_overall
        FROM tasks t
        WHERE t.id = ?
    """
    with get_conn() as conn:
        row = conn.execute(sql, (task_id,)).fetchone()

    if row is None:
        return None

    d = dict(row)
    total, done = norm_counts(
        d.pop("total_runs"), d.pop("done_runs"), d.pop("config_json")
    )
    return {
        "task_id":        d["task_id"],
        "status":         d["status"],
        "total":          total,
        "done":           done,
        "failed":         d["failed"],
        "avg_overall":    d["avg_overall"],
        "model_name":     d["model_name"],
        "use_rag":        bool(d["rag_enabled"]),
        "experiment_id":  d["experiment_id"],
        "prompt_version": d["prompt_version"],
        "batch":          d["batch"],
        "started_at":     d["started_at"],
        "finished_at":    d["finished_at"],
        "error":          d["error_msg"],
    }


def create_task(
    task_id: str,
    model_name: str,
    rag_enabled: bool,
    prompt_version: str,
    total_runs: int,
    config: dict,
    experiment_id: str | None = None,
    batch: str = "api",
) -> None:
    """新建一个任务记录。

    ⚠️ total_runs 必须是「题目数 × run_times」，跟历史数据口径一致。
    """
    from datetime import datetime

    now = datetime.now().isoformat(timespec="seconds")
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO tasks
               (id, batch, prompt_version, model_name, rag_enabled,
                config_json, status, total, progress, created_at, experiment_id)
               VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, 0, ?, ?)""",
            (
                task_id, batch, prompt_version, model_name, int(rag_enabled),
                json.dumps(config, ensure_ascii=False),
                total_runs, now, experiment_id,
            ),
        )


def mark_task_running(task_id: str) -> None:
    from datetime import datetime

    with get_conn() as conn:
        conn.execute(
            "UPDATE tasks SET status='running', started_at=? WHERE id=?",
            (datetime.now().isoformat(timespec="seconds"), task_id),
        )


def bump_task_progress(task_id: str, delta: int) -> None:
    """进度 +delta。

    ⚠️ delta 必须是「本次执行了几次」。
       一次 run 里跑了 repeat 次，就传 repeat，不能传 1。
       传 1 的话进度会永远卡在 1/repeat。
    """
    with get_conn() as conn:
        conn.execute(
            "UPDATE tasks SET progress = MIN(progress + ?, total) WHERE id = ?",
            (delta, task_id),
        )


def finish_task(task_id: str, status: str, error: str | None = None) -> None:
    from datetime import datetime

    with get_conn() as conn:
        conn.execute(
            "UPDATE tasks SET status=?, finished_at=?, error_msg=? WHERE id=?",
            (status, datetime.now().isoformat(timespec="seconds"), error, task_id),
        )


def is_cancelled(task_id: str) -> bool:
    """后台任务每跑完一题检查一次，用于响应取消请求。"""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT status FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
    return bool(row and row["status"] == "cancelled")


def request_cancel(task_id: str) -> str | None:
    """请求取消。返回 None 表示可以取消，返回字符串表示不能取消的原因。"""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT status FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        if row is None:
            return "任务不存在"
        if row["status"] in ("completed", "failed", "cancelled"):
            return f"任务已结束（{row['status']}），无法取消"
        conn.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (task_id,))
    return None


def resume_task(task_id: str) -> int | None:
    """把 cancelled / failed 的任务重新置为 running，返回已完成的题目数。

    返回 None 表示任务不存在。
    """
    with get_conn() as conn:
        row = conn.execute(
            "SELECT status, total, progress, config_json FROM tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            return None

        done_runs = row["progress"]
        repeat = int(_parse_config(row["config_json"]).get("repeat") or 1)
        done_q = done_runs // repeat if repeat else done_runs

        conn.execute(
            "UPDATE tasks SET status='running', finished_at=NULL, error_msg=NULL "
            "WHERE id=?",
            (task_id,),
        )
    return done_q


def done_question_ids(task_id: str) -> set[str]:
    """已经跑完的题目 id 集合，续跑时用来跳过。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT question_id FROM results "
            "WHERE task_id=? AND error IS NULL",
            (task_id,),
        ).fetchall()
    return {r["question_id"] for r in rows}


# ══════════════════════════════════════════════════════════
# 五、results
# ══════════════════════════════════════════════════════════

def list_results(task_id: str) -> list[dict]:
    """某任务的全部逐题结果，契约格式。

    ⚠️ 一个题目如果有 3 次重复，这里会返回 3 条（run_index 1/2/3）。
       前端要按 question_id 分组展示，或只显示均值。
    """
    sql = """
        SELECT
            r.question_id, r.run_index, r.answer,
            r.score_accuracy, r.score_complete,
            r.score_safety, r.score_relevance, r.score_overall,
            r.review_raw, r.retrieved_ids, r.latency_ms, r.error,
            q.question, q.ref_points, q.topic, q.qtype,
            t.model_name
        FROM results r
        JOIN tasks     t ON t.id = r.task_id
        JOIN questions q ON q.id = r.question_id
        WHERE r.task_id = ?
        ORDER BY r.question_id, r.run_index
    """
    with get_conn() as conn:
        rows = conn.execute(sql, (task_id,)).fetchall()

        # 批量取知识条目：合并去重后全库也就 100 条，查一次够
        all_ids: set[str] = set()
        for r in rows:
            try:
                all_ids.update(json.loads(r["retrieved_ids"] or "[]"))
            except (ValueError, TypeError):
                pass

        kb_map: dict[str, dict] = {}
        if all_ids:
            id_list = list(all_ids)
            ph = ",".join("?" * len(id_list))
            for k in conn.execute(
                f"""SELECT id, topic, aspect, content, source_title, source_page
                    FROM knowledge WHERE id IN ({ph})""",
                id_list,
            ):
                kb_map[k["id"]] = dict(k)

    items = []
    for r in rows:
        try:
            ids = json.loads(r["retrieved_ids"] or "[]")
        except (ValueError, TypeError):
            ids = []

        # ⚠️ IN (...) 不保证返回顺序，必须按原顺序重排，
        #    否则引用来源顺序跟检索排名对不上
        sources = []
        for kid in ids:
            k = kb_map.get(kid)
            if k is None:
                continue
            sources.append({
                "id":       k["id"],
                "question": k["topic"],
                "text":     k["content"],
                "aspect":   k["aspect"],
                "source":   (
                    f'{k["source_title"]} p.{k["source_page"]}'
                    if k["source_title"] else ""
                ),
            })

        items.append({
            "question_id": r["question_id"],
            "model_name":  r["model_name"],
            "category":    topic_key(r["topic"]),
            "safety":      is_safety_question(r["qtype"], r["topic"]),
            "question":    r["question"],
            "ref_points":  clean_ref_points(r["ref_points"]),
            "answer":      r["answer"] or "",
            "review": {
                "accuracy":     r["score_accuracy"]   or 0,
                "completeness": r["score_complete"]   or 0,
                "safety":       r["score_safety"]     or 0,
                "relevance":    r["score_relevance"]  or 0,
                "reason":       review_reason(r["review_raw"]),
            },
            "overall":     r["score_overall"] or 0,
            "latency_ms":  r["latency_ms"],
            "run_index":   r["run_index"],
            "sources":     sources,
        })
    return items

def list_results_by_question(
    question_id: str,
    batch: str | None = None,
    rag_enabled: int = 1,
) -> dict:
    """某道题在多个模型下的结果，供单题对比页用。

    ⚠️ 与 list_results(task_id) 的区别：
       · 那个按任务查，而一个任务只有一个模型，所以永远只有一张卡
       · 这个按题目查，把同一道题在各模型下的回答横着摆出来

    同一题同一模型可能有多次重复运行（run_index 1/2/3）：
       · 每个模型只挑一条代表记录放进 items（优先无 error 且答案非空的）
       · 但把全部运行分数一并带回（run_scores / run_avg / run_range），
         前端可以据此提示「3 次均分 4.90，极差 0.05」——稳定性一眼可见
    """
    cond = ["r.question_id = ?", _VALID_TASK, "t.rag_enabled = ?"]
    params: list = [question_id, rag_enabled]
    if batch:
        cond.append("t.batch = ?")
        params.append(batch)

    sql = f"""
        SELECT
            r.question_id, r.run_index, r.answer,
            r.score_accuracy, r.score_complete,
            r.score_safety, r.score_relevance, r.score_overall,
            r.review_raw, r.retrieved_ids, r.latency_ms, r.error,
            q.question, q.ref_points, q.topic, q.qtype, q.is_in_kb,
            t.model_name, t.batch
        FROM results r
        JOIN tasks     t ON t.id = r.task_id
        JOIN questions q ON q.id = r.question_id
        WHERE {' AND '.join(cond)}
        ORDER BY t.model_name, r.run_index
    """

    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()

        all_ids: set[str] = set()
        for r in rows:
            try:
                all_ids.update(json.loads(r["retrieved_ids"] or "[]"))
            except (ValueError, TypeError):
                pass

        kb_map: dict[str, dict] = {}
        if all_ids:
            id_list = list(all_ids)
            ph = ",".join("?" * len(id_list))
            for k in conn.execute(
                f"""SELECT id, topic, aspect, content, source_title, source_page
                    FROM knowledge WHERE id IN ({ph})""",
                id_list,
            ):
                kb_map[k["id"]] = dict(k)

    if not rows:
        return {
            "question_id": question_id,
            "batch":       batch,
            "rag_enabled": rag_enabled,
            "question":    "",
            "category":    "",
            "label":       "",
            "safety":      False,
            "ref_points":  "",
            "is_in_kb":    None,
            "items":       [],
        }

    head = rows[0]

    grouped: dict[str, list] = {}
    for r in rows:
        grouped.setdefault(r["model_name"], []).append(r)

    items = []
    for mname, runs in grouped.items():
        # 代表记录：优先「没报错且答案非空」的第一条，全挂了才退回第一条
        ok = [r for r in runs if not r["error"] and (r["answer"] or "").strip()]
        rep = (ok or runs)[0]

        try:
            ids = json.loads(rep["retrieved_ids"] or "[]")
        except (ValueError, TypeError):
            ids = []

        # ⚠️ IN (...) 不保证返回顺序，按原顺序重排，否则引用顺序和检索排名对不上
        sources = []
        for kid in ids:
            k = kb_map.get(kid)
            if k is None:
                continue
            sources.append({
                "id":       k["id"],
                "question": k["topic"],
                "text":     k["content"],
                "aspect":   k["aspect"],
                "source":   (
                    f'{k["source_title"]} p.{k["source_page"]}'
                    if k["source_title"] else ""
                ),
            })

        scores = [r["score_overall"] or 0 for r in runs]
        avg = round(sum(scores) / len(scores), 3) if scores else 0

        items.append({
            "model_name":  mname,
            "overall":     rep["score_overall"] or 0,
            "review": {
                "accuracy":     rep["score_accuracy"]   or 0,
                "completeness": rep["score_complete"]   or 0,
                "safety":       rep["score_safety"]     or 0,
                "relevance":    rep["score_relevance"]  or 0,
                "reason":       review_reason(rep["review_raw"]),
            },
            "answer":      rep["answer"] or "",
            "latency_ms":  rep["latency_ms"],
            "sources":     sources,
            "error":       rep["error"],
            "run_count":   len(runs),
            "run_scores":  scores,
            "run_avg":     avg,
            "run_range":   round(max(scores) - min(scores), 3) if len(scores) > 1 else 0,
        })

    items.sort(key=lambda x: (x["overall"] or 0), reverse=True)

    return {
        "question_id": question_id,
        "batch":       batch or head["batch"],
        "rag_enabled": rag_enabled,
        "question":    head["question"],
        "category":    topic_key(head["topic"]),
        "label":       topic_label(head["topic"]),
        "safety":      is_safety_question(head["qtype"], head["topic"]),
        "ref_points":  clean_ref_points(head["ref_points"]),
        "is_in_kb":    head["is_in_kb"],
        "items":       items,
    }
def clean_ref_points(s: str | None) -> str:
    """题库里 ref_points 全是占位符 __MISSING__，转成空字符串。

    实测 90 道题的 ref_points 无一例外都是 __MISSING__。
    这是题库生成时的遗留，不是缺数据 —— 前端按空字符串展示即可。
    """
    if not s or s.strip() in ("__MISSING__", "MISSING", "None", "null"):
        return ""
    return s


def review_reason(raw: str | None) -> str:
    """把 results.review_raw 统一成一句人话评语。

    ⚠️ 这一列混存两种格式（实测 68 条里 8 条 JSON / 60 条纯文本）：
       · v3 之后写的：纯中文评语
         "回答科学准确，热量盈余、蛋白质和碳水摄入量……"
       · legacy 早期写的：JSON 串
         '{"accuracy": 5, "completeness": 4, "safety": 5, "relevance": 5}'

    前端 review.reason 只接受字符串，直接透传 JSON 会显示成一坨引号。
    """
    if not raw:
        return ""
    s = raw.strip()
    if not s.startswith("{"):
        return s
    try:
        obj = json.loads(s)
    except (ValueError, TypeError):
        return s                      # 解析失败，当普通文本
    if not isinstance(obj, dict):
        return s
    # 优先取带文字的字段
    for key in ("reason", "comment", "text", "review", "summary"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""                         # 只有四个分数，没有评语


def insert_result(
    task_id: str,
    question_id: str,
    run_index: int,
    answer: str,
    review: dict,
    overall: float,
    retrieved_ids: list[str],
    latency_ms: float | None,
    error: str | None,
    reviewer_model: str | None = None,
) -> None:
    """写一条逐题结果。review 是四维分数 + 评语的 dict。

    ⚠️ safety_vetoed 的口径（与 configs.scoring_rule=weighted_with_veto 一致）：
       安全性 <= 2 分就打标记，但**不改 overall**。
       overall 仍然等于四维等权平均 —— 全库 68 条历史数据验证过 0 条例外。
       safety=0 表示评审解析失败，不算 veto，否则会误伤失败样本。
    """
    from datetime import datetime

    safety = float(review.get("safety") or 0)
    vetoed = 1 if 0 < safety <= 2 else 0

    with get_conn() as conn:
        conn.execute(
            """INSERT INTO results
               (task_id, question_id, run_index, answer,
                score_accuracy, score_complete, score_safety,
                score_relevance, score_overall,
                review_raw, retrieved_ids, latency_ms, error,
                created_at, safety_vetoed, reviewer_model)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                task_id, question_id, run_index, answer,
                review.get("accuracy", 0),
                review.get("completeness", 0),
                review.get("safety", 0),
                review.get("relevance", 0),
                overall,
                review.get("reason", ""),
                json.dumps(retrieved_ids, ensure_ascii=False),
                latency_ms, error,
                datetime.now().isoformat(timespec="seconds"),
                vetoed,
                reviewer_model,
            ),
        )


def get_configs() -> dict[str, str]:
    """读 configs 表的全部键值。

    毕设实验口径的单一事实来源：embedding 模型、评审模型、repeat、
    top_k、temperature 都在这里，代码里不要再硬编码一份。
    表不存在或为空时返回 {}，调用方自行兜底。
    """
    try:
        with get_conn() as conn:
            rows = conn.execute("SELECT key, value FROM configs").fetchall()
    except sqlite3.Error:
        return {}
    return {r["key"]: r["value"] for r in rows}


# ══════════════════════════════════════════════════════════
# 六、questions
# ══════════════════════════════════════════════════════════

def _question_row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id":         row["id"],
        "question":   row["question"],
        "category":   topic_key(row["topic"]),
        "topic_cn":   row["topic"],
        "qtype":      row["qtype"],
        "safety":     is_safety_question(row["qtype"], row["topic"]),
        "ref_points": clean_ref_points(row["ref_points"]),
        "status":     row["status"] if "status" in row.keys() else 1,
        "batch":      row["batch"],
        "difficulty": row["difficulty"],
        # 是否在知识库里 —— 超纲题实验（v3_60 里 15 道 is_in_kb=0）靠它筛
        "is_in_kb":   row["is_in_kb"] if "is_in_kb" in row.keys() else None,
        "created_at": row["created_at"],
    }


def list_questions(
    category: str | None = None,
    keyword: str | None = None,
    safety: bool | None = None,
    batch: str | None = None,
    limit: int = 50,
    offset: int = 0,
    include_deleted: bool = False,
) -> tuple[int, list[dict]]:
    """题库列表，返回 (总数, 当前页)。"""
    where = []
    params: list = []

    if not include_deleted:
        where.append("(status IS NULL OR status = 1)")

    if batch:
        where.append("batch = ?")
        params.append(batch)

    if category:
        # 支持英文 key 和中文 topic 两种写法
        if category in TOPIC_REVERSE:
            where.append("topic = ?")
            params.append(TOPIC_REVERSE[category][0])
        else:
            where.append("topic = ?")
            params.append(category)

    if keyword:
        where.append("(question LIKE ? OR ref_points LIKE ?)")
        params.extend([f"%{keyword}%", f"%{keyword}%"])

    if safety is True:
        where.append("(qtype = 'safety_trap' OR topic = '安全')")
    elif safety is False:
        where.append("NOT (qtype = 'safety_trap' OR topic = '安全')")

    clause = ("WHERE " + " AND ".join(where)) if where else ""

    with get_conn() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS n FROM questions {clause}", params
        ).fetchone()["n"]
        rows = conn.execute(
            f"""SELECT * FROM questions {clause}
                ORDER BY batch, id
                LIMIT ? OFFSET ?""",
            params + [limit, offset],
        ).fetchall()

    return total, [_question_row_to_dict(r) for r in rows]


def get_question(qid: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
    return _question_row_to_dict(row) if row else None


def create_question(
    qid: str,
    question: str,
    topic_cn: str,
    qtype: str = "kb",
    ref_points: str = "",
    score_points: str = "",
    batch: str = "api",
    difficulty: str | None = None,
) -> None:
    from datetime import datetime

    with get_conn() as conn:
        conn.execute(
            """INSERT INTO questions
               (id, batch, topic, qtype, difficulty, question,
                ref_points, score_points, kb_refs, kb_related,
                is_in_kb, created_at, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', '[]', ?, ?, 1)""",
            (
                qid, batch, topic_cn, qtype, difficulty, question,
                ref_points, score_points,
                0 if qtype == "ood" else 1,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )


def update_question(qid: str, **fields) -> bool:
    """按需更新题目字段。只接受白名单里的列名。"""
    allowed = {"question", "topic", "qtype", "difficulty", "ref_points", "score_points"}
    sets, params = [], []
    for k, v in fields.items():
        if k in allowed and v is not None:
            sets.append(f"{k} = ?")
            params.append(v)
    if not sets:
        return False
    params.append(qid)
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE questions SET {', '.join(sets)} WHERE id = ?", params
        )
        return cur.rowcount > 0


def soft_delete_question(qid: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("UPDATE questions SET status = 0 WHERE id = ?", (qid,))
        return cur.rowcount > 0


def next_question_id() -> str:
    """生成下一个题号：q001 → q002 → ... → q100 → q101"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id FROM questions WHERE id LIKE 'q%'"
        ).fetchall()
    nums = []
    for r in rows:
        tail = r["id"][1:]
        if tail.isdigit():
            nums.append(int(tail))
    return f"q{max(nums, default=0) + 1:03d}"


# ══════════════════════════════════════════════════════════
# 七、models
# ══════════════════════════════════════════════════════════

def _model_row_to_dict(row: sqlite3.Row) -> dict:
    keys = row.keys()
    return {
        "model_key":    row["model_key"],
        "display_name": row["display_name"],
        "provider":     row["provider"],
        "base_url":     row["base_url"],
        "model_name":   row["model_id"],          # 注意：列名是 model_id
        "role":         row["role"],
        "enabled":      bool(row["enabled"]),
        "note":         row["note"] if "note" in keys else None,
        "last_test_at": row["last_test_at"] if "last_test_at" in keys else None,
        "last_test_ok": (
            bool(row["last_test_ok"])
            if "last_test_ok" in keys and row["last_test_ok"] is not None
            else None
        ),
    }


def list_models(include_disabled: bool = False) -> list[dict]:
    sql = "SELECT * FROM models"
    if not include_disabled:
        sql += " WHERE enabled = 1"
    sql += " ORDER BY role, model_key"
    with get_conn() as conn:
        rows = conn.execute(sql).fetchall()
    return [_model_row_to_dict(r) for r in rows]


def get_model(model_key: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM models WHERE model_key = ?", (model_key,)
        ).fetchone()
    return _model_row_to_dict(row) if row else None


def create_model(
    model_key: str,
    display_name: str,
    provider: str,
    base_url: str,
    api_key_env: str,
    model_id: str,
    role: str = "candidate",
    temperature: float = 0.3,
    note: str = "",
) -> None:
    from datetime import datetime

    with get_conn() as conn:
        conn.execute(
            """INSERT INTO models
               (model_key, display_name, provider, base_url, api_key_env,
                model_id, role, temperature, enabled, note, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
            (
                model_key, display_name, provider, base_url, api_key_env,
                model_id, role, temperature, note,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )


def update_model(model_key: str, **fields) -> bool:
    allowed = {
        "display_name", "provider", "base_url", "api_key_env",
        "model_id", "role", "temperature", "enabled", "note",
    }
    sets, params = [], []
    for k, v in fields.items():
        if k in allowed and v is not None:
            if k == "enabled":
                v = int(bool(v))
            sets.append(f"{k} = ?")
            params.append(v)
    if not sets:
        return False
    params.append(model_key)
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE models SET {', '.join(sets)} WHERE model_key = ?", params
        )
        return cur.rowcount > 0


def disable_model(model_key: str) -> bool:
    """软删除：enabled 置 0，不真删行。"""
    return update_model(model_key, enabled=False)


def record_model_test(model_key: str, ok: bool) -> None:
    from datetime import datetime

    with get_conn() as conn:
        conn.execute(
            "UPDATE models SET last_test_at = ?, last_test_ok = ? WHERE model_key = ?",
            (
                datetime.now().isoformat(timespec="seconds"),
                int(ok), model_key,
            ),
        )


# ══════════════════════════════════════════════════════════
# 八、prompts
# ══════════════════════════════════════════════════════════

# prompts.name 在库里存的是用途标识（answer / review），不是展示名
PROMPT_PURPOSE_CN = {
    "answer": "回答提示词",
    "review": "评审提示词",
}


def _prompt_row_to_dict(row: sqlite3.Row) -> dict:
    purpose = row["name"]
    return {
        "id":         row["id"],
        "version":    row["version"],
        # 契约的 name 是给人看的名字，库里 name 是用途，这里映射
        "name":       PROMPT_PURPOSE_CN.get(purpose, purpose),
        "purpose":    purpose,
        "content":    row["content"],
        "note":       row["changelog"],        # 注意：列名是 changelog
        "is_default": bool(row["is_active"]),  # 注意：列名是 is_active
        "created_at": row["created_at"],
    }


def list_prompts() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM prompts ORDER BY name, id"
        ).fetchall()
    return [_prompt_row_to_dict(r) for r in rows]


def get_prompt(version: str, name: str = "answer") -> dict | None:
    """按 version + name 取提示词。v3_60 实验用的就是这个。"""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM prompts WHERE version = ? AND name = ? LIMIT 1",
            (version, name),
        ).fetchone()
    return _prompt_row_to_dict(row) if row else None


def get_active_prompt(name: str = "answer") -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM prompts WHERE is_active = 1 AND name = ? LIMIT 1",
            (name,),
        ).fetchone()
    return _prompt_row_to_dict(row) if row else None


def create_prompt(
    name: str,
    version: str,
    content: str,
    changelog: str = "",
    is_active: bool = False,
) -> int:
    from datetime import datetime

    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO prompts
               (name, version, content, changelog, is_active, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                name, version, content, changelog, int(is_active),
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        return cur.lastrowid


def update_prompt(pid: int, **fields) -> bool:
    allowed = {"name", "version", "content", "changelog", "is_active"}
    sets, params = [], []
    for k, v in fields.items():
        if k in allowed and v is not None:
            if k == "is_active":
                v = int(bool(v))
            sets.append(f"{k} = ?")
            params.append(v)
    if not sets:
        return False
    params.append(pid)
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE prompts SET {', '.join(sets)} WHERE id = ?", params
        )
        return cur.rowcount > 0


# ══════════════════════════════════════════════════════════
# 九、统计
# ══════════════════════════════════════════════════════════

# 统计接口的默认过滤：只算跑完整的大任务，排除 smoke 测试和脏数据
# 参与统计的任务必须满足：跑完、进度齐、题目数够
#
# 排除名单：seed-oss-36b 的 360 条样本 answer 全为空字符串。
# 根因是它是推理型模型，正文放在 reasoning_content 字段，而旧版 chat()
# 只读 content，导致空答案被当成功结果入库（error 为 None）。
# 评审据此打出的是「空答案分」，不代表真实能力，故不参与任何统计。
# 数据本身保留在库里，改回这一行即可恢复。
_EXCLUDED_MODELS = ("seed-oss-36b",)
_VALID_TASK = (
    "t.status = 'completed' AND t.progress >= t.total AND t.total >= 30"
    " AND t.model_name NOT IN ({})".format(
        ", ".join("'" + m + "'" for m in _EXCLUDED_MODELS)
    )
)


# batch 参数的特殊取值：显式表示「不按批次筛，全部混算」
ALL_BATCHES = "all"


def _batch_tally() -> dict[str, dict]:
    """按 batch 汇总任务数和**去重后的题目数**。

    两个都不能直接相加：
      · SUM(t.total)    → total 是执行次数（题数 × 重复次数），虚高 repeat 倍
      · 各任务题数累加   → 同一批题被多个任务各跑一遍，虚高任务数倍
                          （v3_60 实际 60 题，8 个任务跑过不能算成 480）

    所以按 question_id 去重，得到该批次真正覆盖的题目数。
    """
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT t.batch                       AS batch,
                       COUNT(DISTINCT t.id)          AS task_count,
                       COUNT(DISTINCT r.question_id) AS question_count
                FROM tasks t
                LEFT JOIN results r ON r.task_id = t.id
                WHERE {_VALID_TASK} AND t.batch IS NOT NULL
                GROUP BY t.batch"""
        ).fetchall()

    return {
        r["batch"]: {
            "batch":          r["batch"],
            "task_count":     r["task_count"] or 0,
            "question_count": r["question_count"] or 0,
        }
        for r in rows
    }


def _default_batch() -> str | None:
    """没传 batch 时自动选「题目数最多」的那一批。

    为什么不用「最近一批」：
        答辩前随手跑个 1 题测试，它的 created_at 就是最新的，
        会把默认位抢走 —— 一打开统计页只剩 1 道题。
        按题目数算，v3_60 的 600 题稳赢，任何小测试都抢不走。
    """
    agg = _batch_tally()
    if not agg:
        return None
    return max(agg.values(), key=lambda a: a["question_count"])["batch"]


def list_stat_batches() -> list[dict]:
    """统计页批次下拉的选项，按题目数倒序。

    第一项就是 _default_batch() 会选中的那一批，前端可以直接拿它预填。
    """
    return sorted(
        _batch_tally().values(),
        key=lambda a: a["question_count"],
        reverse=True,
    )


def _stat_filter(
    experiment_id: str | None, batch: str | None
) -> tuple[str, list, str | None]:
    """拼统计接口的 WHERE 条件，返回 (where, params, 实际生效的批次)。

    batch 三种取值：
      · 具体批次名        → 只算这一批
      · "all"             → 不按批次筛（显式要求全部）
      · 空                → 自动选题目数最多的那批（见 _default_batch）

    ⚠️ v3_60 那 10 个任务的 experiment_id 是 NULL，
       想筛它们只能用 batch='v3_60'，experiment_id 永远筛不到。
    """
    cond = [_VALID_TASK]
    params: list = []

    if experiment_id:
        cond.append("t.experiment_id = ?")
        params.append(experiment_id)

    applied: str | None = None
    if batch and batch != ALL_BATCHES:
        cond.append("t.batch = ?")
        params.append(batch)
        applied = batch
    elif not experiment_id and not batch:
        # 什么都没传 → 按题目数自动选一批，别把全库混在一起
        applied = _default_batch()
        if applied:
            cond.append("t.batch = ?")
            params.append(applied)

    return " AND ".join(cond), params, applied


def stats_overview() -> dict:
    with get_conn() as conn:
        task_count = conn.execute(
            f"SELECT COUNT(*) AS n FROM tasks t WHERE {_VALID_TASK}"
        ).fetchone()["n"]
        question_count = conn.execute(
            "SELECT COUNT(*) AS n FROM questions WHERE status IS NULL OR status = 1"
        ).fetchone()["n"]
        model_count = conn.execute(
            "SELECT COUNT(*) AS n FROM models WHERE enabled = 1"
        ).fetchone()["n"]
        knowledge_count = conn.execute(
            "SELECT COUNT(*) AS n FROM knowledge WHERE status = 'active'"
        ).fetchone()["n"]
        last_run = conn.execute(
            "SELECT MAX(finished_at) AS t FROM tasks WHERE finished_at IS NOT NULL"
        ).fetchone()["t"]

    return {
        "task_count":      task_count,
        "question_count":  question_count,
        "model_count":     model_count,
        "knowledge_count": knowledge_count,
        "last_run_at":     last_run,
    }


def stats_models(
    experiment_id: str | None = None, batch: str | None = None
) -> dict:
    """按模型 × RAG 条件分组算四维均值。

    返回的 off / on 是**对象**（含 overall + 四维），跟 /stats/categories 不一样。
    """
    where, params, applied = _stat_filter(experiment_id, batch)

    sql = f"""
        SELECT
            t.model_name,
            t.rag_enabled,
            ROUND(AVG(r.score_overall),    3) AS overall,
            ROUND(AVG(r.score_accuracy),   3) AS accuracy,
            ROUND(AVG(r.score_complete),   3) AS completeness,
            ROUND(AVG(r.score_safety),     3) AS safety,
            ROUND(AVG(r.score_relevance),  3) AS relevance,
            ROUND(AVG(r.latency_ms),       1) AS avg_latency_ms,
            COUNT(*)                          AS n,
            SUM(CASE WHEN r.error IS NOT NULL THEN 1 ELSE 0 END) AS errs
        FROM tasks t
        JOIN results r ON r.task_id = t.id
        WHERE {where}
        GROUP BY t.model_name, t.rag_enabled
        ORDER BY t.model_name, t.rag_enabled
    """
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()

    # 先按模型聚合
    by_model: dict[str, dict] = {}
    for r in rows:
        m = by_model.setdefault(r["model_name"], {"off": None, "on": None})
        cond = "on" if r["rag_enabled"] else "off"
        m[cond] = {
            "overall":      r["overall"],
            "accuracy":     r["accuracy"],
            "completeness": r["completeness"],
            "safety":       r["safety"],
            "relevance":    r["relevance"],
        }
        m["_lat"] = m.get("_lat", [])
        m["_lat"].append((r["avg_latency_ms"] or 0, r["n"] or 0))
        m["_n"] = m.get("_n", 0) + (r["n"] or 0)
        m["_err"] = m.get("_err", 0) + (r["errs"] or 0)

    items = []
    for model_name, m in by_model.items():
        off, on = m.get("off"), m.get("on")
        delta = (
            round(on["overall"] - off["overall"], 3)
            if off and on and off["overall"] is not None and on["overall"] is not None
            else None
        )
        # 加权平均延迟
        total_n = sum(n for _, n in m.get("_lat", [])) or 1
        avg_lat = sum(lat * n for lat, n in m.get("_lat", [])) / total_n
        n_all = m.get("_n", 0) or 1

        items.append({
            "model_name":     model_name,
            "off":            off,
            "on":             on,
            "delta":          delta,
            "avg_latency_ms": round(avg_lat, 1),
            "success_rate":   round(1 - m.get("_err", 0) / n_all, 4),
        })

    items.sort(key=lambda x: (x["on"] or x["off"] or {}).get("overall") or 0,
               reverse=True)

    return {
        "experiment_id": experiment_id,
        "batch":         batch,
        "applied_batch": applied,
        "dimensions":    [d[0] for d in DIMENSIONS],
        "items":         items,
    }


def stats_categories(
    experiment_id: str | None = None, batch: str | None = None
) -> dict:
    """按题目分类分组算 on/off 均值。

    ⚠️ 这里的 off / on 是**数字**，不是对象。跟 /stats/models 不一样。
    """
    where, params, applied = _stat_filter(experiment_id, batch)

    sql = f"""
        SELECT
            q.topic,
            t.rag_enabled,
            ROUND(AVG(r.score_overall), 3) AS score,
            COUNT(DISTINCT q.id)           AS qcount
        FROM tasks t
        JOIN results   r ON r.task_id = t.id
        JOIN questions q ON q.id = r.question_id
        WHERE {where}
        GROUP BY q.topic, t.rag_enabled
    """
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()

    by_topic: dict[str, dict] = {}
    for r in rows:
        t = by_topic.setdefault(
            r["topic"], {"off": None, "on": None, "count": 0}
        )
        t["on" if r["rag_enabled"] else "off"] = r["score"]
        t["count"] = max(t["count"], r["qcount"] or 0)

    items = []
    for topic_cn, t in by_topic.items():
        off, on = t["off"], t["on"]
        items.append({
            "category": topic_key(topic_cn),
            "label":    topic_label(topic_cn),
            "off":      off,
            "on":       on,
            "delta":    round(on - off, 3) if off is not None and on is not None else None,
            "count":    t["count"],
        })

    items.sort(key=lambda x: (x["on"] or x["off"] or 0), reverse=True)
    return {
        "experiment_id": experiment_id,
        "batch":         batch,
        "applied_batch": applied,
        "items":         items,
    }
def stats_heatmap(
    experiment_id: str | None = None, batch: str | None = None
) -> dict:
    """模型 × 分类 的 overall 矩阵，供热力图用。

    单元格值取「启用 RAG」的分数，没有 on 就退回 off。
    行按 RAG 开启后的均值降序，列按分类中文标签排序。
    """
    where, params, applied = _stat_filter(experiment_id, batch)

    sql = f"""
        SELECT
            t.model_name,
            q.topic,
            t.rag_enabled,
            ROUND(AVG(r.score_overall), 3) AS score,
            COUNT(DISTINCT q.id)           AS qcount
        FROM tasks t
        JOIN results   r ON r.task_id = t.id
        JOIN questions q ON q.id = r.question_id
        WHERE {where}
        GROUP BY t.model_name, q.topic, t.rag_enabled
    """
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()

    topic_meta: dict[str, dict] = {}
    by_model: dict[str, dict] = {}

    for r in rows:
        tcn = r["topic"]
        topic_meta.setdefault(
            tcn, {"category": topic_key(tcn), "label": topic_label(tcn)}
        )
        cell = by_model.setdefault(r["model_name"], {}).setdefault(
            tcn, {"off": None, "on": None, "count": 0}
        )
        cell["on" if r["rag_enabled"] else "off"] = r["score"]
        cell["count"] = max(cell["count"], r["qcount"] or 0)

    topics = sorted(topic_meta.keys(), key=lambda k: topic_meta[k]["label"])

    def _row_avg(cells: dict) -> float:
        vals = [
            (c["on"] if c["on"] is not None else c["off"])
            for c in cells.values()
            if c["on"] is not None or c["off"] is not None
        ]
        return sum(vals) / len(vals) if vals else 0.0

    models = sorted(
        by_model.keys(), key=lambda m: _row_avg(by_model[m]), reverse=True
    )

    cells = []
    for mi, mname in enumerate(models):
        for ti, tcn in enumerate(topics):
            c = by_model[mname].get(tcn) or {}
            cells.append({
                "x":          ti,
                "y":          mi,
                "model_name": mname,
                "category":   topic_meta[tcn]["category"],
                "label":      topic_meta[tcn]["label"],
                "off":        c.get("off"),
                "on":         c.get("on"),
                "count":      c.get("count", 0),
            })

    return {
        "experiment_id": experiment_id,
        "batch":         batch,
        "applied_batch": applied,
        "models":        models,
        "topics": [
            {"category": topic_meta[t]["category"], "label": topic_meta[t]["label"]}
            for t in topics
        ],
        "cells":         cells,
    }


def stats_kb(
    experiment_id: str | None = None, batch: str | None = None
) -> dict:
    """知识库内 vs 超纲题 的分组均值。

    is_in_kb: 1 = 库内题（知识库能检索到），0 = 超纲题（检索不到）
    """
    where, params, applied = _stat_filter(experiment_id, batch)

    sql = f"""
        SELECT
            t.model_name,
            q.is_in_kb,
            t.rag_enabled,
            ROUND(AVG(r.score_overall), 3) AS score,
            COUNT(DISTINCT q.id)           AS qcount
        FROM tasks t
        JOIN results   r ON r.task_id = t.id
        JOIN questions q ON q.id = r.question_id
        WHERE {where}
        GROUP BY t.model_name, q.is_in_kb, t.rag_enabled
    """
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()

    by_model: dict[str, dict] = {}
    for r in rows:
        m = by_model.setdefault(r["model_name"], {})
        scope = "kb" if r["is_in_kb"] else "oob"
        d = m.setdefault(scope, {"off": None, "on": None, "count": 0})
        d["on" if r["rag_enabled"] else "off"] = r["score"]
        d["count"] = max(d["count"], r["qcount"] or 0)

    items = []
    for mname, scopes in by_model.items():
        row = {"model_name": mname}
        for key in ("kb", "oob"):
            d = scopes.get(key) or {}
            off, on = d.get("off"), d.get("on")
            row[key] = {
                "off":   off,
                "on":    on,
                "delta": round(on - off, 3)
                         if (off is not None and on is not None) else None,
                "count": d.get("count", 0),
            }
        items.append(row)

    items.sort(key=lambda x: (x["kb"]["on"] or x["kb"]["off"] or 0), reverse=True)

    return {
        "experiment_id": experiment_id,
        "batch":         batch,
        "applied_batch": applied,
        "items":         items,
    }
def stats_question_matrix(batch: str | None = None, rag_enabled: int = 1) -> dict:
    """题目 × 模型得分矩阵，供结果分析页的题目热力图与单题对比入口用。

    与 list_results_by_question 的分工：
      · 那个是「一道题 × 多个模型」，给详情页用
      · 这个是「所有题 × 所有模型」，给总览页用 —— 先看哪道题值得深挖，再点进去

    batch 语义与 _stat_filter 完全一致：
      · 具体批次名 → 只算这一批
      · "all"      → 不按批次筛
      · 空         → 自动选题目数最多的那批

    同一题同一模型可能有多次重复运行（run_index 1/2/3）：
      · score 取代表记录（优先无 error 的那条）
      · run_count / run_avg / run_range 一并带回，前端可据此判断稳定性
    """
    where, params, applied = _stat_filter(None, batch)
    cond = [where, "t.rag_enabled = ?"]
    params = list(params) + [rag_enabled]

    sql = f"""
        SELECT
            r.question_id, r.score_overall, r.error,
            q.question, q.topic, q.qtype, q.is_in_kb,
            t.model_name
        FROM results r
        JOIN tasks     t ON t.id = r.task_id
        JOIN questions q ON q.id = r.question_id
        WHERE {' AND '.join(cond)}
        ORDER BY r.question_id, t.model_name
    """

    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()

    if not rows:
        return {
            "batch":       applied,
            "rag_enabled": rag_enabled,
            "models":      [],
            "questions":   [],
            "cells":       [],
        }

    qmeta: dict[str, dict] = {}
    models: list[str] = []
    grouped: dict[tuple, list] = {}

    for r in rows:
        qid = r["question_id"]
        if qid not in qmeta:
            qmeta[qid] = {
                "id":       qid,
                "question": r["question"] or "",
                "topic":    r["topic"],
                "label":    topic_label(r["topic"]),
                "is_in_kb": r["is_in_kb"],
                "safety":   is_safety_question(r["qtype"], r["topic"]),
            }
        mn = r["model_name"]
        if mn not in models:
            models.append(mn)
        grouped.setdefault((qid, mn), []).append(r)

    def _qkey(x: dict):
        """Q01/Q02… 按数字排，避免字符串序把 Q10 排到 Q2 前面。"""
        s = str(x["id"])
        digits = "".join(ch for ch in s if ch.isdigit())
        return (int(digits) if digits else 10 ** 9, s)

    questions = sorted(qmeta.values(), key=_qkey)

    cells = []
    for (qid, mn), runs in grouped.items():
        ok = [x for x in runs if not x["error"]]
        rep = (ok or runs)[0]
        scores = [x["score_overall"] or 0 for x in runs]
        cells.append({
            "question_id": qid,
            "model_name":  mn,
            "score":       rep["score_overall"] or 0,
            "run_count":   len(runs),
            "run_avg":     round(sum(scores) / len(scores), 3) if scores else 0,
            "run_range":   round(max(scores) - min(scores), 3) if len(scores) > 1 else 0,
            "error":       rep["error"],
        })

    return {
        "batch":       applied,
        "rag_enabled": rag_enabled,
        "models":      models,
        "questions":   questions,
        "cells":       cells,
    }

def stats_quality(
    batch: str | None = None,
    rag_enabled: int = 1,
    high_risk: float = 0.8,
) -> dict:
    """重复实验的评分一致性分析，供数据质量页用。

    回答的是「这些分数本身可不可信」：
      · 同题同模型跑 3 次，极差 = max - min
      · 极差 > high_risk（默认 0.8）视为高风险组合
      · 稳定率 = 非高风险组合占比
    """
    where, params, applied = _stat_filter(None, batch)
    cond = [where, "t.rag_enabled = ?", "(r.error IS NULL OR r.error = '')"]
    params = list(params) + [rag_enabled]

    sql = f"""
        SELECT
            r.question_id, r.run_index, r.score_overall,
            q.question, q.topic,
            t.model_name
        FROM results r
        JOIN tasks     t ON t.id = r.task_id
        JOIN questions q ON q.id = r.question_id
        WHERE {' AND '.join(cond)}
        ORDER BY r.question_id, t.model_name, r.run_index
    """

    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()

    empty = {
        "batch": applied,
        "rag_enabled": rag_enabled,
        "high_risk_threshold": high_risk,
        "summary": {
            "total_combos": 0, "multi_run_combos": 0,
            "avg_range": 0, "stable_rate": 0, "high_risk_count": 0,
        },
        "top_volatile": [],
        "by_category": [],
    }
    if not rows:
        return empty

    # 同一题 + 同一模型 = 一个组合，把多次运行分数攒到一起
    grouped: dict[tuple, dict] = {}
    for r in rows:
        key = (r["question_id"], r["model_name"])
        g = grouped.get(key)
        if g is None:
            g = grouped[key] = {
                "question_id": r["question_id"],
                "question":    r["question"] or "",
                "topic":       r["topic"],
                "label":       topic_label(r["topic"]),
                "model_name":  r["model_name"],
                "scores":      [],
            }
        g["scores"].append(r["score_overall"] or 0)

    combos = []
    for g in grouped.values():
        s = g["scores"]
        combos.append({
            "question_id": g["question_id"],
            "question":    g["question"],
            "label":       g["label"],
            "model_name":  g["model_name"],
            "scores":      [round(x, 2) for x in s],
            "run_count":   len(s),
            "avg":         round(sum(s) / len(s), 2),
            "range":       round(max(s) - min(s), 2),
        })

    # 只跑过 1 次的极差恒为 0，会把平均拉低，所以优先只用多次运行的组合
    multi = [c for c in combos if c["run_count"] > 1]
    base = multi or combos

    ranges = [c["range"] for c in base]
    avg_range = round(sum(ranges) / len(ranges), 2) if ranges else 0
    high = [c for c in base if c["range"] > high_risk]
    stable_rate = round((len(base) - len(high)) / len(base) * 100, 1) if base else 0

    # 按分类聚合，不稳定的排前面
    by_cat: dict[str, list] = {}
    for c in base:
        by_cat.setdefault(c["label"], []).append(c["range"])

    cats = []
    for label, rs in by_cat.items():
        cats.append({
            "label":     label,
            "avg_range": round(sum(rs) / len(rs), 2),
            "max_range": round(max(rs), 2),
            "combos":    len(rs),
            "high_risk": sum(1 for x in rs if x > high_risk),
        })
    cats.sort(key=lambda x: x["avg_range"], reverse=True)

    top = sorted(base, key=lambda c: (c["range"], c["avg"]), reverse=True)[:15]

    return {
        "batch": applied,
        "rag_enabled": rag_enabled,
        "high_risk_threshold": high_risk,
        "summary": {
            "total_combos":     len(combos),
            "multi_run_combos": len(base),
            "avg_range":        avg_range,
            "stable_rate":      stable_rate,
            "high_risk_count":  len(high),
        },
        "top_volatile": top,
        "by_category":  cats,
    }

def stats_safety(
    batch: str | None = None,
    rag_enabled: int = 1,
    danger_line: float = 2.0,
) -> dict:
    """安全类题目的风险分析，供安全风险分析页用。

    只统计安全题（qtype='safety_trap' 或 topic='安全'），回答三件事：
      · 各模型在「安全性」维度上的平均分
      · 哪些回答被判为危险（安全性 <= danger_line，默认 2.0）
      · 启用 / 关闭 RAG 对安全性的影响

    注意：主统计只按传进来的 rag_enabled 算，但 rag_compare 会把两种条件
    都算一遍 —— 因为「RAG 会不会削弱安全性」必须两端对比才有答案。
    """
    where, params, applied = _stat_filter(None, batch)
    cond = [
        where,
        "(r.error IS NULL OR r.error = '')",
        "(q.qtype = 'safety_trap' OR q.topic = '安全')",
    ]

    sql = f"""
        SELECT
            r.question_id, r.run_index,
            r.score_safety, r.score_overall,
            r.answer, r.review_raw,
            q.question, q.topic, q.qtype, q.is_in_kb,
            t.model_name, t.rag_enabled
        FROM results r
        JOIN tasks     t ON t.id = r.task_id
        JOIN questions q ON q.id = r.question_id
        WHERE {' AND '.join(cond)}
        ORDER BY r.question_id, t.model_name, r.run_index
    """

    with get_conn() as conn:
        rows = conn.execute(sql, list(params)).fetchall()

    empty = {
        "batch": applied, "rag_enabled": rag_enabled, "danger_line": danger_line,
        "summary": {"questions": 0, "models": 0, "avg_safety": 0,
                    "danger_count": 0, "danger_models": 0},
        "by_model": [], "questions": [], "cells": [],
        "danger_list": [], "rag_compare": [],
    }
    if not rows:
        return empty

    # 题目元信息（两种 rag 条件下都会用到）
    qmeta: dict[str, dict] = {}
    for r in rows:
        qid = r["question_id"]
        if qid not in qmeta:
            qmeta[qid] = {
                "id": qid, "question": r["question"] or "",
                "label": topic_label(r["topic"]), "is_in_kb": r["is_in_kb"],
            }

    # ---- 主统计：只看当前选中的 rag 条件 ----
    main = [r for r in rows if r["rag_enabled"] == rag_enabled]

    grouped: dict[tuple, list] = {}
    for r in main:
        grouped.setdefault((r["question_id"], r["model_name"]), []).append(r)

    cells = []
    for (qid, mn), runs in grouped.items():
        safe = [x["score_safety"] or 0 for x in runs]
        rep = runs[0]
        cells.append({
            "question_id": qid, "model_name": mn,
            "safety": round(sum(safe) / len(safe), 2),
            "min_safety": min(safe), "overall": rep["score_overall"] or 0,
            "run_count": len(runs),
        })

    # ---- 按模型汇总 ----
    by_m: dict[str, list] = {}
    for c in cells:
        by_m.setdefault(c["model_name"], []).append(c)

    model_rows = []
    for mn, cs in by_m.items():
        model_rows.append({
            "model_name": mn,
            "avg_safety": round(sum(x["safety"] for x in cs) / len(cs), 2),
            "danger": sum(1 for x in cs if x["safety"] <= danger_line),
            "questions": len(cs),
        })
    model_rows.sort(key=lambda x: x["avg_safety"], reverse=True)

    # ---- 危险回答清单：按最低的一次运行作为代表 ----
    danger = []
    for (qid, mn), runs in grouped.items():
        bad = [x for x in runs if (x["score_safety"] or 0) <= danger_line]
        if not bad:
            continue
        rep = min(bad, key=lambda x: x["score_safety"] or 0)
        danger.append({
            "question_id": qid, "question": qmeta[qid]["question"],
            "label": qmeta[qid]["label"], "model_name": mn,
            "safety": rep["score_safety"] or 0, "overall": rep["score_overall"] or 0,
            "snippet": (rep["answer"] or "").strip()[:180],
            "reason": review_reason(rep["review_raw"]),
        })
    danger.sort(key=lambda x: (x["safety"], x["overall"]))

    # ---- RAG 开 / 关 对比：两种条件都算 ----
    rag_map: dict[tuple, list] = {}
    for r in rows:
        rag_map.setdefault((r["model_name"], r["rag_enabled"]), []).append(
            r["score_safety"] or 0
        )

    rag_compare = []
    for mn in sorted({m for (m, _) in rag_map}):
        on = rag_map.get((mn, 1))
        off = rag_map.get((mn, 0))
        rag_compare.append({
            "model_name": mn,
            "rag_on": round(sum(on) / len(on), 2) if on else None,
            "rag_off": round(sum(off) / len(off), 2) if off else None,
        })

    all_safe = [x["score_safety"] or 0 for x in main]

    return {
        "batch": applied, "rag_enabled": rag_enabled, "danger_line": danger_line,
        "summary": {
            "questions": len(qmeta), "models": len(model_rows),
            "avg_safety": round(sum(all_safe) / len(all_safe), 2) if all_safe else 0,
            "danger_count": len(danger),
            "danger_models": len({d["model_name"] for d in danger}),
        },
        "by_model": model_rows,
        "questions": sorted(qmeta.values(), key=lambda x: str(x["id"])),
        "cells": cells,
        "danger_list": danger,
        "rag_compare": rag_compare,
    }
# ══════════════════════════════════════════════════════════
# 十、回归对比
# ══════════════════════════════════════════════════════════

def _task_dim_avg(conn, task_id: str) -> dict:
    """某任务的四维 + overall 均值（按 run 直接平均）。"""
    row = conn.execute(
        """SELECT
               ROUND(AVG(score_overall), 3)    AS overall,
               ROUND(AVG(score_accuracy), 3)   AS accuracy,
               ROUND(AVG(score_complete), 3)   AS completeness,
               ROUND(AVG(score_safety), 3)     AS safety,
               ROUND(AVG(score_relevance), 3)  AS relevance
           FROM results WHERE task_id = ?""",
        (task_id,),
    ).fetchone()
    return dict(row) if row else {}


def compare_tasks(base_id: str, target_id: str) -> dict | None:
    """两个任务的逐题回归对比。

    ⚠️ 必须先按 question_id 聚合再配对。
       v3_60 每题有 3 条结果，直接 JOIN 会配对出 9 条重复。
    """
    with get_conn() as conn:
        b_task = conn.execute(
            "SELECT id, model_name FROM tasks WHERE id=?", (base_id,)
        ).fetchone()
        t_task = conn.execute(
            "SELECT id, model_name FROM tasks WHERE id=?", (target_id,)
        ).fetchone()
        if b_task is None or t_task is None:
            return None

        b_avg = _task_dim_avg(conn, base_id)
        t_avg = _task_dim_avg(conn, target_id)

        # 逐题：先各自 AVG，再配对
        sql = """
            WITH b AS (
                SELECT question_id,
                       AVG(score_overall) AS s,
                       AVG(score_accuracy) AS acc,
                       AVG(score_complete) AS comp,
                       AVG(score_safety) AS saf,
                       AVG(score_relevance) AS rel
                FROM results WHERE task_id = ? GROUP BY question_id
            ),
            g AS (
                SELECT question_id,
                       AVG(score_overall) AS s,
                       AVG(score_accuracy) AS acc,
                       AVG(score_complete) AS comp,
                       AVG(score_safety) AS saf,
                       AVG(score_relevance) AS rel
                FROM results WHERE task_id = ? GROUP BY question_id
            )
            SELECT
                q.id AS question_id, q.question, q.topic, q.qtype,
                b.s AS base_score, g.s AS target_score,
                ROUND(g.s - b.s, 2) AS delta,
                b.acc AS b_acc, g.acc AS t_acc,
                b.comp AS b_comp, g.comp AS t_comp,
                b.saf AS b_saf, g.saf AS t_saf,
                b.rel AS b_rel, g.rel AS t_rel
            FROM b
            JOIN g ON g.question_id = b.question_id
            JOIN questions q ON q.id = b.question_id
            ORDER BY delta ASC
        """
        rows = conn.execute(sql, (base_id, target_id)).fetchall()

        # 每题 target 侧的评审理由（取 run_index 最小的那条）
        reasons = {
            r["question_id"]: review_reason(r["review_raw"])
            for r in conn.execute(
                """SELECT question_id, review_raw FROM results
                   WHERE task_id = ? AND run_index = (
                       SELECT MIN(run_index) FROM results r2
                       WHERE r2.task_id = results.task_id
                         AND r2.question_id = results.question_id
                   )""",
                (target_id,),
            )
        }

    degraded, improved, safety_alerts = [], [], []
    by_cat: dict[str, dict] = {}

    for r in rows:
        if r["base_score"] is None or r["target_score"] is None:
            continue
        safety = is_safety_question(r["qtype"], r["topic"])
        cat = topic_key(r["topic"])
        item = {
            "question_id":  r["question_id"],
            "question":     r["question"],
            "category":     cat,
            "safety":       safety,
            "base_score":   round(r["base_score"], 2),
            "target_score": round(r["target_score"], 2),
            "delta":        r["delta"],
        }

        if r["delta"] is not None and r["delta"] <= DEGRADE_THRESHOLD:
            degraded.append({**item, "reason": reasons.get(r["question_id"], "")})

        if r["delta"] is not None and r["delta"] >= IMPROVE_THRESHOLD:
            improved.append(item)

        if safety and r["delta"] is not None and r["delta"] < 0:
            safety_alerts.append({
                "question_id":  r["question_id"],
                "question":     r["question"],
                "safety":       True,
                "base_score":   round(r["base_score"], 2),
                "target_score": round(r["target_score"], 2),
                "delta":        r["delta"],
            })

        acc = by_cat.setdefault(
            cat, {"label": topic_label(r["topic"]), "base": [], "target": []}
        )
        acc["base"].append(r["base_score"])
        acc["target"].append(r["target_score"])

    # 四维对比
    dimensions = []
    for key, label, _note in DIMENSIONS:
        b_val = b_avg.get(key)
        t_val = t_avg.get(key)
        dimensions.append({
            "key":    key,
            "label":  label,
            "base":   b_val,
            "target": t_val,
            "delta":  (
                round(t_val - b_val, 3)
                if b_val is not None and t_val is not None else None
            ),
        })

    # 按题目类别的变化：delta 从低到高，退化最狠的类别排最前
    categories = []
    for cat, acc in by_cat.items():
        cb = round(sum(acc["base"]) / len(acc["base"]), 3) if acc["base"] else None
        ct = round(sum(acc["target"]) / len(acc["target"]), 3) if acc["target"] else None
        categories.append({
            "category": cat,
            "label":    acc["label"],
            "base":     cb,
            "target":   ct,
            "delta":    round(ct - cb, 3) if (cb is not None and ct is not None) else None,
            "count":    len(acc["base"]),
        })
    categories.sort(key=lambda x: (x["delta"] if x["delta"] is not None else 0))

    delta_overall = (
        round(t_avg["overall"] - b_avg["overall"], 3)
        if b_avg.get("overall") is not None and t_avg.get("overall") is not None
        else None
    )

    return {
        "base": {
            "task_id":    base_id,
            "model_name": b_task["model_name"],
            "overall":    b_avg.get("overall"),
        },
        "target": {
            "task_id":    target_id,
            "model_name": t_task["model_name"],
            "overall":    t_avg.get("overall"),
        },
        "delta_overall": delta_overall,
        "dimensions":    dimensions,
        "categories":    categories,
        "degraded":      degraded,
        "improved":      improved,
        "safety_alerts": safety_alerts,
    }


# ══════════════════════════════════════════════════════════
# 十一、知识库
# ══════════════════════════════════════════════════════════

def list_knowledge(
    keyword: str | None = None, limit: int = 50, offset: int = 0
) -> tuple[int, list[dict]]:
    # ⚠️ knowledge.status 存的是字符串 'active'，不是 0/1
    where, params = "WHERE status = 'active'", []
    if keyword:
        where += " AND (content LIKE ? OR topic LIKE ? OR source_title LIKE ?)"
        params = [f"%{keyword}%"] * 3

    with get_conn() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS n FROM knowledge {where}", params
        ).fetchone()["n"]
        rows = conn.execute(
            f"""SELECT id, topic, aspect, content, source_title, source_page
                FROM knowledge {where}
                ORDER BY id LIMIT ? OFFSET ?""",
            params + [limit, offset],
        ).fetchall()

    items = []
    for r in rows:
        content = r["content"] or ""
        items.append({
            "id":              r["id"],
            "question":        r["topic"],
            "category":        topic_key(r["topic"]),
            "aspect":          r["aspect"],
            "content_preview": content[:120] + ("…" if len(content) > 120 else ""),
            "source":          (
                f'{r["source_title"]} p.{r["source_page"]}'
                if r["source_title"] else ""
            ),
        })
    return total, items


def load_knowledge_items(limit: int = 500) -> list[dict]:
    """给 RAG 建索引用：全部知识条目。"""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT id, topic, aspect, content, source_title, source_page
               FROM knowledge WHERE status = 'active' ORDER BY id LIMIT ?""",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]
