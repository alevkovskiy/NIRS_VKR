import asyncio
import logging
import re
from collections.abc import Iterator
from datetime import timedelta

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from config import get_settings
from database import get_engine
from models import Pipeline, Run
from services.github import GitHubClient, get_github
from services.runs import RESULT, STATUS, parsed_date

logger = logging.getLogger(__name__)
WORKFLOW_PATH = re.compile(r"\.github/workflows/([A-Za-z0-9._-]+\.ya?ml)(?:@.*)?")
PORTAL_TITLE = re.compile(r"NIRS ([0-9a-f-]{36})")


def import_runs(db: Session, builds: Iterator[dict]) -> int:
    imported = 0
    for build in builds:
        path = WORKFLOW_PATH.fullmatch(build.get("path") or "")
        external_id = build.get("id")
        status = STATUS.get(build.get("status"))
        if path is None or not external_id or not status:
            continue
        workflow = path[1]
        branch = build.get("head_branch") or "—"
        title = build.get("display_title") or build.get("name") or workflow
        event = build.get("event")
        portal_title = (
            PORTAL_TITLE.fullmatch(title) if event == "workflow_dispatch" else None
        )
        if portal_title:
            local_run = db.scalar(
                select(Run)
                .join(Pipeline)
                .where(
                    Run.request_id == portal_title[1],
                    Pipeline.workflow_file == workflow,
                    Run.branch == branch,
                )
            )
            if local_run:
                # The owner's existing run already appears in the personal history.
                continue
        elif event == "workflow_dispatch" and status != "completed":
            created_at = parsed_date(build.get("created_at"))
            # Wait for run-name only when a matching portal dispatch may be resolving.
            if created_at and db.scalar(
                select(Run.id)
                .join(Pipeline)
                .where(
                    Pipeline.workflow_file == workflow,
                    Run.branch == branch,
                    Run.request_id.is_not(None),
                    Run.external_run_id.is_(None),
                    Run.status.in_(("pending", "queued", "submission_unknown")),
                    Run.created_at.between(
                        created_at - timedelta(seconds=60), created_at
                    ),
                )
                .limit(1)
            ):
                continue

        db.execute(
            insert(Pipeline)
            .values(
                workflow_file=workflow,
                name=(build.get("name") or workflow)[:200],
                description="Импортировано из GitHub Actions",
                launch_enabled=False,
            )
            .on_conflict_do_nothing(index_elements=[Pipeline.workflow_file])
        )
        pipeline_id = db.scalar(
            select(Pipeline.id).where(Pipeline.workflow_file == workflow)
        )
        result = RESULT.get(build.get("conclusion")) if status == "completed" else None
        values = {
            "external_run_id": external_id,
            "name": title[:200],
            "branch": branch,
            "source_event": event,
            "status": status,
            "result": "partially_succeeded" if result == "skipped" else result,
            "commit_sha": build.get("head_sha"),
            "started_at": parsed_date(build.get("run_started_at")),
            "external_updated_at": parsed_date(build.get("updated_at")),
        }
        created_at = parsed_date(build.get("created_at"))
        statement = insert(Run).values(
            pipeline_id=pipeline_id,
            **values,
            **({"created_at": created_at} if created_at else {}),
        )
        cursor = db.execute(
            statement.on_conflict_do_update(
                index_elements=[Run.external_run_id],
                set_=values,
                where=Run.user_id.is_(None)
                & or_(
                    Run.external_updated_at.is_(None),
                    Run.external_updated_at < statement.excluded.external_updated_at,
                ),
            )
        )
        imported += cursor.rowcount
    db.commit()
    return imported


def sync_repository(github: GitHubClient | None = None) -> int:
    github = github or get_github()
    builds = list(github.repository_runs())
    with Session(get_engine()) as db:
        return import_runs(db, iter(builds))


async def sync_action_history() -> None:
    interval = get_settings().github_sync_interval
    while True:
        try:
            await asyncio.to_thread(sync_repository)
        except Exception:
            logger.exception("Could not sync GitHub Actions history")
        await asyncio.sleep(interval)
