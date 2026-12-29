# 仅在用户主动请求时申请管理员授权；取消授权仍可本机访问。
$ErrorActionPreference = 'Stop'
$firewallScript = Join-Path $PSScriptRoot 'enable-lan.ps1'
try {
    $process = Start-Process -FilePath powershell.exe -Verb RunAs -WindowStyle Hidden -Wait -PassThru -ArgumentList ('-NoProfile -ExecutionPolicy Bypass -File "' + $firewallScript + '"')
    if ($process.ExitCode -ne 0) { throw 'Firewall configuration failed' }
    Write-Output 'LAN firewall rule configured for LocalSubnet only.'
} catch {
    Write-Output 'Administrator authorization was not completed. Local access is still available.'
    exit 1
}
