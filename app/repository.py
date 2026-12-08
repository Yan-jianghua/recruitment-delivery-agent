"""数据仓库：把“查数据”的代码包在一个类里。
接口只调用仓库的方法拿数据，不关心数据存在哪里。这个文件里有三样东西：
- Repository：仓库的“约定”，规定必须有哪四个方法；
- InMemoryRepository 和演示数据：数据放在内存列表里，测试和导入脚本在用；
- get_repository：接口用的依赖，W8 起返回数据库仓库（app/db/repository.py）。
每个查询都要带上这个 tenant_id：两家公司可能各有一个编号叫cand-1的候选人
"""

from dataclasses import dataclass

# 标准库 typing：
# Annotated  给类型附加说明，这里用来写 FastAPI 的依赖（app/api 里用过）
# Protocol   "约定"：只规定要有哪些方法，不要求继承
from typing import Annotated, Protocol

# Depends：声明依赖（W1 学过）；Session：数据库会话（W8 第 2 步）
from fastapi import Depends
from sqlalchemy.orm import Session

# 我们自己的代码：数据库版仓库，以及"每个请求一个会话"的依赖
from app.db.repository import SqlRepository
from app.db.session import get_session
from app.domain.models import (
    AclEntry,
    Action,
    Candidate,
    ConsentRecord,
    ConsentStatus,
    Resume,
)


class Repository(Protocol):
    """仓库的“约定”：只规定必须有哪四个方法，不管数据放在哪里。

    InMemoryRepository 和 SqlRepository 都没有继承它，但都有这四个方法，
    参数和返回类型也一样，mypy 就认为它们都符合约定。
    接口只认这个约定，所以换仓库时，接口代码不用改。
    """

    # 方法体只写 ...：约定只管"长什么样"，不管"怎么做"
    def get_candidate(self, tenant_id: str, candidate_id: str) -> Candidate | None: ...

    def get_resume(self, tenant_id: str, candidate_id: str) -> Resume | None: ...

    def get_consent(
        self, tenant_id: str, candidate_id: str
    ) -> ConsentRecord | None: ...

    def list_acl_entries(self, tenant_id: str, candidate_id: str) -> list[AclEntry]: ...


@dataclass
class InMemoryRepository:
    """把数据放在内存列表里的仓库。服务重启后，数据会恢复成下面
    的演示数据"""

    candidates: list[Candidate]
    resumes: list[Resume]
    consents: list[ConsentRecord]
    acl_entries: list[AclEntry]

    def get_candidate(self, tenant_id: str, candidate_id: str) -> Candidate | None:
        """按公司和编号找候选人。找不到就返回None"""
        for candidate in self.candidates:
            if (
                candidate.tenant_id == tenant_id
                and candidate.candidate_id == candidate_id
            ):
                return candidate
        return None

    def get_resume(self, tenant_id: str, candidate_id: str) -> Resume | None:
        """按公司和候选人编号找简历。找不到就返回 None。"""
        for resume in self.resumes:
            if resume.tenant_id == tenant_id and resume.candidate_id == candidate_id:
                return resume
        return None

    def get_consent(self, tenant_id: str, candidate_id: str) -> ConsentRecord | None:
        """按公司和候选人编号找同意书。候选人没签过，就返回None"""
        for consent in self.consents:
            if consent.tenant_id == tenant_id and consent.candidate_id == candidate_id:
                return consent
        return None

    def list_acl_entries(self, tenant_id: str, candidate_id: str) -> list[AclEntry]:
        """找出这家公司里、和这个候选人有关的全部授权记录。一条都没有就返回空列表。"""
        result: list[AclEntry] = []
        for entry in self.acl_entries:
            if entry.tenant_id == tenant_id and entry.resource_id == candidate_id:
                result.append(entry)
        return result


# ===== 演示数据（全部是编出来的）=====
# 这些数据同时也是接口测试用的数据：改动这里时，要同步检查 tests 里的测试。
# tenant-1 的员工甲（user-a）和管理员（admin-1）都只参与 project-1，
# 和 local/demo_tokens.json 里的两个演示令牌对应。

# 候选人：Candidate(候选人编号, 公司, 项目)
DEMO_CANDIDATES = [
    Candidate("cand-1", "tenant-2", "project-9"),  # 别家公司也有一个 cand-1
    Candidate("cand-9", "tenant-2", "project-9"),  # 只有别家公司有（RDA-002）
    Candidate("cand-1", "tenant-1", "project-1"),  # 员工甲能看（RDA-001）
    Candidate("cand-2", "tenant-1", "project-1"),  # 没签同意书（RDA-004）
    Candidate("cand-3", "tenant-1", "project-2"),  # 员工甲没参与这个项目（RDA-003）
    Candidate("cand-4", "tenant-1", "project-1"),  # 同意书已撤回（RDA-005）
    Candidate("cand-5", "tenant-1", "project-1"),  # 只有管理员有授权（RDA-006）
]

# 简历：Resume(候选人编号, 公司, 简历正文)
DEMO_RESUMES = [
    Resume("cand-1", "tenant-2", "别家公司的 cand-1：Java 开发，3 年经验"),
    Resume("cand-9", "tenant-2", "别家公司的 cand-9：测试工程师，2 年经验"),
    Resume("cand-1", "tenant-1", "小王：Python 开发，5 年经验"),
    Resume("cand-2", "tenant-1", "小李：前端开发，4 年经验"),
    Resume("cand-3", "tenant-1", "小张：数据分析，3 年经验"),
    Resume("cand-4", "tenant-1", "小赵：运维工程师，6 年经验"),
    Resume("cand-5", "tenant-1", "小孙：产品经理，7 年经验"),
]

# 同意书：ConsentRecord(候选人编号, 公司, 状态, 版本)。cand-2 没签，所以没有它的记录。
DEMO_CONSENTS = [
    ConsentRecord("cand-9", "tenant-2", ConsentStatus.ACTIVE, 1),
    ConsentRecord("cand-1", "tenant-1", ConsentStatus.ACTIVE, 1),
    ConsentRecord("cand-3", "tenant-1", ConsentStatus.ACTIVE, 1),
    ConsentRecord("cand-4", "tenant-1", ConsentStatus.WITHDRAWN, 1),
    ConsentRecord("cand-5", "tenant-1", ConsentStatus.ACTIVE, 1),
]

# 授权记录：AclEntry(公司, 被授权的员工, 候选人编号, 动作)
DEMO_ACL_ENTRIES = [
    AclEntry("tenant-2", "user-a", "cand-9", Action.READ_RESUME),  # 别家公司也有 user-a
    AclEntry("tenant-1", "user-a", "cand-1", Action.READ_RESUME),
    AclEntry("tenant-1", "user-a", "cand-2", Action.READ_RESUME),
    AclEntry("tenant-1", "user-a", "cand-3", Action.READ_RESUME),
    AclEntry("tenant-1", "user-a", "cand-4", Action.READ_RESUME),
    AclEntry("tenant-1", "admin-1", "cand-5", Action.READ_RESUME),
]

# 演示用的内存仓库：测试在用它（tests/conftest.py 和 tests/test_repository.py）。
DEMO_REPOSITORY = InMemoryRepository(
    candidates=DEMO_CANDIDATES,
    resumes=DEMO_RESUMES,
    consents=DEMO_CONSENTS,
    acl_entries=DEMO_ACL_ENTRIES,
)


def get_repository(
    session: Annotated[Session, Depends(get_session)],
) -> Repository:
    """依赖：接口要查数据时，就声明依赖它。

    FastAPI 先运行 get_session，给这个请求开一个会话，再把会话传进来，
    这里用它创建数据库仓库。请求处理完，get_session 负责关闭会话。
    测试时用 dependency_overrides 换成内存仓库（见 tests/conftest.py），
    换掉以后，get_session 根本不会运行，测试不需要数据库。
    """
    return SqlRepository(session)
