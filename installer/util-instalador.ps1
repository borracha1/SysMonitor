# Helper for SysMonitor's Inno Setup installer (runs elevated).
#   -Acao CriarTarefa    : registers the "SysMonitor LHM" logon task from tarefa-lhm.xml
#                          (-SomenteGerar <file> only writes the XML, for tests)
#   -Acao CriarTarefaEtw : registers the "SysMonitor DiskIO" logon task from tarefa-disk-etw.xml
#   -Acao PararLhm       : stops LibreHardwareMonitor.exe only if it runs from -LhmDir
param(
    [Parameter(Mandatory = $true)][ValidateSet('CriarTarefa', 'CriarTarefaEtw', 'PararLhm')][string]$Acao,
    [Parameter(Mandatory = $true)][string]$LhmDir,
    [string]$UserId,
    [string]$SomenteGerar
)
$ErrorActionPreference = 'Stop'
$NomeTarefa = 'SysMonitor LHM'
$LhmDir = $LhmDir.TrimEnd('\')
$exe = Join-Path $LhmDir 'LibreHardwareMonitor.exe'

if ($Acao -eq 'CriarTarefa') {
    if (-not $UserId) { $UserId = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value }
    $modelo = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'tarefa-lhm.xml'), [Text.Encoding]::UTF8)
    $xml = $modelo.Replace('{{USER_ID}}', [Security.SecurityElement]::Escape($UserId))
    $xml = $xml.Replace('{{LHM_EXE}}', [Security.SecurityElement]::Escape($exe))
    $xml = $xml.Replace('{{LHM_DIR}}', [Security.SecurityElement]::Escape($LhmDir))
    if ($SomenteGerar) {
        [IO.File]::WriteAllText($SomenteGerar, $xml, (New-Object Text.UTF8Encoding $false))
        exit 0
    }
    Register-ScheduledTask -TaskName $NomeTarefa -Xml $xml -Force | Out-Null
    exit 0
}

if ($Acao -eq 'CriarTarefaEtw') {
    if (-not $UserId) { $UserId = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value }
    $appExe = Join-Path $LhmDir 'SysMonitor-DiskIO.exe'
    $modelo = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'tarefa-disk-etw.xml'), [Text.Encoding]::UTF8)
    $xml = $modelo.Replace('{{USER_ID}}', [Security.SecurityElement]::Escape($UserId))
    $xml = $xml.Replace('{{APP_EXE}}', [Security.SecurityElement]::Escape($appExe))
    $xml = $xml.Replace('{{APP_DIR}}', [Security.SecurityElement]::Escape($LhmDir))
    if ($SomenteGerar) {
        [IO.File]::WriteAllText($SomenteGerar, $xml, (New-Object Text.UTF8Encoding $false))
        exit 0
    }
    Register-ScheduledTask -TaskName 'SysMonitor DiskIO' -Xml $xml -Force | Out-Null
    exit 0
}

if ($Acao -eq 'PararLhm') {
    Get-Process -Name 'LibreHardwareMonitor' -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -and ($_.Path -ieq $exe) } |
        Stop-Process -Force
    exit 0
}
