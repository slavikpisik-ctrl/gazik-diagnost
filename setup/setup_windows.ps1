# Установка Газик Диагноста на Windows. Запускать через SETUP.bat (двойной щелчок).
# Файл сохранён в UTF-8 с BOM: без BOM Windows PowerShell 5.1 читает русский текст неправильно.
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root

function Say([string]$text, [string]$color = 'Gray') { Write-Host $text -ForegroundColor $color }
function Fail([string]$text) {
    Write-Host ''
    Write-Host "НЕ ПОЛУЧИЛОСЬ: $text" -ForegroundColor Red
    Write-Host 'Можно открыть эту папку в приложении Claude (вкладка Code) и написать «установи» - он доделает сам.' -ForegroundColor Yellow
    exit 1
}

# 1. Разрядность Python должна совпасть с драйвером адаптера J2534
function Get-J2534Names([Microsoft.Win32.RegistryView]$view) {
    try {
        $base = [Microsoft.Win32.RegistryKey]::OpenBaseKey([Microsoft.Win32.RegistryHive]::LocalMachine, $view)
        $key = $base.OpenSubKey('SOFTWARE\PassThruSupport.04.04')
        if ($key) { return @($key.GetSubKeyNames()) }
    } catch {}
    return @()
}
$os64 = [Environment]::Is64BitOperatingSystem
$j64 = @()
if ($os64) { $j64 = @(Get-J2534Names ([Microsoft.Win32.RegistryView]::Registry64)) }
$j32 = @(Get-J2534Names ([Microsoft.Win32.RegistryView]::Registry32))
if ($j64.Count -gt 0) { $bits = 64 } elseif ($j32.Count -gt 0) { $bits = 32 } elseif ($os64) { $bits = 64 } else { $bits = 32 }
Say "Адаптеры J2534: 64 бит [$($j64 -join ', ')]; 32 бит [$($j32 -join ', ')]"
Say "Нужен Python $bits бит"

# 2. Подходящий Python: 3.10-3.13 нужной разрядности
function Test-Python([string]$exe) {
    if (-not $exe -or -not (Test-Path -LiteralPath $exe)) { return $null }
    if ($exe -like '*\WindowsApps\*') { return $null }      # заглушка Microsoft Store
    try {
        $out = & $exe -c "import sys,struct;print(sys.version_info[0]*100+sys.version_info[1], struct.calcsize('P')*8)" 2>$null
    } catch { return $null }
    if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
    $parts = "$out".Trim().Split(' ')
    if ($parts.Count -ne 2) { return $null }
    return [pscustomobject]@{ Exe = $exe; Version = [int]$parts[0]; Bits = [int]$parts[1] }
}

function Find-Python([int]$want) {
    $cands = New-Object System.Collections.Generic.List[string]
    if (Get-Command py -ErrorAction SilentlyContinue) {
        foreach ($v in '3.13', '3.12', '3.11', '3.10') {
            $tag = "-$v-$want"
            try { $p = & py $tag -c "import sys;print(sys.executable)" 2>$null } catch { $p = $null }
            if ($LASTEXITCODE -eq 0 -and $p) { $cands.Add("$p".Trim()) }
        }
    }
    $dirs = @("$env:LOCALAPPDATA\Programs\Python", $env:ProgramFiles, ${env:ProgramFiles(x86)}) | Where-Object { $_ }
    foreach ($d in $dirs) {
        if (Test-Path -LiteralPath $d) {
            Get-ChildItem -LiteralPath $d -Directory -Filter 'Python3*' -ErrorAction SilentlyContinue |
                ForEach-Object { $cands.Add((Join-Path $_.FullName 'python.exe')) }
        }
    }
    $onPath = Get-Command python -ErrorAction SilentlyContinue
    if ($onPath) { $cands.Add($onPath.Source) }
    $best = $null
    foreach ($c in ($cands | Select-Object -Unique)) {
        $info = Test-Python $c
        if ($info -and $info.Bits -eq $want -and $info.Version -ge 310 -and $info.Version -le 313) {
            if (-not $best -or $info.Version -gt $best.Version) { $best = $info }
        }
    }
    return $best
}

# Драйвер 32 бит на 64-битной Windows: годится и обычный Python 64 бит - 32-битную DLL мост
# открывает через своего помощника (встраиваемый Python 32 бит в .py32, ставится ниже).
$python = Find-Python $bits
$helper = $false
if (-not $python -and $bits -eq 32 -and $os64) {
    $python = Find-Python 64
    if ($python) { $helper = $true }
}
if (-not $python) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Fail "нет Python 3.10-3.13, а поставить его сам не могу (нет winget). Скачай Python 3.12 с python.org и запусти SETUP снова."
    }
    $arch = 'x64'
    if (-not $os64) { $arch = 'x86' }
    Say "Ставлю Python 3.12 ($arch), это пара минут..." 'Cyan'
    winget install -e --id Python.Python.3.12 --architecture $arch --scope user --silent --accept-source-agreements --accept-package-agreements
    if ($LASTEXITCODE -ne 0) {
        winget install -e --id Python.Python.3.12 --architecture $arch --silent --accept-source-agreements --accept-package-agreements
    }
    $python = Find-Python $bits
    if (-not $python -and $bits -eq 32 -and $os64) {
        $python = Find-Python 64
        if ($python) { $helper = $true }
    }
    if (-not $python) {
        Fail "Python 3.10-3.13 не нашёлся после установки. Поставь Python 3.12 с python.org (галочка «Add to PATH») и запусти SETUP снова."
    }
}
Say "Python: $($python.Exe) (3.$($python.Version % 100), $($python.Bits) бит)" 'Green'
if ($helper) { Say 'Драйвер адаптера 32 бит, Python 64 бит - мост откроет драйвер через 32-битного помощника.' 'Yellow' }

# 3. Своё окружение Python для моста (.venv)
$venvDir = Join-Path $root '.venv'
$venvPy = Join-Path $venvDir 'Scripts\python.exe'
if (Test-Path -LiteralPath $venvPy) {
    $cur = Test-Python $venvPy
    if (-not $cur -or $cur.Bits -ne $python.Bits) {
        Say 'Пересоздаю окружение под нужную разрядность...' 'Cyan'
        Remove-Item -LiteralPath $venvDir -Recurse -Force
    }
}
if (-not (Test-Path -LiteralPath $venvPy)) {
    & $python.Exe -m venv $venvDir
    if ($LASTEXITCODE -ne 0) { Fail 'не создалось окружение Python (.venv).' }
}
Say 'Ставлю пакеты, нужен интернет...' 'Cyan'
& $venvPy -m pip install --disable-pip-version-check -q -r (Join-Path $root 'setup\requirements.txt')
if ($LASTEXITCODE -ne 0) { Fail 'не скачались пакеты Python. Проверь интернет (прокси, антивирус) и запусти SETUP снова.' }
if ($helper) {
    Say 'Ставлю 32-битного помощника для драйвера адаптера (встраиваемый Python, ~8 МБ)...' 'Cyan'
    & $venvPy -c "import sys; from pathlib import Path; from bridge.extras import install_embedded_python as i; print(i(Path(sys.argv[1])))" $root
    if ($LASTEXITCODE -ne 0) { Say 'Помощник не поставился сейчас - мост скачает его сам при первом подключении к адаптеру.' 'Yellow' }
}
# Bluetooth LE (ELM327 без COM-порта: Rokodil ScanX, Vgate iCar Pro BLE и др.) - не обязательно
& $venvPy -m pip install --disable-pip-version-check -q "bleak>=0.21"
if ($LASTEXITCODE -ne 0) { Say 'Bluetooth LE не поставился (пакет bleak): ELM327 по BLE не будет, остальное работает.' 'Yellow' }

# 4. Подключение моста к Claude: файл .mcp.json в корне папки
$cfg = [ordered]@{ mcpServers = [ordered]@{ gazik = [ordered]@{
    type = 'stdio'
    command = $venvPy
    args = @('-m', 'bridge.launcher')
    env = [ordered]@{ GAZIK_HOME = $root; PYTHONPATH = $root; PYTHONUTF8 = '1' }
} } }
$json = $cfg | ConvertTo-Json -Depth 6
[IO.File]::WriteAllText((Join-Path $root '.mcp.json'), $json, (New-Object System.Text.UTF8Encoding $false))

# 4б. Тот же мост - в настройки приложения Claude (облачный чат на ноутбуке увидит машину)
Say 'Прописываю мост в приложение Claude...' 'Cyan'
& $venvPy (Join-Path $root 'setup\register_desktop.py') $venvPy $root
if ($LASTEXITCODE -ne 0) { Say 'Мост в приложение не прописан: работать можно через вкладку Code.' 'Yellow' }

# 4б2. Настройки MCP для других ИИ (LM Studio, Cursor, Gemini CLI...): setup\other_ai\mcp_*.json
& $venvPy (Join-Path $root 'setup\register_other_ai.py') $venvPy $root

# 4в. Настройки и агенты для вкладки Code (папку .claude удалённо не записать - кладём отсюда)
$cc = Join-Path $root '.claude'
New-Item -ItemType Directory -Force -Path (Join-Path $cc 'agents') | Out-Null
Copy-Item -Force (Join-Path $root 'setup\claude\settings.json') (Join-Path $cc 'settings.json')
Copy-Item -Force (Join-Path $root 'setup\claude\agents\*.md') (Join-Path $cc 'agents')

# 4г. Ярлык «Газик Диагност» на рабочем столе (окно с кнопками)
& (Join-Path $root 'setup\make_shortcut.ps1')

# 5. Самопроверка на эмуляторе
Say 'Самопроверка на эмуляторе...' 'Cyan'
$env:PYTHONUTF8 = '1'
& $venvPy -m pytest (Join-Path $root 'tests') -q -p no:cacheprovider
if ($LASTEXITCODE -ne 0) { Fail 'самопроверка не прошла (подробности выше).' }

# 6. Что мост видит на этом компьютере
& $venvPy -c "from bridge.server import adapters; print(adapters())"

# 7. Общая база опыта: спросить один раз
$consent = Join-Path $root 'logs\share\consent.json'
if (-not (Test-Path -LiteralPath $consent)) {
    Write-Host ''
    Say 'Делиться обезличенным опытом диагностики, чтобы база Газик Диагноста росла у всех?' 'Cyan'
    Say 'Уходит: выученные параметры и выводы, марка и первые 10 знаков VIN (без серийного номера), что поддерживают блоки.'
    Say 'Не уходит: полный VIN, телефоны, сырые записи шины. Передумать можно в любой момент.'
    $ans = Read-Host 'Да или нет [да]'
    if ($ans -match '^(н|n)') { $word = 'нет' } else { $word = 'да' }
    & $venvPy (Join-Path $root 'setup\share_consent.py') $root $word
}

Write-Host ''
Say 'ГОТОВО.' 'Green'
Say 'Перезапусти приложение Claude полностью (выход из значка у часов).'
Say 'Дальше: приложение Claude -> вкладка Code -> выбери эту папку.'
Say 'Если спросит про сервер gazik или про доверие к папке - разреши.'
Say 'Проверка без машины: напиши «подключись к эмулятору и прочитай ошибки».'
Say 'Окно с кнопками - ярлык «Газик Диагност» на рабочем столе.'
Say 'Другие ИИ: инструкция AGENTS.md; LM Studio - setup\LMSTUDIO.bat; по адресу - setup\GAZIK_HTTP.bat.'
