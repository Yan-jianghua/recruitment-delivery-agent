# Docker 镜像部署包说明（v1.0.0）

本目录为 `recruitment-delivery-agent` 的容器镜像部署包，包含自研后端多微服务镜像（`rda-backend:1.0.0`）与生产构建前端镜像（`rda-frontend:1.0.0`），无需在目标服务器安装 Python、Node.js 或复制源代码。

## 部署包清单

- `rda-images-v1.0.0.tar`：`rda-backend:1.0.0` + `rda-frontend:1.0.0` 离线 Docker 镜像归档
- `compose.deploy.yaml`：生产容器编排文件（自动执行 Alembic 迁移并附带健康检查）
- `.env.example`：环境变量模板（请复制为 `.env` 并修改强密码）
- `demo_tokens.example.json`：本地演示令牌模板（部署到服务器前请改为随机令牌或启用 B1 JWT）
- `deploy.sh`（Linux 一键部署脚本）/ `deploy.ps1`（Windows PowerShell 一键部署脚本）

## Linux 服务器部署步骤

```sh
# 1. 复制配置模板并修改强密码（PostgreSQL、内部服务令牌、可选百炼/DeepSeek Key）
cp .env.example .env
mkdir -p local && cp demo_tokens.example.json local/demo_tokens.json

# 2. 导入镜像并一键拉起全部容器
sh deploy.sh
```

## Windows 本地/服务器部署步骤

打开 Docker Desktop 后在部署包目录运行：

```powershell
.\deploy.ps1
```

## 部署后验收地址

- 前端控制台（Nginx 托管并反代 `/api/`）：`http://127.0.0.1:5173`
- 后端 Swagger 接口文档：`http://127.0.0.1:8000/docs`
- 服务健康检查：`http://127.0.0.1:8000/health`

如需对外网开放端口，请在 `.env` 中配置 `FRONTEND_BIND=0.0.0.0:80` 并配合 HTTPS 反向代理与防火墙白名单，切勿直接将未加密端口或演示令牌暴露到公网。
