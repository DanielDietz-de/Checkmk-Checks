#requires -Version 5.1
<#
.SYNOPSIS
Read-only certificate-file and private-key inventory for Checkmk.
The scan deadline is cooperative; configure the Checkmk process timeout
(max_seconds + 60 seconds) as the mandatory outer watchdog for native calls.
.DESCRIPTION
Runs on monitored Windows hosts under SYSTEM or a suitable administrator.
Only bounded metadata is emitted. Private-key material is never exported,
logged, saved, imported persistently, or sent to Checkmk. Configuration is JSON.
LocalMachine store membership is evidence, never authorization for key copies.
The access-control result is a conservative DACL inspection, not AD token
simulation. Deny ACEs do not cancel suspicious Allow ACEs in this inspection.
#>
[CmdletBinding()]
param([string]$ConfigPath = "$env:ProgramData\checkmk\agent\config\certificate_hygiene.windows.json")

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
$script:CertificateHygieneVersion = '1.1.0'

function Initialize-CertificateHygieneNative {
    <# Constant Windows adapter: all opens reject reparse points, ACLs bind to handles. #>
    if ('CertificateHygiene.NativeFile' -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Text;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
namespace CertificateHygiene {
    public static class NativeFile {
        [StructLayout(LayoutKind.Sequential)]
        private struct Info {
            public uint Attributes; public System.Runtime.InteropServices.ComTypes.FILETIME Creation;
            public System.Runtime.InteropServices.ComTypes.FILETIME Access;
            public System.Runtime.InteropServices.ComTypes.FILETIME Write;
            public uint Volume; public uint SizeHigh; public uint SizeLow;
            public uint Links; public uint IndexHigh; public uint IndexLow;
        }
        [StructLayout(LayoutKind.Sequential)]
        private struct UnicodeName { public ushort Length; public ushort MaximumLength; public IntPtr Buffer; }
        [StructLayout(LayoutKind.Sequential)]
        private struct ObjectAttributes {
            public uint Length; public IntPtr RootDirectory; public IntPtr ObjectName;
            public uint Attributes; public IntPtr SecurityDescriptor; public IntPtr SecurityQualityOfService;
        }
        [StructLayout(LayoutKind.Sequential)]
        private struct IoStatus { public IntPtr Status; public UIntPtr Information; }
        [DllImport("ntdll.dll")]
        private static extern int NtCreateFile(out SafeFileHandle handle, uint access,
            ref ObjectAttributes attributes, out IoStatus status, IntPtr allocationSize,
            uint fileAttributes, uint share, uint disposition, uint options, IntPtr ea, uint eaLength);
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode)]
        private static extern uint GetDriveTypeW(string root);
        [DllImport("kernel32.dll", SetLastError=true)]
        private static extern bool GetFileInformationByHandle(SafeFileHandle h, out Info i);
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
        private static extern uint GetFinalPathNameByHandleW(SafeFileHandle h, StringBuilder p,
            uint length, uint flags);
        [DllImport("advapi32.dll")]
        private static extern uint GetSecurityInfo(SafeFileHandle handle, uint objectType, uint information,
            out IntPtr owner, out IntPtr group, out IntPtr dacl, out IntPtr sacl, out IntPtr descriptor);
        [DllImport("advapi32.dll")]
        private static extern uint GetSecurityDescriptorLength(IntPtr descriptor);
        [DllImport("kernel32.dll")]
        private static extern IntPtr LocalFree(IntPtr memory);

        public static SafeFileHandle OpenChecked(string path, bool directory) {
            if (String.IsNullOrEmpty(path) || path.Length > 2048 || path.Length < 3 ||
                !Char.IsLetter(path[0]) || path[1] != ':' || (path[2] != '\\' && path[2] != '/') ||
                path.IndexOf(':', 2) >= 0) throw new IOException("local_path_required");
            string full = Path.GetFullPath(path).Replace('/', '\\');
            if (GetDriveTypeW(Path.GetPathRoot(full)) != 3) throw new IOException("nonfixed_drive_rejected");
            string ntPath = @"\??\" + full;
            IntPtr buffer = Marshal.StringToHGlobalUni(ntPath);
            IntPtr namePointer = IntPtr.Zero;
            SafeFileHandle handle = null;
            try {
                UnicodeName name = new UnicodeName();
                name.Length = checked((ushort)(ntPath.Length * 2));
                name.MaximumLength = checked((ushort)(name.Length + 2));
                name.Buffer = buffer;
                namePointer = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(UnicodeName)));
                Marshal.StructureToPtr(name, namePointer, false);
                ObjectAttributes attributes = new ObjectAttributes();
                attributes.Length = (uint)Marshal.SizeOf(typeof(ObjectAttributes));
                attributes.ObjectName = namePointer;
                // OBJ_CASE_INSENSITIVE | OBJ_DONT_REPARSE: reject reparse points
                // anywhere in the path. Do not retry with weaker open semantics.
                attributes.Attributes = 0x40 | 0x1000;
                IoStatus io;
                // FILE_GENERIC_READ includes SYNCHRONIZE explicitly for synchronous Nt I/O.
                // Share READ only; FILE_OPEN, synchronous, open reparse.
                // Holding directory handles also denies replacement while enumerating.
                uint options = 0x20u | 0x00200000u | (directory ? 0x1u : 0x40u);
                int status = NtCreateFile(out handle, 0x00120089u, ref attributes, out io,
                    IntPtr.Zero, 0, 1, 1, options, IntPtr.Zero, 0);
                if (status < 0) {
                    if (status == unchecked((int)0xC0000034) || status == unchecked((int)0xC000003A) ||
                        status == unchecked((int)0xC000000F)) throw new FileNotFoundException("file_not_found");
                    throw new IOException("no_reparse_open_failed:" + status.ToString("X8"));
                }
                Info info;
                if (handle == null || handle.IsInvalid || !GetFileInformationByHandle(handle, out info))
                    throw new IOException("file_stat_failed");
                if ((info.Attributes & (0x400u | 0x40u)) != 0 ||
                    (((info.Attributes & 0x10u) != 0) != directory)) throw new IOException("not_regular_or_reparse");
                StringBuilder finalName = new StringBuilder(32768);
                uint length = GetFinalPathNameByHandleW(handle, finalName, (uint)finalName.Capacity, 0);
                if (length == 0 || length >= finalName.Capacity) throw new IOException("final_path_failed");
                string final = finalName.ToString();
                if (final.StartsWith(@"\\?\UNC\", StringComparison.OrdinalIgnoreCase))
                    throw new IOException("remote_target_rejected");
                if (final.StartsWith(@"\\?\", StringComparison.Ordinal)) final = final.Substring(4);
                if (!String.Equals(full.TrimEnd('\\'), final.TrimEnd('\\'), StringComparison.OrdinalIgnoreCase))
                    throw new IOException("path_changed_or_reparse_parent");
                return handle;
            } catch { if (handle != null) handle.Dispose(); throw; }
            finally {
                if (namePointer != IntPtr.Zero) Marshal.FreeHGlobal(namePointer);
                Marshal.FreeHGlobal(buffer);
            }
        }
        public static FileStream OpenLocalRegular(string path) {
            SafeFileHandle handle = OpenChecked(path, false);
            try { return new FileStream(handle, FileAccess.Read); }
            catch { handle.Dispose(); throw; }
        }
        public static byte[] ReadSecurity(SafeFileHandle handle) {
            IntPtr owner, group, dacl, sacl, descriptor;
            uint error = GetSecurityInfo(handle, 1, 5, out owner, out group, out dacl, out sacl, out descriptor);
            if (error != 0) throw new IOException("handle_acl_unavailable");
            try {
                uint length = GetSecurityDescriptorLength(descriptor);
                if (length == 0 || length > 1048576) throw new IOException("acl_bounds");
                byte[] result = new byte[(int)length];
                Marshal.Copy(descriptor, result, 0, result.Length);
                return result;
            } finally { LocalFree(descriptor); }
        }
    }
}
'@ -ErrorAction Stop
}

function Get-HygieneEpoch {
    <# Convert local framework dates to integral UTC seconds without locale parsing. #>
    param([datetime]$Value = [datetime]::UtcNow)
    return [int64][math]::Floor(($Value.ToUniversalTime() - [datetime]'1970-01-01T00:00:00Z').TotalSeconds)
}

function Get-HygieneHash {
    <# Hash bytes in memory; no private bytes are returned or persisted. #>
    param([byte[]]$Bytes)
    $hasher = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($hasher.ComputeHash($Bytes))).Replace('-', '').ToLowerInvariant() }
    finally { $hasher.Dispose() }
}

function ConvertTo-HygieneAsciiJson {
    <# Keep one physical agent line even for hostile paths and Unicode separators. #>
    param([object]$Value)
    $json = ConvertTo-Json -InputObject $Value -Depth 20 -Compress
    return [regex]::Replace($json, '[^\x20-\x7e]', {
        param($match)
        return ('\u{0:x4}' -f [int][char]$match.Value[0])
    })
}

function New-HygieneReport {
    <# Allocate the versioned report; completeness starts false until collection finishes. #>
    param([hashtable]$Configuration)
    return [ordered]@{
        schema_version = 1; collector_version = $script:CertificateHygieneVersion
        platform = 'windows'; observed_at = (Get-HygieneEpoch)
        scan = [ordered]@{
            complete = $false; roots = @(); excluded_paths = @()
            scanned_files = 0; candidate_files = 0; error_count = 0; skipped_files = 0
            duration_seconds = 0.0; errors = [Collections.Generic.List[object]]::new()
            limit_reached = $false; content_scan_bytes = $Configuration.content_scan_bytes
            max_file_size = $Configuration.max_file_size; total_read_bytes = [int64]0
            limits = [ordered]@{
                max_seconds=$Configuration.max_seconds; max_files=$Configuration.max_files
                max_candidates=$Configuration.max_candidates; max_read_bytes=$Configuration.max_read_bytes
            }
            index = [ordered]@{provider='none'; status='disabled'; candidates=0; inspected=0}
        }
        approved_files = @($Configuration.approved_files)
        files = [Collections.Generic.List[object]]::new()
    }
}

function Add-HygieneError {
    <# Retain a bounded sample while preserving the complete error count. #>
    param([object]$Report, [string]$Code, [string]$Path = '')
    $Report.scan.error_count++
    $Report.scan.complete = $false
    if ($Report.scan.errors.Count -lt 100) {
        $Report.scan.errors.Add([ordered]@{code=$Code; path=$Path.Substring(0, [math]::Min(2048, $Path.Length))})
    }
}

function Get-HygieneDefaults {
    <# Limits also bound parser work and serialized monitoring output. #>
    return @{
        roots = $null; excluded_paths = @(); known_used_files = @()
        approved_files = @()
        trusted_sids = @('S-1-5-18', 'S-1-5-32-544', 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464')
        max_seconds = 300; max_files = 500000; max_candidates = 1000
        max_file_size = 2097152; content_scan_bytes = 65536
        max_read_bytes = [int64]1073741824; use_index_hints = $false
    }
}

function Test-HygieneLocalPath {
    <# Permit rooted DOS paths only; UNC, device paths and relative paths are rejected. #>
    param([string]$Path)
    if ([string]::IsNullOrWhiteSpace($Path) -or $Path.Length -gt 2048) { return $false }
    if ($Path -notmatch '^[A-Za-z]:[\\/]') { return $false }
    if ($Path.Substring(2).Contains(':')) { return $false }
    if ($Path.IndexOfAny([char[]]@(0,10,13)) -ge 0) { return $false }
    return $true
}

function Get-HygieneDacl {
    <# Inspect Allow ACEs conservatively; never invent effective deny/group evaluation. #>
    param([string]$Path, [string[]]$TrustedSids, [bool]$Directory,
        [Microsoft.Win32.SafeHandles.SafeFileHandle]$Handle=$null)
    $details = [Collections.Generic.List[string]]::new()
    $readable = $false
    $writable = $false
    $ownedHandle=$null
    try {
        if ($null -eq $Handle) { $ownedHandle=[CertificateHygiene.NativeFile]::OpenChecked($Path,$Directory); $Handle=$ownedHandle }
        $descriptor=[CertificateHygiene.NativeFile]::ReadSecurity($Handle)
        $raw = [Security.AccessControl.RawSecurityDescriptor]::new($descriptor, 0)
        $acl=if ($Directory) { [Security.AccessControl.DirectorySecurity]::new() } else { [Security.AccessControl.FileSecurity]::new() }
        $acl.SetSecurityDescriptorBinaryForm($descriptor)
        if ($null -eq $raw.DiscretionaryAcl) {
            return @{status='exposed'; writable=$true; incomplete=$false; details=@('null_dacl')}
        }
        $owner = $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
        if ($owner -notin $TrustedSids) {
            $writable = $true
            $details.Add('untrusted_owner:' + $owner)
        }
        $rightsRead = [int64]1
        # A parent directory matters when another principal can remove/replace
        # an existing child or alter the DACL, not merely create a new sibling.
        $rightsWrite = [int64](65536 -bor 262144 -bor 524288)
        if ($Directory) { $rightsWrite = $rightsWrite -bor 64 }
        else { $rightsWrite = $rightsWrite -bor 2 -bor 4 -bor 16 -bor 256 }
        $rules = $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])
        foreach ($rule in $rules) {
            if ($rule.AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow) { continue }
            if (($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) -ne 0) { continue }
            $sid = $rule.IdentityReference.Value
            if ($sid -in $TrustedSids) { continue }
            $mask = [int64]$rule.FileSystemRights
            if (-not $Directory -and ($mask -band $rightsRead) -ne 0) {
                $readable = $true
                if ($details.Count -lt 20) { $details.Add('read_allow:' + $sid) }
            }
            if (($mask -band $rightsWrite) -ne 0) {
                $writable = $true
                if ($details.Count -lt 20) { $details.Add('write_allow:' + $sid) }
            }
        }
        $status = if ($readable -or $writable) { 'exposed' } else { 'restricted' }
        return @{status=$status; writable=$writable; incomplete=$false; details=@($details.ToArray())}
    } catch {
        return @{status='unknown'; writable=$false; incomplete=$true; details=@('acl_unavailable')}
    } finally { if ($null -ne $ownedHandle) { $ownedHandle.Dispose() } }
}

function Get-HygienePermissions {
    <# File and ancestor permissions stay independent from use/store evidence. #>
    param([string]$Path, [string[]]$TrustedSids,
        [Microsoft.Win32.SafeHandles.SafeFileHandle]$Handle=$null)
    $result = Get-HygieneDacl -Path $Path -TrustedSids $TrustedSids -Directory $false -Handle $Handle
    try { $parent = [IO.Directory]::GetParent($Path) } catch { $parent = $null; $result.status = 'unknown'; $result.incomplete=$true }
    $depth = 0
    while ($null -ne $parent) {
        if (++$depth -gt 128) { $result.status = 'unknown'; $result.incomplete=$true; break }
        $entry = Get-HygieneDacl -Path $parent.FullName -TrustedSids $TrustedSids -Directory $true
        if ($entry.incomplete) {
            $result.incomplete=$true
            if ($result.status -ne 'exposed') { $result.status = 'unknown' }
            $result.details = @($result.details) + @('ancestor_acl_unavailable')
        }
        if ($entry.writable) {
            $result.writable = $true; $result.status = 'exposed'
            $result.details = @($result.details) + @('ancestor_replaceable:' + $parent.FullName)
        }
        $parent = $parent.Parent
    }
    $result.details = @($result.details | Select-Object -First 20)
    return $result
}

function Read-HygieneConfiguration {
    <# Load bounded declarative JSON only after checking ownership, DACL and path. #>
    param([string]$Path, [switch]$Required)
    $cfg = Get-HygieneDefaults
    if (-not (Test-HygieneLocalPath $Path)) { throw 'configuration_path_invalid' }
    $stream=$null
    try { $stream=[CertificateHygiene.NativeFile]::OpenLocalRegular($Path) }
    catch {
        if ($_.Exception -is [IO.FileNotFoundException] -or $_.Exception.InnerException -is [IO.FileNotFoundException]) {
            if ($Required) { throw 'configuration_missing' }
            return $cfg
        }
        throw 'configuration_open_failed'
    }
    try {
        $acl = Get-HygienePermissions -Path $Path -TrustedSids @('S-1-5-18','S-1-5-32-544','S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464') -Handle $stream.SafeFileHandle
        if ($acl.writable -or $acl.incomplete) { throw 'configuration_acl_unsafe' }
        if ($stream.Length -gt 65536) { throw 'configuration_too_large' }
        $reader = [IO.StreamReader]::new($stream, [Text.Encoding]::UTF8, $true, 4096, $true)
        try { $raw = $reader.ReadToEnd() } finally { $reader.Dispose() }
    } finally { $stream.Dispose() }
    return ConvertTo-HygieneConfiguration (ConvertFrom-Json -InputObject $raw -ErrorAction Stop)
}

function ConvertTo-HygieneApprovalPath {
    <# Normalize an exact DOS file path lexically, without touching the filesystem.
       This preserves case in reports; approval identity later folds ASCII case only. #>
    param([string]$Path)
    if (-not (Test-HygieneLocalPath $Path) -or $Path -match '[\x00-\x1f\x7f*?\[\]<>"|]') {
        throw 'configuration_approval_path'
    }
    $normalized=$Path.Replace('/','\')
    if ($normalized.EndsWith('\') -or $normalized.Split('\') -contains '..') { throw 'configuration_approval_path' }
    $parts=[Collections.Generic.List[string]]::new()
    foreach ($part in $normalized.Substring(3).Split('\')) {
        if ($part -eq '' -or $part -eq '.') { continue }
        $parts.Add($part)
    }
    if ($parts.Count -eq 0) { throw 'configuration_approval_path' }
    return $normalized.Substring(0,3)+($parts -join '\')
}

function ConvertTo-HygieneApprovals {
    <# Validate baked acceptance declarations; the collector never applies them.
       Whole-file hashes, exact paths, finding codes and expiry remain server policy. #>
    param([object]$Value)
    if ($Value -isnot [array] -or $Value.Count -gt 1000) { throw 'configuration_approvals' }
    $allowed=@('key_exposure','file_replaceable','permissions_unknown','inspection_failed','unassigned_private_key',
        'private_key_protection_unknown','unassigned_encrypted_key','unapproved_key_container','container_unknown',
        'unparsed_candidate','unassigned_public_certificate','ca_private_key','weak_certificate_crypto',
        'certificate_not_yet_valid','certificate_expired','certificate_expiry','duplicate_key_material')
    $fields=@('path','sha256','owner','reason','expires','finding_codes')
    $seen=[Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    $accepted=[Collections.Generic.List[object]]::new()
    foreach ($entry in $Value) {
        if ($null -eq $entry -or @($entry.PSObject.Properties).Count -ne $fields.Count) { throw 'configuration_approval_fields' }
        foreach ($property in $entry.PSObject.Properties) {
            if ($property.Name -cnotin $fields) { throw 'configuration_approval_fields' }
        }
        if ($entry.path -isnot [string]) { throw 'configuration_approval_path' }
        $path=ConvertTo-HygieneApprovalPath $entry.path
        if ($entry.sha256 -isnot [string] -or $entry.sha256 -cnotmatch '^[A-Fa-f0-9]{64}$') { throw 'configuration_approval_hash' }
        foreach ($name in @('owner','reason')) {
            if ($entry.$name -isnot [string] -or [string]::IsNullOrWhiteSpace($entry.$name) -or
                $entry.$name.Length -gt 512 -or $entry.$name -match '[\x00-\x1f\x7f]') { throw 'configuration_approval_text' }
        }
        if ($entry.expires -isnot [string] -or $entry.expires -cnotmatch '^[0-9]{4}-[0-9]{2}-[0-9]{2}$') {
            throw 'configuration_approval_expiry'
        }
        [void][datetime]::ParseExact($entry.expires,'yyyy-MM-dd',[Globalization.CultureInfo]::InvariantCulture,[Globalization.DateTimeStyles]::None)
        if ($entry.finding_codes -isnot [array] -or $entry.finding_codes.Count -lt 1 -or $entry.finding_codes.Count -gt 17) {
            throw 'configuration_approval_codes'
        }
        $codes=[Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
        foreach ($code in $entry.finding_codes) {
            if ($code -isnot [string] -or $code -cnotin $allowed -or -not $codes.Add($code)) { throw 'configuration_approval_codes' }
        }
        $hash=$entry.sha256.ToLowerInvariant()
        # Policy identity matches the Bakery and server: ASCII case only.
        # Unicode names remain exact so distinct copies cannot share an acceptance.
        $identityPath=$path
        for ($ascii=65; $ascii -le 90; $ascii++) {
            $identityPath=$identityPath.Replace([char]$ascii,[char]($ascii+32))
        }
        if (-not $seen.Add($identityPath+'|'+$hash)) { throw 'configuration_duplicate_approval' }
        $accepted.Add([ordered]@{
            path=$path; sha256=$hash; owner=$entry.owner; reason=$entry.reason; expires=$entry.expires
            finding_codes=@($entry.finding_codes)
        })
    }
    return ,@($accepted.ToArray())
}

function ConvertTo-HygieneConfiguration {
    <# Validate declarative data independently from the protected-file boundary. #>
    param([object]$Value)
    $cfg=Get-HygieneDefaults
    if ($Value -isnot [pscustomobject]) { throw 'configuration_object_required' }
    foreach ($property in $value.PSObject.Properties) {
        if (-not $cfg.ContainsKey($property.Name)) { throw 'configuration_unknown_key' }
        $cfg[$property.Name] = $property.Value
    }
    $bounds = @{
        max_seconds=@(1,7200); max_files=@(1,10000000); max_candidates=@(1,5000)
        max_file_size=@(1024,2097152); content_scan_bytes=@(1024,65536)
        max_read_bytes=@(1024,68719476736)
    }
    foreach ($name in $bounds.Keys) {
        $v = $cfg[$name]
        if ($v -is [bool] -or $v -is [string] -or $v -isnot [ValueType] -or
            [double]$v -ne [math]::Floor([double]$v) -or
            [double]$v -lt $bounds[$name][0] -or [double]$v -gt $bounds[$name][1]) {
            throw 'configuration_numeric_bounds'
        }
    }
    if ($cfg.use_index_hints -isnot [bool]) { throw 'configuration_index_mode' }
    if ($cfg.content_scan_bytes -gt $cfg.max_file_size) { throw 'configuration_content_bound' }
    if ($null -ne $cfg.roots) {
        if ($cfg.roots -isnot [array] -or $cfg.roots.Count -lt 1 -or $cfg.roots.Count -gt 64) { throw 'configuration_roots' }
        foreach ($root in $cfg.roots) { if ($root -isnot [string] -or -not (Test-HygieneLocalPath $root)) { throw 'configuration_root_path' } }
    }
    if ($cfg.excluded_paths -isnot [array] -or $cfg.excluded_paths.Count -gt 128) { throw 'configuration_exclusions' }
    foreach ($excluded in $cfg.excluded_paths) {
        if ($excluded -isnot [string] -or -not (Test-HygieneLocalPath $excluded)) { throw 'configuration_exclusion_path' }
    }
    if ($cfg.trusted_sids -isnot [array] -or $cfg.trusted_sids.Count -gt 64) { throw 'configuration_trusted_sids' }
    foreach ($sid in $cfg.trusted_sids) {
        if ($sid -isnot [string] -or $sid -notmatch '^S-1-(?:\d+-){1,14}\d+$') { throw 'configuration_sid_invalid' }
        [void][Security.Principal.SecurityIdentifier]::new($sid)
        if ($sid -in @('S-1-1-0','S-1-5-11','S-1-5-32-545','S-1-5-32-546')) { throw 'configuration_broad_sid_rejected' }
    }
    $cfg.trusted_sids = @(@('S-1-5-18','S-1-5-32-544','S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464') + @($cfg.trusted_sids) | Select-Object -Unique)
    if ($cfg.known_used_files -isnot [array] -or $cfg.known_used_files.Count -gt 1000) { throw 'configuration_known_files' }
    foreach ($usage in $cfg.known_used_files) {
        if ($null -eq $usage -or $usage.path -isnot [string] -or -not (Test-HygieneLocalPath $usage.path) -or
            $usage.purpose -isnot [string] -or [string]::IsNullOrWhiteSpace($usage.purpose) -or $usage.purpose.Length -gt 160) {
            throw 'configuration_known_file_invalid'
        }
    }
    $cfg.approved_files=ConvertTo-HygieneApprovals $cfg.approved_files
    return $cfg
}

function Get-HygieneStoreIndex {
    <# Read public fingerprints from LocalMachine stores; never export private keys. #>
    param([object]$Report, [datetime]$Deadline = ([datetime]::UtcNow.AddSeconds(300)))
    $index = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    try {
        $stores = @(Get-ChildItem -LiteralPath 'Cert:\LocalMachine' -ErrorAction Stop)
        if ($stores.Count -gt 128) { throw 'store_count_limit' }
        $count = 0
        foreach ($store in $stores) {
            if ([datetime]::UtcNow -ge $Deadline) { $Report.scan.limit_reached=$true; Add-HygieneError $Report 'store_scan_time_limit' ''; break }
            $opened = $null
            try {
                $opened = [Security.Cryptography.X509Certificates.X509Store]::new($store.Name, 'LocalMachine')
                $opened.Open([Security.Cryptography.X509Certificates.OpenFlags]::ReadOnly -bor
                    [Security.Cryptography.X509Certificates.OpenFlags]::OpenExistingOnly)
                foreach ($cert in $opened.Certificates) {
                    try {
                        if ([datetime]::UtcNow -ge $Deadline) { throw 'store_scan_time_limit' }
                        if (++$count -gt 20000) { throw 'store_certificate_limit' }
                        [void]$index.Add((Get-HygieneHash $cert.RawData))
                    } finally { $cert.Dispose() }
                }
            } catch { Add-HygieneError $Report 'certificate_store_unavailable' ('LocalMachine\' + $store.Name) }
            finally { if ($null -ne $opened) { $opened.Close(); $opened.Dispose() } }
        }
    } catch { Add-HygieneError $Report 'certificate_store_inventory_failed' 'LocalMachine' }
    return ,$index
}

function Read-HygieneDerElement {
    <# Bounded DER element navigation for extracting the public SPKI from X.509. #>
    param([byte[]]$Bytes, [int]$Offset)
    if ($Offset -lt 0 -or $Offset + 2 -gt $Bytes.Length) { throw 'der_bounds' }
    $start = $Offset; $tag = $Bytes[$Offset++]; $length = [int64]$Bytes[$Offset++]
    if (($length -band 128) -ne 0) {
        $n = [int]($length -band 127)
        if ($n -lt 1 -or $n -gt 4 -or $Offset + $n -gt $Bytes.Length) { throw 'der_length' }
        $length = [int64]0
        for ($i=0; $i -lt $n; $i++) { $length = ($length * 256) + $Bytes[$Offset++] }
    }
    if ($length -gt $Bytes.Length - $Offset) { throw 'der_content_bounds' }
    return @{tag=[int]$tag; start=$start; content=$Offset; length=[int]$length; end=[int]($Offset+$length)}
}

function New-HygieneDerEncoding {
    <# Encode a public ASN.1 field with a bounded DER length. #>
    param([byte]$Tag,[byte[]]$Body)
    if ($Body.Length -gt 16384) { throw 'public_key_size_limit' }
    $result=[Collections.Generic.List[byte]]::new()
    $result.Add($Tag)
    if ($Body.Length -lt 128) { $result.Add([byte]$Body.Length) }
    else {
        $length=[Collections.Generic.List[byte]]::new(); $value=$Body.Length
        while ($value -gt 0) { $length.Insert(0,[byte]($value -band 255)); $value=$value -shr 8 }
        $result.Add([byte](128+$length.Count)); $result.AddRange($length)
    }
    $result.AddRange($Body)
    return ,$result.ToArray()
}

function Copy-HygieneDerContent {
    param([byte[]]$Bytes,[object]$Part)
    $result=[byte[]]::new($Part.length)
    [Array]::Copy($Bytes,$Part.content,$result,0,$result.Length)
    return ,$result
}

function Get-HygieneRsaIdentity {
    <# A canonical public RSA SPKI from the modulus and exponent; no private import. #>
    param([byte[]]$Modulus,[byte[]]$Exponent)
    if ($Modulus.Length -lt 1 -or $Modulus.Length -gt 2049 -or
        $Exponent.Length -lt 1 -or $Exponent.Length -gt 8 -or
        ($Modulus[0] -band 128) -ne 0 -or ($Exponent[0] -band 128) -ne 0) { throw 'rsa_integer_bounds' }
    # BER-tolerant private envelopes can contain redundant positive sign octets.
    # Normalize public integers so padding cannot hide a CA/duplicate-key match.
    foreach ($name in @('Modulus','Exponent')) {
        $value=if ($name -eq 'Modulus') { $Modulus } else { $Exponent }
        $offset=0
        while ($offset+1 -lt $value.Length -and $value[$offset] -eq 0 -and ($value[$offset+1] -band 128) -eq 0) { $offset++ }
        if ($offset -gt 0) {
            $canonical=[byte[]]::new($value.Length-$offset)
            [Array]::Copy($value,$offset,$canonical,0,$canonical.Length)
            if ($name -eq 'Modulus') { $Modulus=$canonical } else { $Exponent=$canonical }
        }
    }
    $integerN=New-HygieneDerEncoding 2 $Modulus
    $integerE=New-HygieneDerEncoding 2 $Exponent
    $publicSequence=New-HygieneDerEncoding 48 ([byte[]]($integerN+$integerE))
    $algorithm=[byte[]]@(48,13,6,9,42,134,72,134,247,13,1,1,1,5,0)
    $bitString=New-HygieneDerEncoding 3 ([byte[]](@(0)+$publicSequence))
    return Get-HygieneHash (New-HygieneDerEncoding 48 ([byte[]]($algorithm+$bitString)))
}

function Get-HygienePrivateKeyIdentity {
    <# Extract RSA n/e from PKCS1 or PKCS8; unsupported keys remain explicitly unknown. #>
    param([byte[]]$Bytes,[int]$Depth=0)
    if ($Depth -ge 8) { return '' }
    try {
        $outer=Read-HygieneDerElement $Bytes 0
        if ($outer.tag -ne 48 -or $outer.end -ne $Bytes.Length) { return '' }
        $version=Read-HygieneDerElement $Bytes $outer.content
        if ($version.tag -ne 2 -or $version.length -ne 1 -or $Bytes[$version.content] -notin 0,1) { return '' }
        $next=Read-HygieneDerElement $Bytes $version.end
        if ($next.tag -eq 48) {
            $oid=Read-HygieneDerElement $Bytes $next.content
            if ($oid.tag -ne 6) { return '' }
            $algorithm=[BitConverter]::ToString($Bytes,$oid.content,$oid.length)
            if ($algorithm -notin @('2A-86-48-86-F7-0D-01-01-01','2A-86-48-86-F7-0D-01-01-0A')) { return '' }
            $octets=Read-HygieneDerElement $Bytes $next.end
            if ($octets.tag -ne 4) { return '' }
            $inner=Copy-HygieneDerContent $Bytes $octets
            try { return Get-HygienePrivateKeyIdentity $inner ($Depth+1) }
            finally { [Array]::Clear($inner,0,$inner.Length) }
        }
        if ($next.tag -ne 2) { return '' }
        $exponent=Read-HygieneDerElement $Bytes $next.end
        if ($exponent.tag -ne 2) { return '' }
        # PKCS1 RSA needs version, n, e, d, p, q, dP, dQ and inverseQ.
        $cursor=$outer.content
        for ($count=0; $count -lt 9; $count++) {
            $part=Read-HygieneDerElement $Bytes $cursor
            if ($part.tag -ne 2 -or $part.length -lt 1) { return '' }
            $cursor=$part.end
        }
        return Get-HygieneRsaIdentity (Copy-HygieneDerContent $Bytes $next) (Copy-HygieneDerContent $Bytes $exponent)
    } catch { return '' }
}

function Get-HygienePemKeyIdentity {
    param([string]$Body)
    $decoded=[Convert]::FromBase64String(($Body -replace '\s',''))
    try { return Get-HygienePrivateKeyIdentity $decoded }
    finally { [Array]::Clear($decoded,0,$decoded.Length) }
}

function Set-HygieneKeyRoles {
    <# Associate keys with public CA/leaf SPKIs across files, never by file proximity. #>
    param([object]$Report)
    $caIds=[Collections.Generic.HashSet[string]]::new()
    $leafIds=[Collections.Generic.HashSet[string]]::new()
    foreach ($record in $Report.files) {
        foreach ($certificate in $record.certificates) {
            if ($certificate.is_ca) { [void]$caIds.Add($certificate.key_fingerprint) }
            else { [void]$leafIds.Add($certificate.key_fingerprint) }
        }
    }
    foreach ($record in $Report.files) {
        if ($record.private_key -eq $true -and $record.key_fingerprints.Count -gt 0) {
            $anyCa=$false; $allLeaf=$true
            foreach ($key in $record.key_fingerprints) {
                if ($caIds.Contains($key)) { $anyCa=$true }
                if (-not $leafIds.Contains($key)) { $allLeaf=$false }
            }
            if ($anyCa) { $record.is_ca_key=$true }
            elseif ($allLeaf -and $null -eq $record.error) { $record.is_ca_key=$false }
            else { $record.is_ca_key=$null }
        }
    }
}

function Get-HygieneSpkiHash {
    <# Hash only the public SPKI sequence; support all certificate public-key types. #>
    param([byte[]]$CertificateBytes)
    $outer = Read-HygieneDerElement $CertificateBytes 0
    if ($outer.tag -ne 48 -or $outer.end -ne $CertificateBytes.Length) { throw 'certificate_der_invalid' }
    $tbs = Read-HygieneDerElement $CertificateBytes $outer.content
    if ($tbs.tag -ne 48) { throw 'certificate_tbs_invalid' }
    $part = Read-HygieneDerElement $CertificateBytes $tbs.content
    if ($part.tag -eq 160) { $part = Read-HygieneDerElement $CertificateBytes $part.end }
    # serialNumber, signature, issuer, validity and subject precede SPKI.
    for ($i=0; $i -lt 5; $i++) { $part = Read-HygieneDerElement $CertificateBytes $part.end }
    if ($part.tag -ne 48 -or $part.end -gt $tbs.end) { throw 'certificate_spki_invalid' }
    $spki = [byte[]]::new($part.end - $part.start)
    [Array]::Copy($CertificateBytes, $part.start, $spki, 0, $spki.Length)
    # Canonicalize RSA and RSASSA-PSS to the same n/e identity. This public-only
    # representation matches RSA private envelopes even when PSS parameters differ.
    $algorithm=Read-HygieneDerElement $CertificateBytes $part.content
    $oid=Read-HygieneDerElement $CertificateBytes $algorithm.content
    $oidHex=[BitConverter]::ToString($CertificateBytes,$oid.content,$oid.length)
    if ($oid.tag -eq 6 -and $oidHex -in @('2A-86-48-86-F7-0D-01-01-01','2A-86-48-86-F7-0D-01-01-0A')) {
        $bits=Read-HygieneDerElement $CertificateBytes $algorithm.end
        if ($bits.tag -ne 3 -or $CertificateBytes[$bits.content] -ne 0) { throw 'rsa_spki_bits' }
        $rsa=Read-HygieneDerElement $CertificateBytes ($bits.content+1)
        $modulus=Read-HygieneDerElement $CertificateBytes $rsa.content
        $exponent=Read-HygieneDerElement $CertificateBytes $modulus.end
        if ($rsa.tag -ne 48 -or $modulus.tag -ne 2 -or $exponent.tag -ne 2) { throw 'rsa_spki_shape' }
        return Get-HygieneRsaIdentity (Copy-HygieneDerContent $CertificateBytes $modulus) (Copy-HygieneDerContent $CertificateBytes $exponent)
    }
    return Get-HygieneHash $spki
}

function Get-HygieneCertificateMetadata {
    <# Return only public certificate metadata without building chains or network use. #>
    param([Security.Cryptography.X509Certificates.X509Certificate2]$Certificate)
    $isCA = $false
    foreach ($extension in $Certificate.Extensions) {
        if ($extension.Oid.Value -eq '2.5.29.19') {
            $constraints = [Security.Cryptography.X509Certificates.X509BasicConstraintsExtension]::new($extension, $extension.Critical)
            $isCA = $constraints.CertificateAuthority
        }
    }
    $keyType = switch ($Certificate.PublicKey.Oid.Value) {
        '1.2.840.113549.1.1.1' { 'RSA'; break }
        '1.2.840.113549.1.1.10' { 'RSA'; break }
        '1.2.840.10045.2.1' { 'EC'; break }
        '1.2.840.10040.4.1' { 'DSA'; break }
        '1.3.101.112' { 'Ed25519'; break }
        '1.3.101.113' { 'Ed448'; break }
        default { 'unknown' }
    }
    $bits = 0; $publicKey = $null
    try {
        $publicKey = switch ($keyType) {
            'RSA' { [Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPublicKey($Certificate); break }
            'EC' { [Security.Cryptography.X509Certificates.ECDsaCertificateExtensions]::GetECDsaPublicKey($Certificate); break }
            'DSA' { [Security.Cryptography.X509Certificates.DSACertificateExtensions]::GetDSAPublicKey($Certificate); break }
            default { $null }
        }
        if ($null -ne $publicKey) { $bits = $publicKey.get_KeySize() }
    } catch { $bits = 0 }
    finally { if ($null -ne $publicKey) { $publicKey.Dispose() } }
    $sig = switch ($Certificate.SignatureAlgorithm.Value) {
        '1.2.840.113549.1.1.4' { 'md5'; break }
        '1.2.840.113549.1.1.5' { 'sha1'; break }
        '1.2.840.10045.4.1' { 'sha1'; break }
        '1.2.840.10040.4.3' { 'sha1'; break }
        '1.2.840.10045.4.3.2' { 'sha256'; break }
        '1.2.840.10045.4.3.3' { 'sha384'; break }
        '1.2.840.10045.4.3.4' { 'sha512'; break }
        '2.16.840.1.101.3.4.3.2' { 'sha256'; break }
        '1.2.840.113549.1.1.11' { 'sha256'; break }
        '1.2.840.113549.1.1.12' { 'sha384'; break }
        '1.2.840.113549.1.1.13' { 'sha512'; break }
        default { 'unknown' }
    }
    return [ordered]@{
        fingerprint=(Get-HygieneHash $Certificate.RawData)
        not_before=(Get-HygieneEpoch $Certificate.NotBefore); not_after=(Get-HygieneEpoch $Certificate.NotAfter)
        key_type=$keyType; key_bits=$bits; is_ca=[bool]$isCA; signature_hash=$sig
        key_fingerprint=(Get-HygieneSpkiHash $Certificate.RawData)
    }
}

function New-HygieneFileRecord {
    <# A null hash means the complete file was not read and can never match an approval. #>
    param([string]$Path)
    return [ordered]@{
        path=$Path; sha256=$null; kind='unparsed_certificate'; private_key=$null; encrypted=$null
        permissions='unknown'; writable=$false; permission_details=@()
        certificates=@(); key_fingerprints=@(); installed_match=$null; references=@()
        is_ca_key=$null; error=$null
    }
}

function Get-HygieneDerKeyKind {
    <# Identify private-key ASN.1 envelopes without importing or exporting a key. #>
    param([byte[]]$Bytes)
    try {
        $root=Read-HygieneDerElement $Bytes 0
        if ($root.Tag -ne 48 -or $root.End -ne $Bytes.Length) { return '' }
        $first=Read-HygieneDerElement $Bytes $root.Content
        $second=Read-HygieneDerElement $Bytes $first.End
        if ($first.Tag -eq 2 -and $first.Length -eq 1 -and $Bytes[$first.Content] -in 0,1) {
            if ($second.Tag -eq 4 -and $Bytes[$first.Content] -eq 1) { return 'plain' } # SEC1
            if ($second.Tag -eq 48) {
                $third=Read-HygieneDerElement $Bytes $second.End
                if ($third.Tag -eq 4) { return 'plain' } # PKCS8
            }
            if ($second.Tag -eq 2) {
                $offset=$root.Content; $integers=0
                while ($offset -lt $root.End -and $integers -le 10) {
                    $part=Read-HygieneDerElement $Bytes $offset
                    if ($part.Tag -ne 2) { break }
                    $integers++; $offset=$part.End
                }
                if ($integers -ge 9 -or ($integers -eq 6 -and $offset -eq $root.End)) { return 'plain' }
            }
        }
        if ($first.Tag -eq 48 -and $second.Tag -eq 4 -and $second.End -eq $root.End) {
            $oid=Read-HygieneDerElement $Bytes $first.Content
            if ($oid.Tag -eq 6 -and $oid.Length -ge 9 -and $oid.End -lt $first.End -and $second.Length -gt 0) {
                $parameters=Read-HygieneDerElement $Bytes $oid.End
                if ($parameters.Tag -ne 48 -or $parameters.End -ne $first.End -or $parameters.Length -eq 0) { return '' }
                $hex=[BitConverter]::ToString($Bytes, $oid.Content, $oid.Length)
                if ($hex -match '^2A-86-48-86-F7-0D-01-(?:05-(?:01|03|04|06|0A|0B|0D)|0C-01-0[1-6])$') { return 'encrypted' }
            }
        }
    } catch { return '' }
    return ''
}

function Read-HygieneSshField {
    <# Return a bounded offset/length view without copying any private payload. #>
    param([byte[]]$Bytes, [ref]$Offset)
    $at=[int]$Offset.Value
    if ($at -lt 0 -or $at+4 -gt $Bytes.Length) { throw 'truncated_openssh_field' }
    $length=([int64]$Bytes[$at]*16777216)+([int64]$Bytes[$at+1]*65536)+([int64]$Bytes[$at+2]*256)+$Bytes[$at+3]
    if ($length -gt $Bytes.Length-$at-4) { throw 'invalid_openssh_field' }
    $Offset.Value=$at+4+[int]$length
    return @{content=$at+4; length=[int]$length}
}

function Get-HygieneOpenSshEncryption {
    <# Inspect the full outer cipher/KDF envelope; do not derive or export keys. #>
    param([byte[]]$Bytes)
    $magic=[byte[]]([Text.Encoding]::ASCII.GetBytes('openssh-key-v1')+@(0))
    if ($Bytes.Length -lt $magic.Length+4) { throw 'invalid_openssh_header' }
    for ($n=0; $n -lt $magic.Length; $n++) { if ($Bytes[$n] -ne $magic[$n]) { throw 'invalid_openssh_magic' } }
    $at=$magic.Length
    $cipherField=Read-HygieneSshField $Bytes ([ref]$at)
    $kdfField=Read-HygieneSshField $Bytes ([ref]$at)
    $options=Read-HygieneSshField $Bytes ([ref]$at)
    if ($cipherField.length -lt 1 -or $cipherField.length -gt 64 -or
        $kdfField.length -lt 1 -or $kdfField.length -gt 64 -or $options.length -gt 1024 -or $at+4 -gt $Bytes.Length) {
        throw 'invalid_openssh_parameters'
    }
    $cipher=[Text.Encoding]::ASCII.GetString($Bytes,$cipherField.content,$cipherField.length)
    $kdf=[Text.Encoding]::ASCII.GetString($Bytes,$kdfField.content,$kdfField.length)
    $count=([int64]$Bytes[$at]*16777216)+([int64]$Bytes[$at+1]*65536)+([int64]$Bytes[$at+2]*256)+$Bytes[$at+3]
    $at+=4
    if ($count -lt 1) { throw 'invalid_openssh_key_count' }
    if ($count -gt 128) { throw 'private_key_count_limit' }
    for ($n=0; $n -lt $count; $n++) {
        $publicField=Read-HygieneSshField $Bytes ([ref]$at)
        if ($publicField.length -eq 0) { throw 'empty_openssh_public_key' }
    }
    $privateField=Read-HygieneSshField $Bytes ([ref]$at)
    # OpenSSH's authenticated ciphers append their tag outside the encoded string.
    $tagLength=if ($cipher -in @('aes128-gcm@openssh.com','aes256-gcm@openssh.com','chacha20-poly1305@openssh.com')) { 16 } else { 0 }
    if ($at+$tagLength -ne $Bytes.Length -or $privateField.length -lt 8) { throw 'invalid_openssh_private_payload' }
    if ($cipher -eq 'none') {
        if ($kdf -ne 'none' -or $options.length -ne 0) { throw 'inconsistent_openssh_protection' }
        for ($n=0; $n -lt 4; $n++) {
            if ($Bytes[$privateField.content+$n] -ne $Bytes[$privateField.content+4+$n]) { throw 'invalid_openssh_checkints' }
        }
        return $false
    }
    if ($cipher -notin @('aes128-cbc','aes192-cbc','aes256-cbc','aes128-ctr','aes192-ctr','aes256-ctr',
        'aes128-gcm@openssh.com','aes256-gcm@openssh.com','chacha20-poly1305@openssh.com') -or $kdf -ne 'bcrypt') {
        throw 'unsupported_openssh_protection'
    }
    $optionsAt=$options.content
    $salt=Read-HygieneSshField $Bytes ([ref]$optionsAt)
    if ($salt.length -lt 1 -or $salt.length -gt 256 -or $optionsAt+4 -ne $options.content+$options.length) {
        throw 'invalid_openssh_kdf'
    }
    $rounds=([int64]$Bytes[$optionsAt]*16777216)+([int64]$Bytes[$optionsAt+1]*65536)+([int64]$Bytes[$optionsAt+2]*256)+$Bytes[$optionsAt+3]
    if ($rounds -lt 1) { throw 'invalid_openssh_rounds' }
    return $true
}

function Get-HygienePemKeyEncryption {
    <# Recognize supported encryption envelopes; an asserted label is insufficient. #>
    param([string]$Label, [string]$Body)
    if ($Label -notin @('PRIVATE KEY','RSA PRIVATE KEY','EC PRIVATE KEY','DSA PRIVATE KEY',
        'ENCRYPTED PRIVATE KEY','OPENSSH PRIVATE KEY')) { throw 'unsupported_private_key_label' }
    $legacyEncrypted=$Body -match '(?im)^[ \t]*Proc-Type:[ \t]*4,[ \t]*ENCRYPTED[ \t]*\r?$'
    $legacyHeader=$Body -match '(?im)^[ \t]*(Proc-Type|DEK-Info):'
    $payload=($Body -replace '(?im)^[ \t]*(Proc-Type|DEK-Info):[^\r\n]*','') -replace '\s',''
    $decoded=[Convert]::FromBase64String($payload)
    try {
        if ($decoded.Length -eq 0) { throw 'empty_key_body' }
        if ($Label -eq 'OPENSSH PRIVATE KEY') { return Get-HygieneOpenSshEncryption $decoded }
        if ($Label -eq 'ENCRYPTED PRIVATE KEY') {
            if ($legacyHeader -or (Get-HygieneDerKeyKind $decoded) -ne 'encrypted') { throw 'invalid_encrypted_private_envelope' }
            return $true
        }
        if ($legacyHeader) {
            $dek=[regex]::Matches($Body,'(?im)^[ \t]*DEK-Info:[ \t]*(?<cipher>AES-(?:128|192|256)-CBC|DES-EDE3-CBC|DES-CBC),(?<iv>[A-Fa-f0-9]+)[ \t]*\r?$')
            if (-not $legacyEncrypted -or $dek.Count -ne 1 -or (Get-HygieneDerKeyKind $decoded) -ne '') {
                throw 'invalid_legacy_private_envelope'
            }
            $block=if ($dek[0].Groups['cipher'].Value.StartsWith('AES-')) { 16 } else { 8 }
            if ($dek[0].Groups['iv'].Length -ne $block*2 -or $decoded.Length % $block -ne 0) {
                throw 'invalid_legacy_cipher_parameters'
            }
            return $true
        }
        if ((Get-HygieneDerKeyKind $decoded) -ne 'plain') { throw 'invalid_private_key_envelope' }
        return $false
    } finally { [Array]::Clear($decoded,0,$decoded.Length) }
}

function Import-HygienePfx {
    <# Legacy Framework password overloads bypass iteration protections, even for
       null passwords (Microsoft KB5025823). Never use them for untrusted files.
       PS5.1 reports unknown; modern runtimes require bounded public loader APIs. #>
    param([byte[]]$Bytes)
    $loaderType='System.Security.Cryptography.X509Certificates.X509CertificateLoader' -as [type]
    $limitsType='System.Security.Cryptography.X509Certificates.Pkcs12LoaderLimits' -as [type]
    if ($null -eq $loaderType -or $null -eq $limitsType -or
        [Enum]::GetNames([Security.Cryptography.X509Certificates.X509KeyStorageFlags]) -notcontains 'EphemeralKeySet') {
        throw 'pfx_bounded_import_unavailable'
    }
    $limits=[Activator]::CreateInstance($limitsType)
    $limits.MacIterationLimit=100000
    $limits.IndividualKdfIterationLimit=100000
    $limits.TotalKdfIterationLimit=300000
    $limits.MaxCertificates=128
    $limits.MaxKeys=128
    $limits.IgnorePrivateKeys=$false
    $limits.IgnoreEncryptedAuthSafes=$false
    $limits.PreserveKeyName=$false
    $limits.PreserveStorageProvider=$false
    $limits.MakeReadOnly()
    return ,$loaderType::LoadPkcs12Collection($Bytes,[string]::Empty,
        [Security.Cryptography.X509Certificates.X509KeyStorageFlags]::EphemeralKeySet,$limits)
}

function Get-HygienePfxPrivateIdentity {
    <# Export only PUBLIC SPKI from the actual loaded private-key object.
       Certificate public metadata is not proof: localKeyId may misassociate bags. #>
    param([Security.Cryptography.X509Certificates.X509Certificate2]$Certificate)
    $privateObject=$null
    try {
        $privateObject=switch ($Certificate.PublicKey.Oid.Value) {
            '1.2.840.113549.1.1.1' { [Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPrivateKey($Certificate); break }
            '1.2.840.113549.1.1.10' { [Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPrivateKey($Certificate); break }
            '1.2.840.10045.2.1' { [Security.Cryptography.X509Certificates.ECDsaCertificateExtensions]::GetECDsaPrivateKey($Certificate); break }
            '1.2.840.10040.4.1' { [Security.Cryptography.X509Certificates.DSACertificateExtensions]::GetDSAPrivateKey($Certificate); break }
            default { $null }
        }
        if ($null -eq $privateObject) { return '' }
        return Get-HygieneHash $privateObject.ExportSubjectPublicKeyInfo()
    } catch {
        $resource=Get-HygieneResourceFailure $_.Exception
        if ($resource) { throw $resource }
        return ''
    }
    finally { if ($null -ne $privateObject) { $privateObject.Dispose() } }
}

function Set-HygienePrivateHeaderEvidence {
    <# Preserve observed private material when a complete read/parse is unavailable. #>
    param([object]$Record,[byte[]]$Prefix)
    if ($null -eq $Prefix -or $Prefix.Length -eq 0 -or $Record.private_key -eq $true) { return }
    $pattern='-----BEGIN (?:[A-Z0-9 ]{1,28} )?PRIVATE KEY-----'
    if ([regex]::IsMatch([Text.Encoding]::ASCII.GetString($Prefix),$pattern,
        [Text.RegularExpressions.RegexOptions]::CultureInvariant,[timespan]::FromSeconds(1))) {
        $Record.private_key=$true; $Record.encrypted=$null
        $Record.kind='private_key'; $Record.is_ca_key=$null
        if ($null -eq $Record.error) { $Record.error='private_key_inspection_incomplete' }
    }
}

function Get-HygieneResourceFailure {
    <# Preserve bounded-parser failures as fixed codes; never return exception text. #>
    param([Exception]$Exception)
    $current=$Exception
    for ($depth=0; $depth -lt 8 -and $null -ne $current; $depth++) {
        $type=$current.GetType().FullName
        if ($type -eq 'System.Security.Cryptography.X509Certificates.Pkcs12LoadLimitExceededException' -or
            $current.Message -in @('container_certificate_limit','pfx_resource_limit')) { return 'pfx_resource_limit' }
        if ($current -is [Text.RegularExpressions.RegexMatchTimeoutException] -or
            $current -is [TimeoutException] -or $current -is [OutOfMemoryException] -or
            $current.Message -in @('pem_block_limit','pkcs7_certificate_limit','public_key_size_limit',
                'private_key_identity_limit','private_key_count_limit','material_resource_limit')) { return 'material_resource_limit' }
        $current=$current.InnerException
    }
    if ($null -ne $current) { return 'material_resource_limit' }
    return ''
}

function ConvertFrom-HygieneMaterial {
    <# Parse public metadata; failed container decoding must never mean encrypted-safe. #>
    param([byte[]]$Bytes, [string]$Path, [Collections.Generic.HashSet[string]]$Installed)
    $record = New-HygieneFileRecord $Path
    $record.sha256 = Get-HygieneHash $Bytes
    $certificates = [Collections.Generic.List[object]]::new()
    $keys = [Collections.Generic.HashSet[string]]::new()
    $text = [Text.Encoding]::ASCII.GetString($Bytes)
    $pattern = '(?s)-----BEGIN (?<label>[A-Z0-9 ]{1,40})-----(?<body>.*?)-----END \k<label>-----'
    $pem = [regex]::new($pattern, [Text.RegularExpressions.RegexOptions]::CultureInvariant, [timespan]::FromSeconds(1))
    $privatePattern='(?s)(?=-----BEGIN (?<label>(?:[A-Z0-9 ]{1,28} )?PRIVATE KEY)-----(?<body>.*?)-----END \k<label>-----)'
    $privatePem=[regex]::new($privatePattern,[Text.RegularExpressions.RegexOptions]::CultureInvariant,[timespan]::FromSeconds(1))
    $privateHeaderPattern='-----BEGIN (?:[A-Z0-9 ]{1,28} )?PRIVATE KEY-----'
    $privateHeaderCount=[regex]::Matches($text,$privateHeaderPattern,
        [Text.RegularExpressions.RegexOptions]::CultureInvariant,[timespan]::FromSeconds(1)).Count
    $private = $privateHeaderCount -gt 0
    $unencrypted = $false; $encrypted = $false; $unknownKey = $private
    $caPrivate = $false; $parsedCert = $false; $containerOpened=$false; $resourceFailure=''
    $container = $Path -match '(?i)\.(?:pfx|p12|pkcs12|jks|jceks|keystore|bks)(?:\.[^\\/]*)?$'
    $contentType = [Security.Cryptography.X509Certificates.X509ContentType]::Unknown
    try { $contentType=[Security.Cryptography.X509Certificates.X509Certificate2]::GetCertContentType($Bytes) }
    catch { $contentType=[Security.Cryptography.X509Certificates.X509ContentType]::Unknown }
    if ($contentType -eq [Security.Cryptography.X509Certificates.X509ContentType]::Pfx) { $container=$true }
    try {
        $pemMatches = $pem.Matches($text)
        # Read all key headers before certificate decoding: an earlier invalid
        # certificate must never hide a later private key in the same file.
        $processedKeyBlocks=0; $invalidPrivate=$false
        # A separate overlapping private-block search cannot be masked by a
        # malformed outer CERTIFICATE or PRIVATE block. Header counts also retain
        # positive evidence when an END marker is absent entirely.
        foreach ($candidateBlock in $privatePem.Matches($text)) {
            if ($processedKeyBlocks -ge 128) { $invalidPrivate=$true; $record.error='private_key_identity_limit'; $resourceFailure='material_resource_limit'; break }
            $processedKeyBlocks++
            $label=$candidateBlock.Groups['label'].Value
            try {
                $isEncrypted=Get-HygienePemKeyEncryption $label $candidateBlock.Groups['body'].Value
                if ($isEncrypted) { $encrypted=$true } else {
                    $unencrypted=$true
                    $keyIdentity=Get-HygienePemKeyIdentity $candidateBlock.Groups['body'].Value
                    if ($keyIdentity) { [void]$keys.Add($keyIdentity) }
                    else { $record.error='key_identity_unresolved' }
                }
            } catch {
                $invalidPrivate=$true
                $resource=Get-HygieneResourceFailure $_.Exception
                if ($resource) { $resourceFailure=$resource; $record.error=$resource }
                else { $record.error='private_key_parse_failed' }
            }
        }
        $unknownKey=$invalidPrivate -or $privateHeaderCount -gt $processedKeyBlocks
        if ($privateHeaderCount -gt $processedKeyBlocks -and $null -eq $record.error) {
            $record.error='private_key_block_incomplete'
        }
        if ($pemMatches.Count -gt 128) { throw 'pem_block_limit' }
        foreach ($match in $pemMatches) {
            if ($match.Groups['label'].Value -eq 'CERTIFICATE') {
                $cert=$null
                try {
                    $der=[Convert]::FromBase64String(($match.Groups['body'].Value -replace '\s',''))
                    if ([Security.Cryptography.X509Certificates.X509Certificate2]::GetCertContentType($der) -ne
                        [Security.Cryptography.X509Certificates.X509ContentType]::Cert) { throw 'pem_certificate_type' }
                    $cert=[Security.Cryptography.X509Certificates.X509Certificate2]::new($der)
                    $certificates.Add((Get-HygieneCertificateMetadata $cert)); $parsedCert=$true
                } catch {
                    $resource=Get-HygieneResourceFailure $_.Exception
                    if ($resource) { $resourceFailure=$resource; $record.error=$resource }
                    else { $record.error='certificate_parse_failed' }
                }
                finally { if ($null -ne $cert) { $cert.Dispose() } }
            }
        }
        if ($container) {
            $collection=$null
            try {
                # Empty-password test only, bounded KDF and no persistent key flags.
                $collection=Import-HygienePfx $Bytes
                $containerOpened=$true
                # The bounded certificate loader does not inventory every key/secret bag.
                # Keep PFX inspection explicitly incomplete, including public-only results.
                $record.error='pfx_bag_inventory_unverified'
                if ($collection.Count -gt 128) { throw 'container_certificate_limit' }
                foreach ($cert in $collection) {
                    $metadata=Get-HygieneCertificateMetadata $cert
                    $certificates.Add($metadata); $parsedCert=$true
                    if ($cert.HasPrivateKey) {
                        $private=$true; $unencrypted=$true
                        $actualKeyIdentity=Get-HygienePfxPrivateIdentity $cert
                        if (-not $actualKeyIdentity) {
                            if ($record.error -ne 'key_association_mismatch') { $record.error='pfx_private_key_identity_unresolved' }
                        }
                        else {
                            [void]$keys.Add($actualKeyIdentity)
                            if ($actualKeyIdentity -ne $metadata.key_fingerprint) { $record.error='key_association_mismatch' }
                            elseif ($metadata.is_ca) { $caPrivate=$true }
                        }
                    }
                }
            } finally { if ($null -ne $collection) { foreach ($cert in $collection) { $cert.Dispose() } } }
        } elseif ($pemMatches.Count -eq 0) {
            if ($contentType -eq [Security.Cryptography.X509Certificates.X509ContentType]::Cert) {
                $cert=$null
                try { $cert=[Security.Cryptography.X509Certificates.X509Certificate2]::new($Bytes); $certificates.Add((Get-HygieneCertificateMetadata $cert)); $parsedCert=$true }
                finally { if ($null -ne $cert) { $cert.Dispose() } }
            } elseif ($contentType -eq [Security.Cryptography.X509Certificates.X509ContentType]::Pkcs7) {
                # Verified PKCS7 carries public certificates only.
                $collection=[Security.Cryptography.X509Certificates.X509Certificate2Collection]::new()
                try {
                    $collection.Import($Bytes)
                    if ($collection.Count -gt 128) { throw 'pkcs7_certificate_limit' }
                    foreach ($cert in $collection) { $certificates.Add((Get-HygieneCertificateMetadata $cert)); $parsedCert=$true }
                } finally { foreach ($cert in $collection) { $cert.Dispose() } }
            } else {
                $derKey=Get-HygieneDerKeyKind $Bytes
                if ($derKey -eq 'plain') {
                    $private=$true; $unencrypted=$true
                    $keyIdentity=Get-HygienePrivateKeyIdentity $Bytes
                    if ($keyIdentity) { [void]$keys.Add($keyIdentity) } else { $record.error='key_identity_unresolved' }
                }
                elseif ($derKey -eq 'encrypted') { $private=$true; $encrypted=$true }
                else { if ($null -eq $record.error) { $record.error='unsupported_or_invalid_material' } }
            }
        } elseif (-not $private -and -not $parsedCert) { $record.error='unsupported_pem_material' }
    } catch {
        $resource=Get-HygieneResourceFailure $_.Exception
        if ($resource) { $resourceFailure=$resource }
        $record.error = if ($resourceFailure) { $resourceFailure }
            elseif ($record.error -eq 'key_association_mismatch') { 'key_association_mismatch' }
            elseif ($_.Exception.Message -eq 'pfx_bounded_import_unavailable') { 'pfx_bounded_import_unavailable' }
            elseif ($container) { 'container_protected_or_invalid' } else { 'material_parse_failed' }
    }
    if ($resourceFailure) { $record.error=$resourceFailure }
    if ($private) {
        $record.private_key=$true
        $record.encrypted = if ($unencrypted) { $false } elseif ($unknownKey) { $null } else { $true }
        $record.kind = if ($containerOpened) { 'container_private' } elseif ($record.encrypted -eq $true) { 'encrypted_private_key' } else { 'private_key' }
        $record.is_ca_key = if ($caPrivate) { $true } elseif ($containerOpened -and -not $unknownKey -and $null -eq $record.error) { $false } else { $null }
    } elseif ($container) { $record.kind='container_unknown' }
    elseif ($parsedCert -and $null -eq $record.error) { $record.kind='public_certificate'; $record.private_key=$false; $record.encrypted=$false; $record.is_ca_key=$false }
    $record.certificates = @($certificates.ToArray())
    $record.key_fingerprints = @($keys)
    if ($record.certificates.Count -gt 0) {
        $record.installed_match = $false
        foreach ($certInfo in $record.certificates) { if ($Installed.Contains($certInfo.fingerprint)) { $record.installed_match=$true } }
    }
    return $record
}

function Test-HygieneCandidate {
    <# Search the prefix of every regular file and recognize container magic/extensions. #>
    param([byte[]]$Prefix, [string]$Path)
    if ($Path -match '(?i)\.(?:cer|crt|pem|der|key|pfx|p12|pkcs12|p7b|p7c|jks|jceks|keystore|bks)(?:\.[^\\/]*)?$') { return $true }
    if ([Text.Encoding]::ASCII.GetString($Prefix) -match '-----BEGIN (?:[A-Z0-9 ]{1,40})-----') { return $true }
    if ($Prefix.Length -ge 4 -and (($Prefix[0] -eq 254 -and $Prefix[1] -eq 237 -and $Prefix[2] -eq 254 -and $Prefix[3] -eq 237) -or
        ($Prefix[0] -eq 206 -and $Prefix[1] -eq 206 -and $Prefix[2] -eq 206 -and $Prefix[3] -eq 206))) { return $true }
    if ($Prefix.Length -gt 16 -and $Prefix[0] -eq 48) {
        try {
            if ([Security.Cryptography.X509Certificates.X509Certificate2]::GetCertContentType($Prefix) -ne
                [Security.Cryptography.X509Certificates.X509ContentType]::Unknown) { return $true }
            return (Get-HygieneDerKeyKind $Prefix) -ne ''
        } catch { return (Get-HygieneDerKeyKind $Prefix) -ne '' }
    }
    return $false
}

function Test-HygieneExcluded {
    <# Exclusions are exact directory/file prefixes, never executable glob expressions. #>
    param([string]$Path, [string[]]$Exclusions)
    foreach ($entry in $Exclusions) {
        $prefix = [IO.Path]::GetFullPath($entry).TrimEnd('\')
        if ($Path.Equals($prefix, [StringComparison]::OrdinalIgnoreCase) -or
            $Path.StartsWith($prefix + '\', [StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
    return $false
}

function Get-HygieneRoots {
    <# Scan fixed drives; explicitly report fixed volumes without a drive-letter root. #>
    param([hashtable]$Configuration, [object]$Report)
    if ($null -ne $Configuration.roots) {
        return @($Configuration.roots | ForEach-Object { [IO.Path]::GetFullPath($_) } | Sort-Object -Unique)
    }
    $roots = @([IO.DriveInfo]::GetDrives() | Where-Object { $_.DriveType -eq [IO.DriveType]::Fixed } |
        ForEach-Object { $_.RootDirectory.FullName })
    try {
        foreach ($volume in (Get-CimInstance -ClassName Win32_Volume -Filter 'DriveType = 3' -OperationTimeoutSec 15 -ErrorAction Stop)) {
            if ([string]::IsNullOrWhiteSpace($volume.DriveLetter)) {
                Add-HygieneError $Report 'fixed_volume_without_drive_letter' 'local-volume'
            }
        }
    } catch { Add-HygieneError $Report 'volume_inventory_incomplete' '' }
    if ($roots.Count -eq 0) { throw 'no_local_fixed_roots' }
    return @($roots)
}

function New-HygieneSearchConnection {
    <# Create only the local read-only Windows Search OLE DB connection. #>
    $connection=New-Object -ComObject ADODB.Connection
    $connection.Mode=1
    $connection.ConnectionTimeout=5
    $connection.CommandTimeout=5
    return $connection
}

function Get-HygieneSearchHints {
    <# An optional stale index only prioritizes paths; it never proves coverage.
       The provider timeouts are cooperative; the agent is the outer watchdog. #>
    param([hashtable]$Configuration,[object]$Report)
    $paths=[Collections.Generic.List[string]]::new()
    if (-not $Configuration.use_index_hints) { return ,$paths }
    $Report.scan.index.provider='windows_search'
    $Report.scan.index.status='unavailable'
    try {
        $service=Get-Service -Name WSearch -ErrorAction Stop
        if ($service.Status -ne 'Running') { return ,$paths }
    } catch { return ,$paths }
    $connection=$null; $rows=$null
    $watch=[Diagnostics.Stopwatch]::StartNew()
    try {
        $connection=New-HygieneSearchConnection
        $connection.Open("Provider=Search.CollatorDSO.1;Extended Properties='Application=Windows';")
        # No configured path, user value, host name or password enters this query.
        $query="SELECT TOP 2048 System.ItemPathDisplay FROM SystemIndex WHERE SCOPE='file:' AND "+
            "(System.FileExtension IN ('.cer','.crt','.pem','.der','.key','.pfx','.p12','.pkcs12','.p7b','.p7c','.jks','.jceks','.keystore','.bks') "+
            "OR System.FileName LIKE '%.key.%' OR System.FileName LIKE '%.pfx.%' OR System.FileName LIKE '%.p12.%' OR System.FileName LIKE '%.pem.%')"
        if ($watch.Elapsed.TotalSeconds -ge 5) { throw 'index_timeout' }
        $rows=$connection.Execute($query)
        $examined=0
        while (-not $rows.EOF -and $examined -lt 2048) {
            if ($watch.Elapsed.TotalSeconds -ge 5) { throw 'index_timeout' }
            $examined++
            $path=$rows.Fields.Item('System.ItemPathDisplay').Value
            if ($path -is [string] -and (Test-HygieneLocalPath $path)) { $paths.Add($path) }
            $rows.MoveNext()
        }
        $Report.scan.index.status='used'
        $Report.scan.index.candidates=$paths.Count
    } catch {
        # The complete filesystem walk remains authoritative when an optional
        # service/provider/index is absent, stale, malformed or unavailable.
        $paths.Clear(); $Report.scan.index.status='failed'
    } finally {
        if ($null -ne $rows) {
            try { $rows.Close() } catch { $Report.scan.index.status='failed' }
            if ([Runtime.InteropServices.Marshal]::IsComObject($rows)) { [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($rows) }
        }
        if ($null -ne $connection) {
            try { $connection.Close() } catch { $Report.scan.index.status='failed' }
            if ([Runtime.InteropServices.Marshal]::IsComObject($connection)) { [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($connection) }
        }
    }
    return ,$paths
}

function Test-HygieneHintScope {
    <# Revalidate each untrusted index path against current local roots/exclusions. #>
    param([string]$Path,[string[]]$Roots,[string[]]$Exclusions)
    if (-not (Test-HygieneLocalPath $Path) -or $Path.IndexOfAny([char[]]@(1,2,3,4,5,6,7,8,9,11,12,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31,127)) -ge 0) { return $false }
    try { $normalized=[IO.Path]::GetFullPath($Path) } catch { return $false }
    if (Test-HygieneExcluded $normalized $Exclusions) { return $false }
    foreach ($root in $Roots) {
        $prefix=$root.TrimEnd('\')
        if ($normalized.StartsWith($prefix+'\',[StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
    return $false
}

function Add-HygieneCollectedRecord {
    <# Canonical paths form an OR union; confirmed facts merge even with equal hashes. #>
    param([object]$Record,[object]$Report,[ref]$CertificateCount,[ref]$RecordBytes,
        [Collections.Generic.Dictionary[string,object]]$RecordsByPath,[string]$Source)
    $Record['discovery_sources']=@($Source)
    $previous=$null; $oldCertificates=0; $oldBytes=0
    if ($RecordsByPath.TryGetValue($Record.path,[ref]$previous)) {
        $oldCertificates=$previous.certificates.Count
        $oldBytes=(ConvertTo-HygieneAsciiJson $previous).Length
        $sources=@(@($previous.discovery_sources)+@($Source) | Select-Object -Unique)
        $changed=$null -eq $Record.sha256 -or $null -eq $previous.sha256 -or $Record.sha256 -ne $previous.sha256 -or
            $Record.permissions -ne $previous.permissions -or $Record.writable -ne $previous.writable
        # A previous parser failure is not negative evidence. Later confirmed
        # keys must survive even when both observations have the same file hash.
        $wasPrivate=$previous.private_key -eq $true -or $Record.private_key -eq $true
        $plain=($previous.private_key -eq $true -and $previous.encrypted -eq $false) -or
            ($Record.private_key -eq $true -and $Record.encrypted -eq $false)
        $allPublic=$previous.private_key -eq $false -and $Record.private_key -eq $false
        $allProtected=$previous.private_key -eq $true -and $previous.encrypted -eq $true -and
            $Record.private_key -eq $true -and $Record.encrypted -eq $true
        $container=$previous.kind -in @('container_private','container_unknown') -or
            $Record.kind -in @('container_private','container_unknown')
        $passwordlessContainer=($previous.kind -eq 'container_private' -and $previous.private_key -eq $true -and $previous.encrypted -eq $false) -or
            ($Record.kind -eq 'container_private' -and $Record.private_key -eq $true -and $Record.encrypted -eq $false)
        $previous.private_key=if ($wasPrivate) { $true } elseif ($allPublic -and -not $changed) { $false } else { $null }
        $previous.encrypted=if ($plain) { $false } elseif ($allProtected -and -not $changed) { $true }
            elseif ($allPublic -and -not $changed) { $false } else { $null }
        $previous.kind=if ($wasPrivate -and $passwordlessContainer) { 'container_private' }
            elseif ($wasPrivate -and $previous.encrypted -eq $true) { 'encrypted_private_key' }
            elseif ($wasPrivate) { 'private_key' } elseif ($container) { 'container_unknown' }
            elseif ($allPublic -and -not $changed) { 'public_certificate' } else { 'unparsed_certificate' }
        $previous.is_ca_key=if ($previous.is_ca_key -eq $true -or $Record.is_ca_key -eq $true) { $true }
            elseif ($previous.is_ca_key -eq $false -and $Record.is_ca_key -eq $false -and -not $changed) { $false } else { $null }
        $previous.writable=$previous.writable -or $Record.writable
        $previous.permissions=if ($previous.permissions -eq 'exposed' -or $Record.permissions -eq 'exposed') { 'exposed' }
            elseif ($previous.permissions -eq 'unknown' -or $Record.permissions -eq 'unknown' -or $changed) { 'unknown' } else { 'restricted' }
        $previous.permission_details=@(@($previous.permission_details)+@($Record.permission_details) | Select-Object -Unique -First 20)
        $previous.references=@(@($previous.references)+@($Record.references) | Select-Object -Unique -First 20)
        $previous.installed_match=if ($previous.installed_match -eq $true -or $Record.installed_match -eq $true) { $true }
            elseif ($previous.installed_match -eq $false -and $Record.installed_match -eq $false) { $false } else { $null }
        if ($changed) {
            $previous.sha256=$null; $previous.error='file_changed_between_sources'
            Add-HygieneError $Report 'file_changed_between_sources' $previous.path
        } elseif ($null -ne $Record.error -and $null -eq $previous.error) { $previous.error=$Record.error }
        if ($wasPrivate -and $null -eq $previous.encrypted -and $null -eq $previous.error) {
            $previous.error='private_key_inspection_incomplete'
            Add-HygieneError $Report 'private_key_inspection_incomplete' $previous.path
        }
        $keys=@(@($previous.key_fingerprints)+@($Record.key_fingerprints) | Select-Object -Unique)
        if ($keys.Count -gt 128) {
            $keys=@($keys | Select-Object -First 128)
            $previous.error='key_identity_limit'
            Add-HygieneError $Report 'key_identity_limit' $previous.path
        }
        $previous.key_fingerprints=$keys
        $certificateIds=[Collections.Generic.HashSet[string]]::new()
        $certificates=[Collections.Generic.List[object]]::new()
        foreach ($cert in @($previous.certificates)+@($Record.certificates)) {
            if ($certificateIds.Add($cert.fingerprint)) { $certificates.Add($cert) }
        }
        $previous.certificates=@($certificates.ToArray())
        $previous.discovery_sources=$sources
        $Record=$previous
    }
    if ($Record.certificates.Count -gt 512) {
        $Record.certificates=@($Record.certificates | Select-Object -First 512)
        $Record.error='certificate_metadata_limit'
        Add-HygieneError $Report 'certificate_metadata_limit' $Record.path
    }
    $remaining=[math]::Max(0,10000-$CertificateCount.Value+$oldCertificates)
    if ($Record.certificates.Count -gt $remaining) {
        $Record.certificates=@($Record.certificates | Select-Object -First $remaining)
        $Report.scan.limit_reached=$true
        Add-HygieneError $Report 'certificate_metadata_limit' $Record.path
    }
    $CertificateCount.Value+=$Record.certificates.Count-$oldCertificates
    $RecordBytes.Value+=(ConvertTo-HygieneAsciiJson $Record).Length-$oldBytes
    if ($null -eq $previous) {
        $RecordsByPath.Add($Record.path,$Record)
        $Report.files.Add($Record); $Report.scan.candidate_files++
    }
}

function Read-HygieneFile {
    <# Keep one no-reparse handle across sniffing, hashing and parsing. #>
    param([string]$Path, [hashtable]$Configuration, [object]$Report, [Collections.Generic.HashSet[string]]$Installed,
        [switch]$ExpectedCandidate)
    $stream=$null; $bytes=$null; $prefix=$null; $candidate=[bool]$ExpectedCandidate; $record=$null
    try {
        $stream = [CertificateHygiene.NativeFile]::OpenLocalRegular($Path)
        $prefixLength = [int][math]::Min($stream.Length, $Configuration.content_scan_bytes)
        if ($Report.scan.total_read_bytes + $prefixLength -gt $Configuration.max_read_bytes) { throw 'read_budget' }
        $prefix = [byte[]]::new($prefixLength)
        $offset=0
        while ($offset -lt $prefixLength) {
            $read=$stream.Read($prefix,$offset,$prefixLength-$offset)
            if ($read -le 0) { throw 'short_read' }
            $offset+=$read
        }
        $Report.scan.total_read_bytes+=$prefixLength
        $candidate=$ExpectedCandidate -or (Test-HygieneCandidate $prefix $Path)
        if (-not $candidate) { return $null }
        if ($stream.Length -gt $Configuration.max_file_size) {
            $record=New-HygieneFileRecord $Path; $record.error='oversized'
            Set-HygienePrivateHeaderEvidence $record $prefix
            Add-HygieneError $Report 'candidate_oversized' $Path
            return $record
        }
        $remaining=[int]$stream.Length-$prefixLength
        if ($Report.scan.total_read_bytes + $remaining -gt $Configuration.max_read_bytes) { throw 'read_budget' }
        $bytes=[byte[]]::new([int]$stream.Length)
        [Array]::Copy($prefix,0,$bytes,0,$prefixLength); $offset=$prefixLength
        while ($offset -lt $bytes.Length) {
            $read=$stream.Read($bytes,$offset,$bytes.Length-$offset)
            if ($read -le 0) { throw 'short_read' }
            $offset+=$read
        }
        $Report.scan.total_read_bytes+=$remaining
        $record=ConvertFrom-HygieneMaterial $bytes $Path $Installed
        $rights=Get-HygienePermissions $Path $Configuration.trusted_sids -Handle $stream.SafeFileHandle
        $record.permissions=$rights.status; $record.writable=$rights.writable; $record.permission_details=@($rights.details)
        if ($rights.incomplete) { Add-HygieneError $Report 'acl_unavailable' $Path }
        if ($null -ne $record.error) { Add-HygieneError $Report $record.error $Path }
        foreach ($usage in $Configuration.known_used_files) {
            if ($Path.Equals([IO.Path]::GetFullPath($usage.path),[StringComparison]::OrdinalIgnoreCase)) {
                $record.references=@('declared:'+$usage.purpose)
                break
            }
        }
        return $record
    } catch {
        $code=if ($_.Exception.Message -eq 'read_budget') { 'read_budget' } else { 'file_unreadable_or_changed' }
        Add-HygieneError $Report $code $Path
        if ($code -eq 'read_budget') { $Report.scan.limit_reached=$true }
        if ($candidate -or (Test-HygieneCandidate ([byte[]]@($prefix)) $Path)) {
            if ($null -eq $record) { $record=New-HygieneFileRecord $Path }
            $record.error=$code
            Set-HygienePrivateHeaderEvidence $record $prefix
            return $record
        }
        return $null
    } finally {
        if ($null -ne $stream) { $stream.Dispose() }
        if ($null -ne $bytes) { [Array]::Clear($bytes,0,$bytes.Length) }
        if ($null -ne $prefix) { [Array]::Clear($prefix,0,$prefix.Length) }
    }
}

function Invoke-CertificateHygieneScan {
    <# Bounded iterative traversal of local fixed roots; no reparse points are followed. #>
    param([hashtable]$Configuration)
    $report=New-HygieneReport $Configuration
    $watch=[Diagnostics.Stopwatch]::StartNew()
    try {
        $installed=Get-HygieneStoreIndex $report ([datetime]::UtcNow.AddSeconds($Configuration.max_seconds))
        $roots=@(Get-HygieneRoots $Configuration $report)
        $report.scan.roots=$roots; $report.scan.excluded_paths=@($Configuration.excluded_paths)
        $certificateCount=0; $recordBytes=0
        $recordsByPath=[Collections.Generic.Dictionary[string,object]]::new([StringComparer]::OrdinalIgnoreCase)
        $stack=[Collections.Generic.Stack[string]]::new()
        $seen=[Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
        foreach ($root in $roots) {
            if (-not (Test-HygieneLocalPath $root)) { throw 'invalid_root' }
            $drive=[IO.DriveInfo]::new([IO.Path]::GetPathRoot($root))
            if ($drive.DriveType -ne [IO.DriveType]::Fixed) { throw 'nonlocal_root_rejected' }
            if (Test-HygieneExcluded $root $Configuration.excluded_paths) { $report.scan.skipped_files++; continue }
            $stack.Push($root)
        }
        if ($stack.Count -eq 0) { Add-HygieneError $report 'empty_effective_scope' ''; return $report }
        $priorityFiles=[Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
        foreach ($hint in (Get-HygieneSearchHints $Configuration $report)) {
            if ($watch.Elapsed.TotalSeconds -ge $Configuration.max_seconds -or
                $report.scan.scanned_files -ge $Configuration.max_files -or
                $report.files.Count -ge $Configuration.max_candidates -or $recordBytes -ge 2097152 -or $report.scan.limit_reached) {
                $report.scan.limit_reached=$true; Add-HygieneError $report 'scan_limit' ''; break
            }
            if (-not (Test-HygieneHintScope $hint $roots $Configuration.excluded_paths)) { continue }
            $path=[IO.Path]::GetFullPath($hint)
            if (-not $priorityFiles.Add($path)) { continue }
            # Stale/deleted index entries are not coverage errors. Existing entries
            # still pass the ordinary no-reparse handle, content and ACL reader.
            if (-not [IO.File]::Exists($path)) { [void]$priorityFiles.Remove($path); continue }
            $report.scan.scanned_files++; $report.scan.index.inspected++
            $record=Read-HygieneFile $path $Configuration $report $installed
            if ($null -ne $record) {
                Add-HygieneCollectedRecord $record $report ([ref]$certificateCount) ([ref]$recordBytes) $recordsByPath 'index'
            }
        }
        while ($stack.Count -gt 0) {
            if ($watch.Elapsed.TotalSeconds -ge $Configuration.max_seconds -or
                $report.scan.scanned_files -ge $Configuration.max_files -or
                $report.files.Count -ge $Configuration.max_candidates -or $recordBytes -ge 2097152 -or $report.scan.limit_reached) {
                $report.scan.limit_reached=$true; Add-HygieneError $report 'scan_limit' ''; break
            }
            $directory=$stack.Pop()
            if (-not $seen.Add($directory)) { continue }
            if (Test-HygieneExcluded $directory $Configuration.excluded_paths) { $report.scan.skipped_files++; continue }
            $iterator=$null; $directoryHandle=$null
            try {
                $directoryHandle=[CertificateHygiene.NativeFile]::OpenChecked($directory,$true)
                $di=[IO.DirectoryInfo]::new($directory)
                if (-not $di.Exists) { throw 'missing_root_or_directory' }
                if (($di.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                    $report.scan.skipped_files++; Add-HygieneError $report 'reparse_directory_skipped' $directory; continue
                }
                $iterator=$di.EnumerateFileSystemInfos().GetEnumerator()
                while ($iterator.MoveNext()) {
                    if ($watch.Elapsed.TotalSeconds -ge $Configuration.max_seconds -or
                        $report.scan.scanned_files -ge $Configuration.max_files -or
                        $report.files.Count -ge $Configuration.max_candidates -or $recordBytes -ge 2097152 -or $report.scan.limit_reached) {
                        $report.scan.limit_reached=$true; Add-HygieneError $report 'scan_limit' $directory; break
                    }
                    $entry=$iterator.Current
                    if (Test-HygieneExcluded $entry.FullName $Configuration.excluded_paths) { $report.scan.skipped_files++; continue }
                    if (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                        $report.scan.skipped_files++; Add-HygieneError $report 'reparse_entry_skipped' $entry.FullName; continue
                    }
                    if (($entry.Attributes -band [IO.FileAttributes]::Directory) -ne 0) {
                        if ($seen.Count+$stack.Count -ge $Configuration.max_files) {
                            $report.scan.limit_reached=$true; Add-HygieneError $report 'directory_limit' $directory; break
                        }
                        $stack.Push($entry.FullName); continue
                    }
                    $report.scan.scanned_files++
                    $record=Read-HygieneFile $entry.FullName $Configuration $report $installed -ExpectedCandidate:($recordsByPath.ContainsKey($entry.FullName))
                    if ($null -ne $record) {
                        Add-HygieneCollectedRecord $record $report ([ref]$certificateCount) ([ref]$recordBytes) $recordsByPath 'filesystem'
                    }
                }
            } catch { Add-HygieneError $report 'directory_unreadable_or_changed' $directory }
            finally {
                if ($null -ne $iterator -and $iterator -is [IDisposable]) { $iterator.Dispose() }
                if ($null -ne $directoryHandle) { $directoryHandle.Dispose() }
            }
        }
        Set-HygieneKeyRoles $report
        $report.scan.complete=($report.scan.error_count -eq 0 -and -not $report.scan.limit_reached)
    } catch { Add-HygieneError $report 'collector_failed' '' }
    finally {
        $watch.Stop(); $report.scan.duration_seconds=[math]::Round($watch.Elapsed.TotalSeconds,3)
        $report.observed_at=Get-HygieneEpoch
    }
    return $report
}

function Write-CertificateHygieneReport {
    <# Enforce the wire limit without discarding classified private-key findings.
       Traversal reserves output space before reading another file (2 MiB facts);
       error samples and roots have independent bounded space. #>
    param([object]$Report)
    $json=ConvertTo-HygieneAsciiJson $Report
    if ($json.Length -gt 4194304) {
        $Report.scan.limit_reached=$true
        Add-HygieneError $Report 'report_size_limit' ''
        foreach ($record in $Report.files) {
            $record.certificates=@(); $record.key_fingerprints=@()
            $record.permission_details=@(); $record.references=@()
            $record.installed_match=$null
            $record.error='report_metadata_omitted'
        }
        $json=ConvertTo-HygieneAsciiJson $Report
        while ($json.Length -gt 4194304) {
            $remove=-1
            for ($n=$Report.files.Count-1; $n -ge 0; $n--) {
                if ($Report.files[$n].private_key -ne $true) { $remove=$n; break }
            }
            if ($remove -lt 0) { throw 'report_bounds_invariant' }
            $Report.files.RemoveAt($remove)
            $json=ConvertTo-HygieneAsciiJson $Report
        }
    }
    [Console]::Out.WriteLine('<<<certificate_hygiene:sep(0)>>>')
    [Console]::Out.WriteLine($json)
}

if ($MyInvocation.InvocationName -ne '.') {
    $configuration=Get-HygieneDefaults
    try {
        Initialize-CertificateHygieneNative
        $configuration=Read-HygieneConfiguration $ConfigPath -Required:($PSBoundParameters.ContainsKey('ConfigPath'))
        $result=Invoke-CertificateHygieneScan $configuration
    } catch {
        $result=New-HygieneReport $configuration
        Add-HygieneError $result 'configuration_or_runtime_failed' ''
    }
    Write-CertificateHygieneReport $result
    # Valid negative health reports must be cached too; Checkmk owns alert states.
    exit 0
}
