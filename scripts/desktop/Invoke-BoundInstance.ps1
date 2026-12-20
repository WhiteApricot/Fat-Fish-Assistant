# Both DSH and the standalone panel use the same local control configuration.
function Invoke-FfaBoundInstance([string]$Path,[string]$Action){
 if($Path -notmatch '^[a-z]:[\\/]'){throw '请提供本机控制配置文件的绝对路径。'}
 $settings=Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json
 if($settings.directory -notmatch '^[a-z]:[\\/]' -or $settings.python -notmatch '^[a-z]:[\\/]'){
  throw '控制配置需要 directory 和 python 的本机绝对路径。'
 }
 $directory=Get-Item -LiteralPath $settings.directory -ErrorAction Stop
 $python=Get-Item -LiteralPath $settings.python -ErrorAction Stop
 if(-not $directory.PSIsContainer -or $directory.Name -ne 'ffa-dsh-bili-settings' -or
    $directory.Parent.Name -ne 'private' -or $python.Name -ne 'python.exe' -or $python.PSIsContainer){
  throw '请核对设置目录和受管 Python。'
 }
 $instance=$directory.Parent.Parent.FullName
 if(-not (Test-Path -LiteralPath (Join-Path $instance 'instance.json') -PathType Leaf)){
  throw '未找到此设置目录对应的肥鱼助手实例。'
 }
 $controls=Join-Path $project 'fat_fish_management/desktop_controls.py'
 $arguments=@('-I','-B','-X','utf8',$controls,$Action.ToLowerInvariant(),'--instance',$instance)
 if($Action -in @('Start','Stop','Restart')){
  if($Action -ne 'Stop' -and $null -ne $settings.llbotPort){
   $port=[int]$settings.llbotPort
   if($port -lt 1 -or $port -gt 65535){throw 'LLBot 端口无效。'}
   $arguments+=@('--llbot-port',"$port")
  }
  if($settings.llbotRoot){
   if($settings.llbotRoot -notmatch '^[a-z]:[\\/]'){throw 'LLBot 安装目录需要绝对路径。'}
   $arguments+=@('--llbot-root',$settings.llbotRoot)
  }
 }
 Write-Host ('肥鱼助手实例：'+$instance)
 $result=Invoke-FfaManagedProcess $python.FullName $arguments
 if($result.Output -match 'DESKTOP_RESULT:dashboard_port'){throw 'AstrBot 管理端口不可用，请检查占用和保留端口。'}
 if($result.ExitCode -ne 0){throw '操作失败，请检查实例日志、运行环境和发行版本。'}
 if($Action -eq 'Stop'){
  Write-Host '肥鱼助手核心已停止。'
 }elseif($result.Output -match 'DESKTOP_RESULT:llbot_'){
  Write-Warning '核心已启动，QQ 连接还需检查。请打开 LLBot 确认登录和连接状态。'
  if(-not [Console]::IsInputRedirected){[void](Read-Host '按回车关闭')}
 }else{Write-Host '肥鱼助手核心已启动。'}
}
