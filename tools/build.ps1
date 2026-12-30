# PowerShell 7, Windows x64, from a trusted checkout
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path $PSScriptRoot)
if (-not [Environment]::Is64BitProcess -or -not $IsWindows) { throw 'Use Windows x64 PowerShell 7' }
New-Item -ItemType Directory -Force build,dist | Out-Null
$cache = 'build/python-embed.zip'
if (-not (Test-Path $cache)) {
    Invoke-WebRequest 'https://www.python.org/ftp/python/3.14.11/python-3.14.11-embed-amd64.zip' -OutFile $cache
}
if ((Get-FileHash $cache).Hash -ne '52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964') { throw 'Unexpected CPython SHA-256' }
$stage = Join-Path (Resolve-Path build) ([guid]::NewGuid().ToString())
$runtime = Join-Path $stage runtime
Expand-Archive $cache $runtime
$python = Join-Path $runtime python.exe
$sign = Get-AuthenticodeSignature $python
if ($sign.Status -ne 'Valid' -or $sign.SignerCertificate.Subject -notlike 'CN=Python Software Foundation,*') {throw 'Invalid Python signature'}
$offline = @()
if (Test-Path build/wheels) { $offline = @('--no-index','--find-links','build/wheels') }
$deps = "$stage-deps"
python -I -m pip install --disable-pip-version-check --quiet --only-binary=:all: --require-hashes --no-compile @offline --target $deps -r requirements.txt
if ($LASTEXITCODE) {throw 'Dependencies failed'}
# Keep dependency metadata and licenses, but leave test suites and sample calendars in staging.
foreach ($entry in (Get-ChildItem -LiteralPath $deps -Force)) {
    if ($entry.Name -in 'bin','Scripts') { continue }
    if ($entry.PSIsContainer -and $entry.Name -in 'icalendar','recurring_ical_events','win32ctypes') {
        $package = New-Item -ItemType Directory -Path (Join-Path $runtime $entry.Name)
        Get-ChildItem -LiteralPath $entry.FullName -Force |
            Where-Object Name -NotIn 'tests','test' |
            Copy-Item -Destination $package.FullName -Recurse
    } else {
        Copy-Item -LiteralPath $entry.FullName -Destination $runtime -Recurse
    }
}
New-Item -ItemType Directory "$runtime/agent_calendar","$stage/skills/agent-calendar","$stage/examples" | Out-Null
Copy-Item agent_calendar/__init__.py,agent_calendar/__main__.py,agent_calendar/changes.py,agent_calendar/meetings.py,agent_calendar/snapshots.py,agent_calendar/invitations.py,agent_calendar/proposals.py,agent_calendar/availability.py,agent_calendar/freebusy.py,agent_calendar/display.py,agent_calendar/dav.py,agent_calendar/transport.py,agent_calendar/profiles.py,agent_calendar/period.py,agent_calendar/events.py,agent_calendar/schedule.py,agent_calendar/series.py,agent_calendar/participation.py "$runtime/agent_calendar"
Copy-Item tools/agent-calendar.cmd,tools/migrate_profile.py,README.md,SECURITY.md,install.ps1 $stage
New-Item -ItemType Directory "$stage/skills/calendar-briefing" | Out-Null
Copy-Item -LiteralPath 'skills/calendar-briefing/SKILL.md' -Destination "$stage/skills/calendar-briefing/SKILL.md"
$skill = "$stage/skills/agent-calendar"
New-Item -ItemType Directory "$skill/scripts","$skill/assets","$skill/references" | Out-Null
$skillFiles = @(
    'SKILL.md', 'scripts/render.py', 'assets/calendar.html',
    'references/availability.md', 'references/display.md', 'references/events.md',
    'references/history.md', 'references/meetings.md', 'references/profiles.md',
    'references/propose.md', 'references/read.md'
)
foreach ($relative in $skillFiles) {
    Copy-Item -LiteralPath "skills/agent-calendar/$relative" -Destination "$skill/$relative"
}
Copy-Item examples/event.json "$stage/examples"
& $python -I -B -m unittest discover -s tests
if ($LASTEXITCODE) {throw 'Tests failed'}
$version = & "$stage/agent-calendar.cmd" --version
if ($LASTEXITCODE -or $version -notmatch '^\d+\.\d+\.\d+((rc|dev)\d+)?$') {throw 'Version failed'}
$name = "agent-calendar-$version-windows-x64.zip"
[IO.Compression.ZipFile]::CreateFromDirectory($stage, "$stage.zip")
python -I tools/verify.py "$stage.zip" $stage
if ($LASTEXITCODE) {throw 'Archive failed'}
Copy-Item -LiteralPath "$stage.zip" -Destination "dist/$name"
$digest = (Get-FileHash "dist/$name").Hash.ToLowerInvariant()
"$digest  $name" | Set-Content -Encoding ascii dist/SHA256SUMS.txt
Write-Output "$digest  $name"
