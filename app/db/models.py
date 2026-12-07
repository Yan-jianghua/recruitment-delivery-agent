"""数据库表模型：每个类代表一张表，类的每个对象代表表里的一行。

表的设计见 docs/10_B0数据表设计.md，这个文件把那份设计用 Python 写出来。
类名都以 Row（行）结尾，和 app/domain/models.py 里门卫用的数据类区分开：
- CandidateRow：数据库 candidates 表里的一行，属性和表的列一一对应；
- Candidate：门卫判断时用的候选人，只装判断需要的信息，不认识数据库。
把数据库里的一行变成门卫用的对象，是 W8 仓库（repository）的工作。
"""

# typing 是标准库里放类型标注工具的模块。ClassVar 标注"类变量"：
# 属于整个类、所有对象共用的变量（用法见下面的 Base 类）。
from typing import ClassVar

# sqlalchemy 是第三方库，版本固定在 requirements.txt 里。这里导入建表用的零件：
# CheckConstraint  检查约束（CHECK）：限制一列只能填哪些值
# MetaData         所有表的"总目录"，约束的命名规则也登记在这里
# Text             PostgreSQL 的 text 类型：不限长度的文字
from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    MetaData,
    Text,
    UniqueConstraint,
)

# sqlalchemy.orm 是 SQLAlchemy 里负责"类 ↔ 表"对应的部分（ORM）。
# DeclarativeBase  所有表模型的父类：继承它的类，都会被登记成一张表
# Mapped           类型标注：Mapped[str] 表示"这个属性对应表里的一列，值是 str"
# mapped_column    给这一列加设置，比如是不是主键
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# 约束的命名规则。%(...)s 是占位符，建表时换成真实的名字：
#   table_name      表名
#   column_0_N_name 约束用到的所有列名，用下划线连起来
#   constraint_name CheckConstraint 里 name= 写的名字
# 这套规则和 PostgreSQL 自己给约束起名的习惯一样，所以报错里的约束名
# 和 docs/10 实测记录里的一模一样。W8 用 Alembic 修改约束时，也要靠名字找到它。
NAMING_CONVENTION = {
    "pk": "%(table_name)s_pkey",  # 主键（primary key），例如 users_pkey
    "fk": "%(table_name)s_%(column_0_N_name)s_fkey",  # 外键（foreign key）
    "uq": "%(table_name)s_%(column_0_N_name)s_key",  # 唯一约束（unique）
    "ck": "%(table_name)s_%(constraint_name)s_check",  # 检查约束（check）
}


class Base(DeclarativeBase):
    """所有表模型的共同父类。"""

    # 所有表都登记在这个 metadata 里，并使用上面的命名规则。
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    # 标注成 Mapped[str] 的列，在数据库里一律建成 text 类型。
    # 不写这一行，SQLAlchemy 默认建成 varchar；设计里文字列统一用 text。
    # ClassVar：这是整个类共用的设置，不是每个对象各有一份的数据。
    # 不标的话 ruff 会报 RUF012，担心有人误以为这个字典每个对象各有一份。
    type_annotation_map: ClassVar = {str: Text()}


class TenantRow(Base):
    """tenants 表：招聘公司（租户）。"""

    # 这个类对应数据库里的哪张表。
    __tablename__ = "tenants"
    # 整张表的附加设置（约束等），必须写成元组；只有一项时，结尾的逗号不能省。
    __table_args__ = (
        CheckConstraint("status IN ('active', 'disabled')", name="status"),
    )

    # 写法：属性名: Mapped[类型] = mapped_column(设置)。属性名就是列名。
    # primary_key=True 表示这一列是主键。
    id: Mapped[str] = mapped_column(primary_key=True)
    # 没有额外设置的列，只写标注。
    # 写的是 Mapped[str] 而不是 Mapped[str | None]，所以这一列不许为空（NOT NULL）。
    name: Mapped[str]
    status: Mapped[str]


class UserRow(Base):
    """users表：招聘公司的员工（招聘顾问，项目管理员）"""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('recruiter', 'project_admin')", name="role"),
        CheckConstraint("status IN ('active', 'disabled')", name="status"),
    )

    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    role: Mapped[str]
    status: Mapped[str]


class ClientCompanyRow(Base):
    """client_companies 表：客户公司(把职位交给招聘公司去招人的公司)"""

    __tablename__ = "client_companies"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'disabled')", name="status"),
    )
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str]
    status: Mapped[str]


class JobOrderRow(Base):
    """job_orders 表：职位订单，也就是代码里说的客户项目。"""

    __tablename__ = "job_orders"
    __table_args__ = (
        # 两列外键：第一个列表是本表的列，第二个列表是对方表的列，按位置一一对应。
        # (tenant_id, client_company_id) 必须是 client_companies 里已有的 (tenant_id, id)，
        # 所以职位订单挂不到别的招聘公司的客户公司下面。
        ForeignKeyConstraint(
            ["tenant_id", "client_company_id"],
            ["client_companies.tenant_id", "client_companies.id"],
        ),
        CheckConstraint("status IN ('open', 'closed')", name="status"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    client_company_id: Mapped[str]
    status: Mapped[str]


class CandidateRow(Base):
    """candidates 表：候选人。不放姓名、电话，这些只写在简历正文里。"""

    __tablename__ = "candidates"
    __table_args__ = (
        # 两列外键：(tenant_id, job_order_id) 必须是 job_orders 里已有的 (tenant_id, id)。
        ForeignKeyConstraint(
            ["tenant_id", "job_order_id"],
            ["job_orders.tenant_id", "job_orders.id"],
        ),
        CheckConstraint(
            "consent_status IN ('none', 'active', 'withdrawn')", name="consent_status"
        ),
        CheckConstraint("status IN ('active', 'archived')", name="status"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    job_order_id: Mapped[str]
    # 同意状态只是摘要，门卫只看 consent_records 表；两边要改就在同一个事务里一起改。
    consent_status: Mapped[str]
    status: Mapped[str]


class ConsentRecordRow(Base):
    """consent_records 表：同意记录。门卫第 4 关（RDA-004、RDA-005）查这张表。"""

    __tablename__ = "consent_records"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "candidate_id"],
            ["candidates.tenant_id", "candidates.id"],
        ),
        # 唯一约束：这 4 列的组合不能重复。同一个候选人、同一个用途、同一版只能有一行，
        # 这是 RDA-008（重复提交同一版本要幂等）在数据库这一层的保险。
        UniqueConstraint("tenant_id", "candidate_id", "purpose", "version"),
        CheckConstraint("purpose IN ('resume_review')", name="purpose"),
        CheckConstraint("scope IN ('tenant')", name="scope"),
        CheckConstraint("status IN ('active', 'withdrawn')", name="status"),
        CheckConstraint("version >= 1", name="version"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    candidate_id: Mapped[str]
    purpose: Mapped[str]
    scope: Mapped[str]
    status: Mapped[str]
    # Mapped[int]：整数列，数据库里建成 integer。版本号要按数字比大小，所以不用文字。
    version: Mapped[int]


class ResumeVersionRow(Base):
    """resume_versions 表：简历版本。"""

    __tablename__ = "resume_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "candidate_id"],
            ["candidates.tenant_id", "candidates.id"],
        ),
        # 同一个候选人不能有两个"第 1 版"。
        UniqueConstraint("tenant_id", "candidate_id", "version_no"),
        CheckConstraint("version_no >= 1", name="version_no"),
        CheckConstraint("source IN ('upload', 'job_board')", name="source"),
        CheckConstraint("status IN ('active', 'archived')", name="status"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    candidate_id: Mapped[str]
    version_no: Mapped[int]
    source: Mapped[str]
    # 简历正文：查看简历接口要返回它。
    content: Mapped[str]
    # 正文的"指纹"：正文一样，指纹就一样，用来发现重复上传。
    content_hash: Mapped[str]
    status: Mapped[str]


class ResourceAclRow(Base):
    """resource_acls 表：授权记录。门卫第 3 关（RDA-006）查这张表。"""

    __tablename__ = "resource_acls"
    __table_args__ = (
        # 被授权的员工 (tenant_id, subject_id) 必须是 users 里已有的 (tenant_id, id)。
        ForeignKeyConstraint(
            ["tenant_id", "subject_id"],
            ["users.tenant_id", "users.id"],
        ),
        CheckConstraint("resource_type IN ('candidate')", name="resource_type"),
        CheckConstraint("action IN ('read_resume')", name="action"),
        CheckConstraint("status IN ('active', 'revoked')", name="status"),
        CheckConstraint("version >= 1", name="version"),
    )

    # 5 列合起来是主键：同一个员工对同一个资源的同一个动作只有一行，所以没有 id 列。
    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    resource_type: Mapped[str] = mapped_column(primary_key=True)
    # resource_id 不建外键：它以后可能指向不同的表，而一个外键只能指向一张表。
    # 数据库不检查它存不存在，写授权的程序要自己检查。
    resource_id: Mapped[str] = mapped_column(primary_key=True)
    subject_id: Mapped[str] = mapped_column(primary_key=True)
    action: Mapped[str] = mapped_column(primary_key=True)
    status: Mapped[str]
    # 这条授权的版本，每改一次加 1，方便审计时说清"依据的是哪一版"。
    version: Mapped[int]


class JobOrderMemberRow(Base):
    """job_order_members 表：项目成员。门卫第 2 关（RDA-003）查这张表。"""

    __tablename__ = "job_order_members"
    __table_args__ = (
        # 两个外键共用同一个 tenant_id：职位订单和员工必须属于同一家招聘公司。
        ForeignKeyConstraint(
            ["tenant_id", "job_order_id"],
            ["job_orders.tenant_id", "job_orders.id"],
        ),
        ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["users.tenant_id", "users.id"],
        ),
    )

    # 3 列合起来是主键：同一个员工在同一个职位订单里只登记一次。
    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    job_order_id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(primary_key=True)
