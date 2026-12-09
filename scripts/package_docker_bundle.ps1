<#
.SYNOPSIS
构建 rda-backend:1.0.0 与 rda-frontend:1.0.0 Docker 镜像，并生成完整的离线部署包。
#>

$ErrorActionPreference = "Stop"
$version = "1.0.0"
$bundleDir = "dist-docker\rda-docker-deploy-v$version"

Write-Host "[1/4] 构建后端镜像 rda-backend:$version ..."
docker build -t "rda-backend:$version" .
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[2/4] 构建前端生产镜像 rda-frontend:$version ..."
docker build -t "rda-frontend:$version" ./frontend
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[3/4] 组装部署包目录 $bundleDir ..."
New-Item -ItemType Directory -Force -Path $bundleDir | Out-Null
Copy-Item "deploy\compose.deploy.yaml" "$bundleDir\compose.deploy.yaml" -Force
Copy-Item "deploy\demo_tokens.example.json" "$bundleDir\demo_tokens.example.json" -Force
Copy-Item "deploy\deploy.sh" "$bundleDir\deploy.sh" -Force
Copy-Item "deploy\deploy.ps1" "$bundleDir\deploy.ps1" -Force
Copy-Item "deploy\DEPLOY-README.md" "$bundleDir\DEPLOY-README.md" -Force
Copy-Item ".env.example" "$bundleDir\.env.example" -Force

Write-Host "[4/4] 导出离线镜像包 rda-images-v$version.tar ..."
docker save -o "$bundleDir\rda-images-v$version.tar" "rda-backend:$version" "rda-frontend:$version"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$sizeMB = [math]::Round((Get-Item "$bundleDir\rda-images-v$version.tar").Length / 1MB, 2)
Write-Host "打包完成！目录：$bundleDir（镜像包大小：$sizeMB MB）"
