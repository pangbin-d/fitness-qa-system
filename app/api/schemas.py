"""api/schemas.py —— 契约对齐的请求/响应模型

唯一依据是 web/API.md（507 行，v2 · 2026-12-04）。
字段名、类型、可空性都按契约来，不按数据库来。
数据库字段名不一致的地方在 db.py 里已经转换完了。

三条铁律：
  1. 所有响应顶层都是对象，列表放 items 字段，不用裸数组
  2. task_id 是字符串，不是 int
  3. detail 错误信息必须是中文
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# ══════════════════════════════════════════════════════════
# 通用
# ══════════════════════════════════════════════════════════

# ⚠️ 含 cancelled。旧代码少了它，取消后的任务取详情会校验失败。
TaskStatus = Literal["pending", "running", "completed", "failed", "cancelled"]


class HealthResponse(BaseModel):
    status: str = "ok"
    collection_count: int = Field(0, description="向量库条目数，0 表示未加载")
    version: str


class OkResponse(BaseModel):
    ok: bool = True
    message: str = "操作成功"


# ══════════════════════════════════════════════════════════
# 一、评测任务
# ══════════════════════════════════════════════════════════

class TaskItem(BaseModel):
    """任务列表项。total / done 是**题目数**，不是执行次数。"""

    task_id: str
    status: TaskStatus
    total: int = Field(..., description="题目数（不是执行次数）")
    done: int = Field(..., description="已完成题目数")
    failed: int = 0
    avg_overall: float | None = None
    model_name: str | None = None
    use_rag: bool = False
    experiment_id: str | None = None
    prompt_version: str | None = None
    batch: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None


class TaskListResponse(BaseModel):
    total: int
    items: list[TaskItem]


class TaskCreateRequest(BaseModel):
    """新建评测任务。

    ⚠️ model_keys 是数组，一个模型一个任务，不能塞两个模型进一个 task。
    """

    model_keys: list[str] = Field(..., min_length=1, description="要测的模型，至少一个")
    scope: Literal["all", "batch", "ids", "in_kb", "out_kb"] = Field(
        "all",
        description="选题范围：all=全部 / batch=指定批次 / ids=指定题号 / "
                    "in_kb=知识库内题目 / out_kb=超纲题目",
    )
    question_ids: list[str] | None = Field(None, description="scope=ids 时必填")
    batch: str | None = Field(None, description="scope=batch 时必填，如 v3_60")
    prompt_version: str = Field("v2_nutritionist", description="提示词版本")
    use_rag: bool = False
    top_k: int = Field(3, ge=1, le=10)
    run_times: int = Field(1, ge=1, le=5, description="每题跑几次，影响 total 换算")
    experiment_id: str | None = None
    limit: int | None = Field(None, ge=1, description="只跑前 N 题，调试用")


class TaskCreateResponse(BaseModel):
    task_ids: list[str]
    total_questions: int
    message: str


class TaskOption(BaseModel):
    task_id: str
    label: str


class TaskOptionsResponse(BaseModel):
    items: list[TaskOption]


class TaskDetail(BaseModel):
    task_id: str
    status: TaskStatus
    total: int
    done: int
    failed: int = 0
    avg_overall: float | None = None
    model_name: str | None = None
    use_rag: bool = False
    experiment_id: str | None = None
    prompt_version: str | None = None
    batch: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None


class CancelResponse(BaseModel):
    task_id: str
    status: str
    message: str


class ResumeResponse(BaseModel):
    task_id: str
    status: str
    resumed_from: int = Field(..., description="从第几题继续")


class ReviewScores(BaseModel):
    """四维评分。

    ⚠️ reason 是纯文本评语，不是 JSON 字符串。
       legacy 数据里混存过 JSON，db.review_reason() 已经清洗过。
    """

    accuracy: float = 0
    completeness: float = 0
    safety: float = 0
    relevance: float = 0
    reason: str = ""


class SourceItem(BaseModel):
    """RAG 检索到的知识条目。"""

    id: str
    question: str = ""
    text: str = ""
    aspect: str | None = None
    source: str = ""


class TaskResultItem(BaseModel):
    """逐题结果。

    ⚠️ 同一题跑 3 次就是 3 条，run_index 区分。
       前端要么按 question_id 分组，要么只取 run_index=1。
    """

    question_id: str
    model_name: str | None = None
    category: str
    safety: bool = False
    question: str
    ref_points: str = ""
    answer: str = ""
    review: ReviewScores
    overall: float = 0
    latency_ms: float | None = None
    run_index: int = 1
    sources: list[SourceItem] = Field(default_factory=list)


class TaskResultsResponse(BaseModel):
    task_id: str
    status: TaskStatus | None = None
    total: int = 0
    items: list[TaskResultItem]


# ══════════════════════════════════════════════════════════
# 二、题库
# ══════════════════════════════════════════════════════════

class QuestionItem(BaseModel):
    id: str
    question: str
    category: str = Field(..., description="英文 key，如 nutrition")
    topic_cn: str | None = None
    safety: bool = False
    ref_points: str = ""
    status: int = 1
    batch: str | None = None
    difficulty: str | None = None
    is_in_kb: int | None = Field(
        None, description="1=知识库内有对应资料，0=超纲题"
    )
    created_at: str | None = None


class QuestionListResponse(BaseModel):
    total: int
    items: list[QuestionItem]


class QuestionCreateRequest(BaseModel):
    question: str = Field(..., min_length=5)
    category: str = Field(..., description="英文 key 或中文 topic 都接受")
    safety: bool = False
    ref_points: str = ""
    batch: str = "api"
    difficulty: str | None = None


class QuestionUpdateRequest(BaseModel):
    question: str | None = None
    category: str | None = None
    safety: bool | None = None
    ref_points: str | None = None
    difficulty: str | None = None


# ══════════════════════════════════════════════════════════
# 三、模型配置
# ══════════════════════════════════════════════════════════

class ModelItem(BaseModel):
    model_key: str
    display_name: str
    provider: str = "siliconflow"
    base_url: str = ""
    model_name: str = Field(..., description="API 里的 model 参数值")
    role: Literal["candidate", "reviewer"] = "candidate"
    enabled: bool = True
    note: str | None = None
    last_test_at: str | None = None
    last_test_ok: bool | None = None


class ModelListResponse(BaseModel):
    items: list[ModelItem]


class ModelCreateRequest(BaseModel):
    model_key: str = Field(..., min_length=2, description="唯一标识，如 deepseek-v4.1-flash")
    display_name: str
    provider: str = "siliconflow"
    base_url: str = ""
    api_key_env: str = Field("SILICONFLOW_API_KEY", description="环境变量名，不传明文 key")
    model_name: str = Field(..., description="API 里的 model 参数值")
    role: Literal["candidate", "reviewer"] = "candidate"
    temperature: float = Field(0.3, ge=0, le=2)
    note: str = ""


class ModelUpdateRequest(BaseModel):
    display_name: str | None = None
    provider: str | None = None
    base_url: str | None = None
    api_key_env: str | None = None
    model_name: str | None = None
    role: Literal["candidate", "reviewer"] | None = None
    temperature: float | None = Field(None, ge=0, le=2)
    enabled: bool | None = None
    note: str | None = None


class ModelTestResponse(BaseModel):
    ok: bool
    latency_ms: float | None = None
    reply: str = ""
    message: str = ""


# ══════════════════════════════════════════════════════════
# 四、提示词版本
# ══════════════════════════════════════════════════════════

class PromptItem(BaseModel):
    id: int
    version: str
    name: str = Field(..., description="展示名，如「回答提示词」")
    purpose: str | None = Field(None, description="用途标识 answer / review")
    content: str
    note: str = ""
    is_default: bool = False
    created_at: str | None = None


class PromptListResponse(BaseModel):
    items: list[PromptItem]


class PromptCreateRequest(BaseModel):
    name: Literal["answer", "review"] = "answer"
    version: str = Field(..., min_length=1)
    content: str = Field(..., min_length=10)
    note: str = ""
    is_default: bool = False


class PromptUpdateRequest(BaseModel):
    version: str | None = None
    content: str | None = None
    note: str | None = None
    is_default: bool | None = None


# ══════════════════════════════════════════════════════════
# 五、统计
# ══════════════════════════════════════════════════════════

class OverviewResponse(BaseModel):
    task_count: int
    question_count: int
    model_count: int
    knowledge_count: int
    last_run_at: str | None = None


class DimScores(BaseModel):
    """某个模型在某条件下的四维均值。"""

    overall: float | None = None
    accuracy: float | None = None
    completeness: float | None = None
    safety: float | None = None
    relevance: float | None = None


class ModelStatItem(BaseModel):
    """⚠️ off / on 是**对象**，不是数字。跟 categories 接口不一样。"""

    model_name: str
    off: DimScores | None = None
    on: DimScores | None = None
    delta: float | None = None
    avg_latency_ms: float | None = None
    success_rate: float | None = None


class ModelStatsResponse(BaseModel):
    experiment_id: str | None = None
    batch: str | None = None
    applied_batch: str | None = Field(
        None,
        description="实际生效的批次。没传 batch 时后端按题目数自动选；"
                    "'all' 表示全部混算；null 表示没有可筛的批次",
    )
    dimensions: list[str] = Field(default_factory=lambda: [
        "accuracy", "completeness", "safety", "relevance"
    ])
    items: list[ModelStatItem]


class BatchItem(BaseModel):
    """统计页批次下拉的一项。question_count 是题目数，不是执行次数。"""

    batch: str
    task_count: int = 0
    question_count: int = 0


class BatchListResponse(BaseModel):
    items: list[BatchItem]


class CategoryStatItem(BaseModel):
    """⚠️ off / on 是**数字**，不是对象。跟 models 接口不一样。"""

    category: str
    label: str
    off: float | None = None
    on: float | None = None
    delta: float | None = None
    count: int = 0


class CategoryStatsResponse(BaseModel):
    experiment_id: str | None = None
    batch: str | None = None
    applied_batch: str | None = Field(
        None, description="实际生效的批次，含义同 /api/stats/models"
    )
    items: list[CategoryStatItem]


# ══════════════════════════════════════════════════════════
# 六、回归对比
# ══════════════════════════════════════════════════════════

class RegressionTaskRef(BaseModel):
    task_id: str
    model_name: str | None = None
    overall: float | None = None


class DimensionDelta(BaseModel):
    key: str
    label: str
    base: float | None = None
    target: float | None = None
    delta: float | None = None


class DegradedItem(BaseModel):
    question_id: str
    question: str
    category: str
    safety: bool = False
    base_score: float
    target_score: float
    delta: float
    reason: str = ""


class ImprovedItem(BaseModel):
    question_id: str
    question: str
    category: str
    safety: bool = False
    base_score: float
    target_score: float
    delta: float


class SafetyAlertItem(BaseModel):
    question_id: str
    question: str
    safety: bool = True
    base_score: float
    target_score: float
    delta: float


class CategoryDelta(BaseModel):
    """按题目类别的变化。delta 为负表示该类退化了。"""

    category: str
    label: str = ""
    base: float | None = None
    target: float | None = None
    delta: float | None = None
    count: int = 0


class RegressionCompareResponse(BaseModel):
    base: RegressionTaskRef
    target: RegressionTaskRef
    delta_overall: float | None = None
    dimensions: list[DimensionDelta] = Field(default_factory=list)
    categories: list[CategoryDelta] = Field(default_factory=list)
    degraded: list[DegradedItem] = Field(default_factory=list)
    improved: list[ImprovedItem] = Field(default_factory=list)
    safety_alerts: list[SafetyAlertItem] = Field(default_factory=list)


# ══════════════════════════════════════════════════════════
# 七、报告
# ══════════════════════════════════════════════════════════

class ReportMeta(BaseModel):
    """⚠️ question_count / run_times 只在 meta 里有，顶层没有。"""

    model_name: str | None = None
    use_rag: bool = False
    top_k: int | None = None
    prompt_version: str | None = None
    scope: str | None = None
    question_count: int = 0
    run_times: int = 1
    started_at: str | None = None
    finished_at: str | None = None


class ReportSummary(BaseModel):
    overall: float | None = None
    question_count: int = 0
    failed_count: int = 0


class ReportDim(BaseModel):
    key: str
    label: str
    value: float | None = None
    note: str = ""


class ReportResponse(BaseModel):
    task_id: str
    title: str
    generated_at: str
    meta: ReportMeta
    summary: ReportSummary
    dims: list[ReportDim]
    models: list[dict] = Field(default_factory=list)
    findings: list[str] = Field(default_factory=list)
    conclusion: str = ""
    limitations: list[str] = Field(default_factory=list)


# ══════════════════════════════════════════════════════════
# 八、知识库
# ══════════════════════════════════════════════════════════

class KbItem(BaseModel):
    id: str
    question: str = ""
    category: str = "other"
    aspect: str | None = None
    content_preview: str = ""
    source: str = ""


class KbListResponse(BaseModel):
    total: int
    items: list[KbItem]
