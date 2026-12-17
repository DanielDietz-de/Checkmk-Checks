# Native DNS-zone export for a trusted, read-only Checkmk import pipeline.
# Run locally on a Windows DNS server as an explicitly authorized DNS operator.
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][ValidateNotNullOrEmpty()][string]$Zone,
    [Parameter(Mandatory = $true)][ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')][string]$ExportId,
    [Parameter(Mandatory = $true)][ValidateNotNullOrEmpty()][string]$OutputDirectory
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
Import-Module DnsServer -ErrorAction Stop

# The administrator must create and ACL the directory before running this script.
$directory = Get-Item -LiteralPath $OutputDirectory -ErrorAction Stop
if (-not $directory.PSIsContainer -or ($directory.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'OutputDirectory must be an existing, non-reparse-point private directory.'
}
$zoneInfo = Get-DnsServerZone -Name $Zone -ErrorAction Stop
if ($zoneInfo.ZoneType -notin @('Primary', 'Secondary')) {
    throw 'Only authoritative primary or secondary zones can be exported.'
}
$zoneName = $zoneInfo.ZoneName
$dnsDirectory = Join-Path $env:SystemRoot 'System32\dns'
$temporaryName = 'checkmk-dns-' + [Guid]::NewGuid().ToString('N') + '.dns'
$dnsFile = Join-Path $dnsDirectory $temporaryName
$destination = Join-Path $directory.FullName ($ExportId + '.zone')
$temporaryOutput = Join-Path $directory.FullName ('.' + [Guid]::NewGuid().ToString('N') + '.tmp')
try {
    # Query the authoritative SOA before and after the export. A concurrent
    # dynamic update invalidates the run instead of publishing inconsistent data.
    $before = @(Get-DnsServerResourceRecord -ZoneName $zoneName -RRType SOA -ErrorAction Stop)
    if ($before.Count -ne 1) { throw 'Expected exactly one authoritative SOA.' }
    Export-DnsServerZone -Name $zoneName -FileName $temporaryName -ErrorAction Stop
    $after = @(Get-DnsServerResourceRecord -ZoneName $zoneName -RRType SOA -ErrorAction Stop)
    if ($after.Count -ne 1 -or $before[0].RecordData.SerialNumber -ne $after[0].RecordData.SerialNumber) {
        throw 'Zone changed during export; retry at the next collection.'
    }
    $export = Get-Item -LiteralPath $dnsFile -ErrorAction Stop
    if ($export.Length -le 0 -or $export.Length -gt 16777216) {
        throw 'Export is empty or exceeds the 16 MiB bound.'
    }
    if ($export.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Unexpected export file type.' }
    # Windows zone exports may contain UTF-16 or UTF-8 BOMs. Normalize to UTF-8
    # without changing the DNS master-file contents.
    $contents = [IO.File]::ReadAllText($dnsFile)
    if ([Text.Encoding]::UTF8.GetByteCount($contents) -gt 16777216) { throw 'Normalized export exceeds bound.' }
    [IO.File]::WriteAllText($temporaryOutput, $contents, [Text.UTF8Encoding]::new($false))
    if ([IO.File]::Exists($destination)) {
        [IO.File]::Replace($temporaryOutput, $destination, $null)
    } else {
        [IO.File]::Move($temporaryOutput, $destination)
    }
    Write-Output ('Exported authoritative zone to ' + $destination)
} finally {
    if ([IO.File]::Exists($dnsFile)) { Remove-Item -LiteralPath $dnsFile -Force -ErrorAction Stop }
    if ([IO.File]::Exists($temporaryOutput)) { Remove-Item -LiteralPath $temporaryOutput -Force -ErrorAction Stop }
}
