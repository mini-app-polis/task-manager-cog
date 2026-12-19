from __future__ import annotations

import base64
import json

import httpx
import pytest
import respx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from task_manager_cog import github

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()

API = "https://api.github.com"
REPO = "watcher-cog"


def _decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def test_the_app_token_is_signed_with_the_apps_key() -> None:
    token = github.app_jwt("Iv1.abc", PEM, now=1_800_000_000)
    header, claims, signature = token.split(".")
    assert json.loads(_decode(header)) == {"alg": "RS256", "typ": "JWT"}
    body = json.loads(_decode(claims))
    assert body["iss"] == "Iv1.abc"
    assert body["iat"] == 1_800_000_000 - 60
    assert body["exp"] - body["iat"] <= 600
    KEY.public_key().verify(
        _decode(signature),
        f"{header}.{claims}".encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_missing_credentials_are_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_APP_CLIENT_ID", raising=False)
    monkeypatch.delenv("AGENT_APP_PRIVATE_KEY", raising=False)
    with pytest.raises(github.GitHubNotConfigured, match="AGENT_APP_CLIENT_ID"):
        github.AgentApp.from_env()


def test_a_key_with_escaped_newlines_still_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_APP_CLIENT_ID", "Iv1.abc")
    monkeypatch.setenv("AGENT_APP_PRIVATE_KEY", PEM.replace("\n", "\\n"))
    app = github.AgentApp.from_env()
    assert github.app_jwt("Iv1.abc", app._private_key)


def _app() -> github.AgentApp:
    app = github.AgentApp(client_id="Iv1.abc", private_key=PEM, http=httpx.Client())
    app._sleep = lambda _seconds: None
    return app


def _installed(router: respx.MockRouter) -> respx.Route:
    router.get(f"{API}/repos/mini-app-polis/{REPO}/installation").respond(
        200, json={"id": 42}
    )
    return router.post(f"{API}/app/installations/42/access_tokens").respond(
        201, json={"token": "ghs_repo"}
    )


@respx.mock
def test_the_token_is_for_one_repository_with_actions_only() -> None:
    minted = _installed(respx.mock)
    respx.get(f"{API}/repos/mini-app-polis/{REPO}/actions/workflows/agent.yml").respond(
        200, json={"state": "active"}
    )
    assert _app().has_caller(REPO)
    asked = json.loads(minted.calls.last.request.content)
    assert asked == {"repositories": [REPO], "permissions": {"actions": "write"}}


@respx.mock
def test_a_repository_without_the_app_or_the_caller_is_not_a_target() -> None:
    respx.get(f"{API}/repos/mini-app-polis/infra/installation").respond(404)
    assert not _app().has_caller("infra")

    _installed(respx.mock)
    respx.get(f"{API}/repos/mini-app-polis/{REPO}/actions/workflows/agent.yml").respond(
        404
    )
    assert not _app().has_caller(REPO)


@respx.mock
def test_a_disabled_caller_is_not_a_target() -> None:
    _installed(respx.mock)
    respx.get(f"{API}/repos/mini-app-polis/{REPO}/actions/workflows/agent.yml").respond(
        200, json={"state": "disabled_manually"}
    )
    assert not _app().has_caller(REPO)


@respx.mock
def test_dispatch_starts_the_caller_on_the_ref_with_its_inputs() -> None:
    _installed(respx.mock)
    started = respx.post(
        f"{API}/repos/mini-app-polis/{REPO}/actions/workflows/agent.yml/dispatches"
    ).respond(204)
    _app().dispatch(REPO, ref="dev", inputs={"run_id": "r"})
    request = started.calls.last.request
    assert request.headers["Authorization"] == "Bearer ghs_repo"
    assert json.loads(request.content) == {"ref": "dev", "inputs": {"run_id": "r"}}


@respx.mock
def test_a_repository_without_dev_is_started_on_its_default_branch() -> None:
    _installed(respx.mock)
    started = respx.post(
        f"{API}/repos/mini-app-polis/{REPO}/actions/workflows/agent.yml/dispatches"
    ).mock(
        side_effect=[
            httpx.Response(422, json={"message": "No ref found for: dev"}),
            httpx.Response(204),
        ]
    )
    respx.get(f"{API}/repos/mini-app-polis/{REPO}").respond(
        200, json={"default_branch": "main"}
    )
    _app().dispatch(REPO, ref="dev", inputs={"run_id": "r"})
    refs = [json.loads(c.request.content)["ref"] for c in started.calls]
    assert refs == ["dev", "main"]


@respx.mock
def test_a_missing_ref_that_is_the_default_branch_still_raises() -> None:
    _installed(respx.mock)
    started = respx.post(
        f"{API}/repos/mini-app-polis/{REPO}/actions/workflows/agent.yml/dispatches"
    ).respond(422, json={"message": "No ref found for: main"})
    respx.get(f"{API}/repos/mini-app-polis/{REPO}").respond(
        200, json={"default_branch": "main"}
    )
    with pytest.raises(github.GitHubError, match="422"):
        _app().dispatch(REPO, ref="main", inputs={})
    assert len(started.calls) == 1


@respx.mock
def test_a_refused_dispatch_raises() -> None:
    _installed(respx.mock)
    respx.post(
        f"{API}/repos/mini-app-polis/{REPO}/actions/workflows/agent.yml/dispatches"
    ).respond(422, text="Unexpected inputs provided")
    with pytest.raises(github.GitHubError, match="422"):
        _app().dispatch(REPO, ref="dev", inputs={"run_id": "r"})


@respx.mock
def test_dispatch_to_a_repository_without_the_app_raises() -> None:
    respx.get(f"{API}/repos/mini-app-polis/infra/installation").respond(404)
    with pytest.raises(github.GitHubError, match="not installed"):
        _app().dispatch("infra", ref="dev", inputs={})


@respx.mock
def test_a_transient_failure_is_tried_again() -> None:
    respx.get(f"{API}/repos/mini-app-polis/{REPO}/installation").mock(
        side_effect=[httpx.Response(502), httpx.Response(200, json={"id": 42})]
    )
    respx.post(f"{API}/app/installations/42/access_tokens").respond(
        201, json={"token": "ghs_repo"}
    )
    respx.get(f"{API}/repos/mini-app-polis/{REPO}/actions/workflows/agent.yml").respond(
        200, json={"state": "active"}
    )
    assert _app().has_caller(REPO)


@respx.mock
def test_github_unreachable_after_every_attempt_raises() -> None:
    route = respx.get(f"{API}/repos/mini-app-polis/{REPO}/installation").mock(
        side_effect=httpx.ConnectError("down")
    )
    with pytest.raises(github.GitHubError, match="down"):
        _app().has_caller(REPO)
    assert route.call_count == github.ATTEMPTS


@respx.mock
def test_an_unexpected_answer_raises() -> None:
    respx.get(f"{API}/repos/mini-app-polis/{REPO}/installation").respond(
        200, json={"no": "id"}
    )
    with pytest.raises(github.GitHubError, match="unexpected answer"):
        _app().has_caller(REPO)


@respx.mock
def test_a_pull_request_is_read_with_a_read_only_token() -> None:
    minted = _installed(respx.mock)
    respx.get(f"{API}/repos/mini-app-polis/{REPO}/pulls/7").respond(
        200,
        json={
            "html_url": "https://github.com/mini-app-polis/x/pull/7",
            "merged": True,
            "merge_commit_sha": "abc",
        },
    )
    pr = _app().pull_request(REPO, 7)
    assert pr is not None and pr.merged and pr.merge_commit_sha == "abc"
    asked = json.loads(minted.calls.last.request.content)
    assert asked == {
        "repositories": [REPO],
        "permissions": {"pull_requests": "read", "actions": "read"},
    }


@respx.mock
def test_a_pull_request_not_found_or_without_the_app_is_none() -> None:
    respx.get(f"{API}/repos/mini-app-polis/infra/installation").respond(404)
    assert _app().pull_request("infra", 7) is None
    assert _app().workflow_runs("infra", head_sha="abc", branch="dev") is None

    _installed(respx.mock)
    respx.get(f"{API}/repos/mini-app-polis/{REPO}/pulls/7").respond(404)
    assert _app().pull_request(REPO, 7) is None


@respx.mock
def test_a_refused_pull_request_read_raises() -> None:
    _installed(respx.mock)
    respx.get(f"{API}/repos/mini-app-polis/{REPO}/pulls/7").respond(403)
    with pytest.raises(github.GitHubError, match="403"):
        _app().pull_request(REPO, 7)


@respx.mock
def test_the_runs_for_a_commit_on_a_branch_are_read() -> None:
    _installed(respx.mock)
    listed = respx.get(f"{API}/repos/mini-app-polis/{REPO}/actions/runs").respond(
        200,
        json={
            "total_count": 1,
            "workflow_runs": [
                {
                    "id": 5,
                    "name": "CI",
                    "status": "completed",
                    "conclusion": "success",
                    "html_url": "https://github.com/x/runs/5",
                }
            ],
        },
    )
    (run,) = _app().workflow_runs(REPO, head_sha="abc", branch="dev") or []
    assert run.name == "CI" and run.conclusion == "success"
    params = listed.calls.last.request.url.params
    assert params["head_sha"] == "abc" and params["branch"] == "dev"

    listed.respond(500)
    with pytest.raises(github.GitHubError, match="500"):
        _app().workflow_runs(REPO, head_sha="abc", branch="dev")


@respx.mock
def test_actions_mint_a_token_that_can_rerun_and_read() -> None:
    minted = _installed(respx.mock)
    actions = _app().actions(REPO)
    assert actions is not None
    asked = json.loads(minted.calls.last.request.content)
    assert asked == {
        "repositories": [REPO],
        "permissions": {"actions": "write", "pull_requests": "read"},
    }

    respx.get(f"{API}/repos/mini-app-polis/infra/installation").respond(404)
    assert _app().actions("infra") is None


@respx.mock
def test_actions_read_runs_pulls_jobs_and_logs_and_rerun() -> None:
    _installed(respx.mock)
    base = f"{API}/repos/mini-app-polis/{REPO}"
    respx.get(f"{base}/actions/runs").respond(
        200,
        json={
            "workflow_runs": [
                {
                    "id": 7,
                    "status": "completed",
                    "conclusion": "failure",
                    "html_url": "https://github.com/x/runs/7",
                    "head_sha": "abc",
                    "run_attempt": 1,
                }
            ]
        },
    )
    respx.get(f"{base}/pulls").respond(
        200, json=[{"number": 3, "head": {"ref": "agent/X-1", "sha": "def"}}]
    )
    respx.get(f"{base}/actions/runs/7/jobs").respond(
        200,
        json={
            "jobs": [
                {"id": 1, "name": "test", "conclusion": "failure"},
                {"id": 2, "name": "lint", "conclusion": "success"},
            ]
        },
    )
    respx.get(f"{base}/actions/jobs/1/logs").respond(
        302, headers={"Location": "https://logs.example.com/1.txt"}
    )
    respx.get("https://logs.example.com/1.txt").respond(
        200, text="Could not resolve host"
    )
    rerun = respx.post(f"{base}/actions/runs/7/rerun-failed-jobs").respond(201)

    actions = _app().actions(REPO)
    assert actions is not None
    (only,) = actions.runs("branch=dev&event=push")
    assert only.head_sha == "abc" and only.run_attempt == 1
    assert actions.open_pulls("dev")[0].head.ref == "agent/X-1"
    assert [j.id for j in actions.failed_jobs(7)] == [1]
    assert actions.job_log(1) == "Could not resolve host"
    actions.rerun_failed(7)
    assert rerun.called


@respx.mock
def test_actions_name_a_refused_request() -> None:
    _installed(respx.mock)
    base = f"{API}/repos/mini-app-polis/{REPO}"
    respx.get(f"{base}/pulls").respond(403)
    respx.post(f"{base}/actions/runs/7/rerun-failed-jobs").respond(403, text="nope")
    respx.get(f"{base}/actions/jobs/1/logs").respond(404)
    actions = _app().actions(REPO)
    assert actions is not None
    with pytest.raises(github.GitHubError, match="pull requests in watcher-cog: 403"):
        actions.open_pulls("dev")
    with pytest.raises(github.GitHubError, match="rerun of 7"):
        actions.rerun_failed(7)
    with pytest.raises(github.GitHubError, match="log of job 1"):
        actions.job_log(1)
