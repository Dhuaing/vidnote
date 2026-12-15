# G2 restart/takeover drill: upload a video, restart the worker mid-extract,
# then verify the job is reclaimed (attempts incremented) and finishes extract.
$ErrorActionPreference = "Continue"
$logDir = "data/g2"
$out = "$logDir/restart-run.log"
$err = "$logDir/restart-run.err"
Remove-Item $out, $err -ErrorAction SilentlyContinue

$smoke = Start-Process -FilePath ".\.venv\Scripts\python.exe" `
    -ArgumentList @("scripts\g2_smoke.py", "--video", "data\g2\g2-sample.mp4",
                    "--base-url", "http://127.0.0.1:18001", "--timeout", "900", "--poll", "1") `
    -RedirectStandardOutput $out -RedirectStandardError $err -PassThru -NoNewWindow

$deadline = (Get-Date).AddSeconds(120)
$jobId = $null
$restarted = $false
while ((Get-Date) -lt $deadline -and -not $restarted) {
    Start-Sleep -Seconds 1
    if (-not $jobId -and (Test-Path $out)) {
        $match = Select-String -Path $out -Pattern '"job_id": "([0-9a-f-]+)"' | Select-Object -First 1
        if ($match) { $jobId = $match.Matches[0].Groups[1].Value }
    }
    if ($jobId) {
        $row = docker compose exec -T postgres psql -U vidnote -d vidnote -tAc `
            "select status || '|' || stage || '|' || attempts from analysis_jobs where id='$jobId'"
        if ($row -match 'running\|extract\|1') {
            docker compose restart worker 2>&1 | Out-Null
            "RESTARTED_AT $(Get-Date -Format o) job=$jobId" | Tee-Object -FilePath "$logDir/restart-events.log" -Append
            $restarted = $true
        }
    }
}
if (-not $restarted) { "RESTART_NOT_TRIGGERED job=$jobId" }

$smoke.WaitForExit()
"SMOKE_EXIT=$($smoke.ExitCode)"
"--- job ---"
docker compose exec -T postgres psql -U vidnote -d vidnote -c `
    "select id, status, stage, attempts, error_code, progress from analysis_jobs where id='$jobId'"
"--- smoke timeline ---"
Get-Content $out
