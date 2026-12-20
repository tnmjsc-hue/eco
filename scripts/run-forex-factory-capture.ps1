param(
    [switch]$Publish
)
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$secretFolder = Join-Path $env:APPDATA 'ETH-CBBI'
$python = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'
$env:R2_ACCOUNT_ID = '3ebcb7a2f66c7ae9b5804ff91e6ec702'
$env:R2_BUCKET = 'eco-eth-private'
$log = Join-Path $secretFolder 'forex-factory-collector.log'
try {
    foreach ($name in @('r2-access-key-id','r2-secret-access-key')) {
        $file = Join-Path $secretFolder ($name + '.dpapi')
        $secure = (Get-Content -Raw -LiteralPath $file).Trim() | ConvertTo-SecureString
        $credential = New-Object System.Management.Automation.PSCredential ('r2', $secure)
        [Environment]::SetEnvironmentVariable($name.Replace('-','_').ToUpperInvariant(), $credential.GetNetworkCredential().Password, 'Process')
    }
    Push-Location -LiteralPath $project
    try {
        $mode = if ($Publish) { '--prefer-private-capture' } else { '--capture' }
        $output = & $python -m eco.forex_factory $mode 2>&1
        $code = $LASTEXITCODE
        $output | ForEach-Object { Add-Content -LiteralPath $log -Value ("{0} {1}" -f (Get-Date -Format o), $_) }
        $output | Write-Output
        exit $code
    } finally {
        Pop-Location
    }
} finally {
    Remove-Item Env:R2_ACCESS_KEY_ID, Env:R2_SECRET_ACCESS_KEY -ErrorAction SilentlyContinue
}
