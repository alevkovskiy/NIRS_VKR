from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

import main
from database import get_db
from models import Artifact, Chat, Job, Message, Pipeline, Run, User
from models.entities import AccessSession
from routers import auth
from services.github import SubmissionUnknown
from services.ollama import get_ollama


class TestModel:
    def generate(self, messages):
        assert messages[-1]["content"]
        return "Проверьте журнал компилятора."

    def available(self):
        return True


@pytest.fixture
def client(session):
    main.app.dependency_overrides[get_db] = lambda: session
    main.app.dependency_overrides[get_ollama] = TestModel
    auth._attempts.clear()
    with TestClient(main.app) as client:
        yield client
    main.app.dependency_overrides.clear()


def account(client, email="owner@example.com"):
    data = {"email": email, "password": "local-test-password"}
    assert client.post("/auth/register/send", json=data).status_code == 201
    response = client.post("/auth/send", json=data)
    assert response.status_code == 200
    return {"Authorization": "Bearer " + response.json()["access_token"]}


def test_authentication_logout_and_expiry(client, session):
    headers = account(client)
    assert client.get("/api/chats").status_code == 401
    assert client.get("/api/chats", headers=headers).status_code == 200
    stored = session.scalar(select(User))
    assert stored.password_hash.startswith("scrypt$")
    assert stored.password_hash != "local-test-password"
    token = session.scalar(select(AccessSession))
    assert token.token_hash not in headers["Authorization"]
    token.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()
    assert client.get("/api/chats", headers=headers).status_code == 401
    headers = {
        "Authorization": "Bearer "
        + client.post(
            "/auth/send",
            json={"email": "owner@example.com", "password": "local-test-password"},
        ).json()["access_token"]
    }
    assert client.post("/auth/logout", headers=headers).status_code == 204
    assert client.get("/api/chats", headers=headers).status_code == 401
    assert (
        client.post(
            "/auth/register/send",
            json={"email": "OWNER@example.com", "password": "local-test-password"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            "/auth/send",
            json={"email": "owner@example.com", "password": "wrong-password"},
        ).status_code
        == 401
    )


def test_chat_history_is_private_and_failed_generation_is_atomic(client, session):
    headers = account(client)
    other = account(client, "other@example.com")
    chat_id = client.post("/chats/new", json={}, headers=headers).json()["id"]
    url = f"/api/chats/{chat_id}"
    assert client.get(url, headers=other).status_code == 404
    assert (
        client.post(
            url + "/messages", headers=other, json={"content": "hello"}
        ).status_code
        == 404
    )
    assert (
        client.post(
            url + "/messages", headers=headers, json={"content": "   "}
        ).status_code
        == 422
    )
    assert (
        client.post(
            url + "/messages", headers=headers, json={"content": "Ошибка сборки"}
        ).status_code
        == 200
    )
    history = client.get(url, headers=headers).json()["messages"]
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert client.get("/api/chats?q=Ошибка", headers=headers).json()[0]["id"] == chat_id
    assert client.get("/api/chats", headers=other).json() == []

    class FailingModel(TestModel):
        def generate(self, messages):
            raise HTTPException(503, "Model unavailable")

    main.app.dependency_overrides[get_ollama] = FailingModel
    assert (
        client.post(
            url + "/messages", headers=headers, json={"content": "Следующий вопрос"}
        ).status_code
        == 503
    )
    assert len(client.get(url, headers=headers).json()["messages"]) == 2
    assert session.get(Chat, chat_id).generation_id is None
    chat = session.get(Chat, chat_id)
    chat.generation_id = "other-request"
    chat.generation_started_at = datetime.now(UTC)
    session.commit()
    assert (
        client.post(
            url + "/messages", headers=headers, json={"content": "Ещё вопрос"}
        ).status_code
        == 409
    )


def test_chat_accepts_log_and_preserves_filename_and_context(client, monkeypatch):
    headers = account(client)
    chat_id = client.post("/chats/new", headers=headers, json={}).json()["id"]
    url = f"/api/chats/{chat_id}/messages"
    prompts = []

    def generate(_self, messages):
        prompts.append(messages)
        return "**Сборка успешна**"

    monkeypatch.setattr(TestModel, "generate", generate)
    response = client.post(
        url,
        headers=headers,
        json={
            "attachment": {
                "name": "build.log",
                "text": "start\n"
                + "ordinary line\n" * 75_000
                + "27 passed\npassword=dummy-value\nWrote: nirs.rpm",
            }
        },
    )
    assert response.status_code == 200
    assert response.json()["user_message"]["attachment_name"] == "build.log"
    assert "27 passed" in prompts[0][-1]["content"]
    assert "Wrote: nirs.rpm" in prompts[0][-1]["content"]
    assert "dummy-value" not in prompts[0][-1]["content"]
    assert len(prompts[0][-1]["content"]) < 4000
    history = client.get(f"/api/chats/{chat_id}", headers=headers).json()["messages"]
    assert history[0]["attachment_name"] == "build.log"
    assert "attachment_excerpt" not in history[0]
    assert client.post(url, headers=headers, json={"content": "Какой итог?"}).is_success
    assert "27 passed" in prompts[1][0]["content"]


def test_chat_reports_message_length_and_rejects_binary_attachment(client):
    headers = account(client)
    chat_id = client.post("/chats/new", headers=headers, json={}).json()["id"]
    url = f"/api/chats/{chat_id}/messages"
    oversized = client.post(url, headers=headers, json={"content": "а" * 6001})
    assert oversized.status_code == 422
    assert "Сообщение слишком большое" in oversized.json()["detail"][0]["msg"]
    binary = client.post(
        url,
        headers=headers,
        json={"attachment": {"name": "build.log", "text": "binary\x00data"}},
    )
    assert binary.status_code == 422
    assert client.get(f"/api/chats/{chat_id}", headers=headers).json()["messages"] == []


class FakeGitHub:
    calls = 0

    def start(self, workflow_file, branch, request_id):
        self.request_id = request_id
        self.calls += 1
        return {"id": 601, "name": "Aurora #601"}

    def build(self, run_id):
        return {
            "id": 601,
            "path": ".github/workflows/portal.yml",
            "head_branch": "main",
            "display_title": f"NIRS {self.request_id}",
            "status": "completed",
            "conclusion": "failure",
            "head_sha": "abc123",
            "run_started_at": "2026-11-13T10:00:00Z",
            "updated_at": "2026-11-13T10:10:00Z",
        }

    def jobs(self, run_id):
        return [
            {
                "id": 5,
                "name": "Compile",
                "started_at": "2026-11-13T10:00:00Z",
                "completed_at": "2026-11-13T10:01:00Z",
                "status": "completed",
                "conclusion": "failure",
            }
        ]

    def artifacts(self, run_id):
        return [{"id": 9, "name": "test-report", "expired": False}]

    def log(self, run_id, log_id):
        return "compiler error: missing Qt header\npassword=hidden"

    def download(self, run_id, name):
        yield b"PK-test-archive"


def test_run_waits_for_github_request_title_before_accepting_jobs(
    client, session, monkeypatch
):
    headers = account(client)
    pipeline = Pipeline(name="Portal", workflow_file="portal.yml")
    session.add(pipeline)
    session.commit()
    fake = FakeGitHub()
    original = fake.build
    monkeypatch.setattr("routers.pipelines.get_github", lambda: fake)
    monkeypatch.setattr("routers.runs.get_github", lambda: fake)
    run_id = client.post(
        f"/pipelines/{pipeline.id}/start", headers=headers, json={}
    ).json()["id"]
    monkeypatch.setattr(
        fake,
        "build",
        lambda run_id: dict(
            original(run_id),
            name="Portal CI",
            display_title="Portal CI",
            status="queued",
            conclusion=None,
        ),
    )
    response = client.get(f"/api/runs/{run_id}/status", headers=headers)
    assert response.status_code == 200
    assert response.json()["status"] == "queued"
    assert response.json()["jobs"] == []
    assert response.json()["artifacts"] == []
    monkeypatch.setattr(fake, "build", original)
    response = client.get(f"/api/runs/{run_id}/status", headers=headers)
    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    assert len(response.json()["jobs"]) == 1


@pytest.mark.parametrize(
    "title,status,age",
    [
        ("NIRS another-request", "queued", 0),
        ("Portal CI", "queued", 120),
        ("Portal CI", "completed", 0),
    ],
)
def test_run_rejects_wrong_or_unresolved_github_request_title(
    client, session, monkeypatch, title, status, age
):
    headers = account(client)
    pipeline = Pipeline(name="Portal", workflow_file="portal.yml")
    session.add(pipeline)
    session.commit()
    fake = FakeGitHub()
    original = fake.build
    monkeypatch.setattr("routers.pipelines.get_github", lambda: fake)
    monkeypatch.setattr("routers.runs.get_github", lambda: fake)
    run_id = client.post(
        f"/pipelines/{pipeline.id}/start", headers=headers, json={}
    ).json()["id"]
    run = session.get(Run, run_id)
    run.created_at = datetime.now(UTC) - timedelta(seconds=age)
    session.commit()
    monkeypatch.setattr(
        fake,
        "build",
        lambda run_id: dict(
            original(run_id), name="Portal CI", display_title=title, status=status
        ),
    )
    assert client.get(f"/api/runs/{run_id}/status", headers=headers).status_code == 502
    assert list(session.scalars(select(Job).where(Job.run_id == run_id))) == []


def test_build_lifecycle_ownership_logs_artifact_and_analysis(
    client, session, monkeypatch
):
    headers = account(client)
    other = account(client, "other@example.com")
    pipeline = Pipeline(name="Aurora", workflow_file="portal.yml")
    session.add(pipeline)
    session.commit()
    fake = FakeGitHub()
    for module in (
        "routers.pipelines",
        "routers.runs",
        "routers.jobs",
        "services.chats",
    ):
        monkeypatch.setattr(module + ".get_github", lambda: fake)
    url = f"/pipelines/{pipeline.id}/start"
    request_headers = dict(headers, **{"Idempotency-Key": "request-unique-123"})
    run_id = client.post(url, headers=request_headers, json={}).json()["id"]
    assert client.post(url, headers=request_headers, json={}).json()["id"] == run_id
    assert fake.calls == 1
    assert (
        client.post(
            url, headers=request_headers, json={"branch": "different"}
        ).status_code
        == 409
    )
    assert client.get(f"/api/runs/{run_id}", headers=other).status_code == 404
    assert client.get("/api/runs", headers=other).json() == []
    data = client.get(f"/api/runs/{run_id}", headers=headers).json()
    assert data["status"] == "completed" and data["result"] == "failed"
    assert data["commit_sha"] == "abc123"
    assert data["finished_at"] == "2026-11-13T10:01:00Z"
    job_id = data["jobs"][0]["id"]
    artifact_id = data["artifacts"][0]["id"]
    # Repeated polling updates records rather than inserting duplicate jobs/artifacts.
    assert client.get(f"/api/runs/{run_id}/status", headers=headers).status_code == 200
    from services.runs import sync_run

    sync_run(session, session.get(Run, run_id), fake)
    assert len(list(session.scalars(select(Job)))) == 1
    assert len(list(session.scalars(select(Artifact)))) == 1
    assert client.get(f"/api/jobs/{job_id}", headers=other).status_code == 404
    assert client.get(f"/jobs/{job_id}/log", headers=other).status_code == 404
    log = client.get(f"/jobs/{job_id}/log", headers=headers).text
    assert "hidden" not in log and "[REDACTED]" in log
    download = f"/api/artifacts/{artifact_id}/download"
    assert client.get(download, headers=other).status_code == 404
    assert client.get(download, headers=headers).content == b"PK-test-archive"
    analysis = client.post(f"/api/runs/{run_id}/analysis", headers=headers)
    assert analysis.status_code == 201
    chat_id = analysis.json()["id"]
    assert (
        client.get(f"/api/chats/{chat_id}", headers=headers).json()["run_id"] == run_id
    )
    assert len(list(session.scalars(select(Message)))) == 2


def test_ambiguous_submission_never_retries(client, session, monkeypatch):
    headers = account(client)
    pipeline = Pipeline(name="Aurora", workflow_file="portal.yml")
    session.add(pipeline)
    session.commit()

    class UncertainGitHub(FakeGitHub):
        def start(self, workflow_file, branch, request_id):
            self.request_id = request_id
            self.calls += 1
            raise SubmissionUnknown()

    fake = UncertainGitHub()
    monkeypatch.setattr("routers.pipelines.get_github", lambda: fake)
    headers["Idempotency-Key"] = "uncertain-request"
    url = f"/pipelines/{pipeline.id}/start"
    run_id = client.post(url, json={}, headers=headers).json()["id"]
    assert session.get(Run, run_id).status == "submission_unknown"
    assert client.post(url, json={}, headers=headers).json()["id"] == run_id
    assert fake.calls == 1


def test_unconfigured_github_creates_no_fake_run(client, session, monkeypatch):
    from config import get_settings

    headers = account(client)
    settings = get_settings().model_copy(update={"github_owner": ""})
    monkeypatch.setattr("services.github.get_settings", lambda: settings)
    pipeline = Pipeline(name="Aurora", workflow_file="portal.yml")
    session.add(pipeline)
    session.commit()
    response = client.post(f"/pipelines/{pipeline.id}/start", headers=headers, json={})
    assert response.status_code == 503
    assert list(session.scalars(select(Run))) == []


def test_imported_push_is_deduplicated_and_analyzable_by_operator(
    client, session, monkeypatch
):
    from services.action_history import import_runs

    operator = account(client)
    other = account(client, "other@example.com")
    session.scalar(
        select(User).where(User.email == "owner@example.com")
    ).is_operator = True
    session.commit()

    fake = FakeGitHub()
    fake.request_id = "unused-for-push"
    push = {
        **fake.build(601),
        "display_title": "Portal CI — main",
        "event": "push",
        "created_at": "2026-11-13T10:00:00Z",
    }
    import_runs(session, iter([push]))
    import_runs(session, iter([push]))
    assert len(list(session.scalars(select(Run)))) == 1

    monkeypatch.setattr("routers.runs.get_github", lambda: fake)
    monkeypatch.setattr("services.chats.get_github", lambda: fake)
    assert client.get("/api/runs", headers=other).json() == []
    run = client.get("/api/runs", headers=operator).json()[0]
    assert run["source_event"] == "push"
    assert client.get("/api/pipelines", headers=operator).json() == []
    launch = client.post(
        f"/pipelines/{run['pipeline_id']}/start", headers=operator, json={}
    )
    assert launch.status_code == 403
    response = client.get(f"/api/runs/{run['id']}", headers=operator)
    assert response.status_code == 200
    assert response.json()["artifacts"][0]["name"] == "test-report"
    assert response.json()["jobs"][0]["name"] == "Compile"
    assert client.get(f"/api/runs/{run['id']}", headers=other).status_code == 404
    assert (
        client.post(f"/api/runs/{run['id']}/analysis", headers=operator).status_code
        == 201
    )


def test_rollback_requires_operator_and_submits_workflow(client, session, monkeypatch):
    from config import get_settings

    headers = account(client)
    enabled = get_settings().model_copy(update={"portal_rollback_enabled": True})
    monkeypatch.setattr("routers.system.get_settings", lambda: enabled)

    assert client.post("/api/system/rollback", headers=headers).status_code == 403
    session.scalar(select(User)).is_operator = True
    session.commit()

    class RollbackGitHub:
        def rollback_portal(self):
            return {"workflow_run_id": 152}

    monkeypatch.setattr("routers.system.get_github", RollbackGitHub)
    response = client.post("/api/system/rollback", headers=headers)
    assert response.status_code == 202
    assert response.json()["actions_url"].endswith("/actions/runs/152")
