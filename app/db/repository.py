"""数据库版仓库：和内存仓库提供同样的四个方法，数据从 PostgreSQL 的表里查。

接口和门卫只认识 app/domain/models.py 里的 Candidate、Resume 这些类，不认识表模型。
所以每个方法都做两件事：先用 SQLAlchemy 查出表里的行（…Row），
再把它换成门卫认识的对象。这样换成数据库以后，接口和门卫的代码都不用改。
"""

# 标准库 dataclasses：和内存仓库一样，用 @dataclass 自动生成 __init__
from dataclasses import dataclass

# select：生成 SELECT 语句（W7 用过）；Session：会话（第 2 步讲过）
from sqlalchemy import select
from sqlalchemy.orm import Session

# 我们自己的代码：要查的 4 张表，以及门卫认识的数据类和枚举
from app.db.models import (
    CandidateRow,
    ConsentRecordRow,
    ResourceAclRow,
    ResumeVersionRow,
)
from app.domain.models import (
    AclEntry,
    Action,
    Candidate,
    ConsentRecord,
    ConsentStatus,
    Resume,
)


@dataclass
class SqlRepository:
    """从数据库查数据的仓库。每个请求创建一个，用的是这个请求自己的会话。"""

    session: Session

    def get_candidate(self, tenant_id: str, candidate_id: str) -> Candidate | None:
        """按公司和编号找候选人。找不到就返回 None。"""
        # session.get：按主键直接取一行，找不到返回 None。
        # candidates 表的主键是 (tenant_id, id) 两列，所以用字典写清每一列的值。
        row = self.session.get(
            CandidateRow, {"tenant_id": tenant_id, "id": candidate_id}
        )
        if row is None:
            return None
        # 表里叫 job_order_id，门卫叫 project_id，是同一个东西
        return Candidate(
            candidate_id=row.id, tenant_id=row.tenant_id, project_id=row.job_order_id
        )

    def get_resume(self, tenant_id: str, candidate_id: str) -> Resume | None:
        """找这个候选人最新的一份有效简历。没有就返回 None。"""
        stmt = (
            select(ResumeVersionRow)
            # where 里写多个条件，用逗号隔开，意思是"同时满足"（SQL 的 AND）
            .where(
                ResumeVersionRow.tenant_id == tenant_id,
                ResumeVersionRow.candidate_id == candidate_id,
                ResumeVersionRow.status == "active",
            )
            # 按版本号从大到小排，再只要 1 行：拿到的就是最新版
            .order_by(ResumeVersionRow.version_no.desc())
            .limit(1)
        )
        # scalars(...)：每行只取整个 ResumeVersionRow 对象；first()：第一个，没有就是 None
        row = self.session.scalars(stmt).first()
        if row is None:
            return None
        return Resume(
            candidate_id=row.candidate_id, tenant_id=row.tenant_id, content=row.content
        )

    def get_consent(self, tenant_id: str, candidate_id: str) -> ConsentRecord | None:
        """找这个候选人"查看简历"用途的最新一版同意书。没签过就返回 None。"""
        stmt = (
            select(ConsentRecordRow)
            .where(
                ConsentRecordRow.tenant_id == tenant_id,
                ConsentRecordRow.candidate_id == candidate_id,
                ConsentRecordRow.purpose == "resume_review",
            )
            # 同一个候选人以后可能签好几版，最新一版说了算
            .order_by(ConsentRecordRow.version.desc())
            .limit(1)
        )
        row = self.session.scalars(stmt).first()
        if row is None:
            return None
        return ConsentRecord(
            candidate_id=row.candidate_id,
            tenant_id=row.tenant_id,
            # ConsentStatus(...)：把表里的文字换回枚举，"withdrawn" → ConsentStatus.WITHDRAWN。
            # 文字不在枚举里会直接报 ValueError，脏数据不会悄悄混进门卫。
            status=ConsentStatus(row.status),
            version=row.version,
        )

    def list_acl_entries(self, tenant_id: str, candidate_id: str) -> list[AclEntry]:
        """找出这家公司里、对这个候选人仍然有效的全部授权。一条都没有就返回空列表。"""
        stmt = (
            select(ResourceAclRow)
            .where(
                ResourceAclRow.tenant_id == tenant_id,
                ResourceAclRow.resource_type == "candidate",
                ResourceAclRow.resource_id == candidate_id,
                # 已撤销（revoked）的授权不能再算数，只取有效（active）的
                ResourceAclRow.status == "active",
            )
            # 排个固定顺序，每次查出来的列表顺序都一样，测试好比较
            .order_by(ResourceAclRow.subject_id)
        )
        return [
            AclEntry(
                tenant_id=row.tenant_id,
                subject_id=row.subject_id,
                resource_id=row.resource_id,
                action=Action(row.action),
            )
            for row in self.session.scalars(stmt)
        ]
