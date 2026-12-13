#requires -Version 5.1
<#
Behavioral tests use only keys generated in memory for this invocation.
Windows-only ACL/handle/scan tests require Windows PowerShell; -Portable runs the
platform-independent parsing/protocol subset on PowerShell 7 on DEV-001.
#>
[CmdletBinding()]
param([switch]$Portable)
Set-StrictMode -Version 2.0
$ErrorActionPreference='Stop'
$source=Join-Path $PSScriptRoot '..\src\agents\plugins\mk_certificate_hygiene.ps1'
. $source
$script:Assertions=0

function Assert-HygieneTest {
    param([bool]$Condition, [string]$Message)
    if (-not $Condition) { throw ('Assertion failed: ' + $Message) }
    $script:Assertions++
}

function ConvertTo-TestDer {
    param([byte]$Tag,[byte[]]$Body)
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

function ConvertTo-TestRsaPrivateDer {
    param([Security.Cryptography.RSA]$Rsa)
    $parameters=$Rsa.ExportParameters($true)
    $parts=[Collections.Generic.List[byte]]::new()
    $parts.AddRange([byte[]](ConvertTo-TestDer 2 ([byte[]]@(0))))
    foreach ($name in @('Modulus','Exponent','D','P','Q','DP','DQ','InverseQ')) {
        $value=$parameters.$name
        if (($value[0] -band 128) -ne 0) { $value=[byte[]](@(0)+$value) }
        $parts.AddRange([byte[]](ConvertTo-TestDer 2 $value))
    }
    try { return ,(ConvertTo-TestDer 48 $parts.ToArray()) }
    finally {
        foreach ($name in @('D','P','Q','DP','DQ','InverseQ')) {
            [Array]::Clear($parameters.$name,0,$parameters.$name.Length)
        }
    }
}

function New-TestCertificate {
    param([bool]$Ca=$false,[Security.Cryptography.RSA]$ExistingKey=$null)
    if ($null -ne $ExistingKey) { $key=$ExistingKey }
    elseif ($env:OS -eq 'Windows_NT') { $key=[Security.Cryptography.RSACng]::new(2048) }
    else { $key=[Security.Cryptography.RSA]::Create(); $key.set_KeySize(2048) }
    $request=[Security.Cryptography.X509Certificates.CertificateRequest]::new(
        'CN=certificate-hygiene-test.invalid', $key, [Security.Cryptography.HashAlgorithmName]::SHA256,
        [Security.Cryptography.RSASignaturePadding]::Pkcs1)
    $request.CertificateExtensions.Add([Security.Cryptography.X509Certificates.X509BasicConstraintsExtension]::new($Ca,$false,0,$true))
    $certificate=$request.CreateSelfSigned([DateTimeOffset]::UtcNow.AddDays(-1),[DateTimeOffset]::UtcNow.AddDays(7))
    return @{key=$key; cert=$certificate}
}

function ConvertTo-TestPem {
    param([string]$Label,[byte[]]$Bytes)
    return '-----BEGIN '+$Label+"-----"+[Environment]::NewLine+[Convert]::ToBase64String($Bytes)+[Environment]::NewLine+'-----END '+$Label+'-----'
}

function New-SyntheticUnmatchedPfx {
    <# Generate unmatched key/certificate bags; optional matching IDs forge association. #>
    param([bool]$SameLocalKeyId)
    [void][Reflection.Assembly]::Load('System.Security.Cryptography.Pkcs')
    $certificateKey=[Security.Cryptography.RSA]::Create(2048)
    $differentKey=[Security.Cryptography.RSA]::Create(2048)
    $certificate=$null; $publicCertificate=$null
    try {
        $request=[Security.Cryptography.X509Certificates.CertificateRequest]::new(
            'CN=unmatched-key-test.invalid',$certificateKey,[Security.Cryptography.HashAlgorithmName]::SHA256,
            [Security.Cryptography.RSASignaturePadding]::Pkcs1)
        $request.CertificateExtensions.Add([Security.Cryptography.X509Certificates.X509BasicConstraintsExtension]::new($true,$false,0,$true))
        $certificate=$request.CreateSelfSigned([DateTimeOffset]::UtcNow.AddMinutes(-1),[DateTimeOffset]::UtcNow.AddDays(1))
        $publicCertificate=[Security.Cryptography.X509Certificates.X509CertificateLoader]::LoadCertificate($certificate.RawData)
        $safe=[Security.Cryptography.Pkcs.Pkcs12SafeContents]::new()
        $certificateBag=$safe.AddCertificate($publicCertificate)
        $keyBag=$safe.AddKeyUnencrypted($differentKey)
        if ($SameLocalKeyId) {
            $oid=[Security.Cryptography.Oid]::new('1.2.840.113549.1.9.21')
            $encoded=[Security.Cryptography.AsnEncodedData]::new($oid,[byte[]]@(4,1,1))
            $values=[Security.Cryptography.AsnEncodedDataCollection]::new($encoded)
            $attribute=[Security.Cryptography.CryptographicAttributeObject]::new($oid,$values)
            [void]$certificateBag.Attributes.Add($attribute)
            [void]$keyBag.Attributes.Add($attribute)
        }
        $builder=[Security.Cryptography.Pkcs.Pkcs12Builder]::new()
        $builder.AddSafeContentsUnencrypted($safe)
        $builder.SealWithMac('',[Security.Cryptography.HashAlgorithmName]::SHA256,1)
        return @{
            Data=$builder.Encode()
            KeyPublicHash=(Get-HygieneHash $differentKey.ExportSubjectPublicKeyInfo())
            CertPublicHash=(Get-HygieneSpkiHash $certificate.RawData)
        }
    } finally {
        if ($null -ne $publicCertificate) { $publicCertificate.Dispose() }
        if ($null -ne $certificate) { $certificate.Dispose() }
        $certificateKey.Dispose(); $differentKey.Dispose()
    }
}

$resources=[Collections.Generic.List[object]]::new()
$temporary=$null
try {
    $leaf=New-TestCertificate; $resources.Add($leaf.cert); $resources.Add($leaf.key)
    $ca=New-TestCertificate -Ca $true; $resources.Add($ca.cert); $resources.Add($ca.key)
    $issuedAgain=New-TestCertificate -ExistingKey $leaf.key; $resources.Add($issuedAgain.cert)
    $installed=[Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $der=$leaf.cert.Export([Security.Cryptography.X509Certificates.X509ContentType]::Cert)
    $pem=ConvertTo-TestPem 'CERTIFICATE' $der
    $keyDer=ConvertTo-TestRsaPrivateDer $leaf.key
    $keyPem=ConvertTo-TestPem ('RSA '+'PRIVATE KEY') $keyDer
    $public=ConvertFrom-HygieneMaterial $der 'C:\fixture\leaf.cer' $installed
    Assert-HygieneTest ($public.kind -eq 'public_certificate' -and $public.private_key -eq $false) 'public DER has no private key'
    Assert-HygieneTest ($public.certificates.Count -eq 1 -and $public.certificates[0].key_bits -eq 2048) 'certificate public metadata decoded'
    Assert-HygieneTest ($public.sha256 -match '^[a-f0-9]{64}$') 'file hash present'
    Assert-HygieneTest ($public.certificates[0].key_fingerprint -eq (Get-HygieneSpkiHash $issuedAgain.cert.RawData)) 'SPKI stable when certificate is reissued'
    Assert-HygieneTest (-not $public.installed_match) 'absent certificate not installed'
    [void]$installed.Add($public.certificates[0].fingerprint)
    $combined=[Text.Encoding]::ASCII.GetBytes($pem+[Environment]::NewLine+$keyPem)
    $mixed=ConvertFrom-HygieneMaterial $combined 'C:\fixture\certificate.crt.bak' $installed
    Assert-HygieneTest ($mixed.private_key -eq $true -and $mixed.encrypted -eq $false) 'private block after public certificate retained'
    Assert-HygieneTest ($mixed.kind -eq 'private_key' -and $mixed.installed_match) 'store match never hides adjacent private key'
    Assert-HygieneTest ($mixed.key_fingerprints.Count -eq 1 -and $mixed.key_fingerprints[0] -eq $public.certificates[0].key_fingerprint) 'RSA PKCS1 private envelope yields matching public identity'
    $roleReport=New-HygieneReport (Get-HygieneDefaults); $roleReport.files.Add($mixed)
    Set-HygieneKeyRoles $roleReport
    Assert-HygieneTest ($mixed.is_ca_key -eq $false) 'matching leaf public key proves leaf role'
    $caKeyDer=ConvertTo-TestRsaPrivateDer $ca.key
    $caKeyPem=ConvertTo-TestPem ('RSA '+'PRIVATE KEY') $caKeyDer
    $caKeyRecord=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes($caKeyPem)) 'C:\fixture\ca-key' $installed
    $caPublicRecord=ConvertFrom-HygieneMaterial $ca.cert.RawData 'C:\fixture\separate-ca.cer' $installed
    $caRoleReport=New-HygieneReport (Get-HygieneDefaults)
    $caRoleReport.files.Add($caKeyRecord); $caRoleReport.files.Add($caPublicRecord)
    Set-HygieneKeyRoles $caRoleReport
    Assert-HygieneTest ($caKeyRecord.is_ca_key -eq $true -and $null -eq $caKeyRecord.error) 'CA private RSA key linked across separate files'
    $mixedCa=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes((ConvertTo-TestPem 'CERTIFICATE' $ca.cert.RawData)+[Environment]::NewLine+$caKeyPem)) 'C:\fixture\mixed-ca.crt' $installed
    $caMixedReport=New-HygieneReport (Get-HygieneDefaults); $caMixedReport.files.Add($mixedCa)
    Set-HygieneKeyRoles $caMixedReport
    Assert-HygieneTest ($mixedCa.is_ca_key -eq $true) 'mixed CA certificate and matching private key linked'
    $rsaAlgorithm=[byte[]]@(48,13,6,9,42,134,72,134,247,13,1,1,1,5,0)
    $pkcs8=ConvertTo-TestDer 48 ([byte[]](@(2,1,0)+$rsaAlgorithm+(ConvertTo-TestDer 4 $keyDer)))
    $pkcs8Record=ConvertFrom-HygieneMaterial $pkcs8 'C:\fixture\private.pk8.key' $installed
    Assert-HygieneTest ($pkcs8Record.key_fingerprints.Count -eq 1 -and $pkcs8Record.key_fingerprints[0] -eq $mixed.key_fingerprints[0]) 'RSA PKCS8 wrapper yields same public identity'
    $ecEnvelope=ConvertTo-TestDer 48 ([byte[]](@(2,1,1)+(ConvertTo-TestDer 4 ([byte[]]@(1,2,3)))))
    $unknownCurve=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes((ConvertTo-TestPem ('EC '+'PRIVATE KEY') $ecEnvelope))) 'C:\fixture\unknown-curve.key' $installed
    Assert-HygieneTest ($unknownCurve.private_key -eq $true -and $unknownCurve.error -eq 'key_identity_unresolved') 'unsupported private key identity prevents approved-use false OK'
    $badCertificate=ConvertTo-TestPem 'CERTIFICATE' ([byte[]]@(1,2,3))
    $badMixed=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes($badCertificate+[Environment]::NewLine+$keyPem)) 'C:\fixture\mixed.pem' $installed
    Assert-HygieneTest ($badMixed.private_key -eq $true -and $null -ne $badMixed.error) 'malformed earlier certificate never hides a key'
    $unfinishedHeader='-----BEGIN '+('PRIVATE KEY')+'-----'
    $unfinished=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes($pem+[Environment]::NewLine+$unfinishedHeader+[Environment]::NewLine+'truncated')) 'C:\fixture\unfinished.crt' $installed
    Assert-HygieneTest ($unfinished.private_key -eq $true -and $unfinished.kind -eq 'private_key' -and $null -ne $unfinished.error) 'valid certificate plus unfinished private block never becomes public clean'
    $outerCertificate='-----BEGIN CERTIFICATE-----'+[Environment]::NewLine+$keyPem+[Environment]::NewLine+'-----END CERTIFICATE-----'
    $nestedPrivate=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes($outerCertificate)) 'C:\fixture\masked.crt' $installed
    Assert-HygieneTest ($nestedPrivate.private_key -eq $true -and $nestedPrivate.key_fingerprints -contains $mixed.key_fingerprints[0] -and $null -ne $nestedPrivate.error) 'malformed outer certificate cannot mask actual private key and identity'
    $outerPrivate='-----BEGIN '+('RSA PRIVATE KEY')+'-----'+[Environment]::NewLine+$keyPem+[Environment]::NewLine+'-----END '+('RSA PRIVATE KEY')+'-----'
    $nestedSameLabel=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes($outerPrivate)) 'C:\fixture\nested.key' $installed
    Assert-HygieneTest ($nestedSameLabel.private_key -eq $true -and $nestedSameLabel.key_fingerprints -contains $mixed.key_fingerprints[0] -and $null -ne $nestedSameLabel.error) 'overlapping private blocks retain valid inner key'
    $prefixFailure=New-HygieneFileRecord 'C:\fixture\limited.key'; $prefixFailure.error='read_budget'
    Set-HygienePrivateHeaderEvidence $prefixFailure ([Text.Encoding]::ASCII.GetBytes($unfinishedHeader))
    Assert-HygieneTest ($prefixFailure.private_key -eq $true -and $null -eq $prefixFailure.encrypted -and $prefixFailure.error -eq 'read_budget') 'read-boundary fallback retains observed private header without inventing encryption'
    $privateRoot=Read-HygieneDerElement $keyDer 0
    $privateVersion=Read-HygieneDerElement $keyDer $privateRoot.content
    $privateModulus=Read-HygieneDerElement $keyDer $privateVersion.end
    $paddedModulus=ConvertTo-TestDer 2 ([byte[]](@(0)+(Copy-HygieneDerContent $keyDer $privateModulus)))
    $privateTail=[byte[]]::new($privateRoot.end-$privateModulus.end)
    [Array]::Copy($keyDer,$privateModulus.end,$privateTail,0,$privateTail.Length)
    $paddedPrivate=ConvertTo-TestDer 48 ([byte[]](@(2,1,0)+$paddedModulus+$privateTail))
    Assert-HygieneTest ((Get-HygienePrivateKeyIdentity $paddedPrivate) -eq $mixed.key_fingerprints[0]) 'redundant DER integer padding cannot hide CA or duplicate identity'
    $directKey=ConvertFrom-HygieneMaterial $keyDer 'C:\fixture\no_extension' $installed
    Assert-HygieneTest ($directKey.private_key -eq $true -and $directKey.encrypted -eq $false) 'extensionless DER private key recognized'
    Assert-HygieneTest (Test-HygieneCandidate $keyDer 'C:\fixture\no_extension') 'extensionless DER key is a candidate'
    $encryptedPem=ConvertTo-TestPem ('ENCRYPTED '+'PRIVATE KEY') ([byte[]]@(48,3,2,1,1))
    $encrypted=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes($encryptedPem)) 'C:\fixture\encrypted' $installed
    Assert-HygieneTest ($encrypted.private_key -eq $true -and $encrypted.encrypted -eq $true) 'encrypted PEM remains a private-key finding'
    $sshHeader=[Text.Encoding]::ASCII.GetBytes("openssh-key-v1`0")
    $sshPlain=[byte[]]($sshHeader+@(0,0,0,4)+[Text.Encoding]::ASCII.GetBytes('none')+@(0,0,0,0))
    $sshPem=ConvertTo-TestPem ('OPENSSH '+'PRIVATE KEY') $sshPlain
    $ssh=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes($sshPem)) 'C:\fixture\ssh_backup' $installed
    Assert-HygieneTest ($ssh.private_key -eq $true -and $ssh.encrypted -eq $false) 'OpenSSH none cipher detected'
    $pfx=$leaf.cert.Export([Security.Cryptography.X509Certificates.X509ContentType]::Pfx,[string]::Empty)
    $container=ConvertFrom-HygieneMaterial $pfx 'C:\fixture\leaf.pfx.bak' $installed
    $boundedPfxAvailable=$null -ne ('System.Security.Cryptography.X509Certificates.X509CertificateLoader' -as [type])
    if ($boundedPfxAvailable) {
        Assert-HygieneTest ($container.kind -eq 'container_private' -and $container.private_key -eq $true) 'empty-password PFX private key detected'
        Assert-HygieneTest ($container.encrypted -eq $false -and $container.installed_match) 'openable PFX not exempted by store'
        Assert-HygieneTest ($container.key_fingerprints.Count -eq 1 -and $null -eq $container.is_ca_key -and $container.error -eq 'pfx_bag_inventory_unverified') 'actual leaf PFX key is identified while complete bag inventory stays unknown'
    } else {
        Assert-HygieneTest ($container.kind -eq 'container_unknown' -and $container.error -eq 'pfx_bounded_import_unavailable') 'legacy Framework never imports attacker-controlled PFX with unbounded KDF'
    }
    $extensionless=ConvertFrom-HygieneMaterial $pfx 'C:\fixture\archive' $installed
    Assert-HygieneTest ($extensionless.kind -in @('container_private','container_unknown')) 'extensionless PFX recognized by content'
    $protected=$leaf.cert.Export([Security.Cryptography.X509Certificates.X509ContentType]::Pfx,'runtime-only-test-password')
    $locked=ConvertFrom-HygieneMaterial $protected 'C:\fixture\protected.pfx' $installed
    Assert-HygieneTest ($locked.kind -eq 'container_unknown' -and $null -eq $locked.private_key -and $null -eq $locked.encrypted) 'password failure does not prove encrypted-safe contents'
    $caPfx=$ca.cert.Export([Security.Cryptography.X509Certificates.X509ContentType]::Pfx,[string]::Empty)
    $caRecord=ConvertFrom-HygieneMaterial $caPfx 'C:\fixture\ca.p12' $installed
    if ($boundedPfxAvailable) { Assert-HygieneTest ($caRecord.is_ca_key -eq $true) 'CA key proven only on certificate owning private key' }
    $publicCa=[Security.Cryptography.X509Certificates.X509Certificate2]::new($ca.cert.RawData); $resources.Add($publicCa)
    $chain=[Security.Cryptography.X509Certificates.X509Certificate2Collection]::new()
    [void]$chain.Add($leaf.cert); [void]$chain.Add($publicCa)
    $chainPfx=$chain.Export([Security.Cryptography.X509Certificates.X509ContentType]::Pfx,[string]::Empty)
    $chainRecord=ConvertFrom-HygieneMaterial $chainPfx 'C:\fixture\chain.pfx' $installed
    if ($boundedPfxAvailable) { Assert-HygieneTest ($chainRecord.private_key -eq $true -and $null -eq $chainRecord.is_ca_key) 'public CA chain does not turn leaf key into CA key' }
    if ($boundedPfxAvailable) {
        $publicPfx=$publicCa.Export([Security.Cryptography.X509Certificates.X509ContentType]::Pfx,[string]::Empty)
        $publicContainer=ConvertFrom-HygieneMaterial $publicPfx 'C:\fixture\public-only.pfx' $installed
        Assert-HygieneTest ($publicContainer.kind -eq 'container_unknown' -and $publicContainer.error -eq 'pfx_bag_inventory_unverified') 'certificate-only loader result never proves complete PFX bag inventory'
        $orphanFixture=New-SyntheticUnmatchedPfx $false
        $orphan=ConvertFrom-HygieneMaterial $orphanFixture.Data 'C:\fixture\orphan-private.pfx' $installed
        Assert-HygieneTest ($orphan.kind -eq 'container_unknown' -and $null -ne $orphan.error -and $orphan.is_ca_key -ne $true) 'unassociated private bag cannot become public clean'
        $forgedFixture=New-SyntheticUnmatchedPfx $true
        $forged=ConvertFrom-HygieneMaterial $forgedFixture.Data 'C:\fixture\forged-localkeyid.pfx' $installed
        Assert-HygieneTest ($null -ne $forged.error -and $forged.kind -ne 'public_certificate' -and $forged.is_ca_key -ne $true) 'forged bag association never falsely labels an unrelated key as CA'
        if ($forged.key_fingerprints.Count -gt 0) {
            Assert-HygieneTest ($forged.key_fingerprints -contains $forgedFixture.KeyPublicHash -and $forged.key_fingerprints -notcontains $forgedFixture.CertPublicHash) 'private key identity comes from actual private object public SPKI'
            Assert-HygieneTest ($forged.error -eq 'key_association_mismatch') 'mismatched certificate key association is explicit'
        }
    }
    $jks=ConvertFrom-HygieneMaterial ([byte[]]@(254,237,254,237,0,0,0,2)) 'C:\fixture\old.jks' $installed
    Assert-HygieneTest ($jks.kind -eq 'container_unknown' -and $null -eq $jks.encrypted) 'unsupported keystore contents unknown'
    $record=New-HygieneFileRecord ("C:\fixture\line"+[char]10+[char]252+'.pem')
    $record.private_key=$true; $record.kind='private_key'; $record.encrypted=$false
    $json=ConvertTo-HygieneAsciiJson $record
    Assert-HygieneTest ($json -notmatch '[^\x20-\x7e]') 'wire JSON is one ASCII line'
    Assert-HygieneTest (($json | ConvertFrom-Json).path -eq $record.path) 'JSON escaping preserves path exactly'
    Assert-HygieneTest ($json -notmatch 'BEGIN|PRIVATE KEY|runtime-only-test-password') 'wire output has no material or passwords'
    $outer=Read-HygieneDerElement $pfx 0
    $version=Read-HygieneDerElement $pfx $outer.content
    $authSafe=Read-HygieneDerElement $pfx $version.end
    $mac=Read-HygieneDerElement $pfx $authSafe.end
    $digest=Read-HygieneDerElement $pfx $mac.content
    $salt=Read-HygieneDerElement $pfx $digest.end
    $macBody=[byte[]]::new($salt.end-$mac.content)
    [Array]::Copy($pfx,$mac.content,$macBody,0,$macBody.Length)
    $prefix=[byte[]]::new($authSafe.end-$outer.content)
    [Array]::Copy($pfx,$outer.content,$prefix,0,$prefix.Length)
    $hugeIterations=ConvertTo-TestDer 2 ([byte[]]@(5,245,225,0))
    $hugeMac=ConvertTo-TestDer 48 ([byte[]]($macBody+$hugeIterations))
    $hostilePfx=ConvertTo-TestDer 48 ([byte[]]($prefix+$hugeMac))
    $hostile=ConvertFrom-HygieneMaterial $hostilePfx 'C:\fixture\hostile-iterations.pfx' $installed
    Assert-HygieneTest ($hostile.kind -eq 'container_unknown' -and $null -ne $hostile.error) '100 million MAC iterations rejected before native PFX derivation'
    $nested=$keyDer
    for ($i=0; $i -lt 9; $i++) { $nested=ConvertTo-TestDer 48 ([byte[]](@(2,1,0)+$rsaAlgorithm+(ConvertTo-TestDer 4 $nested))) }
    Assert-HygieneTest ((Get-HygienePrivateKeyIdentity $nested) -eq '') 'nested private envelopes have bounded recursion'
    $large=New-HygieneReport (Get-HygieneDefaults)
    for ($i=0; $i -lt 900; $i++) {
        $entry=New-HygieneFileRecord ('C:\fixture\public-'+$i+'.crt')
        $entry.private_key=$false; $entry.kind='public_certificate'; $entry.encrypted=$false
        $entry.permission_details=@(('x'*1000))*5
        $large.files.Add($entry)
    }
    $positive=New-HygieneFileRecord 'C:\fixture\known-private.key'
    $positive.private_key=$true; $positive.kind='private_key'; $positive.encrypted=$false
    $large.files.Add($positive)
    $previousOut=[Console]::Out; $wire=[IO.StringWriter]::new()
    try { [Console]::SetOut($wire); Write-CertificateHygieneReport $large }
    finally { [Console]::SetOut($previousOut) }
    $lines=$wire.ToString().TrimEnd() -split '\r?\n'; $wire.Dispose()
    $bounded=$lines[1] | ConvertFrom-Json
    Assert-HygieneTest ($lines.Length -eq 2 -and $lines[1].Length -le 4194304 -and -not $bounded.scan.complete) 'oversized protocol becomes bounded incomplete report'
    Assert-HygieneTest (@($bounded.files | Where-Object { $_.private_key -eq $true }).Count -eq 1) 'output pressure never drops an already classified private key'
    $cfg=Get-HygieneDefaults; $report=New-HygieneReport $cfg
    $exampleConfig=Get-Content -LiteralPath (Join-Path $PSScriptRoot '..\src\agents\config\certificate_hygiene.windows.json') -Raw | ConvertFrom-Json
    Assert-HygieneTest (@(Compare-Object @($cfg.trusted_sids) @($exampleConfig.trusted_sids)).Count -eq 0) 'runtime default trusted SIDs match packaged config'
    for ($i=0; $i -lt 150; $i++) { Add-HygieneError $report 'test_error' 'fixture' }
    Assert-HygieneTest ($report.scan.error_count -eq 150 -and $report.scan.errors.Count -eq 100 -and -not $report.scan.complete) 'bounded error samples retain true error count'
    Assert-HygieneTest (-not (Test-HygieneLocalPath '\\server\share') -and -not (Test-HygieneLocalPath 'C:\test:stream')) 'UNC and alternate data streams rejected'
    if (-not $Portable) {
    Assert-HygieneTest (Test-HygieneExcluded 'C:\test\keys\secret.key' @('C:\test\keys')) 'explicit directory exclusion recognized'
    Assert-HygieneTest (-not (Test-HygieneExcluded 'C:\test\keys-other\secret.key' @('C:\test\keys'))) 'exclusions respect directory boundary'
        Initialize-CertificateHygieneNative
        $sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        $trusted=@((Get-HygieneDefaults).trusted_sids)+@($sid)
        $installer=[Security.Principal.NTAccount]::new('NT SERVICE\TrustedInstaller').Translate([Security.Principal.SecurityIdentifier]).Value
        Assert-HygieneTest ($installer -in (Get-HygieneDefaults).trusted_sids) 'fixed OS service SID matches TrustedInstaller'
        $temporary=Join-Path (Join-Path $env:SystemRoot 'Temp') ('certificate-hygiene-'+[Guid]::NewGuid().ToString('N'))
        [void][IO.Directory]::CreateDirectory($temporary)
        $acl=[Security.AccessControl.DirectorySecurity]::new()
        $acl.SetAccessRuleProtection($true,$false)
        $acl.SetOwner([Security.Principal.SecurityIdentifier]::new($sid))
        foreach ($principal in $trusted) {
            $rule=[Security.AccessControl.FileSystemAccessRule]::new(
                [Security.Principal.SecurityIdentifier]::new($principal),
                [Security.AccessControl.FileSystemRights]::FullControl,
                [Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit',
                [Security.AccessControl.PropagationFlags]::None,[Security.AccessControl.AccessControlType]::Allow)
            $acl.AddAccessRule($rule)
        }
        Set-Acl -LiteralPath $temporary -AclObject $acl
        $privatePath=Join-Path $temporary 'key.crt.bak'
        [IO.File]::WriteAllBytes($privatePath,$combined)
        $fileAcl=Get-HygieneDacl $privatePath $trusted
        if ($fileAcl.status -ne 'restricted' -or $fileAcl.writable) {
            Write-Output ('ACL fixture result: '+(ConvertTo-HygieneAsciiJson $fileAcl))
            $diagnosticHandle=$null
            try {
                $diagnosticHandle=[CertificateHygiene.NativeFile]::OpenChecked($privatePath,$false)
                $diagnosticDescriptor=[CertificateHygiene.NativeFile]::ReadSecurity($diagnosticHandle)
                Write-Output ('Native ACL descriptor length: '+$diagnosticDescriptor.Length)
            } catch { throw ('Native ACL primitive failed: '+$_.Exception.Message) }
            finally { if ($null -ne $diagnosticHandle) { $diagnosticHandle.Dispose() } }
        }
        Assert-HygieneTest ($fileAcl.status -eq 'restricted' -and -not $fileAcl.writable) 'restricted file ACL recognized by SID'
        $aclFile=Get-Acl -LiteralPath $privatePath
        $aclFile.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            [Security.Principal.SecurityIdentifier]::new('S-1-1-0'),
            [Security.AccessControl.FileSystemRights]::Read,
            [Security.AccessControl.AccessControlType]::Allow))
        Set-Acl -LiteralPath $privatePath -AclObject $aclFile
        $exposed=Get-HygieneDacl $privatePath $trusted
        Assert-HygieneTest ($exposed.status -eq 'exposed') 'Everyone read ACL is exposed'
        $cfg.roots=@($temporary); $cfg.trusted_sids=$trusted
        $readReport=New-HygieneReport $cfg
        $read=Read-HygieneFile $privatePath $cfg $readReport $installed
        Assert-HygieneTest ($read.private_key -eq $true -and $read.permissions -eq 'exposed') 'locked handle reader returns key and ACL facts'
        $cfg.max_file_size=1024
        $oversized=Read-HygieneFile $privatePath $cfg (New-HygieneReport $cfg) $installed
        Assert-HygieneTest ($null -eq $oversized.sha256 -and $null -ne $oversized.error -and $oversized.private_key -eq $true) 'oversized candidate is unknown with no hash'
        $cfg.max_file_size=2097152
        $budgetPath=Join-Path $temporary 'private-first.backup'
        [IO.File]::WriteAllText($budgetPath,$keyPem+[Environment]::NewLine+$pem)
        $cfg.content_scan_bytes=1024; $cfg.max_read_bytes=1024
        $budgetReport=New-HygieneReport $cfg
        $budgetRecord=Read-HygieneFile $budgetPath $cfg $budgetReport $installed
        Assert-HygieneTest ($budgetRecord.private_key -eq $true -and $budgetRecord.error -eq 'read_budget' -and -not $budgetReport.scan.complete) 'native read-budget abort retains private prefix evidence'
        $cfg.content_scan_bytes=65536; $cfg.max_read_bytes=1073741824
        $missing=Get-HygieneDacl (Join-Path $temporary 'missing.key') $trusted
        Assert-HygieneTest ($missing.status -eq 'unknown') 'ACL lookup failure unknown'
        $junction=Join-Path $temporary 'junction'
        [void](New-Item -ItemType Junction -Path $junction -Target $temporary)
        $reparseRejected=$false
        try { $stream=[CertificateHygiene.NativeFile]::OpenLocalRegular($junction); $stream.Dispose() }
        catch { $reparseRejected=$true }
        Assert-HygieneTest $reparseRejected 'native open refuses directory reparse points'
        $parentReparseRejected=$false
        try { $stream=[CertificateHygiene.NativeFile]::OpenLocalRegular((Join-Path $junction 'key.crt.bak')); $stream.Dispose() }
        catch { $parentReparseRejected=$true }
        Assert-HygieneTest $parentReparseRejected 'native open refuses a reparse parent before opening its target'
        [IO.Directory]::Delete($junction)
        $parentAcl=Get-Acl -LiteralPath $temporary
        $parentAcl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            [Security.Principal.SecurityIdentifier]::new('S-1-1-0'),
            [Security.AccessControl.FileSystemRights]::DeleteSubdirectoriesAndFiles,
            [Security.AccessControl.AccessControlType]::Allow))
        Set-Acl -LiteralPath $temporary -AclObject $parentAcl
        $replaceable=Get-HygienePermissions $privatePath $trusted
        Assert-HygieneTest ($replaceable.writable -and ($replaceable.details -contains ('ancestor_replaceable:'+$temporary))) 'directory deletion rights expose a restricted child'
        Set-Acl -LiteralPath $temporary -AclObject $acl
        $badConfig=Join-Path $temporary 'unsafe-config.json'
        [IO.File]::WriteAllText($badConfig,'{"roots":[]}')
        $configurationRejected=$false
        try { [void](Read-HygieneConfiguration $badConfig) } catch { $configurationRejected=$true }
        Assert-HygieneTest $configurationRejected 'unsafe or empty-root config never silently disables scan'
        # Isolate host certificate store access; integration scan is only the test root.
        function Get-HygieneStoreIndex {
            param([object]$Report,[datetime]$Deadline)
            return ,([Collections.Generic.HashSet[string]]::new())
        }
        $cfg.max_candidates=1
        [IO.File]::WriteAllBytes((Join-Path $temporary 'public.cer'),$der)
        $limited=Invoke-CertificateHygieneScan $cfg
        Assert-HygieneTest ($limited.scan.limit_reached -and -not $limited.scan.complete) 'candidate limit never produces complete success'
        $launcherRoot=Join-Path $temporary 'wrapper smoke'
        [void][IO.Directory]::CreateDirectory($launcherRoot)
        $launcher=Join-Path $launcherRoot 'mk_certificate_hygiene.cmd'
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot '..\src\agents\plugins\mk_certificate_hygiene.cmd') -Destination $launcher
        [IO.File]::WriteAllText((Join-Path $launcherRoot 'mk_certificate_hygiene.ps1'),'Write-Output "certificate-hygiene-wrapper-smoke"; exit 23')
        $wrapperOutput=@(& $launcher)
        $wrapperExit=$LASTEXITCODE
        Assert-HygieneTest ($wrapperExit -eq 23 -and $wrapperOutput -contains 'certificate-hygiene-wrapper-smoke') 'fixed launcher handles spaces and forwards child exit without scanning host'
    }
    Write-Output ('Certificate hygiene tests passed: '+$script:Assertions+' assertions; mode='+$(if ($Portable) { 'portable parsing/protocol' } else { 'Windows native' }))
} finally {
    if ($null -ne $temporary -and [IO.Directory]::Exists($temporary)) { Remove-Item -LiteralPath $temporary -Recurse -Force }
    foreach ($item in $resources) { $item.Dispose() }
    foreach ($name in @('orphanFixture','forgedFixture')) {
        $fixture=Get-Variable -Name $name -ValueOnly -ErrorAction SilentlyContinue
        if ($null -ne $fixture -and $fixture.Data -is [byte[]]) { [Array]::Clear($fixture.Data,0,$fixture.Data.Length) }
    }
    foreach ($name in @('keyDer','combined','pfx','protected','caPfx','chainPfx','caKeyDer','pkcs8','hostilePfx','nested','paddedPrivate','privateTail','publicPfx')) {
        $bytes=Get-Variable -Name $name -ValueOnly -ErrorAction SilentlyContinue
        if ($bytes -is [byte[]]) { [Array]::Clear($bytes,0,$bytes.Length) }
    }
}

# The wrapper smoke deliberately exercises a nonzero child exit; assertions own success.
exit 0
