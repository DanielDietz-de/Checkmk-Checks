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
$source=Join-Path $PSScriptRoot '..\src\agents\windows\plugins\mk_certificate_hygiene.ps1'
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

function ConvertTo-TestSshField {
    param([byte[]]$Bytes)
    $length=$Bytes.Length
    $prefix=[byte[]]@((($length -shr 24) -band 255),(($length -shr 16) -band 255),(($length -shr 8) -band 255),($length -band 255))
    return ,([byte[]]($prefix+$Bytes))
}

function New-TestApproval {
    <# Synthetic policy metadata only; no private bytes or stored passwords. #>
    return [pscustomobject]@{
        path='C:\fixture\leaf.key'; sha256=('AB'*32); owner='Example operations'
        reason='Temporary reviewed exception'; expires='2027-12-31'
        finding_codes=@('unassigned_private_key','duplicate_key_material')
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
    $pbeOid=[byte[]]@(6,10,42,134,72,134,247,13,1,12,1,3)
    $pbeParameters=ConvertTo-TestDer 48 ([byte[]]((ConvertTo-TestDer 4 ([byte[]]@(1,2,3,4,5,6,7,8)))+@(2,1,1)))
    $pbeAlgorithm=ConvertTo-TestDer 48 ([byte[]]($pbeOid+$pbeParameters))
    $encryptedDer=ConvertTo-TestDer 48 ([byte[]]($pbeAlgorithm+(ConvertTo-TestDer 4 ([byte[]]::new(16)))))
    $encryptedPem=ConvertTo-TestPem ('ENCRYPTED '+'PRIVATE KEY') $encryptedDer
    $encrypted=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes($encryptedPem)) 'C:\fixture\encrypted' $installed
    Assert-HygieneTest ($encrypted.private_key -eq $true -and $encrypted.encrypted -eq $true) 'encrypted PEM remains a private-key finding'
    $sshHeader=[Text.Encoding]::ASCII.GetBytes("openssh-key-v1`0")
    $sshPlain=[byte[]]($sshHeader+@(0,0,0,4)+[Text.Encoding]::ASCII.GetBytes('none')+
        @(0,0,0,4)+[Text.Encoding]::ASCII.GetBytes('none')+@(0,0,0,0,0,0,0,1,0,0,0,1,1,0,0,0,8,1,2,3,4,1,2,3,4))
    $sshPem=ConvertTo-TestPem ('OPENSSH '+'PRIVATE KEY') $sshPlain
    $ssh=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes($sshPem)) 'C:\fixture\ssh_backup' $installed
    Assert-HygieneTest ($ssh.private_key -eq $true -and $ssh.encrypted -eq $false) 'OpenSSH none cipher detected'
    $spoofedEncrypted=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes((ConvertTo-TestPem ('ENCRYPTED '+'PRIVATE KEY') $keyDer))) 'C:\fixture\spoofed-encrypted.pem' $installed
    Assert-HygieneTest ($spoofedEncrypted.private_key -eq $true -and $null -eq $spoofedEncrypted.encrypted -and $null -ne $spoofedEncrypted.error) 'encrypted PEM label cannot turn plaintext into encrypted-safe'
    $malformedEncrypted=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes((ConvertTo-TestPem ('ENCRYPTED '+'PRIVATE KEY') ([byte[]]@(48,3,2,1,1))))) 'C:\fixture\malformed-encrypted.pem' $installed
    Assert-HygieneTest ($malformedEncrypted.private_key -eq $true -and $null -eq $malformedEncrypted.encrypted -and $null -ne $malformedEncrypted.error) 'malformed encrypted envelope has unknown protection'
    $unknownLabel=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes($pem+[Environment]::NewLine+(ConvertTo-TestPem ('UNSUPPORTED '+'PRIVATE KEY') $keyDer))) 'C:\fixture\unknown-private.crt' $installed
    Assert-HygieneTest ($unknownLabel.private_key -eq $true -and $null -eq $unknownLabel.encrypted -and $null -ne $unknownLabel.error) 'unrecognized private label beside public cert cannot become public-only'
    $truncatedSsh=[byte[]]($sshHeader+@(0,0,0,10)+[Text.Encoding]::ASCII.GetBytes('aes256-ctr'))
    $truncatedSshRecord=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes((ConvertTo-TestPem ('OPENSSH '+'PRIVATE KEY') $truncatedSsh))) 'C:\fixture\truncated-ssh.key' $installed
    Assert-HygieneTest ($truncatedSshRecord.private_key -eq $true -and $null -eq $truncatedSshRecord.encrypted -and $null -ne $truncatedSshRecord.error) 'cipher name without full SSH envelope cannot prove protection'
    $legacyBody='Proc-Type: 4,ENCRYPTED'+[Environment]::NewLine+'DEK-Info: AES-256-CBC,00112233445566778899AABBCCDDEEFF'+[Environment]::NewLine+[Convert]::ToBase64String([byte[]]::new(16))
    Assert-HygieneTest (Get-HygienePemKeyEncryption ('RSA '+'PRIVATE KEY') $legacyBody) 'legacy PEM encryption envelope has validated cipher IV and block length'
    foreach ($lineEnding in @([string][char]10,([string][char]13+[char]10))) {
        $crossPlatformLegacy='Proc-Type: 4,ENCRYPTED'+$lineEnding+'DEK-Info: AES-256-CBC,00112233445566778899AABBCCDDEEFF'+$lineEnding+[Convert]::ToBase64String([byte[]]::new(16))
        Assert-HygieneTest (Get-HygienePemKeyEncryption ('RSA '+'PRIVATE KEY') $crossPlatformLegacy) 'legacy PEM structure accepts both LF and CRLF without trusting labels alone'
        $invalidCrossPlatform=$false
        try { [void](Get-HygienePemKeyEncryption ('RSA '+'PRIVATE KEY') ($crossPlatformLegacy.Replace('00112233445566778899AABBCCDDEEFF','00'))) } catch { $invalidCrossPlatform=$true }
        Assert-HygieneTest $invalidCrossPlatform 'legacy PEM structure rejects invalid IV with either line ending'
    }
    $badLegacy=$false
    try { [void](Get-HygienePemKeyEncryption ('RSA '+'PRIVATE KEY') ($legacyBody.Replace('00112233445566778899AABBCCDDEEFF','00'))) } catch { $badLegacy=$true }
    Assert-HygieneTest $badLegacy 'invalid legacy cipher IV yields unknown protection'
    foreach ($cipherName in @('aes128-gcm@openssh.com','aes256-gcm@openssh.com','chacha20-poly1305@openssh.com')) {
        $kdfOptions=[byte[]]((ConvertTo-TestSshField ([byte[]]::new(16)))+@(0,0,0,4))
        $sshBody=[byte[]]($sshHeader+(ConvertTo-TestSshField ([Text.Encoding]::ASCII.GetBytes($cipherName)))+
            (ConvertTo-TestSshField ([Text.Encoding]::ASCII.GetBytes('bcrypt')))+(ConvertTo-TestSshField $kdfOptions)+
            @(0,0,0,1)+(ConvertTo-TestSshField ([byte[]]@(1,2,3)))+(ConvertTo-TestSshField ([byte[]]::new(16))))
        $sshTagged=[byte[]]($sshBody+[byte[]]::new(16))
        $aeadRecord=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes((ConvertTo-TestPem ('OPENSSH '+'PRIVATE KEY') $sshTagged))) 'C:\fixture\aead-ssh.key' $installed
        Assert-HygieneTest ($aeadRecord.private_key -eq $true -and $aeadRecord.encrypted -eq $true) 'OpenSSH AEAD encryption recognizes its 16-byte external authentication tag'
        foreach ($tagSize in @(0,15,17)) {
            $badTagged=[byte[]]($sshBody+[byte[]]::new($tagSize))
            $badTagRecord=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes((ConvertTo-TestPem ('OPENSSH '+'PRIVATE KEY') $badTagged))) 'C:\fixture\bad-aead-ssh.key' $installed
            Assert-HygieneTest ($badTagRecord.private_key -eq $true -and $null -eq $badTagRecord.encrypted -and $null -ne $badTagRecord.error) 'missing truncated or extra OpenSSH AEAD tag stays unresolved'
        }
    }
    $pemOverflow=ConvertFrom-HygieneMaterial ([Text.Encoding]::ASCII.GetBytes((($pem+[Environment]::NewLine)*129))) 'C:\fixture\too-many.pem' $installed
    Assert-HygieneTest ($pemOverflow.error -eq 'material_resource_limit') 'PEM parser count limit is never hidden as generic format failure'
    $pkcs7Fixture=[Security.Cryptography.X509Certificates.X509Certificate2Collection]::new()
    for ($i=0; $i -lt 129; $i++) {
        $fixtureCertificate=New-TestCertificate -ExistingKey $leaf.key
        $resources.Add($fixtureCertificate.cert)
        [void]$pkcs7Fixture.Add($fixtureCertificate.cert)
    }
    $pkcs7Bytes=$pkcs7Fixture.Export([Security.Cryptography.X509Certificates.X509ContentType]::Pkcs7)
    $pkcs7Overflow=ConvertFrom-HygieneMaterial $pkcs7Bytes 'C:\fixture\too-many.p7b' $installed
    Assert-HygieneTest ($pkcs7Overflow.error -eq 'material_resource_limit') 'PKCS7 certificate limit is never hidden as generic format failure'
    foreach ($limitCode in @('pem_block_limit','pkcs7_certificate_limit','public_key_size_limit','private_key_count_limit')) {
        $limitException=[Exception]::new($limitCode)
        Assert-HygieneTest ((Get-HygieneResourceFailure $limitException) -eq 'material_resource_limit') 'explicit bounded parser errors retain non-acceptable resource classification'
    }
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
    if ($boundedPfxAvailable) {
        Assert-HygieneTest ($hostile.error -eq 'pfx_resource_limit') 'actual bounded .NET KDF limit is never hidden as password or format ambiguity'
    }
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
    $largeConfig=ConvertTo-HygieneConfiguration ('{"trusted_sids":[],"max_seconds":7200,"max_files":10000000,"max_candidates":5000,"max_read_bytes":68719476736,"use_index_hints":true}' | ConvertFrom-Json)
    Assert-HygieneTest ($largeConfig.max_read_bytes -eq [int64]68719476736 -and $largeConfig.max_seconds -eq 7200 -and $largeConfig.max_candidates -eq 5000) 'large-server budgets survive numeric validation without overflow'
    Assert-HygieneTest ($largeConfig.trusted_sids.Count -eq 3 -and $largeConfig.use_index_hints) 'fixed trust set retained independently of configurable index option'
    foreach ($badInput in @(
        '{"trusted_sids":[],"max_seconds":7201}',
        '{"trusted_sids":[],"max_read_bytes":68719476737}',
        '{"trusted_sids":[],"max_candidates":5001}',
        '{"trusted_sids":[],"max_files":10000001}',
        '{"trusted_sids":[],"use_index_hints":"true"}',
        '{"trusted_sids":[],"content_scan_bytes":65537}',
        '{"trusted_sids":[],"max_file_size":2097153}'
    )) {
        $rejected=$false
        try { [void](ConvertTo-HygieneConfiguration ($badInput | ConvertFrom-Json)) } catch { $rejected=$true }
        Assert-HygieneTest $rejected 'oversized or wrong-typed configuration remains rejected'
    }
    foreach ($scalarConfig in @($true,42,3.5)) {
        $scalarRejected=$false
        try { [void](ConvertTo-HygieneConfiguration $scalarConfig) } catch { $scalarRejected=$_.Exception.Message -eq 'configuration_object_required' }
        Assert-HygieneTest $scalarRejected 'scalar JSON configuration cannot silently expand to default full-drive scan'
    }
    $approval=New-TestApproval
    $approval.path='C:/fixture/./leaf.key'
    $approvals=ConvertTo-HygieneApprovals @($approval)
    Assert-HygieneTest ($approvals.Count -eq 1 -and $approvals[0].path -ceq 'C:\fixture\leaf.key' -and $approvals[0].sha256 -ceq ('ab'*32)) 'baked acceptance normalizes exact path and whole-file hash'
    $expiredApproval=New-TestApproval; $expiredApproval.expires='2020-02-29'
    $expiredApprovals=ConvertTo-HygieneApprovals @($expiredApproval)
    Assert-HygieneTest ($expiredApprovals.Count -eq 1 -and $expiredApprovals[0].expires -eq '2020-02-29') 'collector transports expired real dates for server-side expiry policy'
    $approvalConfigInput=[pscustomobject]@{trusted_sids=@(); approved_files=@($approval)}
    $approvalConfig=ConvertTo-HygieneConfiguration $approvalConfigInput
    $approvalReport=New-HygieneReport $approvalConfig
    $approvalReport.files.Add($mixed)
    $approvalWire=(ConvertTo-HygieneAsciiJson $approvalReport) | ConvertFrom-Json
    Assert-HygieneTest ($approvalWire.approved_files.Count -eq 1 -and $approvalWire.approved_files[0].finding_codes.Count -eq 2 -and $approvalWire.files[0].private_key -eq $true) 'approval report transport never removes private findings'
    $duplicateApproval=New-TestApproval; $duplicateApproval.path='c:\FIXTURE\leaf.key'
    $duplicateRejected=$false
    try { [void](ConvertTo-HygieneApprovals @($approval,$duplicateApproval)) } catch { $duplicateRejected=$true }
    Assert-HygieneTest $duplicateRejected 'same normalized Windows path and SHA cannot have duplicate acceptance entries'
    foreach ($case in @(
        @{name='path'; value='relative.key'},
        @{name='path'; value='\\server\share\leaf.key'},
        @{name='path'; value='C:\fixture\leaf.key:secret'},
        @{name='path'; value='C:\fixture\*.key'},
        @{name='path'; value='C:\fixture\[leaf].key'},
        @{name='path'; value='C:\fixture\..\leaf.key'},
        @{name='path'; value='C:\fixture\'},
        @{name='path'; value='C:\'},
        @{name='sha256'; value='bad'},
        @{name='owner'; value=' '},
        @{name='reason'; value=('x'*513)},
        @{name='reason'; value=('bad'+[char]10+'reason')},
        @{name='expires'; value='2026-02-30'},
        @{name='expires'; value='2027-1-01'},
        @{name='finding_codes'; value=@()},
        @{name='finding_codes'; value=@('unknown_code')},
        @{name='finding_codes'; value=@('key_exposure','key_exposure')},
        @{name='finding_codes'; value='key_exposure'}
    )) {
        $invalidApproval=New-TestApproval
        $invalidApproval.($case.name)=$case.value
        $invalidRejected=$false
        try { [void](ConvertTo-HygieneApprovals @($invalidApproval)) } catch { $invalidRejected=$true }
        Assert-HygieneTest $invalidRejected 'invalid or overbroad acceptance fails closed'
    }
    $unicodeApproval=New-TestApproval
    $unicodeApproval.path='C:\fixture\'+[char]0x0130+'.key'
    $combiningApproval=New-TestApproval
    $combiningApproval.path='C:\fixture\i'+[char]0x0307+'.key'
    $unicodeAccepted=ConvertTo-HygieneApprovals @($unicodeApproval,$combiningApproval)
    Assert-HygieneTest ($unicodeAccepted.Count -eq 2) 'distinct Unicode path spellings never share an approval identity'
    $nonAsciiUpper=New-TestApproval
    $nonAsciiUpper.path='C:\fixture\'+[char]0x00C4+'.key'
    $nonAsciiLower=New-TestApproval
    $nonAsciiLower.path='C:\fixture\'+[char]0x00E4+'.key'
    $nonAsciiExact=ConvertTo-HygieneApprovals @($nonAsciiUpper,$nonAsciiLower)
    Assert-HygieneTest ($nonAsciiExact.Count -eq 2) 'policy identity preserves exact non-ASCII case across Bakery collector and server'
    $legacyApproval=New-TestApproval
    $legacyApproval | Add-Member -NotePropertyName allow_ca_key -NotePropertyValue $true
    $legacyRejected=$false
    try { [void](ConvertTo-HygieneApprovals @($legacyApproval)) } catch { $legacyRejected=$true }
    Assert-HygieneTest $legacyRejected 'baked acceptance rejects legacy blanket approval fields'
    $tooManyRejected=$false
    try { [void](ConvertTo-HygieneApprovals (@($approval)*1001)) } catch { $tooManyRejected=$true }
    Assert-HygieneTest $tooManyRejected 'baked acceptance list retains finite count bound'
    $union=New-HygieneReport $cfg
    $unionCount=0; $unionBytes=0
    $unionPaths=[Collections.Generic.Dictionary[string,object]]::new([StringComparer]::OrdinalIgnoreCase)
    $indexRecord=ConvertFrom-HygieneMaterial $combined 'C:\fixture\same.key' $installed
    $indexRecord.permissions='restricted'
    Add-HygieneCollectedRecord $indexRecord $union ([ref]$unionCount) ([ref]$unionBytes) $unionPaths 'index'
    Assert-HygieneTest ($union.files.Count -eq 1 -and $union.files[0].discovery_sources[0] -eq 'index') 'index-only private finding survives before filesystem scan'
    $sameRecord=ConvertFrom-HygieneMaterial $combined 'c:\FIXTURE\SAME.key' $installed
    $sameRecord.permissions='restricted'
    Add-HygieneCollectedRecord $sameRecord $union ([ref]$unionCount) ([ref]$unionBytes) $unionPaths 'filesystem'
    Assert-HygieneTest ($union.files.Count -eq 1 -and $union.scan.candidate_files -eq 1 -and $union.files[0].discovery_sources.Count -eq 2) 'case-insensitive same-path union merges both sources once'
    $fileOnly=ConvertFrom-HygieneMaterial $combined 'C:\fixture\independent.key' $installed
    $fileOnly.permissions='restricted'
    Add-HygieneCollectedRecord $fileOnly $union ([ref]$unionCount) ([ref]$unionBytes) $unionPaths 'filesystem'
    Assert-HygieneTest ($union.files.Count -eq 2 -and $union.files[1].discovery_sources[0] -eq 'filesystem') 'filesystem-only finding survives and identical key at another path is not deduplicated'
    $changed=ConvertFrom-HygieneMaterial $der 'C:\fixture\SAME.key' $installed
    $changed.permissions='restricted'
    Add-HygieneCollectedRecord $changed $union ([ref]$unionCount) ([ref]$unionBytes) $unionPaths 'filesystem'
    Assert-HygieneTest ($union.files.Count -eq 2 -and $union.files[0].private_key -eq $true -and $union.files[0].encrypted -eq $false -and $null -eq $union.files[0].sha256) 'changed overlap retains original plaintext private risk and invalidates exact approval'
    Assert-HygieneTest ($union.files[0].error -eq 'file_changed_between_sources' -and -not $union.scan.complete) 'contradictory snapshots produce explicit incomplete coverage'
    $failedFirst=New-HygieneFileRecord 'C:\fixture\later-proven.key'
    $failedFirst.sha256=$mixed.sha256; $failedFirst.permissions='restricted'; $failedFirst.error='private_key_parse_failed'
    Add-HygieneCollectedRecord $failedFirst $union ([ref]$unionCount) ([ref]$unionBytes) $unionPaths 'index'
    $provedLater=ConvertFrom-HygieneMaterial $combined 'C:\fixture\later-proven.key' $installed
    $provedLater.permissions='restricted'
    Add-HygieneCollectedRecord $provedLater $union ([ref]$unionCount) ([ref]$unionBytes) $unionPaths 'filesystem'
    Assert-HygieneTest ($unionPaths['C:\fixture\later-proven.key'].private_key -eq $true -and $unionPaths['C:\fixture\later-proven.key'].encrypted -eq $false) 'same hash after earlier parser failure cannot suppress later proven plaintext key'
    Assert-HygieneTest ($unionPaths['C:\fixture\later-proven.key'].key_fingerprints.Count -eq 1 -and $unionPaths['C:\fixture\later-proven.key'].certificates.Count -eq 1) 'later confirmed public correlation facts survive equal-hash merge'
    $exposure=New-HygieneFileRecord 'C:\fixture\later-proven.key'
    $exposure.sha256=$mixed.sha256; $exposure.private_key=$true; $exposure.encrypted=$true
    $exposure.kind='encrypted_private_key'; $exposure.permissions='exposed'; $exposure.writable=$true
    Add-HygieneCollectedRecord $exposure $union ([ref]$unionCount) ([ref]$unionBytes) $unionPaths 'filesystem'
    Assert-HygieneTest ($unionPaths['C:\fixture\later-proven.key'].encrypted -eq $false -and $unionPaths['C:\fixture\later-proven.key'].permissions -eq 'exposed' -and $unionPaths['C:\fixture\later-proven.key'].writable) 'plain restricted plus encrypted exposed keeps both plaintext and exposure findings'
    $lostRead=New-HygieneFileRecord 'C:\fixture\independent.key'
    $lostRead.error='file_read_failed'
    Add-HygieneCollectedRecord $lostRead $union ([ref]$unionCount) ([ref]$unionBytes) $unionPaths 'index'
    Assert-HygieneTest ($null -eq $unionPaths['C:\fixture\independent.key'].sha256 -and $unionPaths['C:\fixture\independent.key'].private_key -eq $true -and $unionPaths['C:\fixture\independent.key'].encrypted -eq $false) 'failed second read removes approval identity without losing proven plaintext'
    $manyFirst=New-HygieneFileRecord 'C:\fixture\many-identities.key'
    $manyFirst.sha256=$mixed.sha256; $manyFirst.private_key=$true; $manyFirst.encrypted=$false
    $manyFirst.kind='private_key'; $manyFirst.permissions='restricted'
    $manyFirst.key_fingerprints=@(1..128 | ForEach-Object { '{0:x64}' -f $_ })
    Add-HygieneCollectedRecord $manyFirst $union ([ref]$unionCount) ([ref]$unionBytes) $unionPaths 'index'
    $manySecond=New-HygieneFileRecord 'C:\fixture\many-identities.key'
    $manySecond.sha256=$mixed.sha256; $manySecond.private_key=$true; $manySecond.encrypted=$false
    $manySecond.kind='private_key'; $manySecond.permissions='restricted'
    $manySecond.key_fingerprints=@(129..256 | ForEach-Object { '{0:x64}' -f $_ })
    Add-HygieneCollectedRecord $manySecond $union ([ref]$unionCount) ([ref]$unionBytes) $unionPaths 'filesystem'
    Assert-HygieneTest ($unionPaths['C:\fixture\many-identities.key'].key_fingerprints.Count -eq 128 -and $unionPaths['C:\fixture\many-identities.key'].private_key -eq $true -and $unionPaths['C:\fixture\many-identities.key'].error -eq 'key_identity_limit') 'union cannot overflow schema key bound and retains positive private evidence'
    Assert-HygieneTest (@($union.scan.errors | Where-Object { $_.code -eq 'key_identity_limit' }).Count -eq 1 -and -not $union.scan.complete) 'bounded key identity truncation remains an explicit coverage failure'
    $certBound=New-HygieneFileRecord 'C:\fixture\certificate-union.cer'
    $certBound.sha256=$public.sha256; $certBound.private_key=$false; $certBound.kind='public_certificate'; $certBound.permissions='restricted'
    $certBound.certificates=@(1..300 | ForEach-Object {
        $copy=[ordered]@{}
        foreach ($name in $public.certificates[0].Keys) { $copy[$name]=$public.certificates[0][$name] }
        $copy.fingerprint='{0:x64}' -f $_
        $copy
    })
    Add-HygieneCollectedRecord $certBound $union ([ref]$unionCount) ([ref]$unionBytes) $unionPaths 'index'
    $certMore=New-HygieneFileRecord 'C:\fixture\certificate-union.cer'
    $certMore.sha256=$public.sha256; $certMore.private_key=$false; $certMore.kind='public_certificate'; $certMore.permissions='restricted'
    $certMore.certificates=@(301..600 | ForEach-Object {
        $copy=[ordered]@{}
        foreach ($name in $public.certificates[0].Keys) { $copy[$name]=$public.certificates[0][$name] }
        $copy.fingerprint='{0:x64}' -f $_
        $copy
    })
    Add-HygieneCollectedRecord $certMore $union ([ref]$unionCount) ([ref]$unionBytes) $unionPaths 'filesystem'
    Assert-HygieneTest ($unionPaths['C:\fixture\certificate-union.cer'].certificates.Count -eq 512 -and $unionPaths['C:\fixture\certificate-union.cer'].error -eq 'certificate_metadata_limit') 'per-file certificate union stays within 512-record wire limit'
    $mergeNumber=0
    foreach ($protection in @($true,$null)) {
        $mergeNumber++
        $mergePath='C:\fixture\unknown-container-merge-'+$mergeNumber+'.key'
        $unknownContainer=New-HygieneFileRecord $mergePath
        $unknownContainer.sha256=$public.sha256; $unknownContainer.permissions='restricted'
        $unknownContainer.kind='container_unknown'; $unknownContainer.error='container_protected_or_invalid'
        Add-HygieneCollectedRecord $unknownContainer $union ([ref]$unionCount) ([ref]$unionBytes) $unionPaths 'index'
        $laterPrivate=New-HygieneFileRecord $mergePath
        $laterPrivate.sha256=$public.sha256; $laterPrivate.permissions='restricted'
        $laterPrivate.private_key=$true; $laterPrivate.encrypted=$protection
        $laterPrivate.kind=if ($protection -eq $true) { 'encrypted_private_key' } else { 'private_key' }
        if ($null -eq $protection) { $laterPrivate.error='private_key_parse_failed' }
        Add-HygieneCollectedRecord $laterPrivate $union ([ref]$unionCount) ([ref]$unionBytes) $unionPaths 'filesystem'
        $mergedPrivate=$unionPaths[$mergePath]
        Assert-HygieneTest ($mergedPrivate.kind -eq 'private_key' -and $mergedPrivate.private_key -eq $true -and $null -eq $mergedPrivate.encrypted -and $null -ne $mergedPrivate.error) 'unknown container plus encrypted or malformed key stays schema-valid private material with unknown protection'
    }
    $hintCfg=Get-HygieneDefaults
    $hintReport=New-HygieneReport $hintCfg
    $disabledHints=Get-HygieneSearchHints $hintCfg $hintReport
    Assert-HygieneTest ($disabledHints.Count -eq 0 -and $hintReport.scan.index.status -eq 'disabled') 'disabled index never queries provider'
    $savedService=Get-Item -Path Function:\Get-Service -ErrorAction SilentlyContinue
    $savedConnection=(Get-Item -Path Function:\New-HygieneSearchConnection).ScriptBlock
    try {
        function Get-Service { param($Name,$ErrorAction) throw 'fixture_service_absent' }
        $hintCfg.use_index_hints=$true
        $unavailableReport=New-HygieneReport $hintCfg
        $absentHints=Get-HygieneSearchHints $hintCfg $unavailableReport
        Assert-HygieneTest ($absentHints.Count -eq 0 -and $unavailableReport.scan.index.status -eq 'unavailable' -and $unavailableReport.scan.error_count -eq 0) 'absent index is informational and leaves full walk authoritative'
        function Get-Service { param($Name,$ErrorAction) return [pscustomobject]@{Status='Running'} }
        $script:HintFakeRow=[pscustomobject]@{EOF=$false; Closed=$false; Position=0; Fields=$null}
        $script:HintFakeFields=[pscustomobject]@{}
        $script:HintFakeFields | Add-Member -MemberType ScriptMethod -Name Item -Value {
            param($Name)
            $values=@('C:\fixture\indexed.key','\\remote\share\ignored.key','C:\fixture\indexed.key')
            return [pscustomobject]@{Value=$values[$script:HintFakeRow.Position]}
        }
        $script:HintFakeRow.Fields=$script:HintFakeFields
        $script:HintFakeRow | Add-Member -MemberType ScriptMethod -Name MoveNext -Value {
            $this.Position++; if ($this.Position -ge 3) { $this.EOF=$true }
        }
        $script:HintFakeRow | Add-Member -MemberType ScriptMethod -Name Close -Value { $this.Closed=$true }
        $script:HintFakeConnection=[pscustomobject]@{Closed=$false; Opened=''; Query=''}
        $script:HintFakeConnection | Add-Member -MemberType ScriptMethod -Name Open -Value { param($Text) $this.Opened=$Text }
        $script:HintFakeConnection | Add-Member -MemberType ScriptMethod -Name Execute -Value { param($Text) $this.Query=$Text; return $script:HintFakeRow }
        $script:HintFakeConnection | Add-Member -MemberType ScriptMethod -Name Close -Value { $this.Closed=$true }
        function New-HygieneSearchConnection { return $script:HintFakeConnection }
        $usedReport=New-HygieneReport $hintCfg
        $indexedHints=Get-HygieneSearchHints $hintCfg $usedReport
        Assert-HygieneTest ($indexedHints.Count -eq 2 -and $usedReport.scan.index.status -eq 'used') 'bounded index adapter rejects UNC rows and retains local candidate paths'
        Assert-HygieneTest ($script:HintFakeConnection.Query -match '^SELECT TOP 2048 ' -and $script:HintFakeConnection.Query -match "SCOPE='file:'") 'static index query has local scope and hard row cap'
        Assert-HygieneTest ($script:HintFakeConnection.Closed -and $script:HintFakeRow.Closed) 'index adapter always releases connection and rows'
        function New-HygieneSearchConnection { throw 'fixture_provider_failed' }
        $failedReport=New-HygieneReport $hintCfg
        $failedHints=Get-HygieneSearchHints $hintCfg $failedReport
        Assert-HygieneTest ($failedHints.Count -eq 0 -and $failedReport.scan.index.status -eq 'failed' -and $failedReport.scan.error_count -eq 0) 'provider failure does not suppress filesystem fallback'
    } finally {
        Set-Item -Path Function:\New-HygieneSearchConnection -Value $savedConnection
        if ($null -ne $savedService) { Set-Item -Path Function:\Get-Service -Value $savedService.ScriptBlock }
        else { Remove-Item -Path Function:\Get-Service -ErrorAction SilentlyContinue }
    }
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
        $missingConfig=Join-Path $temporary 'missing-config.json'
        $defaultMissing=Read-HygieneConfiguration $missingConfig
        Assert-HygieneTest ($defaultMissing.max_seconds -eq 300) 'implicit missing configuration retains documented legacy defaults'
        $explicitMissingRejected=$false
        try { [void](Read-HygieneConfiguration $missingConfig -Required) } catch { $explicitMissingRejected=$true }
        Assert-HygieneTest $explicitMissingRejected 'explicit missing configuration never falls back to all fixed drives'
        Assert-HygieneTest (Test-HygieneHintScope $privatePath @($temporary) @()) 'indexed path inside explicit root accepted'
        Assert-HygieneTest (-not (Test-HygieneHintScope ($temporary+'-outside\key.pem') @($temporary) @())) 'indexed path outside root boundary rejected'
        Assert-HygieneTest (-not (Test-HygieneHintScope $privatePath @($temporary) @($temporary))) 'indexed path cannot bypass exclusion'
        $cfg.excluded_paths=@($temporary)
        $excludedScan=Invoke-CertificateHygieneScan $cfg
        Assert-HygieneTest (-not $excludedScan.scan.complete -and @($excludedScan.scan.errors | Where-Object { $_.code -eq 'empty_effective_scope' }).Count -eq 1) 'excluding every root cannot become complete zero scan'
        $cfg.excluded_paths=@()
        $emptyRoot=Join-Path $temporary 'empty-scope-fixture'
        [void][IO.Directory]::CreateDirectory($emptyRoot)
        $cfg.roots=@($emptyRoot)
        $emptyScan=Invoke-CertificateHygieneScan $cfg
        Assert-HygieneTest ($emptyScan.scan.complete -and $emptyScan.scan.scanned_files -eq 0) 'an actually scanned empty folder remains valid'
        $cfg.roots=@($temporary)
        $nativeHintCfg=Get-HygieneDefaults; $nativeHintCfg.use_index_hints=$true
        $nativeHintReport=New-HygieneReport $nativeHintCfg
        $nativeHints=Get-HygieneSearchHints $nativeHintCfg $nativeHintReport
        Assert-HygieneTest ($nativeHintReport.scan.index.status -in @('used','unavailable','failed') -and $nativeHints.Count -le 2048 -and $nativeHintReport.scan.error_count -eq 0) 'real native WindowsSearch provider or absence remains bounded advisory evidence'
        Write-Output ('Windows Search native provider status: '+$nativeHintReport.scan.index.status)
        $savedHints=(Get-Item -Path Function:\Get-HygieneSearchHints).ScriptBlock
        try {
            $script:HintNativePrivate=$privatePath
            function Get-HygieneSearchHints {
                param($Configuration,$Report)
                $Report.scan.index.provider='windows_search'; $Report.scan.index.status='used'; $Report.scan.index.candidates=2
                return ,@($script:HintNativePrivate,$script:HintNativePrivate.ToUpperInvariant())
            }
            $cfg.use_index_hints=$true
            $independentPath=Join-Path $temporary 'filesystem-only.cer'
            [IO.File]::WriteAllBytes($independentPath,$der)
            $nativeApproval=New-TestApproval
            $nativeApproval.path=$privatePath; $nativeApproval.sha256=$mixed.sha256
            $nativeApproval.expires='2020-01-01'
            $cfg.approved_files=ConvertTo-HygieneApprovals @($nativeApproval)
            $unionScan=Invoke-CertificateHygieneScan $cfg
            $samePath=@($unionScan.files | Where-Object { $_.path -eq $privatePath })
            $independentPathRecords=@($unionScan.files | Where-Object { $_.path -eq $independentPath })
            Assert-HygieneTest ($samePath.Count -eq 1 -and $samePath[0].discovery_sources.Count -eq 2 -and $unionScan.scan.index.inspected -eq 1) 'native scan independently validates indexed and filesystem overlap without duplicate records'
            Assert-HygieneTest ($independentPathRecords.Count -eq 1 -and $independentPathRecords[0].discovery_sources[0] -eq 'filesystem') 'full native traversal finds file absent from index'
            Assert-HygieneTest ($unionScan.approved_files.Count -eq 1 -and $samePath[0].private_key -eq $true) 'native collection reports acceptance metadata without suppressing accepted file'
            $cfg.approved_files=@()
            $cfg.max_files=1
            $indexOnlyScan=Invoke-CertificateHygieneScan $cfg
            Assert-HygieneTest ($indexOnlyScan.scan.limit_reached -and -not $indexOnlyScan.scan.complete -and $indexOnlyScan.files.Count -eq 1 -and $indexOnlyScan.files[0].private_key -eq $true) 'index-only private evidence survives independent filesystem budget exhaustion'
            $cfg.max_files=500000; $cfg.use_index_hints=$false
        } finally { Set-Item -Path Function:\Get-HygieneSearchHints -Value $savedHints }
        $cfg.max_candidates=1
        [IO.File]::WriteAllBytes((Join-Path $temporary 'public.cer'),$der)
        $limited=Invoke-CertificateHygieneScan $cfg
        Assert-HygieneTest ($limited.scan.limit_reached -and -not $limited.scan.complete) 'candidate limit never produces complete success'
        $launcherRoot=Join-Path $temporary 'wrapper smoke'
        [void][IO.Directory]::CreateDirectory($launcherRoot)
        $launcher=Join-Path $launcherRoot 'mk_certificate_hygiene.cmd'
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot '..\src\agents\windows\plugins\mk_certificate_hygiene.cmd') -Destination $launcher
        [IO.File]::WriteAllText((Join-Path $launcherRoot 'mk_certificate_hygiene.ps1'),'Write-Output "certificate-hygiene-wrapper-smoke"; exit 23')
        $wrapperOutput=@(& $launcher)
        $wrapperExit=$LASTEXITCODE
        Assert-HygieneTest ($wrapperExit -eq 23 -and $wrapperOutput -contains 'certificate-hygiene-wrapper-smoke') 'fixed launcher handles spaces and forwards child exit without scanning host'
        $originalProgramData=$env:ProgramData
        try {
            $env:ProgramData=$temporary
            Remove-Item -LiteralPath (Join-Path $launcherRoot 'mk_certificate_hygiene.ps1')
            $missingScriptOutput=@(& $launcher)
            $missingScriptExit=$LASTEXITCODE
            $missingScriptReport=$missingScriptOutput[1] | ConvertFrom-Json
            Assert-HygieneTest ($missingScriptExit -eq 0 -and $missingScriptOutput[0] -eq '<<<certificate_hygiene:sep(0)>>>' -and $missingScriptReport.scan.errors[0].code -eq 'collector_script_unavailable') 'missing collector emits cacheable failure section rather than disappearing'
        } finally { $env:ProgramData=$originalProgramData }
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
