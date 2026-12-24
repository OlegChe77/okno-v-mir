# Скачивает портативный Python (официальная embeddable-сборка с python.org, ~11 МБ) в папку python\ рядом с программой.
# Python уже лежит в архиве релиза (его кладёт tools\make_release.ps1, вызывая этот скрипт с -Cache).
# start.bat запускает его только как запасной путь: python\ повреждён или пуст, а в системе Python нет.
# -Cache <папка>: скачанный архив хранится там и при совпадении SHA256 берётся повторно без скачивания.
param([string]$Dest = (Join-Path (Split-Path $PSScriptRoot -Parent) "python"), [string]$Cache = "")
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$ver = "3.12.10"
$url = "https://www.python.org/ftp/python/$ver/python-$ver-embed-amd64.zip"
$sha = "4ACBED6DD1C744B0376E3B1CF57CE906F9DC9E95E68824584C8099A63025A3C3"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
if ($Cache) { New-Item -ItemType Directory -Force $Cache | Out-Null; $zip = Join-Path $Cache "python-$ver-embed-amd64.zip" }
else { $zip = Join-Path $env:TEMP "okno-python-$ver.zip" }
$tmp = "$Dest.tmp"
try {
    if (-not ($Cache -and (Test-Path $zip) -and (Get-FileHash $zip -Algorithm SHA256).Hash -eq $sha)) {
        Invoke-WebRequest $url -OutFile $zip -UseBasicParsing
    }
    if ((Get-FileHash $zip -Algorithm SHA256).Hash -ne $sha) { Remove-Item $zip -Force; throw "Контрольная сумма скачанного файла не совпала" }
    if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
    Expand-Archive $zip -DestinationPath $tmp -Force
    if (Test-Path $Dest) { Remove-Item $Dest -Recurse -Force }
    Move-Item $tmp $Dest
} finally {
    if (-not $Cache -and (Test-Path $zip)) { Remove-Item $zip -Force }
    if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
}
