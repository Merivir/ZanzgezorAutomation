# ---- CONFIG ----
# FROM_EMAIL / TO_EMAIL / SMTP_APP_PASSWORD must be set as environment variables
# before running this script. Do not hardcode credentials here.
$FromEmail = $env:JMETER_MAIL_FROM
$ToEmail   = $env:JMETER_MAIL_TO
$SmtpServer = "smtp.gmail.com"
$Port = 587
$AppPassword = $env:JMETER_MAIL_APP_PASSWORD
$BaseOut = Join-Path $PSScriptRoot "..\results"

if (-not $FromEmail -or -not $ToEmail -or -not $AppPassword) {
    throw "Set JMETER_MAIL_FROM, JMETER_MAIL_TO and JMETER_MAIL_APP_PASSWORD env vars before running this script."
}
# ----------------

$LogFile = Join-Path $BaseOut "send_mail_log.txt"
"===== $(Get-Date) =====" | Out-File -Append $LogFile

try {
    $LastRunFile = Join-Path $BaseOut "last_run.txt"
    if (!(Test-Path $LastRunFile)) { throw "last_run.txt not found at $LastRunFile" }

    $RunDir = (Get-Content $LastRunFile -Raw).Trim()
    "RunDir=$RunDir" | Out-File -Append $LogFile

    $Jtl = Join-Path $RunDir "results.jtl"
    $ReportDir = Join-Path $RunDir "html"
    $ZipPath = Join-Path $RunDir "html_report.zip"

    if (!(Test-Path $Jtl)) { throw "results.jtl not found: $Jtl" }
    if (!(Test-Path $ReportDir)) { throw "html report folder not found: $ReportDir" }

    if (Test-Path $ZipPath) { Remove-Item $ZipPath -Force }
    Compress-Archive -Path "$ReportDir\*" -DestinationPath $ZipPath

    $Subject = "JMeter Results: $(Split-Path $RunDir -Leaf)"
    $Body = "Test finished.`nRun folder:`n$RunDir"

    $SecurePass = ConvertTo-SecureString $AppPassword -AsPlainText -Force
    $Cred = New-Object System.Management.Automation.PSCredential ($FromEmail, $SecurePass)

    Send-MailMessage `
      -From $FromEmail `
      -To $ToEmail `
      -Subject $Subject `
      -Body $Body `
      -SmtpServer $SmtpServer `
      -Port $Port `
      -UseSsl `
      -Credential $Cred `
      -Attachments $Jtl

    "MAIL SENT OK" | Out-File -Append $LogFile
}
catch {
    ("MAIL FAILED: " + $_.Exception.Message) | Out-File -Append $LogFile
    throw
}
