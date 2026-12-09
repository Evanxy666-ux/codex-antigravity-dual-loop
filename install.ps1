[CmdletBinding()]
param(
    [string]$TargetSkillsDir = (Join-Path $HOME '.agents/skills'),
    [string]$PythonExe = 'python',
    [switch]$SkipTest
)
$ErrorActionPreference = 'Stop'
$sourceDir = $PSScriptRoot
if (-not (Test-Path -LiteralPath (Join-Path $sourceDir 'SKILL.md') -PathType Leaf)) {
    $sourceDir = Join-Path $sourceDir 'codex-antigravity-dual-loop'
}
$installer = Join-Path $sourceDir 'scripts/install_payload.py'
$arguments = @('-B', $installer, '--target', $TargetSkillsDir)
if ($SkipTest) { $arguments += '--skip-test' }
& $PythonExe @arguments
exit $LASTEXITCODE
