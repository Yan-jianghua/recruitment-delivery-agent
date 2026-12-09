"""导入演示数据：把内存仓库里的演示数据原样写进数据库。

运行方法（在项目根目录）：python -m app.db.seed
每次运行都先清空 9 张表再重新写入，所以可以反复运行，结果都一样。
注意：它会删掉这 9 张表里原有的全部数据，只能用在本机的开发数据库上。

数据全部是编出来的。候选人、简历、同意书、授权记录直接取自
app/repository.py 里的 DEMO_ 列表，所以换成数据库以后，接口的行为和以前完全一样。
"""

# 标准库 hashlib：计算"指纹"（哈希值）。同样的文字，算出的指纹一定相同。
import hashlib

# sqlalchemy 的三个工具：
# delete  生成 DELETE 语句（删除行）
# func    调用数据库自带的函数，这里用 func.count() 数行数
# select  生成 SELECT 语句（W7 用过）
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

# 我们自己的代码：9 个表模型、引擎，以及内存仓库里的演示数据
from app.db.models import (
    Base,
    CandidateRow,
    ClientCompanyRow,
    ConsentRecordRow,
    JobOrderMemberRow,
    JobOrderRow,
    ResourceAclRow,
    ResumeVersionRow,
    TenantRow,
    UserRow,
)
from app.db.session import get_engine
from app.repository import (
    DEMO_ACL_ENTRIES,
    DEMO_CANDIDATES,
    DEMO_CONSENTS,
    DEMO_RESUMES,
)


def content_hash(content: str) -> str:
    """简历正文的指纹：把文字编码成字节，再算 SHA-256，结果是 64 个十六进制字符。"""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def seed(session: Session) -> None:
    """清空 9 张表，再写入演示数据。

    只在会话里写，不提交（commit）：要不要提交，由调用它的代码决定。
    这样 W9 的测试也能用它准备数据，测完直接撤销。
    """
    # ===== 第一步：清空 =====
    # sorted_tables：按外键依赖排好序的表，被引用的"父表"在前。
    # reversed 反过来删：先删"子表"再删"父表"，就不会违反外键约束。
    for table in reversed(Base.metadata.sorted_tables):
        session.execute(delete(table))

    # ===== 第二步：按外键依赖，一层一层写入 =====
    # 表模型没写 relationship()，SQLAlchemy 不知道该先插哪张表
    # （W7 实测过：9 张表的数据一次提交会失败）。所以每写完一层就 flush 一次：
    # flush 把这一层的 INSERT 马上发给数据库（还没提交），下一层就能引用它们了。

    # 第 1 层：招聘公司（租户）
    session.add_all(
        [
            TenantRow(id="tenant-1", name="演示招聘公司一", status="active"),
            TenantRow(id="tenant-2", name="演示招聘公司二", status="active"),
        ]
    )
    session.flush()

    # 第 2 层：员工和客户公司，它们都只引用招聘公司。
    # tenant-2 也有一个 user-a：两家公司各有一个同名员工（授权记录里会用到）。
    session.add_all(
        [
            UserRow(
                tenant_id="tenant-1", id="user-a", role="recruiter", status="active"
            ),
            UserRow(
                tenant_id="tenant-1", id="user-b", role="recruiter", status="active"
            ),
            UserRow(
                tenant_id="tenant-1",
                id="admin-1",
                role="project_admin",
                status="active",
            ),
            UserRow(
                tenant_id="tenant-2", id="user-a", role="recruiter", status="active"
            ),
            ClientCompanyRow(
                tenant_id="tenant-1", id="client-1", name="演示客户甲", status="active"
            ),
            ClientCompanyRow(
                tenant_id="tenant-2", id="client-9", name="演示客户乙", status="active"
            ),
        ]
    )
    session.flush()

    # 第 3 层：职位订单，也就是代码里说的"项目"。
    # 编号沿用 project-N，和候选人所属的项目、演示令牌里员工参与的项目对得上。
    session.add_all(
        [
            JobOrderRow(
                tenant_id="tenant-1",
                id="project-1",
                client_company_id="client-1",
                status="open",
            ),
            JobOrderRow(
                tenant_id="tenant-1",
                id="project-2",
                client_company_id="client-1",
                status="open",
            ),
            JobOrderRow(
                tenant_id="tenant-2",
                id="project-9",
                client_company_id="client-9",
                status="open",
            ),
        ]
    )
    session.flush()

    # 第 4 层：候选人和项目成员，它们都引用职位订单。
    # 候选人表有一列"同意状态摘要"。先把每个候选人的同意状态整理成字典：
    # 键是 (公司, 候选人编号)，值是状态文字，例如 ("tenant-1", "cand-4") → "withdrawn"。
    consent_status = {
        (c.tenant_id, c.candidate_id): c.status.value for c in DEMO_CONSENTS
    }
    session.add_all(
        [
            CandidateRow(
                tenant_id=c.tenant_id,
                id=c.candidate_id,
                # 内存版叫 project_id，数据库里叫 job_order_id，是同一个东西
                job_order_id=c.project_id,
                # 字典里查不到（没签同意书，比如 cand-2），就用 "none"
                consent_status=consent_status.get(
                    (c.tenant_id, c.candidate_id), "none"
                ),
                status="active",
            )
            for c in DEMO_CANDIDATES
        ]
    )
    # 项目成员：和演示令牌一致，tenant-1 的员工甲和管理员都在 project-1。
    session.add_all(
        [
            JobOrderMemberRow(
                tenant_id="tenant-1", job_order_id="project-1", user_id="user-a"
            ),
            JobOrderMemberRow(
                tenant_id="tenant-1", job_order_id="project-2", user_id="user-b"
            ),
            JobOrderMemberRow(
                tenant_id="tenant-1", job_order_id="project-1", user_id="admin-1"
            ),
            JobOrderMemberRow(
                tenant_id="tenant-2", job_order_id="project-9", user_id="user-a"
            ),
        ]
    )
    session.flush()

    # 第 5 层：同意记录、简历版本、授权记录，全部取自内存仓库的演示数据。
    session.add_all(
        [
            ConsentRecordRow(
                tenant_id=c.tenant_id,
                # f"..."：把花括号里的值填进文字，例如 consent-cand-1
                id=f"consent-{c.candidate_id}",
                candidate_id=c.candidate_id,
                purpose="resume_review",
                scope="tenant",
                # .value：枚举成员里存的文字，例如 ConsentStatus.ACTIVE.value 是 "active"
                status=c.status.value,
                version=c.version,
            )
            for c in DEMO_CONSENTS
        ]
    )
    session.add_all(
        [
            ResumeVersionRow(
                tenant_id=r.tenant_id,
                id=f"resume-{r.candidate_id}-v1",
                candidate_id=r.candidate_id,
                version_no=1,
                source="upload",
                content=r.content,
                content_hash=content_hash(r.content),
                status="active",
            )
            for r in DEMO_RESUMES
        ]
    )
    session.add_all(
        [
            ResourceAclRow(
                tenant_id=e.tenant_id,
                resource_type="candidate",
                resource_id=e.resource_id,
                subject_id=e.subject_id,
                action=e.action.value,
                status="active",
                version=1,
            )
            for e in DEMO_ACL_ENTRIES
        ]
    )
    session.flush()


def main() -> None:
    """命令行入口：开一个会话，写入演示数据并提交，再数一数每张表有几行。"""
    with Session(get_engine()) as session:
        seed(session)
        # commit：确认保存。上面的删除和写入在这一刻一起生效；
        # 如果中途出错，走不到这一行，离开 with 块时全部撤销，数据库保持原样。
        session.commit()
        # 按建表顺序数一数每张表的行数，确认真的写进去了
        for table in Base.metadata.sorted_tables:
            count = session.scalar(select(func.count()).select_from(table))
            print(f"{table.name}: {count}")


# 用 python -m app.db.seed 运行时，__name__ 是 "__main__"，才会调用 main()。
# 被别的代码 import 时（比如 W9 的测试），__name__ 是 "app.db.seed"，不会自动运行。
if __name__ == "__main__":
    main()
