"""M6 API application: FastAPI app factory, health route, advisor endpoints.

Reads the pipeline-owned ``ml_predictions`` table (read-only —
DB_CONTRACT.md v1.0 rev2). Every prediction access is written to
``audit_logs`` (no PII, no secrets).
"""

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from learnguard_backend.api.auth import AuthenticationService, current_user
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from learnguard_backend import __version__

logger = logging.getLogger("learnguard_backend.api")
from learnguard_backend.api import eval_runner
from learnguard_backend.api.schemas import DecisionRequest, StudentListFilters
from learnguard_backend.db.models import (
    AuditLogEntry,
    AuditLogRecord,
    BriefRecord,
    ChatMessageRecord,
    ChatSessionRecord,
    DecisionRecord,
    LLMCallRecord,
    MLPredictionRecord,
    UserRecord,
)
from learnguard_backend.db.repository import (
    PredictionPage,
    PredictionStats,
    SQLAuditLogRepository,
    SQLBriefRepository,
    SQLChatRepository,
    SQLDecisionRepository,
    SQLLLMCallRepository,
    SQLMLPredictionRepository,
    SQLUserRepository,
)
from learnguard_backend.db.session import get_session_factory
from learnguard_backend.db.entities import PREDICTION_STATUSES
from learnguard_backend.services.briefs import (
    STATUS_UNAVAILABLE,
    AdvisorBriefService,
    build_context,
)
from learnguard_backend.services.chat import AdvisorChatService, chat_provenance
from learnguard_backend.services.chat_context import (
    build_chat_context,
    resolve_feature_semantics,
)
from learnguard_backend.services.student_activity import (
    STUDENT_ACTIVITY_CUTOFF_DAY,
    build_student_activity,
    resolve_student_id,
)
from learnguard_backend.settings import BackendSettings

API_TITLE = "LearnGuard Backend"
API_DESCRIPTION = (
    "Advisor API for early-warning briefs: serves predictions produced by the "
    "M1-M5 data pipeline (read-only) and manages the advisor review workflow. "
    "No student-facing endpoints and no ML/data code imports by design."
)

CONFIGURED = "configured"
NOT_CONFIGURED = "not_configured"
REACHABLE = "reachable"
UNREACHABLE = "unreachable"

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 500

# Risk alert threshold for /predictions/stats: a scored prediction counts
# as "above_threshold" at risk_score >= 0.6 — matches the frontend note
# "vượt ngưỡng 60%".
RISK_ALERT_THRESHOLD = 0.6

EVALUATIONS_DEFAULT_LIMIT = 20
EVALUATIONS_MAX_LIMIT = 100
EVAL_REPORT_SCHEMA = "eval-report.v1"

AUDIT_LOGS_DEFAULT_LIMIT = 50
AUDIT_LOGS_MAX_LIMIT = 200
# run_id is a single directory name: no separators, no leading dot — this
# blocks path traversal out of EVALUATIONS_DIR at the validation layer.
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


# --- Response models (None-safe: predicted_label may be NULL) -----------------


class SignalOut(BaseModel):
    feature_name: str
    contribution: float
    direction: str


class PredictionOut(BaseModel):
    code_module: str
    code_presentation: str
    student_key: str
    split: str
    risk_score: float | None = None
    predicted_label: int | None = None
    threshold: float | None = None
    uncertainty: float | None = None
    status: str
    review_reason: str | None = None
    model_version: str
    snapshot_version: str
    cutoff_day: int
    top_signals: list[SignalOut] = Field(default_factory=list)
    # Thống kê hành vi/học thuật GỐC của SV tại cutoff (features_json trong DB).
    features: dict[str, float | None] = Field(default_factory=dict)
    run_id: str
    scored_at: Any = None


class PredictionPageOut(BaseModel):
    items: list[PredictionOut]
    total: int
    limit: int
    offset: int


class ActivityWeekOut(BaseModel):
    label: str
    from_day: int
    to_day: int
    clicks: int
    days_active: int


class ActivitySubmissionOut(BaseModel):
    assessment_type: str
    assessment_day: int
    submitted_day: int | None = None
    score: int | None = None
    weight: int | None = None
    status: str  # submitted | not_submitted


class ActivityCategoryOut(BaseModel):
    category: str
    clicks: int


class PredictionActivityOut(BaseModel):
    # Raw OULAD behaviour stats for one student up to the day-27 cutoff
    # (matches ml-data CUTOFF_DAY) — rendered by the Student Profile cards.
    cutoff_day: int
    weeks: list[ActivityWeekOut] = Field(default_factory=list)
    submissions: list[ActivitySubmissionOut] = Field(default_factory=list)
    activity_breakdown: list[ActivityCategoryOut] = Field(default_factory=list)


class PredictionStatsOut(BaseModel):
    # flagged_total = count after ALL filters (incl. status); the four
    # per-status counts ignore the status param so the 4 cards always
    # render; above_threshold = scored rows with risk_score >= 0.6.
    flagged_total: int
    scored: int
    insufficient_data: int
    manual_review: int
    no_prediction: int
    above_threshold: int


class BriefGenerateRequest(BaseModel):
    code_module: str = Field(min_length=1, max_length=8)
    code_presentation: str = Field(min_length=1, max_length=8)
    student_key: str = Field(min_length=1, max_length=16)


class BriefReasonOut(BaseModel):
    text: str
    evidence_features: list[str] = Field(default_factory=list)


class BriefOut(BaseModel):
    brief_id: int
    code_module: str
    code_presentation: str
    student_key: str
    version: int
    status: str  # generated | fallback_review | unavailable
    summary: str
    reasons: list[BriefReasonOut] = Field(default_factory=list)
    support_suggestions: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    model_name: str | None = None
    latency_ms: int | None = None
    created_at: str | None = None
    edited_at: str | None = None  # set after an advisor edit (content.edited_at)
    review_status: str = 'awaiting_review'


class BriefDecisionRequestBody(BaseModel):
    decision: str  # accepted | rejected (validated in-route for a 400)
    feedback: str | None = Field(default=None, max_length=4000)


class BriefDecisionOut(BaseModel):
    brief_id: int
    decision: str
    decided_at: str
    feedback: str | None = None


class LoginBody(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=1024)


class ChatSessionCreateRequest(BaseModel):
    code_module: str = Field(min_length=1, max_length=8)
    code_presentation: str = Field(min_length=1, max_length=8)
    student_key: str = Field(min_length=1, max_length=16)
    title: str | None = None


class ChatSessionOut(BaseModel):
    session_id: int
    student_key: str
    code_module: str
    code_presentation: str
    user_id: int
    title: str
    status: str
    brief_id: int | None = None
    created_at: str | None = None
    updated_at: str | None = None
    quick_prompts: list[str] = Field(default_factory=list)


class ChatMessageSendRequest(BaseModel):
    content: str = Field(min_length=1, max_length=4000)


class ChatMessageOut(BaseModel):
    message_id: int
    session_id: int
    role: str
    content: str
    cited_evidence: list[dict[str, Any]] = Field(default_factory=list)
    tokens_used: int = 0
    created_at: str | None = None


class ChatFinalizeBriefRequest(BaseModel):
    advisor_notes: str | None = None


class DependencyHealth(BaseModel):
    database: str
    llm: str


class HealthResponse(BaseModel):
    status: str
    app: str
    version: str
    dependencies: DependencyHealth


class EvaluationRunSummaryOut(BaseModel):
    run_id: str
    created_at: str | None = None
    subjects: list[str] = Field(default_factory=list)
    combined_summary: dict[str, int] = Field(default_factory=dict)
    overall_status: str  # pass | warn | fail
    reports_available: list[str] = Field(default_factory=list)


class EvaluationListOut(BaseModel):
    runs: list[EvaluationRunSummaryOut]
    total: int
    limit: int


class EvaluationDetailOut(BaseModel):
    run_id: str
    created_at: str | None = None
    reports: dict[str, dict[str, Any]] = Field(default_factory=dict)


class EvaluationRunStartedOut(BaseModel):
    run_id: str
    status: str  # "started"


class EvaluationRunStatusOut(BaseModel):
    status: str  # idle | running | done | error
    run_id: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    summary: dict[str, int] | None = None


class AuditLogOut(BaseModel):
    log_id: int
    at: str | None = None
    user_id: int | None = None
    actor_email: str | None = None
    actor_name: str | None = None
    action: str
    entity: str
    entity_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class AuditLogListOut(BaseModel):
    logs: list[AuditLogOut]
    total: int
    limit: int
    actions: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)


def _parse_top_signals(raw: str | None) -> list[SignalOut]:
    """Parse ``top_signals_json`` defensively — never crash serialization."""
    if not raw:
        return []
    try:
        signals = json.loads(raw)
    except json.JSONDecodeError:
        return []
    parsed: list[SignalOut] = []
    for signal in signals if isinstance(signals, list) else []:
        if not isinstance(signal, dict):
            continue
        try:
            parsed.append(
                SignalOut(
                    feature_name=str(signal["feature_name"]),
                    contribution=float(signal["contribution"]),
                    direction=str(signal["direction"]),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return parsed


def _parse_features(raw: str | None) -> dict[str, float | None]:
    """Parse ``features_json`` defensively — never crash serialization."""
    if not raw:
        return {}
    try:
        features = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(features, dict):
        return {}
    parsed: dict[str, float | None] = {}
    for name, value in features.items():
        if not isinstance(name, str):
            continue
        if value is None:
            parsed[name] = None
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            parsed[name] = float(value)
    return parsed


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    """Read a JSON file defensively — ``None`` for missing/corrupt/non-dict."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _is_valid_run_id(run_id: str) -> bool:
    """Only ``[A-Za-z0-9._-]``, no leading dot — blocks path traversal."""
    return bool(run_id) and not run_id.startswith(".") and bool(
        _RUN_ID_RE.fullmatch(run_id)
    )


def _load_manifest(run_dir: Path) -> dict[str, Any] | None:
    """Return a valid eval-report manifest or ``None`` (run is skipped)."""
    manifest = _read_json_dict(run_dir / "manifest.json")
    if manifest is None or manifest.get("schema_version") != EVAL_REPORT_SCHEMA:
        return None
    if not isinstance(manifest.get("run_id"), str) or not manifest["run_id"]:
        return None
    return manifest


def _load_scorecard(path: Path) -> dict[str, Any] | None:
    """Return a scorecard dict (with a string ``subject``) or ``None``."""
    card = _read_json_dict(path)
    if card is None or not isinstance(card.get("subject"), str):
        return None
    return card


def _combined_summary(scorecards: list[dict[str, Any]]) -> dict[str, int]:
    """Sum the per-scorecard summaries into one combined tally."""
    keys = ("total", "pass", "warn", "fail", "skipped")
    combined = dict.fromkeys(keys, 0)
    for card in scorecards:
        summary = card.get("summary")
        summary = summary if isinstance(summary, dict) else {}
        for key in keys:
            value = summary.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                combined[key] += value
    return combined


def _overall_status(summary: dict[str, int]) -> str:
    """fail if any check failed, warn if any warned, otherwise pass."""
    if summary.get("fail", 0) > 0:
        return "fail"
    if summary.get("warn", 0) > 0:
        return "warn"
    if summary.get("pass", 0) == 0:
        return "skipped"
    return "pass"


def _scan_runs(root: Path) -> list[dict[str, Any]]:
    """Scan ``root`` for valid evaluation runs (corrupt subdirs are skipped).

    Never raises for a missing/unreadable root: the caller decides whether
    that is a 404/empty-list situation, not a crash.
    """
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return []
    runs: list[dict[str, Any]] = []
    for entry in entries:
        if not entry.is_dir():
            continue
        manifest = _load_manifest(entry)
        if manifest is None:
            continue
        scorecards: list[dict[str, Any]] = []
        available: list[str] = []
        try:
            report_paths = sorted(entry.glob("eval_*.json"))
        except OSError:
            report_paths = []
        for path in report_paths:
            card = _load_scorecard(path)
            if card is not None:
                scorecards.append(card)
                available.append(path.name)
        subjects = manifest.get("subjects")
        if not isinstance(subjects, list):
            subjects = [
                card["subject"] for card in scorecards
            ]
        subjects = [s for s in subjects if isinstance(s, str)]
        summary = _combined_summary(scorecards)
        created_at = manifest.get("created_at")
        runs.append(
            {
                "run_id": manifest["run_id"],
                "created_at": (
                    created_at if isinstance(created_at, str) else None
                ),
                "subjects": subjects,
                "combined_summary": summary,
                "overall_status": _overall_status(summary),
                "reports_available": available,
            }
        )
    return runs


def _to_out(record: MLPredictionRecord) -> PredictionOut:
    return PredictionOut(
        code_module=record.code_module,
        code_presentation=record.code_presentation,
        student_key=record.student_key,
        split=record.split,
        risk_score=record.risk_score,
        predicted_label=record.predicted_label,
        threshold=record.threshold,
        uncertainty=record.uncertainty,
        status=record.status,
        review_reason=record.review_reason,
        model_version=record.model_version,
        snapshot_version=record.snapshot_version,
        cutoff_day=record.cutoff_day,
        top_signals=_parse_top_signals(record.top_signals_json),
        features=_parse_features(record.features_json),
        run_id=record.run_id,
        scored_at=record.scored_at.isoformat() if record.scored_at else None,
    )


def create_app(
    settings: BackendSettings | None = None, llm_service: Any = None
) -> FastAPI:
    """Build the FastAPI application.

    Settings are loaded once at startup; an invalid configuration fails fast
    here instead of at request time. Pass an explicit ``settings`` in tests.
    ``llm_service`` injects a (fake) LLM for tests; when omitted the shared
    ``get_llm_service()`` is resolved lazily on first brief generation.
    """
    if settings is None:
        settings = BackendSettings.from_environment()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    bearer = HTTPBearer(auto_error=False)
    auth_service = None

    def get_auth():
        nonlocal auth_service
        if not settings.database_url or len(settings.jwt_secret) < 32 or settings.jwt_ttl_minutes <= 0:
            raise HTTPException(503, 'authentication_not_configured')
        if auth_service is None:
            auth_service = AuthenticationService(SQLUserRepository(_session_factory), settings.jwt_secret, settings.jwt_ttl_minutes)
        return auth_service

    async def require_advisor(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
        current_user.set(None)
        if request.url.path in {'/health', '/auth/login'} or not settings.auth_enabled:
            return
        if credentials is None:
            raise HTTPException(401, 'authentication_required', headers={'WWW-Authenticate': 'Bearer'})
        roles = {'admin'} if request.url.path.startswith(('/evaluations', '/audit-logs')) else {'advisor', 'admin'}
        try:
            user = get_auth().require_role(credentials.credentials, roles)
        except PermissionError as exc:
            raise HTTPException(403, 'role_not_allowed') from exc
        except ValueError as exc:
            raise HTTPException(401, 'invalid_or_expired_token', headers={'WWW-Authenticate': 'Bearer'}) from exc
        current_user.set(user)

    app = FastAPI(
        title=API_TITLE,
        description=API_DESCRIPTION,
        version=__version__,
        dependencies=[Depends(require_advisor)],
    )
    app.state.settings = settings

    # The advisor SPA (frontend repo, default Vite origin) calls this API
    # cross-origin. Origins are configurable; "*" is deliberately not used.
    allowed_origins = [
        origin.strip()
        for origin in settings.cors_origins.split(",")
        if origin.strip()
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_methods=["GET", "POST", "PUT", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
        max_age=600,
    )

    _session_factory: sessionmaker[Session] | None = None
    if settings.database_url:
        _session_factory = get_session_factory(settings)

    @app.post('/auth/login', tags=['auth'])
    def login(body: LoginBody):
        try:
            user = get_auth().authenticate(body.email, body.password)
        except ValueError as exc:
            SQLAuditLogRepository(_session_factory).append(_audit_event('login_failed', None, {'reason': 'invalid_credentials'}, entity='user'))
            raise HTTPException(401, 'invalid_credentials') from exc
        SQLAuditLogRepository(_session_factory).append(_audit_event('login', str(user.user_id), {}, entity='user', user_id=user.user_id))
        return {'access_token': get_auth().create_access_token(user), 'token_type': 'bearer',
                'expires_in': settings.jwt_ttl_minutes * 60, 'role': user.role, 'display_name': user.full_name}

    def actor_id(user_repo):
        user = current_user.get()
        return user.user_id if user is not None else user_repo.get_or_create_system_user()

    def require_session_access(session):
        user = current_user.get()
        if user is not None and user.role != 'admin' and session.user_id != user.user_id:
            raise HTTPException(403, 'chat_session_forbidden')

    def _repositories() -> tuple[
        SQLMLPredictionRepository, SQLAuditLogRepository
    ]:
        if _session_factory is None:
            raise HTTPException(
                status_code=503,
                detail="database_not_configured (set DATABASE_URL)",
            )
        return (
            SQLMLPredictionRepository(_session_factory),
            SQLAuditLogRepository(_session_factory),
        )

    def _brief_repositories() -> tuple[
        SQLBriefRepository,
        SQLDecisionRepository,
        SQLLLMCallRepository,
        SQLUserRepository,
    ]:
        if _session_factory is None:
            raise HTTPException(
                status_code=503,
                detail="database_not_configured (set DATABASE_URL)",
            )
        return (
            SQLBriefRepository(_session_factory),
            SQLDecisionRepository(_session_factory),
            SQLLLMCallRepository(_session_factory),
            SQLUserRepository(_session_factory),
        )

    def _chat_repositories() -> tuple[
        SQLChatRepository,
        SQLMLPredictionRepository,
        SQLBriefRepository,
        SQLUserRepository,
        SQLAuditLogRepository,
        SQLLLMCallRepository,
    ]:
        if _session_factory is None:
            raise HTTPException(
                status_code=503,
                detail="database_not_configured (set DATABASE_URL)",
            )
        return (
            SQLChatRepository(_session_factory),
            SQLMLPredictionRepository(_session_factory),
            SQLBriefRepository(_session_factory),
            SQLUserRepository(_session_factory),
            SQLAuditLogRepository(_session_factory),
            SQLLLMCallRepository(_session_factory),
        )

    # M8: the brief service uses the shared LLM unless a test fake is
    # injected. Without a configured LLM, generation degrades to
    # ``unavailable`` instead of erroring.
    brief_service = AdvisorBriefService(llm=llm_service)
    chat_service = AdvisorChatService(
        llm=llm_service,
        max_history_pairs=settings.chat_history_window_pairs,
        max_input_tokens=settings.llm_max_input_tokens,
    )
    llm_configured = (
        llm_service is not None
        or bool(settings.llm_api_key or settings.llm_fallback_model)
    )

    def _audit_evaluation(
        action: str, entity_id: str | None, payload: dict[str, Any]
    ) -> None:
        """Best-effort audit for the read-only evaluation endpoints.

        EVALUATIONS_DIR is filesystem-only, so /evaluations works without a
        database; when no DB is configured the audit entry is skipped
        instead of failing the request.
        """
        if _session_factory is None:
            return
        SQLAuditLogRepository(_session_factory).append(
            _audit_event(
                action=action,
                entity_id=entity_id,
                entity="evaluation",
                payload=payload,
            )
        )

    def _evaluations_root() -> Path:
        if not settings.evaluations_dir:
            raise HTTPException(
                status_code=503,
                detail="evaluations_dir_not_configured (set EVALUATIONS_DIR)",
            )
        return Path(settings.evaluations_dir)

    def _oulad_data_dir() -> Path:
        """Raw OULAD CSV dir for /predictions/.../activity (503 when unset
        or the directory does not exist)."""
        if not settings.oulad_data_dir:
            raise HTTPException(
                status_code=503,
                detail="oulad_data_not_configured (set OULAD_DATA_DIR)",
            )
        data_dir = Path(settings.oulad_data_dir)
        if not data_dir.is_dir():
            raise HTTPException(
                status_code=503,
                detail="oulad_data_not_configured (directory not found)",
            )
        return data_dir

    @app.get(
        "/health",
        response_model=HealthResponse,
        tags=["ops"],
        summary="Liveness and dependency configuration status",
    )
    def health() -> HealthResponse:
        database = REACHABLE if _session_factory is not None else NOT_CONFIGURED
        if _session_factory is not None:
            try:
                with _session_factory() as session:
                    session.execute(text("SELECT 1"))
            except Exception:  # noqa: BLE001 — health must never raise
                database = UNREACHABLE
        return HealthResponse(
            status="ok",
            app=API_TITLE,
            version=__version__,
            dependencies=DependencyHealth(
                database=database,
                llm=(
                    CONFIGURED
                    if settings.llm_api_key or settings.llm_fallback_model
                    else NOT_CONFIGURED
                ),
            ),
        )

    @app.get(
        "/evaluations",
        response_model=EvaluationListOut,
        tags=["evaluations"],
        summary="List published evaluation runs (read-only scorecards)",
    )
    def list_evaluations(
        limit: Annotated[
            int, Query(ge=1, le=EVALUATIONS_MAX_LIMIT)
        ] = EVALUATIONS_DEFAULT_LIMIT,
    ) -> EvaluationListOut:
        root = _evaluations_root()
        runs = _scan_runs(root)
        runs.sort(
            key=lambda run: run["created_at"] or "", reverse=True
        )
        _audit_evaluation(
            action="evaluation_list",
            entity_id=None,
            payload={
                "limit": limit,
                "total": len(runs),
                "returned": min(len(runs), limit),
            },
        )
        return EvaluationListOut(
            runs=[EvaluationRunSummaryOut(**run) for run in runs[:limit]],
            total=len(runs),
            limit=limit,
        )

    @app.post(
        "/evaluations/run",
        response_model=EvaluationRunStartedOut,
        status_code=202,
        tags=["evaluations"],
        summary="Trigger one ml-data evaluation run in the background",
    )
    def run_evaluation() -> EvaluationRunStartedOut:
        _evaluations_root()  # 503 evaluations_dir_not_configured when empty
        try:
            run_id = eval_runner.start_run(
                {
                    "ml_repo_dir": settings.ml_repo_dir,
                    "learnguard_bin": settings.ml_eval_learnguard_bin,
                    "model_dir": settings.ml_eval_model_dir,
                    "preprocessing_dir": settings.ml_eval_preprocessing_dir,
                    "pg_dsn": settings.ml_eval_pg_dsn or settings.database_url,
                    "judge_sample": settings.eval_judge_sample,
                    "evaluations_dir": settings.evaluations_dir,
                }
            )
        except eval_runner.EvaluationAlreadyRunning as exc:
            raise HTTPException(
                status_code=409, detail="evaluation_already_running"
            ) from exc
        except eval_runner.RunnerNotConfigured as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        _audit_evaluation(
            action="evaluation_run",
            entity_id=run_id,
            payload={"trigger": "ui", "judge_sample": settings.eval_judge_sample},
        )
        return EvaluationRunStartedOut(run_id=run_id, status="started")

    # Declared BEFORE /evaluations/{run_id} so "run-status" is never
    # captured by the {run_id} path parameter.
    @app.get(
        "/evaluations/run-status",
        response_model=EvaluationRunStatusOut,
        tags=["evaluations"],
        summary="Status of the latest UI-triggered evaluation run",
    )
    def run_evaluation_status() -> EvaluationRunStatusOut:
        return EvaluationRunStatusOut(**eval_runner.get_state())

    @app.get(
        "/evaluations/{run_id}",
        response_model=EvaluationDetailOut,
        tags=["evaluations"],
        summary="Full scorecards for one evaluation run, keyed by subject",
    )
    def get_evaluation(run_id: str) -> EvaluationDetailOut:
        if not _is_valid_run_id(run_id):
            raise HTTPException(
                status_code=400,
                detail=(
                    "invalid_run_id (only [A-Za-z0-9._-], no leading dot)"
                ),
            )
        run_dir = _evaluations_root() / run_id
        manifest = _load_manifest(run_dir)
        if manifest is None:
            raise HTTPException(status_code=404, detail="evaluation_not_found")
        reports: dict[str, dict[str, Any]] = {}
        for path in sorted(run_dir.glob("eval_*.json")):
            card = _load_scorecard(path)
            if card is not None:
                subject = card["subject"]
                reports[subject] = card
        _audit_evaluation(
            action="evaluation_read",
            entity_id=run_id,
            payload={"subjects": sorted(reports)},
        )
        created_at = manifest.get("created_at")
        return EvaluationDetailOut(
            run_id=str(manifest["run_id"]),
            created_at=created_at if isinstance(created_at, str) else None,
            reports=reports,
        )

    @app.get(
        "/predictions",
        response_model=PredictionPageOut,
        tags=["advisor"],
        summary="Paginated prediction list for the advisor review queue",
    )
    def list_predictions(
        status: Annotated[str | None, Query(description="4-value status filter")] = None,
        code_module: Annotated[str | None, Query(max_length=8)] = None,
        code_presentation: Annotated[str | None, Query(max_length=8)] = None,
        order_by: Annotated[
            str, Query(description="risk_score | uncertainty | scored_at")
        ] = "risk_score",
        order: Annotated[
            str | None, Query(description="Alias of order_by (accepted for convenience)")
        ] = None,
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> PredictionPageOut:
        prediction_repo, audit_repo = _repositories()
        try:
            page: PredictionPage = prediction_repo.list(
                status=status,
                code_module=code_module,
                code_presentation=code_presentation,
                order_by=order or order_by,
                limit=limit,
                offset=offset,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit_repo.append(
            _audit_event(
                action="prediction_list",
                entity_id=None,
                payload={
                    "status": status,
                    "code_module": code_module,
                    "code_presentation": code_presentation,
                    "order_by": order_by,
                    "limit": limit,
                    "offset": offset,
                    "returned": len(page.items),
                },
            )
        )
        return PredictionPageOut(
            items=[_to_out(item) for item in page.items],
            total=page.total,
            limit=page.limit,
            offset=page.offset,
        )

    # Declared BEFORE /predictions/{code_module}/... so the literal
    # "stats" segment is never captured by a path parameter.
    @app.get('/predictions/{code_module}/{code_presentation}/{student_key}/brief', response_model=BriefOut | None, tags=['advisor'])
    def latest_brief(code_module: str, code_presentation: str, student_key: str):
        brief_repo, _, _, _ = _brief_repositories()
        row = brief_repo.latest(code_module, code_presentation, student_key)
        _, audit_repo = _repositories()
        audit_repo.append(_audit_event('brief_read', str(row.brief_id) if row else None, {}, entity='brief'))
        return _to_brief_out(row) if row else None

    @app.get(
        "/predictions/stats",
        response_model=PredictionStatsOut,
        tags=["advisor"],
        summary="Aggregate prediction counts for the dashboard stat cards",
    )
    def prediction_stats(
        status: Annotated[
            str | None, Query(description="Optional status filter: "
                                        "only narrows flagged_total")
        ] = None,
        code_module: Annotated[str | None, Query(max_length=8)] = None,
        code_presentation: Annotated[str | None, Query(max_length=8)] = None,
    ) -> PredictionStatsOut:
        prediction_repo, audit_repo = _repositories()
        try:
            stats: PredictionStats = prediction_repo.stats(
                status=status,
                code_module=code_module,
                code_presentation=code_presentation,
                threshold=None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit_repo.append(
            _audit_event(
                action="prediction_stats",
                entity_id=None,
                payload={
                    "status": status,
                    "code_module": code_module,
                    "code_presentation": code_presentation,
                    "flagged_total": stats.flagged_total,
                },
            )
        )
        return PredictionStatsOut(
            flagged_total=stats.flagged_total,
            scored=stats.scored,
            insufficient_data=stats.insufficient_data,
            manual_review=stats.manual_review,
            no_prediction=stats.no_prediction,
            above_threshold=stats.above_threshold,
        )

    @app.get(
        "/predictions/{code_module}/{code_presentation}/{student_key}",
        response_model=PredictionOut,
        tags=["advisor"],
        summary="Detail for one prediction (composite PK of ml_predictions)",
    )
    def get_prediction(
        code_module: str,
        code_presentation: str,
        student_key: str,
    ) -> PredictionOut:
        prediction_repo, audit_repo = _repositories()
        record = prediction_repo.get(code_module, code_presentation, student_key)
        if record is None:
            raise HTTPException(status_code=404, detail="prediction_not_found")
        audit_repo.append(
            _audit_event(
                action="prediction_detail",
                entity_id=record.student_key,
                payload={
                    "code_module": record.code_module,
                    "code_presentation": record.code_presentation,
                    "status": record.status,
                    "run_id": record.run_id,
                },
            )
        )
        return _to_out(record)

    # Declared AFTER /predictions/{code_module}/{code_presentation}/
    # {student_key}: this route is one segment longer, so it never clashes
    # with the detail route's match.
    @app.get(
        "/predictions/{code_module}/{code_presentation}/{student_key}/activity",
        response_model=PredictionActivityOut,
        tags=["advisor"],
        summary=(
            "Raw OULAD behaviour stats for one student over the 4 weeks up "
            "to the day-27 cutoff (Student Profile cards)"
        ),
    )
    def get_prediction_activity(
        code_module: str,
        code_presentation: str,
        student_key: str,
    ) -> PredictionActivityOut:
        data_dir = _oulad_data_dir()
        _, audit_repo = _repositories()
        # student_key is one-way sha256: reverse-map by hashing every
        # id_student enrolled in this presentation (student_keys.py).
        id_student = resolve_student_id(
            data_dir, code_module, code_presentation, student_key
        )
        if id_student is None:
            raise HTTPException(status_code=404, detail="student_not_found")
        activity = build_student_activity(
            data_dir, code_module, code_presentation, id_student
        )
        audit_repo.append(
            _audit_event(
                action="prediction_activity",
                entity_id=f"{code_module}/{code_presentation}/{student_key}",
                payload={
                    "code_module": code_module,
                    "code_presentation": code_presentation,
                    "cutoff_day": STUDENT_ACTIVITY_CUTOFF_DAY,
                    "total_clicks": sum(
                        week["clicks"] for week in activity["weeks"]
                    ),
                },
            )
        )
        return PredictionActivityOut(**activity)

    @app.get(
        "/predictions/by-student/{student_key}",
        response_model=PredictionPageOut,
        tags=["advisor"],
        summary="All predictions for one pseudonymous student (may span modules)",
    )
    def list_predictions_for_student(
        student_key: str,
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> PredictionPageOut:
        prediction_repo, audit_repo = _repositories()
        try:
            page = prediction_repo.list(
                student_key=student_key, order_by="scored_at",
                limit=limit, offset=offset,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit_repo.append(
            _audit_event(
                action="prediction_student_lookup",
                entity_id=student_key,
                payload={"returned": len(page.items)},
            )
        )
        return PredictionPageOut(
            items=[_to_out(item) for item in page.items],
            total=page.total,
            limit=limit,
            offset=offset,
        )

    @app.post(
        "/briefs/generate",
        response_model=BriefOut,
        tags=["advisor"],
        summary="Generate (or regenerate) an advisor brief for one prediction",
    )
    def generate_brief(body: BriefGenerateRequest) -> BriefOut:
        logger.info(
            "[API BRIEF] POST /briefs/generate: %s/%s/%s (llm_configured=%s)",
            body.code_module,
            body.code_presentation,
            body.student_key,
            llm_configured,
        )
        prediction_repo, audit_repo = _repositories()
        brief_repo, _, llm_call_repo, _ = _brief_repositories()
        record = prediction_repo.get(
            body.code_module, body.code_presentation, body.student_key
        )
        if record is None:
            raise HTTPException(status_code=404, detail="prediction_not_found")

        prediction_ref = (
            f"{record.code_module}/{record.code_presentation}/{record.student_key}"
        )
        if llm_configured:
            # Minimal PII-free context only (hashed student_key, aggregates).
            result = brief_service.generate(prediction_ref, build_context(record))
        else:
            result = brief_service.make_fallback(
                prediction_ref, "llm_not_configured", status=STATUS_UNAVAILABLE
            )

        content = _brief_content(result)
        citations = _cited_evidence(result)
        active = brief_repo.get_active(
            record.code_module, record.code_presentation, record.student_key
        )
        if active is not None:
            # Regenerate: version+1 on the same brief row (mock behaviour).
            row = brief_repo.bump_version(
                active.brief_id, active.version + 1, content, citations
            )
        else:
            version = brief_repo.next_version(
                record.code_module,
                record.code_presentation,
                record.student_key,
            )
            row = brief_repo.insert(
                BriefRecord(
                    brief_id=None,
                    code_module=record.code_module,
                    code_presentation=record.code_presentation,
                    student_key=record.student_key,
                    version=version,
                    content=content,
                    citations=citations,
                    status="awaiting_review",
                    created_by=current_user.get().user_id if current_user.get() else None,
                )
            )

        if llm_configured:
            llm_call_repo.save(
                LLMCallRecord(
                    call_id=None,
                    brief_id=row.brief_id,
                    model=result.model_name
                    or settings.llm_model
                    or "unknown",
                    latency_ms=result.latency_ms or 0,
                    status=_llm_call_status(result),
                    cost_usd=result.cost_usd,
                    prompt_tokens=result.prompt_tokens,
                    completion_tokens=result.completion_tokens,
                )
            )
        audit_repo.append(
            _audit_event(
                action="brief_generate",
                entity_id=str(row.brief_id),
                entity="brief",
                payload={
                    "code_module": record.code_module,
                    "code_presentation": record.code_presentation,
                    "student_key": record.student_key,
                    "version": row.version,
                    "generation_status": result.status,
                    "error_reason": result.error_reason,
                },
            )
        )
        return _to_brief_out(row)

    @app.get(
        "/briefs/{brief_id}",
        response_model=BriefOut,
        tags=["advisor"],
        summary="One advisor brief by id",
    )
    def get_brief(brief_id: int) -> BriefOut:
        brief_repo, _, _, _ = _brief_repositories()
        row = brief_repo.get(brief_id)
        if row is None:
            raise HTTPException(status_code=404, detail="brief_not_found")
        return _to_brief_out(row)

    @app.put(
        "/briefs/{brief_id}",
        response_model=BriefOut,
        tags=["advisor"],
        summary=(
            "Advisor edit of a brief's editable content (no version bump, "
            "evidence citations untouched)"
        ),
    )
    def edit_brief(brief_id: int, body: dict[str, Any]) -> BriefOut:
        """Save advisor edits in place.

        Version is NOT bumped (only regeneration creates a new version),
        ``status`` and the persisted ``citations`` column are untouched.
        The edit is recorded in ``content`` (edited_at/edited_by/source_history)
        and in ``audit_logs`` (action ``brief_edit``).
        """
        brief_repo, _, _, user_repo = _brief_repositories()
        _, audit_repo = _repositories()
        row = brief_repo.get(brief_id)
        if row is None:
            raise HTTPException(status_code=404, detail="brief_not_found")

        updates = _validated_brief_edits(body)
        if not updates:
            raise HTTPException(
                status_code=400,
                detail=(
                    "empty_edit_payload (supply at least one of: summary, "
                    "reasons, support_suggestions, limitations)"
                ),
            )

        # TODO(M6 auth): replace the system principal with the authenticated
        # advisor; audit_logs.user_id is NOT NULL so an actor is required.
        user_id = actor_id(user_repo)
        content = dict(row.content or {})
        content.update(updates)
        edited_at = datetime.now(timezone.utc).isoformat()
        content["edited_at"] = edited_at
        content["edited_by"] = current_user.get().email if current_user.get() else SQLUserRepository.SYSTEM_EMAIL
        history = content.get("source_history")
        history = (
            [item for item in history if isinstance(item, str)]
            if isinstance(history, list)
            else []
        )
        if "advisor_edit" not in history:
            history.append("advisor_edit")
        content["source_history"] = history

        updated = brief_repo.update_content(brief_id, content)
        audit_repo.append(
            _audit_event(
                action="brief_edit",
                entity_id=str(brief_id),
                entity="brief",
                user_id=user_id,
                payload={
                    "fields": sorted(updates),
                    "edited_at": edited_at,
                },
            )
        )
        return _to_brief_out(updated)

    @app.post(
        "/briefs/{brief_id}/decision",
        response_model=BriefDecisionOut,
        tags=["advisor"],
        summary="Record the advisor's accept/reject decision for a brief",
    )
    def decide_brief(brief_id: int, body: BriefDecisionRequestBody) -> BriefDecisionOut:
        if body.decision not in ("accepted", "rejected"):
            raise HTTPException(
                status_code=400,
                detail="invalid_decision (must be 'accepted' or 'rejected')",
            )
        brief_repo, decision_repo, _, user_repo = _brief_repositories()
        _, audit_repo = _repositories()
        row = brief_repo.get(brief_id)
        if row is None:
            raise HTTPException(status_code=404, detail="brief_not_found")

        user_id = actor_id(user_repo)
        action = "accept" if body.decision == "accepted" else "reject"
        decision = decision_repo.save(
            DecisionRecord(
                decision_id=None,
                brief_id=brief_id,
                user_id=user_id,
                action=action,
                feedback=body.feedback.strip() if body.feedback else None,
            )
        )
        brief_repo.set_status(brief_id, "accepted" if action == "accept" else "rejected")
        audit_repo.append(
            _audit_event(
                action="brief_decision",
                entity_id=str(brief_id),
                entity="brief",
                payload={"decision": body.decision, "action": action},
            )
        )
        decided_at = decision.decided_at or datetime.now(timezone.utc)
        return BriefDecisionOut(
            brief_id=brief_id,
            decision=body.decision,
            decided_at=decided_at.isoformat(),
            feedback=decision.feedback,
        )

    # --- Interactive Advisor Chatbot Endpoints (/briefs/chat/...) ---------------

    def _build_chat_context_for(record: MLPredictionRecord) -> dict[str, Any]:
        data_dir: Path | None = None
        if settings.oulad_data_dir:
            p = Path(settings.oulad_data_dir)
            if p.is_dir():
                data_dir = p
        return build_chat_context(
            record,
            data_dir=data_dir,
            max_input_tokens=settings.llm_max_input_tokens,
        )

    @app.get(
        "/briefs/chat/quick-prompts",
        response_model=list[str],
        tags=["advisor", "chat"],
        summary="List recommended starter questions for advisor chat",
    )
    def list_quick_prompts() -> list[str]:
        return AdvisorChatService.get_quick_prompts()

    @app.post(
        "/briefs/chat/sessions",
        response_model=ChatSessionOut,
        tags=["advisor", "chat"],
        summary="Create or resume an active chat session for a student prediction",
    )
    def create_or_resume_chat_session(
        body: ChatSessionCreateRequest,
    ) -> ChatSessionOut:
        logger.info(
            "[API CHAT] POST /briefs/chat/sessions: student=%s (%s-%s)",
            body.student_key,
            body.code_module,
            body.code_presentation,
        )
        chat_repo, pred_repo, _, user_repo, audit_repo, _ = _chat_repositories()
        prediction = pred_repo.get(
            body.code_module, body.code_presentation, body.student_key
        )
        if prediction is None:
            raise HTTPException(status_code=404, detail="prediction_not_found")

        context = _build_chat_context_for(prediction)
        user_id = actor_id(user_repo)
        session_title = body.title or f"Tư vấn SV {body.student_key} ({body.code_module}-{body.code_presentation})"
        session_record = ChatSessionRecord(
            session_id=None,
            student_key=body.student_key,
            code_module=body.code_module,
            code_presentation=body.code_presentation,
            user_id=user_id,
            title=session_title,
            status="active",
        )

        if hasattr(chat_repo, "get_or_create_active_session"):
            session_obj, created = chat_repo.get_or_create_active_session(session_record)
        else:
            active = chat_repo.get_active_session(
                body.code_module, body.code_presentation, body.student_key
            )
            if active is not None:
                return _to_chat_session_out(active, context)
            session_obj = chat_repo.create_session(session_record)
            created = True

        if created:
            audit_repo.append(
                _audit_event(
                    action="chat_session_create",
                    entity_id=str(session_obj.session_id),
                    entity="chat_session",
                    payload={
                        "code_module": body.code_module,
                        "code_presentation": body.code_presentation,
                        "student_key": body.student_key,
                    },
                )
            )
        return _to_chat_session_out(session_obj, context)

    @app.get(
        "/briefs/chat/sessions/{session_id}",
        response_model=ChatSessionOut,
        tags=["advisor", "chat"],
        summary="Get details of a chat session",
    )
    def get_chat_session(session_id: int) -> ChatSessionOut:
        chat_repo, pred_repo, _, _, _, _ = _chat_repositories()
        session = chat_repo.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="chat_session_not_found")
        require_session_access(session)
        prediction = pred_repo.get(
            session.code_module, session.code_presentation, session.student_key
        )
        context = _build_chat_context_for(prediction) if prediction is not None else None
        return _to_chat_session_out(session, context)

    @app.get(
        "/briefs/chat/sessions/{session_id}/messages",
        response_model=list[ChatMessageOut],
        tags=["advisor", "chat"],
        summary="List messages in a chat session",
    )
    def list_chat_messages(
        session_id: int,
        limit: Annotated[int, Query(description="Limit messages", ge=1, le=200)] = 50,
        offset: Annotated[int, Query(description="Offset", ge=0)] = 0,
    ) -> list[ChatMessageOut]:
        chat_repo, _, _, _, _, _ = _chat_repositories()
        session = chat_repo.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="chat_session_not_found")
        require_session_access(session)
        messages = chat_repo.list_messages(session_id, limit=limit, offset=offset)
        return [_to_chat_message_out(m) for m in messages]

    @app.post(
        "/briefs/chat/sessions/{session_id}/messages",
        response_model=ChatMessageOut,
        tags=["advisor", "chat"],
        summary="Send a message to the advisor assistant and get a reply",
    )
    def send_chat_message(
        session_id: int,
        body: ChatMessageSendRequest,
    ) -> ChatMessageOut:
        logger.info("[API CHAT] session=%s message_length=%s", session_id, len(body.content))
        chat_repo, pred_repo, _, _, audit_repo, llm_repo = _chat_repositories()
        session = chat_repo.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="chat_session_not_found")
        require_session_access(session)
        if session.status != "active":
            raise HTTPException(
                status_code=400,
                detail=f"chat_session_not_active (status is '{session.status}')",
            )

        prediction = pred_repo.get(
            session.code_module, session.code_presentation, session.student_key
        )
        if prediction is None:
            raise HTTPException(status_code=404, detail="prediction_not_found")

        context = _build_chat_context_for(prediction)

        # 1. Store the advisor's message
        chat_repo.add_message(
            ChatMessageRecord(
                message_id=None,
                session_id=session_id,
                role="advisor",
                content=body.content,
                cited_evidence=[],
                tokens_used=0,
            )
        )

        # 2. Retrieve conversation history
        history = chat_repo.recent_messages(session_id, limit=2 * settings.chat_history_window_pairs + 1)

        # 3. Call chat service for assistant reply
        reply_content, cited_evidence, tokens_used, model_name = chat_service.reply(
            session_id=session_id,
            user_message=body.content,
            history=history,
            context=context,
            on_call=llm_repo.save,
        )

        # 4. Store the assistant's response
        assistant_msg = chat_repo.add_message(
            ChatMessageRecord(
                message_id=None,
                session_id=session_id,
                role="assistant",
                content=reply_content,
                cited_evidence=cited_evidence,
                tokens_used=tokens_used,
            )
        )

        # 5. Log audit trail
        audit_repo.append(
            _audit_event(
                action="chat_message_turn",
                entity_id=str(session_id),
                entity="chat_session",
                payload={
                    "advisor_msg_length": len(body.content),
                    "reply_length": len(reply_content),
                    "provenance": chat_provenance(),
                    "model": model_name,
                    "tokens_used": tokens_used,
                },
            )
        )

        return _to_chat_message_out(assistant_msg)

    @app.post(
        "/briefs/chat/sessions/{session_id}/finalize-brief",
        response_model=BriefOut,
        tags=["advisor", "chat"],
        summary="Synthesize the chat session into an official Brief record",
    )
    def finalize_chat_to_brief(
        session_id: int,
        body: ChatFinalizeBriefRequest | None = None,
    ) -> BriefOut:
        logger.info("[API CHAT] POST /briefs/chat/sessions/%s/finalize-brief", session_id)
        chat_repo, pred_repo, brief_repo, user_repo, audit_repo, llm_repo = _chat_repositories()
        session = chat_repo.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="chat_session_not_found")
        require_session_access(session)
        if session.status != "active":
            raise HTTPException(
                status_code=400,
                detail=f"chat_session_not_active (status is '{session.status}')",
            )

        prediction = pred_repo.get(
            session.code_module, session.code_presentation, session.student_key
        )
        if prediction is None:
            raise HTTPException(status_code=404, detail="prediction_not_found")

        context = _build_chat_context_for(prediction)
        history = chat_repo.recent_messages(session_id, limit=50)
        synthesis_calls = []

        # Synthesize into an AdvisorBriefDraft
        draft = chat_service.finalize_to_brief(
            session_id=session_id,
            history=history,
            context=context,
            on_call=synthesis_calls.append,
        )

        if body and body.advisor_notes:
            draft.limitations.append(f"Ghi chú cố vấn: {body.advisor_notes}")

        user_id = actor_id(user_repo)

        # Build mock result for _brief_content
        from types import SimpleNamespace
        generation_result = SimpleNamespace(
            status=draft.generation_status,
            draft=draft,
            model_name=synthesis_calls[-1].model if synthesis_calls else 'advisor_chat_synthesizer',
            provenance=chat_provenance(),
            latency_ms=synthesis_calls[-1].latency_ms if synthesis_calls else None,
            error_reason=None,
        )

        # Save to briefs table
        content = _brief_content(generation_result)
        citations = _cited_evidence(generation_result)
        active = brief_repo.get_active(
            session.code_module, session.code_presentation, session.student_key
        )
        if active is not None:
            saved_brief = brief_repo.bump_version(
                active.brief_id, active.version + 1, content, citations
            )
        else:
            version = brief_repo.next_version(
                session.code_module,
                session.code_presentation,
                session.student_key,
            )
            saved_brief = brief_repo.insert(
                BriefRecord(
                    brief_id=None,
                    code_module=session.code_module,
                    code_presentation=session.code_presentation,
                    student_key=session.student_key,
                    version=version,
                    content=content,
                    citations=citations,
                    status="awaiting_review",
                    created_by=user_id,
                )
            )

        for call in synthesis_calls:
            call.brief_id = saved_brief.brief_id
            llm_repo.save(call)

        # Update chat session status to finalized and link brief_id
        chat_repo.update_session(
            session_id,
            status="finalized",
            brief_id=saved_brief.brief_id,
        )

        audit_repo.append(
            _audit_event(
                action="chat_finalize_brief",
                entity_id=str(saved_brief.brief_id),
                entity="brief",
                payload={"session_id": session_id},
            )
        )

        return _to_brief_out(saved_brief)

    @app.get(
        "/audit-logs",
        response_model=AuditLogListOut,
        tags=["admin"],
        summary="Read audit logs for the admin system journal (read-only)",
    )
    def list_audit_logs(
        limit: Annotated[
            int, Query(description="Page size, 1-200")
        ] = AUDIT_LOGS_DEFAULT_LIMIT,
        action: Annotated[
            str | None, Query(max_length=64, description="Exact action filter")
        ] = None,
        entity: Annotated[
            str | None, Query(max_length=64, description="Exact entity filter")
        ] = None,
    ) -> AuditLogListOut:
        if _session_factory is None:
            raise HTTPException(
                status_code=503,
                detail="database_not_configured (set DATABASE_URL)",
            )
        # Validated in-route (not via Query(ge/le)) so an out-of-range
        # limit answers the contract's 400 instead of FastAPI's 422.
        if limit < 1 or limit > AUDIT_LOGS_MAX_LIMIT:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"invalid_limit (must be 1-{AUDIT_LOGS_MAX_LIMIT})"
                ),
            )
        audit_repo = SQLAuditLogRepository(_session_factory)
        page = audit_repo.list_logs(limit=limit, action=action, entity=entity)
        # Deliberately NOT audited: reading the audit trail must not add
        # noise to the trail itself.
        return AuditLogListOut(
            logs=[_to_audit_out(entry) for entry in page.items],
            total=page.total,
            limit=limit,
            actions=audit_repo.distinct_actions(),
            entities=audit_repo.distinct_entities(),
        )

    return app


def _audit_event(
    action: str,
    entity_id: str | None,
    payload: dict[str, Any],
    entity: str = "ml_prediction",
    user_id: int | None = None,
) -> AuditLogRecord:
    return AuditLogRecord(
        log_id=None,
        user_id=user_id if user_id is not None else (current_user.get().user_id if current_user.get() else None),
        action=action,
        entity=entity,
        entity_id=entity_id,
        payload=payload,
    )


def _brief_content(result: Any) -> dict[str, Any]:
    """Serialize a BriefGenerationResult into the briefs.content JSONB."""
    draft = result.draft
    return {
        "summary": draft.summary if draft else "",
        "reasons": [
            {
                "text": reason.text,
                "evidence_features": list(reason.evidence_features),
            }
            for reason in (draft.reasons if draft else [])
        ],
        "support_suggestions": (
            list(draft.support_template_ids) if draft else []
        ),
        "limitations": list(draft.limitations) if draft else [],
        "generation_status": result.status,
        "model_name": result.model_name,
        "latency_ms": result.latency_ms,
        "error_reason": result.error_reason,
        "provenance": getattr(result, "provenance", None),
        # Fresh LLM content replaces any previous advisor edit: the new
        # version has not been edited yet and starts with a clean history.
        "edited_at": None,
        "source_history": [],
    }


def _cited_evidence(result: Any) -> list[dict[str, Any]]:
    """Only evidence actually cited by a (grounded) reason is persisted."""
    if result.draft is None:
        return []
    cited = {
        name
        for reason in result.draft.reasons
        for name in reason.evidence_features
    }
    evidence_out = []
    for evidence in result.draft.evidence:
        if evidence.feature_name in cited:
            sem = resolve_feature_semantics(evidence.feature_name)
            friendly_name = sem.get("ten", evidence.feature_name)
            evidence_out.append(
                {
                    "feature_name": evidence.feature_name,
                    "display_name": friendly_name,
                    "raw_feature_name": evidence.feature_name,
                    "observed_value": evidence.observed_value,
                    "contribution": evidence.contribution,
                    "unit": sem.get("don_vi", ""),
                }
            )
    return evidence_out


def _llm_call_status(result: Any) -> str:
    """Map a generation result to the llm_calls.status enum."""
    if result.status == "generated":
        return "ok"
    if result.error_reason and result.error_reason.startswith("llm_error"):
        return "api_error"
    return "validation_failed"


def _to_chat_session_out(
    record: ChatSessionRecord, context: dict[str, Any] | None = None
) -> ChatSessionOut:
    created_at_str = record.created_at.isoformat() if record.created_at else None
    updated_at_str = record.updated_at.isoformat() if record.updated_at else None
    prompts = AdvisorChatService.get_quick_prompts(context)
    return ChatSessionOut(
        session_id=record.session_id or 0,
        student_key=record.student_key,
        code_module=record.code_module,
        code_presentation=record.code_presentation,
        user_id=record.user_id,
        title=record.title,
        status=record.status,
        brief_id=record.brief_id,
        created_at=created_at_str,
        updated_at=updated_at_str,
        quick_prompts=prompts,
    )


def _to_chat_message_out(record: ChatMessageRecord) -> ChatMessageOut:
    created_at_str = record.created_at.isoformat() if record.created_at else None
    return ChatMessageOut(
        message_id=record.message_id or 0,
        session_id=record.session_id,
        role=record.role,
        content=record.content,
        cited_evidence=record.cited_evidence,
        tokens_used=record.tokens_used,
        created_at=created_at_str,
    )


def _to_brief_out(record: BriefRecord) -> BriefOut:
    content = record.content or {}
    reasons: list[BriefReasonOut] = []
    for item in content.get("reasons") or []:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        features = item.get("evidence_features")
        reasons.append(
            BriefReasonOut(
                text=item["text"],
                evidence_features=[
                    name
                    for name in (features if isinstance(features, list) else [])
                    if isinstance(name, str)
                ],
            )
        )
    created_at = record.created_at
    raw_edited_at = content.get("edited_at")
    return BriefOut(
        brief_id=record.brief_id,
        code_module=record.code_module,
        code_presentation=record.code_presentation,
        student_key=record.student_key,
        version=record.version,
        status=str(content.get("generation_status") or STATUS_UNAVAILABLE),
        review_status=record.status,
        summary=str(content.get("summary") or ""),
        reasons=reasons,
        support_suggestions=[
            item
            for item in (content.get("support_suggestions") or [])
            if isinstance(item, str)
        ],
        limitations=[
            item
            for item in (content.get("limitations") or [])
            if isinstance(item, str)
        ],
        model_name=(
            content.get("model_name")
            if isinstance(content.get("model_name"), str)
            else None
        ),
        latency_ms=(
            content.get("latency_ms")
            if isinstance(content.get("latency_ms"), int)
            else None
        ),
        created_at=created_at.isoformat() if created_at else None,
        edited_at=raw_edited_at if isinstance(raw_edited_at, str) else None,
    )


def _to_audit_out(entry: AuditLogEntry) -> AuditLogOut:
    return AuditLogOut(
        log_id=entry.log_id,
        at=entry.at.isoformat() if entry.at else None,
        user_id=entry.user_id,
        actor_email=entry.actor_email,
        actor_name=entry.actor_name,
        action=entry.action,
        entity=entry.entity,
        entity_id=entry.entity_id,
        payload=entry.payload or {},
    )


def _validated_brief_edits(body: dict[str, Any]) -> dict[str, Any]:
    """Keep only the four editable brief fields and validate their shapes.

    Unknown keys (``brief_id``/``student_key``/``code_module``/...) are
    deliberately ignored — identity fields can never be edited. Raises 400
    when a present editable field has the wrong shape; returns ``{}`` when
    no editable field was supplied at all.
    """
    errors: list[str] = []
    updates: dict[str, Any] = {}

    if "summary" in body:
        summary = body["summary"]
        if not isinstance(summary, str) or not summary.strip():
            errors.append("summary must be a non-empty string")
        else:
            updates["summary"] = summary

    if "reasons" in body:
        raw_reasons = body["reasons"]
        if not isinstance(raw_reasons, list):
            errors.append("reasons must be a list of {text, evidence_features}")
        elif any(
            not isinstance(item, dict) or not isinstance(item.get("text"), str)
            for item in raw_reasons
        ):
            errors.append(
                "reasons must be a list of {text, evidence_features}"
            )
        else:
            updates["reasons"] = [
                {
                    "text": item["text"],
                    "evidence_features": [
                        name
                        for name in (
                            item.get("evidence_features")
                            if isinstance(item.get("evidence_features"), list)
                            else []
                        )
                        if isinstance(name, str)
                    ],
                }
                for item in raw_reasons
            ]

    for key in ("support_suggestions", "limitations"):
        if key in body:
            raw_items = body[key]
            if not isinstance(raw_items, list):
                errors.append(f"{key} must be a list of strings")
            else:
                updates[key] = [
                    item for item in raw_items if isinstance(item, str)
                ]

    if errors:
        raise HTTPException(
            status_code=400,
            detail="invalid_edit_payload: " + "; ".join(errors),
        )
    return updates


class AuthenticationController:
    def login(self, email: str, password: str) -> dict[str, str]:
        """TODO: authenticate, issue token, and audit the login attempt."""
        raise NotImplementedError

    def current_user(self, token: str) -> UserRecord:
        """TODO: resolve the current user and enforce active-account policy."""
        raise NotImplementedError


class PredictionController:
    def list_students(self, filters: StudentListFilters) -> list[MLPredictionRecord]:
        """TODO: return paginated predictions for an advisor's review queue."""
        raise NotImplementedError

    def get_student(
        self, code_module: str, code_presentation: str, student_key: str
    ) -> MLPredictionRecord:
        """TODO: return a prediction detail and safe display metadata."""
        raise NotImplementedError


class BriefController:
    def generate(
        self, code_module: str, code_presentation: str, student_key: str,
        actor: UserRecord,
    ) -> BriefRecord:
        """TODO: request an M8 draft and persist a new brief version."""
        raise NotImplementedError

    def edit(self, brief_id: int, content: dict[str, Any],
             actor: UserRecord) -> BriefRecord:
        """TODO: save edits as a new immutable brief version."""
        raise NotImplementedError

    def decide(self, brief_id: int, request: DecisionRequest,
               actor: UserRecord) -> BriefRecord:
        """TODO: persist advisor accept/reject and feedback."""
        raise NotImplementedError


class LearnGuardApi:
    """Owns API route wiring and application lifecycle."""

    def create_app(self) -> FastAPI:
        """Build the FastAPI app via the module-level factory."""
        return create_app()
