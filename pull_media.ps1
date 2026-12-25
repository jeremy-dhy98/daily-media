# Run on your PC before the uploaders. Needs GitHub CLI (gh auth login). Copies every run not yet pulled.
param([Parameter(Mandatory)][string]$Repo, [string]$Out = "C:\Users\Jeremy\Desktop\Yt_Outputs")
$seenFile = Join-Path $Out ".pulled_runs"
$seen = @(Get-Content $seenFile -ErrorAction SilentlyContinue)
$ids = gh run list --repo $Repo --workflow daily-media.yml --status completed --limit 14 --json databaseId --jq ".[].databaseId"
if ($LASTEXITCODE) { throw "Could not list runs" }
foreach ($id in ($ids | Sort-Object { [long]$_ })) {
    if ($seen -contains $id) { continue }
    $tmp = Join-Path $env:TEMP "media_$id"
    foreach ($try in 1..5) { Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue; gh run download $id --repo $Repo -n daily-media -D $tmp; if ($LASTEXITCODE -eq 0) { break }; Start-Sleep 20 }
    if ($LASTEXITCODE) { Write-Warning "No media from run $id"; continue }
    Copy-Item "$tmp\*" $Out -Recurse -Force
    Add-Content $seenFile $id
    Remove-Item $tmp -Recurse -Force
}
