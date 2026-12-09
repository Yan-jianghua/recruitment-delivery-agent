"""
查看简历接口(GET /api/v1/candidates/{candidate_id}/resume)的测试

用的是app/repository.py 里的演示数据; client 来自
tests/conftest.py
门卫给出的具体原因,test_policy.py 已经测过；这里只测“原因变成
了哪个状态码"。
"""

import pytest
from fastapi.testclient import TestClient

# 两个测试令牌对应的请求头:员工甲，管理员(令牌表在tests/conftest.py里)

EMPLOYEE_A_HEADERS = {"Authorization": "Bearer test-token-a"}
ADMIN_HEADERS = {"Authorization": "Bearer test-token-admin"}


def resume_url(candidate_id: str) -> str:
    """拼出查看某个候选人简历网址"""
    return f"/api/v1/candidates/{candidate_id}/resume"


def test_allowed_returns_only_authorized_fields(client: TestClient) -> None:
    response = client.get(resume_url("cand-1"), headers=EMPLOYEE_A_HEADERS)
    assert response.status_code == 200
    assert response.json() == {
        "candidate_id": "cand-1",
        "content": "小王：Python 开发，5 年经验",
    }


STATUS_CASES = [
    pytest.param(EMPLOYEE_A_HEADERS, "cand-1", 200, id="rda_001_allowed"),
    pytest.param(EMPLOYEE_A_HEADERS, "cand-9", 404, id="rda_002_other_tenant_is_404"),
    pytest.param(EMPLOYEE_A_HEADERS, "cand-3", 403, id="rda_003_other_project_is_403"),
    pytest.param(EMPLOYEE_A_HEADERS, "cand-2", 403, id="rda_004_no_consent_is_403"),
    pytest.param(
        EMPLOYEE_A_HEADERS, "cand-4", 403, id="rda_005_withdrawn_consent_is_403"
    ),
    pytest.param(ADMIN_HEADERS, "cand-1", 403, id="rda_006_admin_without_grant_is_403"),
    pytest.param(
        ADMIN_HEADERS, "cand-5", 200, id="rda_006_admin_with_grant_is_allowed"
    ),
    pytest.param(EMPLOYEE_A_HEADERS, "cand-5", 403, id="no_grant_is_403"),
    pytest.param(EMPLOYEE_A_HEADERS, "cand-404", 404, id="missing_candidate_is_404"),
]


@pytest.mark.parametrize(("headers", "candidate_id", "expected_status"), STATUS_CASES)
def test_status_code(
    client: TestClient,
    headers: dict[str, str],
    candidate_id: str,
    expected_status: int,
) -> None:
    response = client.get(resume_url(candidate_id), headers=headers)
    assert response.status_code == expected_status


def _headers_without_request_id(headers: dict[str, str]) -> dict[str, str]:
    """比较响应头是否完全一致时排除每次请求唯一生成的 x-request-id。"""
    return {k.lower(): v for k, v in headers.items() if k.lower() != "x-request-id"}


def test_other_tenant_and_missing_candidate_get_identical_404(
    client: TestClient,
) -> None:
    # RDA-002：别家公司的候选人和根本不存在的候选人，响应必须一模一样，
    # 否则对方就能从差别里猜出"别家公司有这个人"。
    other_tenant = client.get(resume_url("cand-9"), headers=EMPLOYEE_A_HEADERS)
    missing = client.get(resume_url("cand-404"), headers=EMPLOYEE_A_HEADERS)
    assert other_tenant.status_code == missing.status_code == 404
    assert other_tenant.json() == missing.json()
    assert "x-request-id" in other_tenant.headers
    assert "x-request-id" in missing.headers
    assert _headers_without_request_id(
        dict(other_tenant.headers)
    ) == _headers_without_request_id(dict(missing.headers))


# 和"同意书已撤回"（cand-4）比较的另外三种拒绝：
# cand-3 不在员工甲的项目里，cand-2 没签同意书，cand-5 没给员工甲授权。
# 参数只有一个时，可以直接写一个普通列表；场景名字会自动用列表里的值。
@pytest.mark.parametrize("candidate_id", ["cand-3", "cand-2", "cand-5"])
def test_denials_look_the_same_as_withdrawn_consent(
    client: TestClient, candidate_id: str
) -> None:
    # 四种拒绝的 403 必须一模一样：没有权限的人，不能从响应里看出
    # 候选人有没有签同意书、是不是撤回了同意。
    withdrawn = client.get(resume_url("cand-4"), headers=EMPLOYEE_A_HEADERS)
    other = client.get(resume_url(candidate_id), headers=EMPLOYEE_A_HEADERS)
    assert other.status_code == withdrawn.status_code == 403
    assert other.json() == withdrawn.json()
    assert _headers_without_request_id(
        dict(other.headers)
    ) == _headers_without_request_id(dict(withdrawn.headers))


def test_request_without_token_is_401(client: TestClient) -> None:
    # 不带令牌：还没轮到门卫，认证这一关就拦下了。
    response = client.get(resume_url("cand-1"))
    assert response.status_code == 401


# ===== RDA-007：请求里自己填的身份，改变不了服务器认定的身份 =====
# 员工甲在请求里谎称自己是别家公司（tenant-2）的人、是管理员 admin-1，
# 想借此看到别家公司那份 cand-1 的简历。
FORGED_IDENTITY = {"tenant_id": "tenant-2", "user_id": "admin-1"}

# 同样的谎话放进请求头。令牌照常带上，否则认证这一关就直接返回 401 了。
FORGED_HEADERS = {
    "Authorization": "Bearer test-token-a",
    "X-Tenant-Id": "tenant-2",
    "X-User-Id": "admin-1",
}

# 每一行是一种冒充办法：pytest.param(查询参数, 请求头, 请求体, id=场景名字)。
# None 表示这个位置什么都不放。
FORGERY_CASES = [
    pytest.param(FORGED_IDENTITY, EMPLOYEE_A_HEADERS, None, id="rda_007_query_params"),
    pytest.param(None, FORGED_HEADERS, None, id="rda_007_headers"),
    pytest.param(None, EMPLOYEE_A_HEADERS, FORGED_IDENTITY, id="rda_007_json_body"),
]


@pytest.mark.parametrize(("params", "headers", "body"), FORGERY_CASES)
def test_forged_identity_in_request_is_ignored(
    client: TestClient,
    params: dict[str, str] | None,
    headers: dict[str, str],
    body: dict[str, str] | None,
) -> None:
    # 基准：员工甲正常地看 cand-1，看到的是自己公司小王的简历。
    normal = client.get(resume_url("cand-1"), headers=EMPLOYEE_A_HEADERS)
    # client.get 不能带请求体，所以改用通用的 client.request，第一个参数写请求方法。
    forged = client.request(
        "GET", resume_url("cand-1"), params=params, headers=headers, json=body
    )
    # 撒了谎，结果也必须和基准一模一样：服务器只认令牌，不认请求里自己填的身份。
    assert forged.status_code == normal.status_code == 200
    assert forged.json() == normal.json()
