param(
    [switch]$Remove,
    [string]$Folder = "$env:LOCALAPPDATA\Programs\DevDashboard",
    [string]$Desktop = [Environment]::GetFolderPath("Desktop")
)
$ErrorActionPreference = 'Stop'
$Folder = [IO.Path]::GetFullPath($Folder)
$link = Join-Path $Desktop '開発状況.lnk'
$target = "$env:SystemRoot\System32\wscript.exe"
$scriptPath = Join-Path $Folder 'launch.js'
$icon = Join-Path $Folder 'icon.ico'
$arguments = '//Nologo "{0}"' -f $scriptPath
$marker = '// DevDashboard launcher'
$names = @('launch.js', 'icon.ico')
if (-not $Remove) {
    foreach ($name in $names) {
        if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $name) -PathType Leaf)) {
            throw '設置元のファイルがありません。'
        }
    }
}
if ((Test-Path -LiteralPath $scriptPath) -or (Test-Path -LiteralPath $icon)) {
    if (-not (Test-Path -LiteralPath $scriptPath -PathType Leaf) -or
        (Get-Content -LiteralPath $scriptPath -TotalCount 1) -cne $marker -or
        (Test-Path -LiteralPath $icon -PathType Container)) {
        throw '設置先に識別できないファイルがあります。'
    }
}
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($link)
$exists = Test-Path -LiteralPath $link
if ($exists -and ($shortcut.TargetPath -ne $target -or $shortcut.Arguments -ne $arguments)) {
    throw '同名のショートカットが別のものを指しています。'
}

if ($Remove) {
    if ($exists) { Remove-Item -LiteralPath $link }
    foreach ($path in @($scriptPath, $icon)) {
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            Remove-Item -LiteralPath $path
        }
    }
    if ([IO.Directory]::Exists($Folder) -and [IO.Directory]::GetFileSystemEntries($Folder).Length -eq 0) {
        [IO.Directory]::Delete($Folder)
    }
    '消しました'
} else {
    [void][IO.Directory]::CreateDirectory($Folder)
    foreach ($name in $names) {
        [IO.File]::Copy((Join-Path $PSScriptRoot $name), (Join-Path $Folder $name), $true)
    }
    $shortcut.TargetPath = $target
    $shortcut.Arguments = $arguments
    $shortcut.IconLocation = "$icon,0"
    $shortcut.WorkingDirectory = $Folder
    $shortcut.Save()
    '置きました'
}
