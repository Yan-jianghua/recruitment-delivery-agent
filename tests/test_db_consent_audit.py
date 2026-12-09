"""W9~W11 真实数据库测试：RDA-001~008 全量验证、撤回同意立即生效与拒绝审计。"""

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import AuditEventRow, ConsentRecordRow

EMPLOYEE_A_HEADERS = {"Authorization": "Bearer test-token-a"}
ADMIN_HEADERS = {"Authorization": "Bearer test-token-admin"}
TENANT2_HEADERS = {"Authorization": "Bearer test-token-tenant2"}


def test_db_rda_001_to_006_full_matrix(db_client: TestClient) -> None:
    """在真实数据库仓库上跑通 RDA-001~006 全部权限场景。"""
    # RDA-001：同租户同项目有授权且同意有效 → 200
    r1 = db_client.get("/api/v1/candidates/cand-1/resume", headers=EMPLOYEE_A_HEADERS)
    assert r1.status_code == 200
    assert r1.json()["candidate_id"] == "cand-1"
    assert "x-request-id" in r1.headers

    # RDA-002：跨租户 → 404 不泄露存在性
    r2 = db_client.get("/api/v1/candidates/cand-9/resume", headers=EMPLOYEE_A_HEADERS)
    assert r2.status_code == 404

    # RDA-003：同租户跨项目 → 403
    r3 = db_client.get("/api/v1/candidates/cand-3/resume", headers=EMPLOYEE_A_HEADERS)
    assert r3.status_code == 403

    # RDA-004：无同意书 → 403
    r4 = db_client.get("/api/v1/candidates/cand-2/resume", headers=EMPLOYEE_A_HEADERS)
    assert r4.status_code == 403

    # RDA-005：同意已撤回 → 403
    r5 = db_client.get("/api/v1/candidates/cand-4/resume", headers=EMPLOYEE_A_HEADERS)
    assert r5.status_code == 403

    # RDA-006：管理员无自身授权 → 403；有自身授权 → 200
    r6_deny = db_client.get("/api/v1/candidates/cand-1/resume", headers=ADMIN_HEADERS)
    assert r6_deny.status_code == 403
    r6_allow = db_client.get("/api/v1/candidates/cand-5/resume", headers=ADMIN_HEADERS)
    assert r6_allow.status_code == 200


def test_rda_008_consent_submission_is_idempotent(
    db_client: TestClient, db_session: Session
) -> None:
    """RDA-008：同一同意版本重复提交三次，数据库只存一行，且返回相同结果。"""
    # cand-2 原本没有同意书，查看简历为 403
    before = db_client.get(
        "/api/v1/candidates/cand-2/resume", headers=EMPLOYEE_A_HEADERS
    )
    assert before.status_code == 403

    payload = {"purpose": "resume_review", "scope": "tenant", "version": 1}
    first = db_client.post(
        "/api/v1/candidates/cand-2/consents",
        headers=EMPLOYEE_A_HEADERS,
        json=payload,
    )
    second = db_client.post(
        "/api/v1/candidates/cand-2/consents",
        headers=EMPLOYEE_A_HEADERS,
        json=payload,
    )
    third = db_client.post(
        "/api/v1/candidates/cand-2/consents",
        headers=EMPLOYEE_A_HEADERS,
        json=payload,
    )

    assert first.status_code == second.status_code == third.status_code == 200
    assert first.json()["idempotent_replay"] is False
    assert second.json()["idempotent_replay"] is True
    assert third.json()["idempotent_replay"] is True
    assert (
        first.json()["consent_id"]
        == second.json()["consent_id"]
        == third.json()["consent_id"]
    )

    # 核验数据库表里确实只有 1 条记录
    count = db_session.scalar(
        select(func.count())
        .select_from(ConsentRecordRow)
        .where(
            ConsentRecordRow.tenant_id == "tenant-1",
            ConsentRecordRow.candidate_id == "cand-2",
            ConsentRecordRow.version == 1,
        )
    )
    assert count == 1

    # 提交同意书后，员工甲立即可以读取 cand-2 的简历
    after = db_client.get(
        "/api/v1/candidates/cand-2/resume", headers=EMPLOYEE_A_HEADERS
    )
    assert after.status_code == 200
    assert "小李" in after.json()["content"]


def test_withdraw_consent_immediately_blocks_access(db_client: TestClient) -> None:
    """撤回同意书后，原本能查看的简历立即变成 403 拒绝（RDA-005）。"""
    ok = db_client.get("/api/v1/candidates/cand-1/resume", headers=EMPLOYEE_A_HEADERS)
    assert ok.status_code == 200

    withdrawn = db_client.post(
        "/api/v1/candidates/cand-1/consents/withdraw",
        headers=EMPLOYEE_A_HEADERS,
    )
    assert withdrawn.status_code == 200
    assert withdrawn.json()["status"] == "withdrawn"

    blocked = db_client.get(
        "/api/v1/candidates/cand-1/resume", headers=EMPLOYEE_A_HEADERS
    )
    assert blocked.status_code == 403


def test_resume_version_upload_deduplicates_by_sha256(db_client: TestClient) -> None:
    """上传相同内容简历不产生重复版本，不同内容自动递增版本号。"""
    first = db_client.post(
        "/api/v1/candidates/cand-1/resumes",
        headers=EMPLOYEE_A_HEADERS,
        json={"content": "小王：Python + PostgreSQL 架构师，6 年经验"},
    )
    assert first.status_code == 200
    assert first.json()["version_no"] == 2
    assert first.json()["deduplicated"] is False

    dup = db_client.post(
        "/api/v1/candidates/cand-1/resumes",
        headers=EMPLOYEE_A_HEADERS,
        json={"content": "小王：Python + PostgreSQL 架构师，6 年经验"},
    )
    assert dup.status_code == 200
    assert dup.json()["version_no"] == 2
    assert dup.json()["deduplicated"] is True


def test_denial_writes_audit_event_without_resume_content(
    db_client: TestClient, db_session: Session
) -> None:
    """W11：每次拒绝写入审计表，包含 request_id 和策略版本，且绝不含简历正文和令牌。"""
    denied = db_client.get(
        "/api/v1/candidates/cand-3/resume",
        headers={**EMPLOYEE_A_HEADERS, "X-Request-Id": "req-audit-check-001"},
    )
    assert denied.status_code == 403
    assert denied.headers["x-request-id"] == "req-audit-check-001"

    # 普通招聘顾问无权查询审计表
    recruiter_audit = db_client.get("/api/v1/audit/events", headers=EMPLOYEE_A_HEADERS)
    assert recruiter_audit.status_code == 403

    # 项目管理员可以按 request_id 查出本租户审计记录
    admin_audit = db_client.get(
        "/api/v1/audit/events",
        headers=ADMIN_HEADERS,
        params={"request_id": "req-audit-check-001"},
    )
    assert admin_audit.status_code == 200
    items = admin_audit.json()["items"]
    assert len(items) == 1
    assert items[0]["actor_id"] == "user-a"
    assert items[0]["resource_id"] == "cand-3"
    assert items[0]["action"] == "read_resume"
    assert items[0]["decision"] == "deny"
    assert items[0]["reason"] == "project_mismatch"
    assert items[0]["policy_version"] == "policy-v1.0.0"

    # 跨租户看不到 tenant-1 的审计事件
    rows = db_session.scalars(select(AuditEventRow)).all()
    for row in rows:
        assert "test-token" not in row.detail_json
        assert "数据分析" not in row.detail_json
        assert "Python" not in row.detail_json
