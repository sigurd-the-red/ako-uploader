# Collects everything about an uploader test into one zip on your Desktop.
#
# Run it from the dev folder (where compose.yaml is), with the test services still running:
#     powershell -ExecutionPolicy Bypass -File .\collect-test-report.ps1
#
# Read-only: it lists and copies; it does not stop, delete or change anything.
# It does NOT copy workflow files (they may contain your Dataverse token). From the AkôFlow
# workspaces it copies only the uploader's own metadata (metadata_uploads.json, .akoflow-uploads/,
# manifests, RO-Crates, schema descriptions). It copies the whole local AkôHub database and
# downloads every object stored in the test Silo and fake GCS (skipped above 500 MB). Dataverse
# is not contacted (that needs your token): the datasets your runs created are listed instead.

$ErrorActionPreference = "Continue"
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$desktop = [Environment]::GetFolderPath("Desktop")
$out = Join-Path $desktop "akoflow-test-report-$stamp"
New-Item -ItemType Directory -Force -Path $out | Out-Null
$problems = Join-Path $out "collector-problems.txt"

function Step($name, [scriptblock]$action) {
    Write-Host "- $name"
    try { & $action } catch { Add-Content -Path $problems -Value "$name : $($_.Exception.Message)" }
}
function WriteLf($path, $text) {
    # shell scripts must have Unix line endings
    [IO.File]::WriteAllText($path, ($text -replace "`r`n", "`n"))
}

if (-not (Test-Path ".\compose.yaml")) {
    Write-Host "Run this from the folder that contains compose.yaml (akoflow-driver-uploader\dev)." -ForegroundColor Red
    exit 1
}

Step "Docker and Compose versions" {
    docker version 2>&1 | Out-File (Join-Path $out "docker-version.txt")
    docker compose version 2>&1 | Out-File (Join-Path $out "docker-version.txt") -Append
}
Step "Test services status and logs" {
    docker compose ps -a 2>&1 | Out-File (Join-Path $out "services-ps.txt")
    docker compose logs --no-color --timestamps 2>&1 | Out-File (Join-Path $out "services-logs.txt")
}
Step "Images in use" {
    docker image ls --digests 2>&1 | Select-String -Pattern "akoflow|akohub|silo|fake-gcs|earthquake|REPOSITORY" |
        Out-File (Join-Path $out "images.txt")
}

# ---------------------------------------------------------------- local AkôHub
$hubDir = Join-Path $out "akohub"
New-Item -ItemType Directory -Force -Path $hubDir | Out-Null
Step "AkôHub stats and home page" {
    Invoke-WebRequest -UseBasicParsing -Uri "http://localhost:8787/api/v1/stats" -OutFile (Join-Path $hubDir "stats.json")
    Invoke-WebRequest -UseBasicParsing -Uri "http://localhost:8787/" -OutFile (Join-Path $hubDir "home.html")
}
Step "AkôHub database (copy)" {
    docker compose cp akohub:/data (Join-Path $hubDir "data") 2>&1 | Out-File (Join-Path $hubDir "copy-log.txt")
}

# ---------------------------------------------------------------- Silo (S3) and fake GCS listings
# Use only sh and mcli here: the Silo image has no sed, grep, awk or find.
$siloScript = @'
set -eu
mcli alias set local http://silo:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" > /dev/null
mcli ls local > /out/silo-buckets.txt
mcli ls --recursive --json local > /out/silo-objects.jsonl
usage=$(mcli du --json local)
total=${usage#*'"size":'}; total=${total%%[!0-9]*}
if [ -z "$total" ]; then echo "no total size in: $usage" >&2; exit 1; fi
if [ "$total" -le 524288000 ]; then
  mcli mirror --quiet local /out/silo-objects
else
  echo "Silo holds $total bytes: objects not downloaded (limit 500 MB)" > /out/silo-objects-skipped.txt
fi
'@
Step "Silo bucket listings" {
    WriteLf (Join-Path $out "silo-list.sh") $siloScript
    docker compose run --rm --no-deps -v "${out}:/out" --entrypoint sh silo-init /out/silo-list.sh 2>&1 |
        Out-File (Join-Path $out "silo-list-log.txt")
    $exitCode = $LASTEXITCODE
    Remove-Item (Join-Path $out "silo-list.sh")
    if ($exitCode -ne 0) { throw "Silo objects not (all) collected, exit code ${exitCode}; see silo-list-log.txt" }
}
Step "Fake GCS listing" {
    Invoke-WebRequest -UseBasicParsing -Uri "http://localhost:4443/storage/v1/b" -OutFile (Join-Path $out "gcs-buckets.json")
    Invoke-WebRequest -UseBasicParsing -Uri "http://localhost:4443/storage/v1/b/test-bucket/o" -OutFile (Join-Path $out "gcs-test-bucket-objects.json")
}
Step "Fake GCS objects" {
    $listing = Get-Content (Join-Path $out "gcs-test-bucket-objects.json") -Raw | ConvertFrom-Json
    $objects = @($listing.items)
    $total = ($objects | Measure-Object -Property size -Sum).Sum
    if ($total -gt 524288000) {
        Add-Content -Path $problems -Value "Fake GCS holds $total bytes: objects not downloaded (limit 500 MB)"
    } else {
        foreach ($o in $objects) {
            if (-not $o.name) { continue }
            $dest = Join-Path (Join-Path $out "gcs-objects\test-bucket") ($o.name -replace "/", "\")
            New-Item -ItemType Directory -Force -Path (Split-Path $dest) | Out-Null
            $encoded = [uri]::EscapeDataString($o.name)
            Invoke-WebRequest -UseBasicParsing -OutFile $dest `
                -Uri "http://localhost:4443/download/storage/v1/b/test-bucket/o/$($encoded)?alt=media"
        }
    }
}

# ---------------------------------------------------------------- AkôFlow workspaces (uploader metadata only)
$wsScript = @'
cd /w || exit 0
find . -type f -size -20M \( -name metadata_uploads.json -o -path "*/.akoflow-uploads/*" \
     -o -name "*manifest*.json" -o -name ro-crate-metadata.json -o -name "*.resource.json" \) \
     -exec cp --parents {} /out/files/ \;
find . -printf "%y %12s %TY-%Tm-%Td %TH:%TM %p\n" | sort -k5 > /out/tree.txt
'@
Step "AkôFlow workspaces" {
    $volumes = docker volume ls --format "{{.Name}}" | Where-Object { $_ -match "workspace" }
    if (-not $volumes) {
        Add-Content -Path $problems -Value "No Docker volume with 'workspace' in its name was found. All volumes: $(docker volume ls --format '{{.Name}}')"
    }
    foreach ($v in $volumes) {
        $dest = Join-Path $out "workspaces\$v"
        New-Item -ItemType Directory -Force -Path (Join-Path $dest "files") | Out-Null
        WriteLf (Join-Path $dest "collect.sh") $wsScript
        docker run --rm -v "${v}:/w:ro" -v "${dest}:/out" python:3.12-slim sh /out/collect.sh 2>&1 |
            Out-File (Join-Path $dest "collect-log.txt")
        Remove-Item (Join-Path $dest "collect.sh")
    }
}

Step "Dataverse datasets created by the runs" {
    $lines = @()
    Get-ChildItem -Path (Join-Path $out "workspaces") -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -eq "metadata_uploads.json" -or $_.FullName -match "\\.akoflow-uploads\\" } |
        ForEach-Object {
            $doc = Get-Content $_.FullName -Raw | ConvertFrom-Json
            $uploads = @($doc) + @($doc.earlier_uploads)
            foreach ($u in $uploads) {
                if ($u.source -and $u.source.driver -eq "dataverse") {
                    $lines += "$($u.source.dataset_pid)`t$($u.source.dataset_state)`t$($u.source.base_url)`t$($u.workflow_id)`t$($u.activity_name)`t$($u.upload_id)"
                }
            }
        }
    $file = Join-Path $out "dataverse-datasets.txt"
    "dataset_pid`tstate`tbase_url`tworkflow`tactivity`tupload_id" | Out-File $file
    $lines | Sort-Object -Unique | Out-File $file -Append
}

# ---------------------------------------------------------------- AkôFlow Desktop logs (by hand)
$logDir = Join-Path $out "akoflow-logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
Write-Host ""
Write-Host "Last step, by hand: in AkôFlow Desktop, copy the log of each activity of each run" -ForegroundColor Yellow
Write-Host "(at least the upload activities) into text files in the folder that opens now," -ForegroundColor Yellow
Write-Host "named like  uploader-s3-hub-demo_run1_publish.txt . Screenshots are welcome too." -ForegroundColor Yellow
Write-Host "Dataverse: for each draft listed in dataverse-datasets.txt, you may also save the dataset" -ForegroundColor Yellow
Write-Host "page as PDF/screenshot, or use 'Access Dataset > Download' and put the zip in this folder." -ForegroundColor Yellow
Start-Process explorer.exe $logDir
Read-Host "Press Enter when you are done"

# ---------------------------------------------------------------- zip
$zip = "$out.zip"
Step "Zip" { Compress-Archive -Path "$out\*" -DestinationPath $zip -Force }
Write-Host ""
if (Test-Path $zip) {
    Write-Host "Done: $zip  ($([math]::Round((Get-Item $zip).Length / 1MB, 2)) MB). Attach this file in the chat." -ForegroundColor Green
} else {
    Write-Host "Could not create the zip; attach the folder's files instead: $out" -ForegroundColor Red
}
if (Test-Path $problems) { Write-Host "Some steps had problems: see collector-problems.txt inside." -ForegroundColor Yellow }
