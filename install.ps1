param([switch]$WithSkill, [switch]$WithBriefing)
$ErrorActionPreference = 'Stop'
if (-not $IsWindows) {throw 'Use PowerShell 7 on Windows'}
$dest = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'agent-calendar/bin'
$skill = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.agents/skills/agent-calendar'
$briefing = Join-Path (Split-Path -Parent $skill) 'calendar-briefing'
if ($WithBriefing -and (Test-Path -LiteralPath $briefing)) {throw 'Briefing skill already exists. Back it up before upgrading.'}
if ($WithBriefing -and !$WithSkill -and !(Test-Path -LiteralPath "$skill/SKILL.md")) {throw 'Briefing requires agent-calendar. Use -WithSkill.'}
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
    New-Item -ItemType Directory -Path "$skill/scripts","$skill/assets","$skill/references" | Out-Null
    $skillFiles = @(
        'SKILL.md', 'scripts/render.py', 'assets/calendar.html',
        'references/availability.md', 'references/display.md', 'references/events.md',
        'references/history.md', 'references/meetings.md', 'references/profiles.md',
        'references/propose.md', 'references/read.md'
    )
    foreach ($relative in $skillFiles) {
        Copy-Item -LiteralPath "$PSScriptRoot/skills/agent-calendar/$relative" -Destination "$skill/$relative"
    }
}
if ($WithBriefing) {
    New-Item -ItemType Directory -Path $briefing | Out-Null
    Copy-Item -LiteralPath "$PSScriptRoot/skills/calendar-briefing/SKILL.md" -Destination "$briefing/SKILL.md"
}
Write-Output "$dest/agent-calendar.cmd"
