param([ValidateRange(1,65535)][int]$Port, [Parameter(Mandatory)][string]$BrowserPath)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
$secret = [Console]::In.ReadToEnd()
if (-not $secret -or $secret.Length -gt 256) { exit 1 }
$root = [Windows.Automation.AutomationElement]::RootElement
$scope = [Windows.Automation.TreeScope]
$control = [Windows.Automation.ControlType]
$any = [Windows.Automation.Condition]::TrueCondition
$value = [Windows.Automation.ValuePattern]::Pattern
$invoke = [Windows.Automation.InvokePattern]::Pattern
$base = [uri]("http://127.0.0.1:$Port/")
try {
 for ($attempt=0; $attempt -lt 18; $attempt++) {
  $windows = $root.FindAll($scope::Children,$any) | Where-Object {
   $_.Current.Name -match 'SnowLuma' -and (Get-Process -Id $_.Current.ProcessId -ErrorAction SilentlyContinue).Path -eq $BrowserPath
  }
  foreach ($window in $windows) {
   $docs = $window.FindAll($scope::Descendants,$any) | Where-Object {
    $_.Current.ControlType -eq $control::Document -and $_.Current.Name -match '^SnowLuma' -and -not $_.Current.IsOffscreen
   }
   foreach ($doc in $docs) {
    try {
     $address = [string]$doc.GetCurrentPattern($value).Current.Value
     if ($address -match '^127\.0\.0\.1:[0-9]+(?:/|$)') { $address = 'http://' + $address }
     $uri = [uri]$address
     if (-not $uri.IsAbsoluteUri -or $uri.Scheme -ne 'http' -or $uri.Host -ne '127.0.0.1' -or
         $uri.Port -ne $base.Port -or $uri.UserInfo) { continue }
     if ($doc.Current.ProcessId -ne $window.Current.ProcessId) { continue }
     $items = $doc.FindAll($scope::Descendants,$any)
     if ($items | Where-Object {
      $_.Current.Name -match '^(登出|退出登录|Log out|Sign out)$'
     }) { exit 0 }
     $fields = @($items | Where-Object {
      $_.Current.ControlType -eq $control::Edit -and $_.Current.IsPassword -and $_.Current.IsEnabled -and -not $_.Current.IsOffscreen
     })
     $buttons = @($items | Where-Object {
      $_.Current.ControlType -eq $control::Button -and $_.Current.Name.Trim() -match '^(登录|登錄|登入|进入控制台|進入控制台|登[录錄]控制台|Log in|Sign in)$' -and -not $_.Current.IsOffscreen
     })
     if ($fields.Count -ne 1 -or $buttons.Count -ne 1) { continue }
     $fields[0].GetCurrentPattern($value).SetValue($secret)
     Start-Sleep -Milliseconds 180
     if ($buttons[0].Current.IsEnabled) { $buttons[0].GetCurrentPattern($invoke).Invoke() }
     exit 0
    } catch [Windows.Automation.ElementNotAvailableException] { continue }
   }
  }
  Start-Sleep -Milliseconds 400
 }
} finally { $secret = $null }
