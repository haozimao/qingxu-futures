# 准备本项目锁定的运行依赖和网页构建；此脚本不是自动升级入口。
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
Set-Location -LiteralPath $projectRoot
$env:UV_CACHE_DIR = Join-Path $projectRoot '.uv-cache'
if (-not (Test-Path -LiteralPath '.venv\Scripts\python.exe')) {
    uv venv .venv --python python
    if ($LASTEXITCODE -ne 0) { throw 'Python virtual environment creation failed' }
}
uv pip install --python .venv\Scripts\python.exe -r requirements-lock.txt --index-url https://pypi.tuna.tsinghua.edu.cn/simple
if ($LASTEXITCODE -ne 0) { throw 'Python dependency installation failed' }
uv pip install --python .venv\Scripts\python.exe --target .local/mcp-tools -r requirements-mcp.txt
if ($LASTEXITCODE -ne 0) { throw 'MCP dependency installation failed' }
Push-Location -LiteralPath web
try {
    npm.cmd ci --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) { throw 'Frontend dependency installation failed' }
    npm.cmd run build
    if ($LASTEXITCODE -ne 0) { throw 'Frontend build failed' }
} finally { Pop-Location }
