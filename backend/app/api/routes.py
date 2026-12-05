from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from slowapi import Limiter
from slowapi.util import get_remote_address

from app.config import settings
from app.models.evaluation import EvaluationSuiteReport
from app.models.incident import IncidentDetail, IncidentSummary
from app.models.investigation import InvestigationReport
from app.models.runbook import CreateRunbook
from app.services.evaluator import evaluation_engine
from app.services.incident_repository import incident_repo
from app.services.investigator import RetrievalMode, investigator_service
from app.services.vector_store import vector_store

limiter = Limiter(key_func=get_remote_address)
router = APIRouter(prefix="/api/v1")


@router.get("/health", tags=["System"])
def health_check():
    try:
        with incident_repo.get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1;")
        active_provider = settings.resolve_llm_provider()
        return {
            "status": "healthy",
            "database": "connected",
            "provider": active_provider,
            "model": settings.resolve_llm_model(active_provider),
            "embedding_provider": settings.resolve_embedding_provider(),
            "retrieval_mode": settings.RETRIEVAL_MODE,
        }
    except Exception as e:
        return {
            "status": "degraded",
            "error": str(e),
        }


@router.post("/runbooks", tags=["Knowledge"])
def create_runbook(payload: CreateRunbook):
    """Chunk, embed, and index a new runbook or historical post-mortem into pgvector."""
    try:
        new_id = vector_store.add_runbook(
            title=payload.title,
            service=payload.service,
            doc_type=payload.doc_type,
            content=payload.content,
        )
        return {"id": new_id, "title": payload.title, "status": "indexed"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to index runbook: {e!s}")


@router.get("/runbooks/search", tags=["Knowledge"])
def search_runbooks(
    query: str,
    limit: int = 2,
    mode: Literal["dense", "hybrid"] = "dense",
):
    try:
        if mode == "hybrid":
            matches = vector_store.search_hybrid_docs(query, limit=limit)
        else:
            matches = vector_store.search_similar_docs(query, limit=limit)
        return {"matches": matches}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Search failed: {e!s}")


@router.get("/incidents", response_model=list[IncidentSummary], tags=["Incidents"])
def list_incidents():
    return incident_repo.list_all_summaries()


@router.get("/incidents/{incident_id}", response_model=IncidentDetail, tags=["Incidents"])
def get_incident(incident_id: str):
    inc = incident_repo.get_incident_by_id(incident_id)
    if not inc:
        raise HTTPException(status_code=404, detail="Incident not found")
    return inc


@router.post("/incidents/ingest", response_model=IncidentSummary, tags=["Incidents"])
def ingest_incident(incident: IncidentDetail):
    """Live Telemetry Webhook: Ingest production incidents from AlertManager, Datadog, PagerDuty, or UI."""
    try:
        incident_repo.save_incident(incident)
        return IncidentSummary(
            id=incident.id,
            title=incident.title,
            service=incident.service,
            severity=incident.severity,
            created_at=incident.created_at,
            status=incident.status,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Ingestion failed: {e!s}")


@router.post("/incidents/{incident_id}/investigate", response_model=InvestigationReport, tags=["Investigation"])
@limiter.limit("5/minute")
def investigate_incident(request: Request, incident_id: str):
    inc = incident_repo.get_incident_by_id(incident_id)
    if not inc:
        raise HTTPException(status_code=404, detail="Incident not found")

    try:
        return investigator_service.investigate(inc)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Investigation failed: {e!s}")


@router.post("/evaluations/run", response_model=EvaluationSuiteReport, tags=["Evaluation"])
@limiter.limit("2/minute")
def run_evaluation_suite(
    request: Request,
    mode: Literal["quick", "full"] = "quick",
    retrieval_mode: RetrievalMode | None = None,
):
    try:
        return evaluation_engine.run_suite(mode=mode, retrieval_mode=retrieval_mode)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Evaluation failed: {e!s}")
