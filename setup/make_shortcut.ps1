# Ярлык «Газик Диагност» на рабочем столе: открывает окно программы (страница в браузере).
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$pyw = Join-Path $root '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $pyw)) {
    Write-Host 'Нет окружения .venv: сначала запусти setup\SETUP.bat' -ForegroundColor Red
    exit 1
}
$desktop = [Environment]::GetFolderPath('Desktop')
$old = Join-Path $desktop 'Автодиаг.lnk'
if (Test-Path -LiteralPath $old) { Remove-Item -LiteralPath $old -Force }
$lnk = Join-Path $desktop 'Газик Диагност.lnk'
$shell = New-Object -ComObject WScript.Shell
$s = $shell.CreateShortcut($lnk)
$s.TargetPath = $pyw
$s.Arguments = '-m bridge.gui'
$s.WorkingDirectory = $root
$s.IconLocation = (Join-Path $root 'setup\gazik.ico') + ',0'
$s.Description = 'Газик Диагност: диагностика автомобиля'
$s.Save()
$observer = $shell.CreateShortcut((Join-Path $desktop 'Газик — Монитор ИИ.lnk'))
$observer.TargetPath = $pyw
$observer.Arguments = '-m bridge.gui --observe'
$observer.WorkingDirectory = $root
$observer.IconLocation = $s.IconLocation
$observer.Description = 'Наблюдение за действиями ИИ и обменом с блоками в реальном времени'
$observer.Save()
Write-Host "Ярлык готов: $lnk" -ForegroundColor Green
