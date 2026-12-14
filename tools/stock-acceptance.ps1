param(
    [Parameter(Mandatory=$true)][string]$LabDatabase,
    [int]$Stock = 10,
    [int]$Buyers = 50,
    [int]$ReservationSeconds = 120,
    [int]$Repeats = 5,
    [switch]$Reset
)
$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$labRoot = [IO.Path]::GetFullPath((Join-Path $projectRoot '.scratch\stock-acceptance-lab'))
$allowedDatabase = Join-Path $labRoot 'recovery-lab\store.sqlite3'
$requestedDatabase = [IO.Path]::GetFullPath($LabDatabase)
if ($requestedDatabase -cne $allowedDatabase) { throw 'Only the exact documented isolated lab database is allowed.' }
if ($Stock -lt 1 -or $Stock -gt 1000 -or $Buyers -lt 1 -or $Buyers -gt 200 -or
    $ReservationSeconds -lt 1 -or $ReservationSeconds -gt 86400 -or $Repeats -lt 5) { throw 'Invalid lab parameters.' }
# Check every existing ancestor before any write or recursive operation.
$checkedPath = $labRoot
while ($checkedPath) {
    if (Test-Path -LiteralPath $checkedPath) {
        if ((Get-Item -LiteralPath $checkedPath -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Lab paths must not be links or junctions.' }
    }
    $checkedPath = Split-Path -Parent $checkedPath
}
$marker = Join-Path $labRoot 'ISOLATED-LAB'
if (Test-Path -LiteralPath $labRoot) {
    if (-not (Test-Path -LiteralPath $marker) -or (Get-Content -Raw -LiteralPath $marker) -cne "synthetic-only`n") { throw 'Missing isolated lab marker; no files were removed.' }
    if (-not $Reset) { throw 'Lab exists. Use -Reset with the same exact lab database to prepare fresh data.' }
    # Refuse even nested links before the explicitly scoped recursive reset.
    $linkedItems = Get-ChildItem -LiteralPath $labRoot -Force -Recurse | Where-Object { $_.Attributes -band [IO.FileAttributes]::ReparsePoint }
    if ($linkedItems) { throw 'Lab contains a link; reset refused.' }
    Remove-Item -LiteralPath $labRoot -Recurse -Force
}
New-Item -ItemType Directory -Path $labRoot | Out-Null
[IO.File]::WriteAllText($marker, "synthetic-only`n")
Push-Location -LiteralPath $projectRoot
try {
    & (Join-Path $projectRoot '.venv\Scripts\python.exe') 'tests/stock_acceptance.py' --lab-database $allowedDatabase --stock $Stock --buyers $Buyers --seconds $ReservationSeconds --repeats $Repeats
    $resultCode = $LASTEXITCODE
} finally { Pop-Location }
exit $resultCode
