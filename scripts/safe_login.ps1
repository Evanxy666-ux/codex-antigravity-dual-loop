[CmdletBinding()]
param([string]$PcsBin = $env:BAIDUPCS_GO_BIN)
$ErrorActionPreference = 'Stop'
if (-not $PcsBin) { $PcsBin = 'BaiduPCS-Go' }
$client = (Get-Command -Name $PcsBin -CommandType Application -ErrorAction Stop).Source
function Test-ClientSession {
    $result = & $client who 2>$null
    return ($LASTEXITCODE -eq 0 -and ($result -join ' ') -match '\buid:\s*[1-9]\d*')
}
if (-not (Test-ClientSession)) {
    if ([Console]::IsInputRedirected) { throw 'Open an interactive terminal to sign in.' }
    & $client login
    if ($LASTEXITCODE -ne 0 -or -not (Test-ClientSession)) { throw 'BaiduPCS-Go session is unavailable.' }
}
Write-Output 'BaiduPCS-Go session ready.'
