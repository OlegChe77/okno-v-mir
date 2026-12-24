# Собирает ZIP релиза: файлы из git (HEAD) в папке okno-v-mir\ плюс встроенный Python в okno-v-mir\python\.
# Python берётся через tools\get_python.ps1 (та же версия и проверка SHA256), скачанный архив кэшируется в dist\.
# Итог: dist\okno-v-mir.zip и dist\okno-v-mir-v<VERSION>.zip (одинаковые; оба грузятся в релиз).
# Запуск: powershell -NoProfile -ExecutionPolicy Bypass -File tools\make_release.ps1
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$dist = Join-Path $root "dist"
$ver = (Get-Content (Join-Path $root "VERSION") -Raw).Trim()
$zip = Join-Path $dist "okno-v-mir.zip"
$stage = Join-Path $dist "stage"
New-Item -ItemType Directory -Force $dist | Out-Null
if (git -C $root status --porcelain --untracked-files=no) { Write-Warning "Есть незакоммиченные правки: в архив попадёт только HEAD." }

# 1) файлы программы из git
if (Test-Path $zip) { Remove-Item $zip -Force }
git -C $root archive --format=zip --prefix=okno-v-mir/ -o $zip HEAD
if ($LASTEXITCODE) { throw "git archive завершился с ошибкой" }

# 2) встроенный Python, проверяем, что он запускается и в нём есть нужное
if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
$py = Join-Path $stage "python"
& (Join-Path $PSScriptRoot "get_python.ps1") -Dest $py -Cache $dist
& (Join-Path $py "python.exe") -c "import ssl, ctypes, json, http.server"
if ($LASTEXITCODE) { throw "встроенный Python не запускается" }
if (-not (Test-Path (Join-Path $py "pythonw.exe"))) { throw "во встроенном Python нет pythonw.exe" }

# 3) докладываем python\ в архив
Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
$za = [IO.Compression.ZipFile]::Open($zip, [IO.Compression.ZipArchiveMode]::Update)
try {
    foreach ($f in Get-ChildItem $py -Recurse -File) {
        $rel = $f.FullName.Substring($py.Length + 1).Replace("\", "/")
        [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($za, $f.FullName, "okno-v-mir/python/$rel", [IO.Compression.CompressionLevel]::Optimal)
    }
} finally { $za.Dispose() }
Remove-Item $stage -Recurse -Force

Copy-Item $zip (Join-Path $dist "okno-v-mir-v$ver.zip") -Force
$mb = [math]::Round((Get-Item $zip).Length / 1MB, 1)
Write-Host "Готово: $zip ($mb МБ), версия $ver"
