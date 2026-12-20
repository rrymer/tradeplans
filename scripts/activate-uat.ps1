# Operator-installed scheduled task entry point; no arguments or runner input.
# Keep this script and activation.json protected from the runner and workers.
$ErrorActionPreference = 'Stop'
try {
    if ($args.Count -ne 0) { throw 'Unexpected activation arguments' }
    $config = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'activation.json') -Raw | ConvertFrom-Json
    foreach ($key in @('deploy','releases','inbox','db','base_python','uv','gh','token_file')) {
        $path = $config.$key
        if ($path -isnot [string] -or $path -notmatch '^[A-Za-z]:\\' -or -not (Test-Path -LiteralPath $path)) {
            throw 'Missing protected activation path'
        }
    }
    # Read-only secret belongs only to the scheduled-task identity; never to the runner.
    $env:GH_TOKEN = (Get-Content -LiteralPath $config.token_file -Raw).Trim()
    if (-not $env:GH_TOKEN) { throw 'Missing activation GitHub token' }
    & $config.deploy release activate-next --releases $config.releases --inbox $config.inbox `
        --db $config.db --base-python $config.base_python --uv $config.uv --gh $config.gh
    $result = $LASTEXITCODE
    if ($result -ne 0) { throw 'Activation operation failed' }
    exit 0
} catch {
    # Do not emit configuration contents or client token.
    Write-Error -ErrorAction Continue 'TradePlans UAT activation failed; inspect protected attempt records'
    exit 1
} finally {
    Remove-Item Env:GH_TOKEN -ErrorAction SilentlyContinue
}
