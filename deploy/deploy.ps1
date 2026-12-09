$ErrorActionPreference = "Stop"

Write-Host "[1/4] 检查配置文件..."
if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "已生成 .env，请修改其中的密码与密钥。"
}
if (-not (Test-Path "local")) {
    New-Item -ItemType Directory -Path "local" | Out-Null
}
if (-not (Test-Path "local\demo_tokens.json")) {
    Copy-Item "demo_tokens.example.json" "local\demo_tokens.json"
    Write-Host "已生成 local\demo_tokens.json，请替换为随机令牌。"
}

Write-Host "[2/4] 导入离线 Docker 镜像包..."
docker load -i rda-images-v1.0.0.tar
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[3/4] 启动全部服务..."
docker compose -f compose.deploy.yaml up -d
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[4/4] 写入合成演示数据..."
docker compose -f compose.deploy.yaml exec -T api python -m app.db.seed

Write-Host "部署完成！前端：http://127.0.0.1:5173  接口文档：http://127.0.0.1:8000/docs"
