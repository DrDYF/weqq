param(
    [int]$Minutes = 1440,
    [int]$IntervalSec = 300
)
# 24 小时挂机观察：每 5 分钟采一次样，写 CSV，最后给一份汇总。
# 采样：四个端口是否活着、MaiBot 内存、新增错误条数、机器人会话目录数。

$novel = "C:\Users\Dr_DYF\Desktop\UESTC\Agent\日程"
$csv = Join-Path $novel "soak.csv"
$log = Join-Path $novel "soak.log"
$sessionDir = Join-Path $env:USERPROFILE ".dsh\sessions\--C-Users-Dr_DYF-Desktop-UESTC-Agent--"

function Test-Port([int]$port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect("127.0.0.1", $port, $null, $null)
        if ($iar.AsyncWaitHandle.WaitOne(900)) { $client.EndConnect($iar); return $true }
        return $false
    } catch { return $false } finally { $client.Close() }
}

function Get-MaibotRssMb {
    $procs = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -like "*maibot*" }
    $sum = 0
    foreach ($p in $procs) {
        $proc = Get-Process -Id $p.ProcessId -ErrorAction SilentlyContinue
        if ($proc) { $sum += $proc.WorkingSet64 }
    }
    return [math]::Round($sum / 1MB, 1)
}

function Get-ErrorCount {
    $f = Get-ChildItem "D:\Github Apps\MaiBot\logs\app_*.log.jsonl" -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $f) { return 0 }
    return (Select-String -Path $f.FullName -SimpleMatch '"level": "error"' -ErrorAction SilentlyContinue).Count
}

if (-not (Test-Path $csv)) { "time,llbot_3004,maibot_8001,tts_9880,dsh,maibot_rss_mb,errors_total,sessions" | Set-Content -Path $csv -Encoding UTF8 }

$stopAt = (Get-Date).AddMinutes($Minutes)
$prevErr = Get-ErrorCount
$firstRss = $null
$downEvents = 0
"$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') soak start, ${Minutes}min @ ${IntervalSec}s" | Add-Content -Path $log -Encoding UTF8

while ((Get-Date) -lt $stopAt) {
    $llbot = Test-Port 3004
    $maibot = Test-Port 8001
    $tts = Test-Port 9880
    $dsh = @(Get-Process -Name "DeepSeek Harness" -ErrorAction SilentlyContinue).Count -gt 0
    $rss = Get-MaibotRssMb
    $err = Get-ErrorCount
    if ($null -eq $firstRss) { $firstRss = $rss }
    if (-not ($llbot -and $maibot)) { $downEvents++ }

    $row = "{0},{1},{2},{3},{4},{5},{6},{7}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $llbot, $maibot, $tts, $dsh, $rss, $err, (@(Get-ChildItem $sessionDir -Directory -ErrorAction SilentlyContinue)).Count
    Add-Content -Path $csv -Encoding UTF8 -Value $row

    if (-not ($llbot -and $maibot -and $tts)) {
        "$(Get-Date -Format 'HH:mm:ss') WARN down: llbot=$llbot maibot=$maibot tts=$tts" | Add-Content -Path $log -Encoding UTF8
    }
    Start-Sleep -Seconds $IntervalSec
}

$last = Import-Csv $csv | Select-Object -Last 1
"$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') soak done" | Add-Content -Path $log -Encoding UTF8
"  rss first=$firstRss MB last=$($last.maibot_rss_mb) MB" | Add-Content -Path $log -Encoding UTF8
"  down events: $downEvents" | Add-Content -Path $log -Encoding UTF8
"  errors total: $($last.errors_total)" | Add-Content -Path $log -Encoding UTF8
