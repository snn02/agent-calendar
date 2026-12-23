param([switch]$WithSkill)
$ErrorActionPreference = 'Stop'
if (-not $IsWindows) {throw 'Use PowerShell 7 on Windows'}
$dest = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'agent-calendar/bin'
$skill = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.agents/skills/agent-calendar'
if (Test-Path -LiteralPath $dest) {throw 'Installation already exists. Rename bin for rollback before upgrading.'}
if ($WithSkill -and (Test-Path -LiteralPath $skill)) {throw 'Skill already exists. Back it up before upgrading.'}
$runtime = Join-Path $PSScriptRoot runtime
$signature = Get-AuthenticodeSignature -LiteralPath "$runtime/python.exe"
if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notlike 'CN=Python Software Foundation,*') {throw 'Invalid Python signature'}
New-Item -ItemType Directory -Path $dest | Out-Null
Copy-Item -LiteralPath $runtime,"$PSScriptRoot/agent-calendar.cmd" -Destination $dest -Recurse
& "$dest/agent-calendar.cmd" --version
if ($LASTEXITCODE) {throw 'Installed command failed'}
if ($WithSkill) {
    New-Item -ItemType Directory -Path $skill | Out-Null
    Copy-Item -LiteralPath "$PSScriptRoot/skills/agent-calendar/SKILL.md" -Destination $skill
    New-Item -ItemType Directory -Path "$skill/scripts" | Out-Null
    Copy-Item -LiteralPath "$PSScriptRoot/skills/agent-calendar/scripts/render.py","$PSScriptRoot/skills/agent-calendar/scripts/calendar.html" -Destination "$skill/scripts"
}
Write-Output "$dest/agent-calendar.cmd"
