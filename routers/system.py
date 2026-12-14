from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from config import get_settings
from security import CurrentUser
from services.github import SubmissionUnknown, get_github
from services.ollama import OllamaClient, get_ollama

router = APIRouter(tags=["System"])


@router.get("/api/system/status")
def status(user: CurrentUser, ollama: Annotated[OllamaClient, Depends(get_ollama)]):
    settings = get_settings()
    return {
        "ollama": {"model": settings.ollama_model, "available": ollama.available()},
        "github": {"configured": settings.github_configured},
        "rollback_available": (
            user.is_operator
            and settings.github_configured
            and settings.portal_rollback_enabled
        ),
    }


@router.post("/api/system/rollback", status_code=202)
def rollback(user: CurrentUser):
    settings = get_settings()
    if not user.is_operator or not settings.portal_rollback_enabled:
        raise HTTPException(403, "Откат портала недоступен.")
    actions_url = (
        f"https://github.com/{settings.github_owner}/{settings.github_repo}"
        "/actions/workflows/deploy.yml"
    )
    try:
        result = get_github().rollback_portal()
    except SubmissionUnknown:
        return {"actions_url": actions_url, "submission_unknown": True}
    run_id = result.get("workflow_run_id")
    if type(run_id) is int and run_id > 0:
        actions_url = (
            f"https://github.com/{settings.github_owner}/{settings.github_repo}"
            f"/actions/runs/{run_id}"
        )
    return {"actions_url": actions_url, "submission_unknown": False}
