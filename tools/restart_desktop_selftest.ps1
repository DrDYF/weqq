param([switch]$SelfTestOnly)

# Restart DSH Desktop and verify the MaiBot <-> Bridge <-> Agent chain.
# ASCII only on purpose: no BOM headaches in Windows PowerShell 5.1.

$ErrorActionPreference = 'Continue'
$log       = 'D:\Github Apps\LLBot\_restart_selftest.log'
$manifest  = Join-Path $env:USERPROFILE '.dsh\maibot-desktop.json'
$maiBotExe = Join-Path $env:USERPROFILE '.local\bin\maibot.exe'
$desktopExe= 'D:\DeepSeek Harness\DeepSeek Harness.exe'

function Write-Log([string]$msg) {
    $line = '{0} {1}' -f (Get-Date -Format 'HH:mm:ss'), $msg
    Add-Content -Path $log -Value $line -Encoding UTF8
}

function Get-ManifestTime {
    if (Test-Path $manifest) { return (Get-Item $manifest).LastWriteTimeUtc } else { return $null }
}

function Wait-Manifest([datetime]$before, [int]$timeoutSec) {
    $deadline = (Get-Date).AddSeconds($timeoutSec)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 2
        $now = Get-ManifestTime
        if ($null -eq $before) { if ($null -ne $now) { return $now } }
        elseif ($null -ne $now -and $now -gt $before) { return $now }
    }
    return $null
}

function Invoke-SelfTest {
    Write-Log '--- selftest: agent chain ---'
    try {
        # The CLI resolves the workspace from the current directory.
        Push-Location 'D:\Github Apps\MaiBot'
        $out = & $maiBotExe host open-webui 2>&1 | Out-String
        Pop-Location
        $json = $out | ConvertFrom-Json
        $ticket = ($json.url -split 'ticket=')[-1]
        Write-Log ("ticket acquired: {0}..." -f $ticket.Substring(0, [Math]::Min(10, $ticket.Length)))

        $base = 'http://127.0.0.1:8001'
        $hdr  = @{ 'x-maibot-host' = '1'; 'Origin' = $base; 'Content-Type' = 'application/json' }
        $body = @{ ticket = $ticket } | ConvertTo-Json

        $null = Invoke-RestMethod -Uri "$base/api/host/session" -Method Post -Headers $hdr -Body $body -SessionVariable sess
        Write-Log 'host session: ok'

        $bots = Invoke-RestMethod -Uri "$base/api/host/bots" -Method Get -WebSession $sess
        $bot  = $bots.bots[0]
        Write-Log ("bot: {0} status={1}" -f $bot.bot_id, $bot.status)

        $api = "$base/api/host/bots/$($bot.bot_id)/proxy/api/webui"
        $st  = Invoke-RestMethod -Uri "$api/agent" -Method Get -WebSession $sess
        Write-Log ("agent before: state={0} paused={1} error={2}" -f $st.agent_state, $st.paused, ($st.error -replace '\s+', ' '))

        if ($st.paused) {
            $null = Invoke-RestMethod -Uri "$api/agent/control" -Method Post -Headers @{ 'Content-Type' = 'application/json' } -Body (@{ operation = 'resume' } | ConvertTo-Json) -WebSession $sess
            Write-Log 'agent resumed'
        }

        $msg = @{ text = 'selftest: reply with the single word pong' } | ConvertTo-Json
        $queued = Invoke-RestMethod -Uri "$api/agent/message" -Method Post -Headers @{ 'Content-Type' = 'application/json' } -Body $msg -WebSession $sess
        Write-Log ("queued: {0}" -f $queued.id)

        $deadline = (Get-Date).AddSeconds(90)
        $ev = $null
        while ((Get-Date) -lt $deadline) {
            Start-Sleep -Seconds 5
            $ev = Invoke-RestMethod -Uri "$api/agent/events?after=0" -Method Get -WebSession $sess
            if ($ev.state -ne 'running' -and -not $ev.pending) { break }
        }
        Write-Log ("agent after: state={0} pending={1} error={2}" -f $ev.state, $ev.pending, ($ev.error -replace '\s+', ' '))
        $n = 0
        foreach ($e in $ev.events) {
            $n++
            if ($n -gt 6) { break }
            Write-Log ("event: {0}" -f (($e | ConvertTo-Json -Compress -Depth 4).Substring(0, [Math]::Min(240, ($e | ConvertTo-Json -Compress -Depth 4).Length))))
        }
        if ($ev.error) { Write-Log 'RESULT: FAIL (see agent error above)' } else { Write-Log 'RESULT: OK' }
    } catch {
        Write-Log ("selftest exception: {0}" -f $_.Exception.Message)
        Write-Log 'RESULT: FAIL'
    }
}

if ($SelfTestOnly) {
    Invoke-SelfTest
    exit 0
}

Start-Sleep -Seconds 90
Write-Log '=== restart Desktop begin ==='

$before = Get-ManifestTime
Write-Log ("manifest before: {0}" -f $before)

Get-Process 'DeepSeek Harness' -ErrorAction SilentlyContinue | ForEach-Object {
    $_.CloseMainWindow() | Out-Null
}
Start-Sleep -Seconds 8
Get-Process 'DeepSeek Harness' -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep -Seconds 4

Start-Process -FilePath $desktopExe
Write-Log 'Desktop relaunched, waiting for bridge manifest...'

$after = Wait-Manifest -before $before -timeoutSec 180
if ($null -eq $after) {
    Write-Log 'ERROR: manifest did not refresh within 180s'
} else {
    Write-Log ("manifest after: {0}" -f $after)
    $m = Get-Content $manifest -Raw | ConvertFrom-Json
    Write-Log ("bridge: {0}:{1}" -f $m.host, $m.port)
    Start-Sleep -Seconds 20
    Invoke-SelfTest
}
Write-Log '=== restart Desktop end ==='
