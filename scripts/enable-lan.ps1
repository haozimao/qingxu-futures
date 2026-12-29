# 仅为本项目解释器和端口放行本地子网，须由用户主动执行。
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
$portNumber = 8765
if ($env:QUANT_PORT) { $portNumber = [int]$env:QUANT_PORT }
$ruleName = 'Qingxu-Quant-LocalSubnet-' + $portNumber
$existing = Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue
if ($existing) { $existing | Remove-NetFirewallRule }
New-NetFirewallRule -Name $ruleName -DisplayName 'Qingxu Quant - Home LAN' -Direction Inbound -Action Allow -Protocol TCP -LocalPort $portNumber -RemoteAddress LocalSubnet -Profile Any -Program $pythonPath | Out-Null
$marker = Join-Path $projectRoot '.local\lan-firewall.json'
@{ rule = $ruleName; port = $portNumber; scope = 'LocalSubnet'; configured_at = (Get-Date).ToString('o') } | ConvertTo-Json | Set-Content -LiteralPath $marker -Encoding UTF8
