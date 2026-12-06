$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:PYTHONUTF8 = '1'
$script = Join-Path $PSScriptRoot 'assistant.py'
$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) { $python = Get-Command python3 -ErrorAction SilentlyContinue }
if (-not $python) { $python = Get-Command py -ErrorAction SilentlyContinue }
if ($python) {
    if ($python.Name -eq 'py.exe') { & py -3 -X utf8 $script @args }
    else { & $python.Source -X utf8 $script @args }
} else {
    throw '需要 Python 3.10+，请将 python 或 python3 加入 PATH'
}
exit $LASTEXITCODE
