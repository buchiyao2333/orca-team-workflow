$python = Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if (!$python) { [Console]::Error.WriteLine('Python 3.10+ is required'); exit 2 }
& $python.Source -B (Join-Path $PSScriptRoot 'scripts/init_workspace.py') @args
exit $LASTEXITCODE
