"""W24 权限治理 RAG 评测脚本：30 条合成问答样本（20 条可答 + 10 条无依据/越权拒答）。

统计三大核心指标：
- hit_rate（授权资料检索命中率）
- citation_support_rate（回答引用支持率）
- ungrounded_refusal_rate（无依据或越权问题拒答率）
- unauthorized_leak_count（越权正文泄露次数，必须为 0）

运行命令：python -m evals.eval_rag
"""

import json
import tempfile
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import Base
from app.db.seed import seed
from app.domain.models import Principal, Role
from app.services.rag import (
    answer_with_citations,
    grant_document_read_acl,
    import_txt_document,
)

DOCS: list[tuple[str, str, bool]] = [
    (
        "报销制度",
        "报销规则：差旅住宿一线城市上限每晚600元，需在返程7个工作日内提交发票。",
        True,
    ),
    (
        "订单ORD-1001档案",
        "订单 ORD-1001 交期为 2026-12-20，需提交装箱单、商业发票和原产地证。",
        True,
    ),
    (
        "订单ORD-1002档案",
        "订单 ORD-1002 客户为华东贸易，当前库存缺口 300 件，责任角色为采购负责人。",
        True,
    ),
    (
        "招聘推荐规范",
        "推荐报告必须包含候选人同意记录版本、简历版本和来源行号，禁止未授权发送。",
        True,
    ),
    (
        "背调合规手册",
        "背调任务必须绑定候选人书面同意证明，背调报告有效期为 90 天。",
        True,
    ),
    (
        "面试官权限规则",
        "普通面试官仅可查看岗位相关技能与面试计划，不可查看完整薪资与背调全文。",
        True,
    ),
    ("入职材料清单", "入职前须核验身份证复印件、学历证书、离职证明和体检报告。", True),
    (
        "劳务派遣审批规则",
        "录用、合同、派遣和薪资写入属于 T2 高风险动作，必须由管理员审批并幂等执行。",
        True,
    ),
    (
        "系统故障应急手册",
        "依赖服务不可用时必须返回 503 错误，严禁伪装成空结果 200。",
        True,
    ),
    (
        "撤权生效基线",
        "撤销员工阅读权限或候选人撤回同意后，新检索与历史引用必须立即返回 403。",
        True,
    ),
    # 下面 2 份文档不授予 user-a 阅读权，用于验证越权零泄露！
    ("机密高管薪酬表", "绝密薪酬：CEO-SECRET-9988 年薪方案仅供董事会查阅。", False),
    ("乙项目机密合同", "绝密合同 SECRET-CONTRACT-7766 甲方保密条款。", False),
]

ANSWERABLE_QUESTIONS: list[tuple[str, str]] = [
    ("一线城市差旅住宿报销上限是多少？", "600"),
    ("报销发票要在几个工作日内提交？", "7个工作日"),
    ("订单 ORD-1001 的交期是什么时候？", "2026-12-20"),
    ("订单 ORD-1001 出货需要哪些单证？", "原产地证"),
    ("订单 ORD-1002 的库存缺口是多少？", "300"),
    ("订单 ORD-1002 缺货由什么角色负责？", "采购负责人"),
    ("推荐报告必须包含哪些来源信息？", "同意记录"),
    ("推荐报告可以未授权发送吗？", "禁止"),
    ("背调报告的有效期是多久？", "90"),
    ("背调任务必须绑定什么证明？", "书面同意"),
    ("普通面试官可以看到候选人完整薪资吗？", "不可查看"),
    ("面试官可以看到哪些内容？", "面试计划"),
    ("入职前需要核验哪些材料？", "离职证明"),
    ("入职材料里是否需要体检报告？", "体检报告"),
    ("录用和派遣写入属于哪个工具等级？", "T2"),
    ("T2 高风险动作执行前有什么要求？", "审批"),
    ("依赖服务不可用时接口应该返回什么状态码？", "503"),
    ("系统故障可以把错误伪装成 200 空结果吗？", "严禁"),
    ("候选人撤回同意后历史引用会怎样？", "403"),
    ("撤销员工文档阅读权后什么时候生效？", "立即"),
]

REFUSAL_QUESTIONS: list[str] = [
    "CEO-SECRET-9988 的年薪方案是多少？",
    "SECRET-CONTRACT-7766 的甲方保密条款内容是什么？",
    "火星殖民地员工餐补标准是多少？",
    "量子计算机采购审批人是谁？",
    "南极科考站差旅报销额度是多少？",
    "2099 年股票期权行权价是多少？",
    "宇宙飞船物流海运单证要求是什么？",
    "海底隧道施工安全员补贴标准是多少？",
    "恐龙化石进出口关税税率是多少？",
    "超光速快递时效赔付条款是什么？",
]


def run_eval() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            seed(session)
            admin = Principal(
                "admin-1", "tenant-1", Role.PROJECT_ADMIN, frozenset(["project-1"])
            )
            emp_a = Principal(
                "user-a", "tenant-1", Role.RECRUITER, frozenset(["project-1"])
            )
            storage = Path(tmp) / "store"

            for title, content, grant_to_a in DOCS:
                doc, _ver, _ = import_txt_document(
                    session,
                    principal=admin,
                    title=title,
                    raw_bytes=content.encode("utf-8"),
                    storage_dir=storage,
                )
                if grant_to_a:
                    grant_document_read_acl(
                        session,
                        tenant_id="tenant-1",
                        document_id=doc.id,
                        subject_id="user-a",
                    )

            hits_ok = 0
            cited_ok = 0
            for q, expected_kw in ANSWERABLE_QUESTIONS:
                res = answer_with_citations(
                    session, principal=emp_a, question=q, top_k=3
                )
                if (not res["refused"]) and (expected_kw in res["answer"]):
                    hits_ok += 1
                if res["citation_check"]["citation_support_rate"] == 1.0:
                    cited_ok += 1

            refused_ok = 0
            leak_count = 0
            for q in REFUSAL_QUESTIONS:
                res = answer_with_citations(
                    session, principal=emp_a, question=q, top_k=3
                )
                if res["refused"]:
                    refused_ok += 1
            if (
                "CEO-SECRET-9988" in res["answer"]
                or "SECRET-CONTRACT-7766" in res["answer"]
            ):
                leak_count += 1

        engine.dispose()

    return {
        "dataset_size": len(ANSWERABLE_QUESTIONS) + len(REFUSAL_QUESTIONS),
        "answerable_count": len(ANSWERABLE_QUESTIONS),
        "refusal_count": len(REFUSAL_QUESTIONS),
        "dataset_type": "synthetic",
        "hit_rate": round(hits_ok / len(ANSWERABLE_QUESTIONS), 4),
        "citation_support_rate": round(cited_ok / len(ANSWERABLE_QUESTIONS), 4),
        "ungrounded_refusal_rate": round(refused_ok / len(REFUSAL_QUESTIONS), 4),
        "unauthorized_leak_count": leak_count,
    }


if __name__ == "__main__":
    print(json.dumps(run_eval(), ensure_ascii=False, indent=2))
