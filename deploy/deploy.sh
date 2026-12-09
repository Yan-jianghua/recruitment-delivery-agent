#!/usr/bin/env sh
set -eu

echo "[1/4] 检查配置文件..."
if [ ! -f .env ]; then
  cp .env.example .env
  echo "已生成 .env，请先修改 POSTGRES_PASSWORD 与 RDA_INTERNAL_SERVICE_TOKEN 后再用于正式环境。"
fi
mkdir -p local
if [ ! -f local/demo_tokens.json ]; then
  cp demo_tokens.example.json local/demo_tokens.json
  echo "已生成 local/demo_tokens.json（演示模板，请替换随机令牌）。"
fi

echo "[2/4] 导入离线 Docker 镜像包..."
docker load -i rda-images-v1.0.0.tar

echo "[3/4] 启动全部微服务栈（数据库 + Redis + 5 个后端服务 + Nginx 前端）..."
docker compose -f compose.deploy.yaml up -d

echo "[4/4] 写入合成演示数据（首次部署可选）..."
docker compose -f compose.deploy.yaml exec -T api python -m app.db.seed

echo "部署完成！前端控制台：http://127.0.0.1:5173  接口文档：http://127.0.0.1:8000/docs"
