# Use a personal Workers Free account. No purchasing or plan changes.
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$env:WRANGLER_SEND_METRICS = 'false'
$env:WRANGLER_LOG = 'info'
$env:NO_COLOR = '1'
$env:npm_config_prefix = $PSScriptRoot
$env:CLOUDFLARE_AUTH_USE_KEYRING = 'true'
$wrangler = Join-Path $PSScriptRoot 'node_modules/.bin/wrangler.cmd'
$private = Join-Path $PSScriptRoot '.wrangler'
New-Item -ItemType Directory -Path $private -Force | Out-Null
$config = Join-Path $PSScriptRoot 'wrangler.local.toml'
$stored = Join-Path $private 'operator.dpapi'
if (-not (Test-Path -LiteralPath $stored)) {
    $bytes = [Security.Cryptography.RandomNumberGenerator]::GetBytes(32)
    $secret = ConvertTo-SecureString -String ([Convert]::ToHexString($bytes)) -AsPlainText -Force
    ConvertFrom-SecureString -SecureString $secret | Set-Content -LiteralPath $stored
}
$key = Get-Content -LiteralPath $stored | ConvertTo-SecureString
if (-not (Test-Path -LiteralPath $config)) {
    $auth = (& $wrangler auth token --json 2>$null) | ConvertFrom-Json
    if (!$auth.token) { throw 'Wrangler authentication required' }
    $headers = @{Authorization='Bearer '+$auth.token}
    $api='https://api.cloudflare.com/client/v4/accounts'
    $accounts=@((Invoke-RestMethod -Headers $headers -MaximumRedirection 0 -Uri $api).result)
    if ($accounts.Count -ne 1 -or !$accounts[0].id) { throw 'Select one personal account' }
    $base=$api+'/'+$accounts[0].id
    $sub=(Invoke-RestMethod -Headers $headers -MaximumRedirection 0 -Uri ($base+'/workers/subdomain')).result.subdomain
    if($sub -notmatch '^[a-z0-9-]+$'){ throw 'Register a free workers.dev subdomain first' }
    $existing=@((Invoke-RestMethod -Headers $headers -MaximumRedirection 0 -Uri ($base+'/workers/scripts')).result)
    if ($existing | Where-Object {$_.id -eq 'oilgas-training-mcp'}) {throw 'Worker name in use'}
    $kv=$base+'/storage/kv/namespaces'
    $title='oilgas-training-mcp-oauth'
    $found=@((Invoke-RestMethod -Headers $headers -MaximumRedirection 0 -Uri ($kv+'?per_page=100')).result | Where-Object {$_.title -eq $title})
    if ($found.Count -eq 0) {
        $namespace=(Invoke-RestMethod -Method Post -Headers $headers -MaximumRedirection 0 -Uri $kv -ContentType 'application/json' -Body (@{title=$title}|ConvertTo-Json)).result.id
    } elseif ($found.Count -eq 1) { $namespace=$found[0].id } else { throw 'Namespace collision' }
    Remove-Variable auth,headers
    if ($namespace -notmatch '^[0-9a-f]{32}$') {throw 'Namespace binding'}
    $baseConfig=Get-Content -Raw -LiteralPath wrangler.toml
    $origin='https://oilgas-training-mcp.'+$sub+'.workers.dev'
    "$baseConfig`n[[kv_namespaces]]`nbinding = `"OAUTH_KV`"`nid = `"$namespace`"`n[vars]`nISSUER = `"$origin`"" | Set-Content -LiteralPath $config
    & $wrangler deploy --config $config
    if ($LASTEXITCODE) {throw 'Initial deny-only deployment failed'}
}
$origin = (Select-String -LiteralPath $config -Pattern '^ISSUER = "(.+)"').Matches[0].Groups[1].Value
if ($origin -notmatch '^https://oilgas-training-mcp\.[a-z0-9-]+\.workers\.dev$') { throw 'Worker origin' }
try {
    $plain = ConvertFrom-SecureString -SecureString $key -AsPlainText
    $plain | & $wrangler secret put OPERATOR_KEY --config $config | Out-Null
    if ($LASTEXITCODE) { throw 'Worker secret setup failed' }
    & $wrangler deploy --config $config
    if ($LASTEXITCODE) { throw 'Worker deployment failed' }
    $plain | node probe.js $origin
    if ($LASTEXITCODE) { throw 'External verification failed' }
} finally {
    Remove-Variable -Name plain -ErrorAction SilentlyContinue
}
