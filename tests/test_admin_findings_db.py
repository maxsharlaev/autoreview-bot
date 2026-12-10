"""Postgres: admin findings API + orchestrator store (suppress, re-report, unsuppress) and migration 010."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, func, inspect, select, update
from tests.test_admin_api import FakeRedis
from tests.test_admin_guards_db import _asyncpg_url, _skip_reason, _upgrade_head
from tests.test_finding_suppression import _view

_skip = _skip_reason()
pytestmark = [pytest.mark.skipif(bool(_skip), reason=_skip or ""), pytest.mark.postgres]

ROOT_LOGIN = "rootadmin"
ROOT_PASSWORD = "root-password-16c"
VIEWER_PASSWORD = "viewer-pass-12"


def _alembic(target: str, *, down: bool = False) -> None:
    import concurrent.futures
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", _asyncpg_url())
    cfg.attributes["use_test_url"] = True
    cfg.attributes["configure_logger"] = False
    fn = command.downgrade if down else command.upgrade
    with concurrent.futures.ThreadPoolExecutor() as ex:
        ex.submit(fn, cfg, target).result()


@pytest.fixture
async def factory():  # noqa: ANN201
    from app.models import AdminUser, Repository
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    _upgrade_head()
    engine = create_async_engine(_asyncpg_url())
    sf = async_sessionmaker(engine, expire_on_commit=False)

    async def _clean() -> None:
        async with sf() as s:
            await s.execute(delete(Repository).where(Repository.full_name == "acme/findings-api"))
            await s.execute(delete(AdminUser).where(AdminUser.login == "vera"))
            await s.commit()

    await _clean()
    yield sf
    await _clean()
    await engine.dispose()


async def _seed(sf):  # noqa: ANN001, ANN202
    from app.models import Finding, PullRequest, Repository, ReviewRun

    async with sf() as s:
        repo = Repository(id=uuid.uuid4(), full_name="acme/findings-api")
        pr = PullRequest(id=uuid.uuid4(), repository_id=repo.id, number=7)
        runs = [ReviewRun(id=uuid.uuid4(), pull_request_id=pr.id, base_sha="a" * 40, head_sha=c * 40) for c in "bcd"]
        finding = Finding(
            id=uuid.uuid4(),
            pull_request_id=pr.id,
            first_seen_run_id=runs[0].id,
            last_seen_run_id=runs[0].id,
            owner_id="default",
            stable_id="sup-1",
            severity="P2",
            category="correctness",
            path="app/x.py",
            line=10,
            title="Issue",
            scenario="scenario",
            evidence="evidence",
            recommendation="fix it",
            current_status="open",
        )
        s.add(repo)
        await s.flush()
        s.add(pr)
        await s.flush()
        s.add_all(runs)
        await s.flush()
        s.add(finding)
        await s.commit()
        return pr.id, [r.id for r in runs], finding.id


async def _store_again(sf, pr_id: uuid.UUID, run_id: uuid.UUID) -> None:  # noqa: ANN001
    from app.models import PullRequest
    from app.services.orchestrator import _store_findings
    from app.services.publisher import empty_verified
    from sqlalchemy.orm import selectinload

    async with sf() as s:
        pr = (
            await s.execute(
                select(PullRequest).options(selectinload(PullRequest.findings)).where(PullRequest.id == pr_id)
            )
        ).scalar_one()
        verified = empty_verified(files_total=1, files_reviewed=1, skipped=[], truncated=False)
        verified.findings = [_view()]
        run = type("Run", (), {"id": run_id})()
        await _store_findings(
            s,
            pr,
            run,
            verified,
            fresh_ids={"sup-1"},
            details_visibility="private",
            owner_id="default",
            owner_findings=list(pr.findings),
        )
        await s.commit()


async def test_suppress_reappear_unsuppress_flow(factory) -> None:  # noqa: ANN001
    import httpx
    from app.api.deps import get_session
    from app.models import AdminUser, Finding
    from app.services.admin_passwords import hash_password
    from app.services.admin_root_crypto import clear_root_credentials, load_root_credentials
    from tests.test_admin_api import _app, _settings

    pr_id, run_ids, fid = await _seed(factory)
    async with factory() as s:
        s.add(AdminUser(id=uuid.uuid4(), login="vera", password_hash=hash_password(VIEWER_PASSWORD), role="viewer"))
        await s.commit()

    app = _app(None, FakeRedis())  # type: ignore[arg-type]
    write_after_commit = False

    async def real_session() -> AsyncIterator:
        async with factory() as s:
            if write_after_commit:
                commit = s.commit

                async def commit_then_write_again():
                    await commit()
                    async with factory() as writer:
                        await writer.execute(
                            update(Finding)
                            .where(Finding.id == fid)
                            .values(current_status="false_positive", status_reason="later decision")
                        )
                        await writer.commit()

                s.commit = commit_then_write_again
            yield s

    app.dependency_overrides[get_session] = real_session
    app.state.session_factory = factory
    settings = _settings()
    load_root_credentials(ROOT_LOGIN, ROOT_PASSWORD)
    from unittest.mock import patch

    try:
        with (
            patch("app.api.admin_auth.get_settings", return_value=settings),
            patch("app.api.v1.admin.get_settings", return_value=settings),
        ):
            transport = httpx.ASGITransport(app=app)
            async with (
                httpx.AsyncClient(transport=transport, base_url="http://test") as viewer,
                httpx.AsyncClient(transport=transport, base_url="http://test") as root,
            ):
                assert (
                    await viewer.post("/api/v1/admin/login", json={"login": "vera", "password": VIEWER_PASSWORD})
                ).status_code == 200
                assert (
                    await root.post("/api/v1/admin/login", json={"login": ROOT_LOGIN, "password": ROOT_PASSWORD})
                ).status_code == 200

                listed = (
                    await viewer.get("/api/v1/admin/findings", params={"repo": "acme/findings-api", "pr": 7})
                ).json()
                assert (await viewer.get("/api/v1/admin/findings", params={"pr": 2_147_483_648})).status_code == 422
                assert (await viewer.get("/api/v1/admin/findings", params={"offset": 2_147_483_648})).status_code == 422
                assert listed["count"] == 1 and listed["items"][0]["id"] == str(fid)
                assert "next_cursor" not in listed
                cursor_page = await viewer.get(
                    "/api/v1/admin/findings", params={"repo": "acme/findings-api", "cursor": ""}
                )
                assert cursor_page.status_code == 200
                assert cursor_page.json()["next_cursor"] is None
                for cursor in ("", f"next|2026-01-01T00:00:00+00:00|{fid}"):
                    invalid_offset = await viewer.get("/api/v1/admin/findings", params={"cursor": cursor, "offset": 1})
                    assert invalid_offset.status_code == 422
                invalid = await viewer.get("/api/v1/admin/findings", params={"cursor": "invalid"})
                assert invalid.status_code == 422
                assert "evidence" not in listed["items"][0]
                initial = (await viewer.get(f"/api/v1/admin/findings/{fid}")).json()
                assert initial["evidence"] == "evidence"
                root_ref = (await root.get("/api/v1/admin/me")).json()["session_ref"]
                viewer_ref = (await viewer.get("/api/v1/admin/me")).json()["session_ref"]
                for action, fields in (("suppress", {"status": "accepted"}), ("reconcile", {}), ("unsuppress", {})):
                    rejected = await root.post(
                        f"/api/v1/admin/findings/{fid}/{action}",
                        json={
                            **fields,
                            "expected_updated_at": initial["updated_at"],
                            "expected_session_ref": viewer_ref,
                        },
                    )
                    assert rejected.status_code == 412
                    assert rejected.json() == {"detail": "admin session changed"}
                assert (await viewer.get(f"/api/v1/admin/findings/{fid}")).json() == initial
                assert (
                    await viewer.post(f"/api/v1/admin/findings/{fid}/suppress", json={"status": "accepted"})
                ).status_code == 403
                assert (
                    await viewer.post(
                        f"/api/v1/admin/findings/{fid}/reconcile", json={"expected_updated_at": initial["updated_at"]}
                    )
                ).status_code == 403
                assert (await root.post(f"/api/v1/admin/findings/{fid}/reconcile", json={})).status_code == 422

                r = await root.post(
                    f"/api/v1/admin/findings/{fid}/suppress",
                    json={
                        "status": "false_positive",
                        "expected_session_ref": root_ref,
                        "reason": " noise ",
                        "expected_updated_at": initial["updated_at"],
                    },
                )
                assert r.status_code == 200
                body = r.json()
                assert body["current_status"] == "false_positive"
                assert body["status_changed_by"] == ROOT_LOGIN and body["status_reason"] == "noise"
                assert body["status_changed_at"]
                stale_payload = {"expected_updated_at": initial["updated_at"]}
                assert (
                    await root.post(
                        f"/api/v1/admin/findings/{fid}/suppress", json={"status": "accepted", **stale_payload}
                    )
                ).status_code == 409
                assert (
                    await root.post(f"/api/v1/admin/findings/{fid}/unsuppress", json=stale_payload)
                ).status_code == 409
                filtered = (
                    await viewer.get(
                        "/api/v1/admin/findings", params=[("status", "accepted"), ("status", "false_positive")]
                    )
                ).json()
                assert [i["id"] for i in filtered["items"] if i["id"] == str(fid)] == [str(fid)]

                # Same finding reported again by a new run: stays suppressed, only last_seen moves.
                await _store_again(factory, pr_id, run_ids[1])
                async with factory() as s:
                    row = (await s.execute(select(Finding).where(Finding.id == fid))).scalar_one()
                    assert row.current_status == "false_positive"
                    assert row.last_seen_run_id == run_ids[1]
                    assert row.status_reason == "noise"

                current = (await root.get(f"/api/v1/admin/findings/{fid}")).json()
                r = await root.post(
                    f"/api/v1/admin/findings/{fid}/unsuppress", json={"expected_updated_at": current["updated_at"]}
                )
                assert r.status_code == 200
                assert r.json()["current_status"] == "open" and r.json()["status_reason"] is None
                assert (await root.post(f"/api/v1/admin/findings/{fid}/unsuppress", json={})).status_code == 409

                await _store_again(factory, pr_id, run_ids[2])
                async with factory() as s:
                    row = (await s.execute(select(Finding).where(Finding.id == fid))).scalar_one()
                    assert row.current_status == "open"
                    assert row.last_seen_run_id == run_ids[2]

                # A separate writer can commit before the HTTP response is built only
                # after the original row lock is released. The response stays tied to our write.
                write_after_commit = True
                response = await root.post(
                    f"/api/v1/admin/findings/{fid}/suppress",
                    json={"status": "accepted", "reason": "original decision"},
                )
                write_after_commit = False
                assert response.status_code == 200
                assert response.json()["current_status"] == "accepted"
                assert response.json()["status_reason"] == "original decision"
                latest = (await root.get(f"/api/v1/admin/findings/{fid}")).json()
                assert latest["current_status"] == "false_positive"
                assert latest["status_reason"] == "later decision"
    finally:
        clear_root_credentials()


async def test_reconciliation_fences_a_late_save_and_observes_a_committed_save(factory) -> None:  # noqa: ANN001
    from app.api.admin_auth import AdminPrincipal
    from app.api.v1.admin import get_finding, reconcile_finding, suppress_finding
    from app.api.v1.admin_schemas import AdminFindingReconcileRequest, AdminFindingSuppressRequest
    from app.models import Finding
    from fastapi import HTTPException

    _, _, fid = await _seed(factory)
    admin = AdminPrincipal(kind="root", role="admin", login=ROOT_LOGIN, user_id=None, session_token="test")
    async with factory() as session:
        initial = await get_finding(fid, session, admin)
        retired = AdminFindingReconcileRequest(expected_updated_at=initial.updated_at)
        fenced = await reconcile_finding(fid, session, None, admin, retired)
        assert fenced.updated_at > initial.updated_at
        assert fenced.current_status == "open"
        assert fenced.status_changed_at is None
        assert fenced.status_changed_by is None
        assert (await reconcile_finding(fid, session, None, admin, retired)).updated_at == fenced.updated_at
        with pytest.raises(HTTPException) as late:
            await suppress_finding(
                fid,
                session,
                None,
                admin,
                AdminFindingSuppressRequest(status="accepted", expected_updated_at=initial.updated_at),
            )
        assert late.value.status_code == 409

    async with factory() as writer, factory() as recovery:
        writer_pid = await writer.scalar(select(func.pg_backend_pid()))
        recovery_pid = await recovery.scalar(select(func.pg_backend_pid()))
        await writer.execute(
            update(Finding)
            .where(Finding.id == fid, Finding.updated_at == fenced.updated_at)
            .values(current_status="accepted", status_reason="decision from the original save")
        )
        pending = asyncio.create_task(
            reconcile_finding(
                fid, recovery, None, admin, AdminFindingReconcileRequest(expected_updated_at=fenced.updated_at)
            )
        )
        try:
            async with asyncio.timeout(5):
                while writer_pid not in await writer.scalar(select(func.pg_blocking_pids(recovery_pid))):
                    if pending.done():
                        pending.result()
                        pytest.fail("reconciliation finished without waiting on the original write")
                    await asyncio.sleep(0.01)
            await writer.commit()
            current = await pending
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
    assert current.current_status == "accepted"
    assert current.status_reason == "decision from the original save"


async def test_finding_cursor_survives_triage_on_the_previous_page(factory) -> None:  # noqa: ANN001
    from app.api.admin_auth import AdminPrincipal
    from app.api.v1.admin import list_findings
    from app.models import Finding

    pr_id, run_ids, finding_id = await _seed(factory)
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    other_ids = [uuid.uuid4() for _ in range(3)]
    async with factory() as session:
        await session.execute(update(Finding).where(Finding.id == finding_id).values(created_at=timestamp))
        session.add_all(
            Finding(
                id=row_id,
                pull_request_id=pr_id,
                first_seen_run_id=run_ids[0],
                last_seen_run_id=run_ids[0],
                stable_id=f"cursor-{row_id}",
                severity="P2",
                created_at=timestamp,
            )
            for row_id in other_ids
        )
        await session.commit()

    expected = sorted([finding_id, *other_ids], reverse=True)
    viewer = AdminPrincipal(kind="user", role="viewer", login="test", user_id=None, session_token="test")

    async def fetch(cursor: str):
        async with factory() as session:
            return await list_findings(
                session, viewer, repo="acme/findings-api", status=["open"], limit=2, cursor=cursor
            )

    first = await fetch("")
    assert [item.id for item in first.items] == expected[:2]
    assert first.next_cursor is not None
    assert first.previous_cursor is None

    async with factory() as writer:
        await writer.execute(update(Finding).where(Finding.id == expected[0]).values(current_status="accepted"))
        await writer.commit()

    second = await fetch(first.next_cursor)
    assert [item.id for item in second.items] == expected[2:]
    assert second.count == 3
    assert second.next_cursor is None
    assert second.previous_cursor is not None
    previous = await fetch(second.previous_cursor)
    assert [item.id for item in previous.items] == [expected[1]]
    assert previous.previous_cursor is None

    # Triage removes the remaining rows after the saved boundary. The recovery cursor must
    # include the original boundary row because that finding is still open.
    for row_id in expected[2:]:
        async with factory() as writer:
            await writer.execute(update(Finding).where(Finding.id == row_id).values(current_status="accepted"))
            await writer.commit()
    empty = await fetch(first.next_cursor)
    assert not empty.items
    assert empty.previous_cursor is not None
    nearby = await fetch(empty.previous_cursor)
    assert [item.id for item in nearby.items] == [expected[1]]
    assert nearby.previous_cursor is None
    assert nearby.next_cursor is None


async def test_migration_010_up_down(factory) -> None:  # noqa: ANN001
    from sqlalchemy.ext.asyncio import create_async_engine

    cols = {"status_changed_by", "status_changed_at", "status_reason"}

    async def finding_columns() -> set[str]:
        engine = create_async_engine(_asyncpg_url())
        async with engine.connect() as conn:
            names = await conn.run_sync(lambda c: {col["name"] for col in inspect(c).get_columns("findings")})
        await engine.dispose()
        return names

    assert cols <= await finding_columns()
    _alembic("009_admin_users", down=True)
    assert not cols & await finding_columns()
    _alembic("head")
    assert cols <= await finding_columns()
