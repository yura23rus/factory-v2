param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[a-zA-Z0-9_][a-zA-Z0-9_-]{0,62}$')]
    [string]$Name
)
$ErrorActionPreference = 'Stop'
if ($Name -match '^(con|prn|aux|nul|com\d|lpt\d|secrets|credentials|passwords|tokens)$') {
    throw 'Reserved project name'
}
$root = Join-Path $HOME 'FactoryProjects'
$config = Join-Path $env:LOCALAPPDATA 'FactoryPC\config.json'
foreach ($p in @($root, $config)) {
    if ((Get-Item -LiteralPath $p).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw 'Links are not supported'
    }
}
$settings = Get-Content -Raw -LiteralPath $config -Encoding UTF8 | ConvertFrom-Json
$target = Join-Path $root $Name
if (($settings.projects -contains $Name) -or (Test-Path -LiteralPath $target)) {
    throw 'Choose a new project name. Existing folders are never connected automatically.'
}
New-Item -ItemType Directory -Path $target | Out-Null
$settings.projects = @($settings.projects) + @($Name)
$staged = "$config.$([guid]::NewGuid()).tmp"
$settings | ConvertTo-Json | Set-Content -Encoding utf8 -LiteralPath $staged
[IO.File]::Replace($staged, $config, "$config.previous")
Write-Output $target
