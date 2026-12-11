function Protect-FfaWindowsArgument([string]$Value) {
 $escaped=[regex]::Replace($Value,'(\\*)"','$1$1\"')
 $escaped=[regex]::Replace($escaped,'(\\+)$','$1$1')
 return '"'+$escaped+'"'
}

function Invoke-FfaManagedProcess {
 param([string]$Executable,[string[]]$Arguments,[hashtable]$Payload,
       [scriptblock]$OnErrorLine,[scriptblock]$OnPoll,[switch]$RedirectInput,[switch]$TransferProgress)

 $start=New-Object Diagnostics.ProcessStartInfo
 $start.FileName=$Executable
 $start.Arguments=($Arguments | Where-Object {$null -ne $_} | ForEach-Object {Protect-FfaWindowsArgument $_}) -join ' '
 $start.UseShellExecute=$false;$start.CreateNoWindow=$true;$start.WindowStyle='Hidden'
 $start.RedirectStandardInput=$RedirectInput.IsPresent
 $start.RedirectStandardOutput=$true;$start.RedirectStandardError=$true
 $start.StandardOutputEncoding=New-Object Text.UTF8Encoding($false)
 $start.StandardErrorEncoding=New-Object Text.UTF8Encoding($false)
 if($TransferProgress){$start.EnvironmentVariables['FFA_TRANSFER_PROGRESS']='1'}
 $process=New-Object Diagnostics.Process
 $process.StartInfo=$start
 try{
  [void]$process.Start()
  $stdout=$process.StandardOutput.ReadToEndAsync()
  $stderr=$process.StandardError.ReadLineAsync()
  if($RedirectInput){
   if($null -ne $Payload){
    $json=$Payload|ConvertTo-Json -Compress
    $json=[regex]::Replace($json,'[^\x00-\x7F]',[Text.RegularExpressions.MatchEvaluator]{param($m) '\u{0:x4}' -f [int][char]$m.Value[0]})
    $process.StandardInput.WriteLine($json)
   }
   $process.StandardInput.Close()
  }
  while(-not $process.HasExited -or $null -ne $stderr){
   if($OnPoll){& $OnPoll | Out-Null}
   if($null -ne $stderr -and $stderr.IsCompleted){
    $line=$stderr.GetAwaiter().GetResult()
    if($null -eq $line){$stderr=$null}
    else{
     if($OnErrorLine){& $OnErrorLine $line | Out-Null}
     $stderr=$process.StandardError.ReadLineAsync()
    }
   }else{Start-Sleep -Milliseconds 100}
  }
  $process.WaitForExit()
  return @{Output=$stdout.GetAwaiter().GetResult(); ExitCode=$process.ExitCode}
 } finally {$process.Dispose()}
}
