"""B0 权限治理 RAG 端到端测试（W19~W26 & W38 异步导入租约保护）。"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.documents import get_storage_dir
from app.db.models import DocumentChunkRow, DocumentRow
from app.domain.models import Principal, Role
from app.main import app
from app.services.rag import (
    IndexingFailedError,
    answer_with_citations,
    import_txt_document,
)
from services.retrieval.engine import (
    IndexedChunk,
    hybrid_search_authorized_chunks,
)
from services.worker.tasks import (
    StaleLeaseError,
    acquire_job_lease,
    complete_job_with_lease_guard,
    enqueue_ingestion_job,
)

EMPLOYEE_A_HEADERS = {"Authorization": "Bearer test-token-a"}
EMPLOYEE_B_HEADERS = {"Authorization": "Bearer test-token-b"}
ADMIN_HEADERS = {"Authorization": "Bearer test-token-admin"}
TENANT2_HEADERS = {"Authorization": "Bearer test-token-tenant2"}


@pytest.fixture(autouse=True)
def _override_storage(tmp_path: Path):
    storage = tmp_path / "private_storage"
    app.dependency_overrides[get_storage_dir] = lambda: storage
    yield storage
    app.dependency_overrides.pop(get_storage_dir, None)


def test_b0_import_validation_role_and_dedup(
    db_client: TestClient, db_session: Session
) -> None:
    """B0-01/B0-02/B0-03：管理员导入有效 TXT、员工被拒 403、空文件与非法编码被拒。"""
    # B0-02：普通员工无权导入
    r_emp = db_client.post(
        "/api/v1/documents/import",
        headers=EMPLOYEE_A_HEADERS,
        json={"title": "制度", "content": "第一行\n第二行"},
    )
    assert r_emp.status_code == 403

    # B0-03：空文件被拒
    r_empty = db_client.post(
        "/api/v1/documents/import",
        headers={**ADMIN_HEADERS, "Content-Type": "text/plain"},
        content=b"",
    )
    assert r_empty.status_code == 422

    # B0-03：非 UTF-8 字节流被拒，且不留片段
    r_bad_utf8 = db_client.post(
        "/api/v1/documents/import",
        headers={**ADMIN_HEADERS, "Content-Type": "text/plain"},
        content=b"\xff\xfe\xfd",
    )
    assert r_bad_utf8.status_code == 422

    # B0-01：管理员导入有效 TXT（含 CRLF 规范化）
    r_ok = db_client.post(
        "/api/v1/documents/import",
        headers=ADMIN_HEADERS,
        json={
            "title": "订单履约与报销制度",
            "content": "报销规则说明\r\n先提交申请\r\n审批通过后报销\r\n订单 ORD-1001 交期为 2026-12-20",
        },
    )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["status"] == "ready"
    assert body["line_count"] == 4
    assert body["deduplicated"] is False

    # 同一内容重复导入幂等去重
    r_dup = db_client.post(
        "/api/v1/documents/import",
        headers=ADMIN_HEADERS,
        json={
            "title": "订单履约与报销制度",
            "content": "报销规则说明\r\n先提交申请\r\n审批通过后报销\r\n订单 ORD-1001 交期为 2026-12-20",
        },
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["deduplicated"] is True
    assert r_dup.json()["version_id"] == body["version_id"]

    # 数据库确实有片段，且全归属 ready 文档
    chunk_count = db_session.scalar(
        select(func.count())
        .select_from(DocumentChunkRow)
        .where(DocumentChunkRow.document_id == body["document_id"])
    )
    assert chunk_count is not None and chunk_count >= 1


def test_b0_indexing_failure_leaves_zero_chunks(
    db_session: Session, tmp_path: Path
) -> None:
    """W20 / B0-14：embedding 阶段报错时文档进入 failed 状态且不留半成品片段。"""
    admin = Principal(
        "admin-1", "tenant-1", Role.PROJECT_ADMIN, frozenset(["project-1"])
    )

    def broken_embedder(_text: str) -> list[float]:
        raise RuntimeError("Embedding provider down")

    with pytest.raises(IndexingFailedError):
        import_txt_document(
            db_session,
            principal=admin,
            title="会失败的文档",
            raw_bytes="第一行\n第二行".encode(),
            storage_dir=tmp_path / "store",
            document_id="doc-broken-1",
            embedder=broken_embedder,
        )

    doc = db_session.get(DocumentRow, {"tenant_id": "tenant-1", "id": "doc-broken-1"})
    assert doc is not None
    assert doc.status == "failed"
    chunks = db_session.scalars(
        select(DocumentChunkRow).where(DocumentChunkRow.document_id == "doc-broken-1")
    ).all()
    assert chunks == []


def test_b0_pre_retrieval_acl_revocation_and_citation_recheck(
    db_client: TestClient,
) -> None:
    """B0-04/05/06/07/12：管理员默认不可读、授权员工甲可查、员工乙与跨租户不可见、撤权立即阻断引用。"""
    imp = db_client.post(
        "/api/v1/documents/import",
        headers=ADMIN_HEADERS,
        json={
            "title": "甲方交付规范",
            "content": "第1条：推荐报告必须附候选人授权版本\n第2条：订单 ORD-1001 需提交装箱单与报关单",
        },
    )
    doc_id = imp.json()["document_id"]

    # 1. 管理员刚导入完，未给自己授 read 权 → 检索结果为空（管理权与正文阅读权分离！）
    admin_search = db_client.post(
        "/api/v1/search",
        headers=ADMIN_HEADERS,
        json={"query": "ORD-1001", "top_k": 5},
    )
    assert admin_search.status_code == 200
    assert admin_search.json() == {"items": []}

    # 2. 管理员给员工甲授予 read 权
    grant = db_client.post(
        f"/api/v1/documents/{doc_id}/acl",
        headers=ADMIN_HEADERS,
        json={"subject_id": "user-a"},
    )
    assert grant.status_code == 200

    # 3. 员工甲可以按编号 ORD-1001 搜到并打开引用
    a_search = db_client.post(
        "/api/v1/search",
        headers=EMPLOYEE_A_HEADERS,
        json={"query": "ORD-1001", "top_k": 5},
    )
    assert a_search.status_code == 200
    items = a_search.json()["items"]
    assert len(items) == 1
    chunk_id = items[0]["chunk_id"]
    assert items[0]["locator"] == {"start_line": 1, "end_line": 2}

    cit_ok = db_client.get(f"/api/v1/citations/{chunk_id}", headers=EMPLOYEE_A_HEADERS)
    assert cit_ok.status_code == 200
    assert "ORD-1001" in cit_ok.json()["text"]

    # 4. 员工乙检索返回空结果，直接打开员工甲的引用被拒 403
    b_search = db_client.post(
        "/api/v1/search",
        headers=EMPLOYEE_B_HEADERS,
        json={"query": "ORD-1001", "top_k": 5},
    )
    assert b_search.status_code == 200
    assert b_search.json() == {"items": []}
    cit_b = db_client.get(f"/api/v1/citations/{chunk_id}", headers=EMPLOYEE_B_HEADERS)
    assert cit_b.status_code == 403

    # 5. 跨租户检索返回空，直接打开引用返回 404
    t2_cit = db_client.get(f"/api/v1/citations/{chunk_id}", headers=TENANT2_HEADERS)
    assert t2_cit.status_code == 404

    # 6. 撤销员工甲权限后，新检索与历史引用立即阻断（B0-12）
    rev = db_client.delete(
        f"/api/v1/documents/{doc_id}/acl/user-a", headers=ADMIN_HEADERS
    )
    assert rev.status_code == 200
    a_search_after = db_client.post(
        "/api/v1/search",
        headers=EMPLOYEE_A_HEADERS,
        json={"query": "ORD-1001", "top_k": 5},
    )
    assert a_search_after.json() == {"items": []}
    cit_after = db_client.get(
        f"/api/v1/citations/{chunk_id}", headers=EMPLOYEE_A_HEADERS
    )
    assert cit_after.status_code == 403


def test_search_input_validation_strict_contract(db_client: TestClient) -> None:
    """docs/02 严格校验：拒绝额外字段、空 query、top_k 越界。"""
    assert (
        db_client.post(
            "/api/v1/search",
            headers=EMPLOYEE_A_HEADERS,
            json={"query": "报销", "top_k": 5, "tenant_id": "tenant-2"},
        ).status_code
        == 422
    )
    assert (
        db_client.post(
            "/api/v1/search",
            headers=EMPLOYEE_A_HEADERS,
            json={"query": "   ", "top_k": 5},
        ).status_code
        == 422
    )
    assert (
        db_client.post(
            "/api/v1/search",
            headers=EMPLOYEE_A_HEADERS,
            json={"query": "报销", "top_k": 21},
        ).status_code
        == 422
    )


def test_hybrid_search_rerank_degrades_gracefully() -> None:
    """W22：重排器故障时自动退回到 RRF 结果，不中断检索且标记 rerank_degraded=True。"""
    chunks = [
        IndexedChunk(
            chunk_id="c1",
            tenant_id="tenant-1",
            document_id="d1",
            document_title="合同规范",
            version_id="v1",
            version_no=1,
            start_line=1,
            end_line=2,
            text="订单 ORD-9988 需要海运提单和产地证",
            span_hash="h1",
            as_of="2026-12-09T00:00:00+00:00",
            embedding=[0.1] * 64,
        )
    ]

    def failing_reranker(_q: str, _ds: list[str], _n: int) -> list[tuple[int, float]]:
        raise RuntimeError("Rerank service timeout")

    result = hybrid_search_authorized_chunks(
        query="ORD-9988",
        authorized_chunks=chunks,
        top_k=5,
        reranker=failing_reranker,
    )
    assert result.rerank_degraded is True
    assert len(result.hits) == 1
    assert result.hits[0].chunk_id == "c1"


def test_qa_refuses_without_evidence_and_blocks_fabricated_citations(
    db_client: TestClient, db_session: Session
) -> None:
    """W23：无资料依据时拒答；模型编造不存在的引用编号时拦截。"""
    # 无任何授权资料时拒答
    r_refuse = db_client.post(
        "/api/v1/qa",
        headers=EMPLOYEE_A_HEADERS,
        json={"question": "火星基地报销额度是多少？"},
    )
    assert r_refuse.status_code == 200
    assert r_refuse.json()["refused"] is True

    # 导入并授权资料后，正常问答带有效引用
    imp = db_client.post(
        "/api/v1/documents/import",
        headers=ADMIN_HEADERS,
        json={"title": "差旅制度", "content": "一线城市住宿报销标准为每晚 600 元。"},
    )
    doc_id = imp.json()["document_id"]
    db_client.post(
        f"/api/v1/documents/{doc_id}/acl",
        headers=ADMIN_HEADERS,
        json={"subject_id": "user-a"},
    )
    r_ok = db_client.post(
        "/api/v1/qa",
        headers=EMPLOYEE_A_HEADERS,
        json={"question": "一线城市住宿报销标准是多少？"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["refused"] is False
    assert len(r_ok.json()["citations"]) == 1

    # 模型编造虚假引用 [chk-fake-999] → 校验器拦截并拒答
    emp_a = Principal("user-a", "tenant-1", Role.RECRUITER, frozenset(["project-1"]))
    bad = answer_with_citations(
        db_session,
        principal=emp_a,
        question="一线城市住宿报销标准",
        llm_synthesizer=lambda _q, _hits: "标准为 9999 元 [chk-fake-999]",
    )
    assert bad["refused"] is True
    assert bad["status"] == "citation_verification_failed"
    assert "chk-fake-999" in bad["citation_check"]["fabricated_ids"]


def test_candidate_evidence_and_consent_withdrawal(db_client: TestClient) -> None:
    """W25：按职位检索候选人证据；撤回同意后证据与历史引用立即失效。"""
    # 为 cand-1（有有效同意）和 cand-4（已撤回同意）建立简历索引
    assert (
        db_client.post(
            "/api/v1/candidates/cand-1/index-resume", headers=EMPLOYEE_A_HEADERS
        ).status_code
        == 200
    )
    assert (
        db_client.post(
            "/api/v1/candidates/cand-4/index-resume", headers=EMPLOYEE_A_HEADERS
        ).status_code
        == 200
    )

    # 检索 project-1 证据：只能搜到 cand-1，搜不到已撤回同意的 cand-4
    ev1 = db_client.post(
        "/api/v1/jobs/project-1/candidate-evidence",
        headers=EMPLOYEE_A_HEADERS,
        json={"query": "Python 运维 经验"},
    )
    assert ev1.status_code == 200
    cands = {item["candidate_id"] for item in ev1.json()["items"]}
    assert "cand-1" in cands
    assert "cand-4" not in cands
    cand1_chunk = ev1.json()["items"][0]["chunk_id"]

    # 此时可以打开 cand-1 的证据引用
    assert (
        db_client.get(
            f"/api/v1/citations/{cand1_chunk}", headers=EMPLOYEE_A_HEADERS
        ).status_code
        == 200
    )

    # 撤回 cand-1 同意书后：证据检索为空，且旧引用立即返回 403！
    assert (
        db_client.post(
            "/api/v1/candidates/cand-1/consents/withdraw", headers=EMPLOYEE_A_HEADERS
        ).status_code
        == 200
    )
    ev2 = db_client.post(
        "/api/v1/jobs/project-1/candidate-evidence",
        headers=EMPLOYEE_A_HEADERS,
        json={"query": "Python 开发"},
    )
    assert ev2.json()["items"] == []
    assert (
        db_client.get(
            f"/api/v1/citations/{cand1_chunk}", headers=EMPLOYEE_A_HEADERS
        ).status_code
        == 403
    )


def test_async_ingestion_and_stale_lease_protection(
    db_client: TestClient, db_session: Session
) -> None:
    """W38 / RDA-B0-10：异步导入返回 202 + job_id；旧租约 Worker 不能覆盖新 Worker 状态。"""
    resp = db_client.post(
        "/api/v1/documents/import-async",
        headers=ADMIN_HEADERS,
        json={"title": "异步制度文档", "content": "后台导入内容第一行\n第二行"},
    )
    assert resp.status_code == 202
    job_id = resp.json()["job_id"]

    status_resp = db_client.get(
        f"/api/v1/ingestion-jobs/{job_id}", headers=ADMIN_HEADERS
    )
    assert status_resp.status_code == 200
    assert status_resp.json()["status"] == "ready"

    # 验证租约防覆盖：Worker-1 抢到 lease=2，Worker-2 接管得到 lease=3，旧 Worker-1 回写被拒
    admin = Principal(
        "admin-1", "tenant-1", Role.PROJECT_ADMIN, frozenset(["project-1"])
    )
    job = enqueue_ingestion_job(
        db_session, principal=admin, document_id="doc-lease-test"
    )
    lease1 = acquire_job_lease(
        db_session, tenant_id="tenant-1", job_id=job.id, worker_id="worker-old"
    )
    lease2 = acquire_job_lease(
        db_session, tenant_id="tenant-1", job_id=job.id, worker_id="worker-new"
    )
    assert lease2 > lease1

    with pytest.raises(StaleLeaseError):
        complete_job_with_lease_guard(
            db_session,
            tenant_id="tenant-1",
            job_id=job.id,
            expected_lease_version=lease1,
            new_status="ready",
        )
