# The parent owns the credential and transport. This view sees only the device projection.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework, System.Windows.Forms, System.Drawing
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$reader = [IO.StreamReader]::new([Console]::OpenStandardInput(), [Text.Encoding]::ASCII)
[xml]$layout = @'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
 Title="肥鱼助手 · Work" Width="730" Height="750" MinWidth="510" MinHeight="460"
 WindowStartupLocation="CenterScreen" Background="#F3F5F8" Foreground="#142D48" FontSize="14"
 FontFamily="Segoe UI, Microsoft YaHei UI" UseLayoutRounding="True">
 <Window.Resources>
  <Style TargetType="Button"><Setter Property="Padding" Value="15,6"/><Setter Property="Background" Value="White"/>
   <Setter Property="BorderBrush" Value="#C5D1DE"/><Setter Property="MinHeight" Value="34"/></Style>
  <Style TargetType="TextBox"><Setter Property="Padding" Value="9,6"/><Setter Property="BorderBrush" Value="#BECDDB"/></Style>
  <Style TargetType="CheckBox"><Setter Property="MinHeight" Value="42"/><Setter Property="VerticalContentAlignment" Value="Center"/>
   <Setter Property="Template"><Setter.Value><ControlTemplate TargetType="CheckBox">
    <DockPanel Background="Transparent" Margin="14,0">
     <Border Name="Track" DockPanel.Dock="Right" Width="40" Height="21" CornerRadius="11" Background="#E8EDF2" BorderThickness="1" BorderBrush="#697D91">
      <Ellipse Name="Dot" Height="13" Width="13" Margin="3,0" HorizontalAlignment="Left" Fill="#526377"/>
     </Border>
     <TextBlock Name="TagText" DockPanel.Dock="Right" Margin="12,0" Foreground="#4A6076" Text="关闭" VerticalAlignment="Center"/>
     <ContentPresenter VerticalAlignment="Center"/>
    </DockPanel>
    <ControlTemplate.Triggers>
     <Trigger Property="IsChecked" Value="True"><Setter TargetName="Track" Property="Background" Value="#136BC1"/>
      <Setter TargetName="Track" Property="BorderBrush" Value="#136BC1"/><Setter TargetName="Dot" Property="HorizontalAlignment" Value="Right"/>
      <Setter TargetName="Dot" Property="Fill" Value="White"/><Setter TargetName="TagText" Property="Text" Value="开启"/></Trigger>
     <Trigger Property="IsEnabled" Value="False"><Setter TargetName="TagText" Property="Text" Value="不可用"/>
      <Setter Property="Foreground" Value="#6B7886"/><Setter TargetName="Track" Property="Opacity" Value="0.4"/></Trigger>
     <Trigger Property="IsKeyboardFocused" Value="True"><Setter TargetName="Track" Property="BorderBrush" Value="#092347"/><Setter TargetName="Track" Property="BorderThickness" Value="2"/></Trigger>
    </ControlTemplate.Triggers>
   </ControlTemplate></Setter.Value></Setter>
  </Style>
 </Window.Resources>
 <DockPanel Margin="24,20">
  <StackPanel DockPanel.Dock="Top">
   <Button Name="Pause" HorizontalAlignment="Right" Margin="0,2,0,-38">暂停接单</Button>
   <TextBlock FontSize="24" FontWeight="SemiBold" HorizontalAlignment="Left">Work 设备设置</TextBlock>
   <TextBlock Name="Status" Margin="0,6,0,14" Foreground="#415973" TextWrapping="Wrap"/>
  </StackPanel>
  <TextBlock DockPanel.Dock="Bottom" Name="Notice" TextWrapping="Wrap" Margin="0,12,0,0" Foreground="#325479">关闭窗口后仍在托盘运行。右键托盘图标可退出。</TextBlock>
  <ScrollViewer VerticalScrollBarVisibility="Auto" HorizontalScrollBarVisibility="Disabled">
   <StackPanel Margin="0,0,10,0">
    <Border Background="White" Padding="16" CornerRadius="8" BorderBrush="#DCE3EB" BorderThickness="1">
     <StackPanel>
      <TextBlock FontSize="16" FontWeight="SemiBold" Margin="0,0,0,10">连接到实例</TextBlock>
      <DockPanel>
       <Button Name="Apply" DockPanel.Dock="Right" Background="#106AC0" BorderBrush="#106AC0" Foreground="White" Margin="12,0,0,0">保存并重连</Button>
       <ComboBox Name="Mode" VerticalContentAlignment="Center" Padding="10,5" AutomationProperties.Name="连接方式">
        <ComboBoxItem>此电脑上的实例</ComboBoxItem>
        <ComboBoxItem>远程实例 · 由 Work 建立 SSH 隧道</ComboBoxItem>
        <ComboBoxItem>远程实例 · 使用已有隧道</ComboBoxItem>
       </ComboBox>
      </DockPanel>
      <Grid Margin="0,10,0,0" Name="Remote">
       <Grid.ColumnDefinitions><ColumnDefinition/><ColumnDefinition/></Grid.ColumnDefinitions>
       <StackPanel Margin="0,0,10,0"><TextBlock Margin="0,0,0,5">本地转发端口</TextBlock><TextBox Name="Port" MaxLength="5" AutomationProperties.Name="本地转发端口"/></StackPanel>
       <StackPanel Grid.Column="1" Name="Host"><TextBlock Margin="0,0,0,5">OpenSSH 配置别名</TextBlock><TextBox Name="Alias" MaxLength="128" AutomationProperties.Name="OpenSSH 配置别名"/></StackPanel>
      </Grid>
      <TextBlock Name="Hint" Margin="0,10,0,0" Foreground="#4B6279" TextWrapping="Wrap"/>
     </StackPanel>
    </Border>
    <TextBlock FontSize="18" FontWeight="SemiBold" Margin="0,20,0,5">功能权限</TextBlock>
    <TextBlock TextWrapping="Wrap" Foreground="#4B6279">与已连接的管理面板双向同步。不可用时，请检查上级开关和本机配置。</TextBlock>
    <StackPanel Name="Groups"/>
   </StackPanel>
  </ScrollViewer>
 </DockPanel>
</Window>
'@
$window = [Windows.Markup.XamlReader]::Load([Xml.XmlNodeReader]::new($layout))
foreach ($name in 'Pause','Status','Mode','Apply','Remote','Host','Port','Alias','Hint','Groups','Notice') {
    Set-Variable -Name ("ui"+$name) -Value $window.FindName($name)
}
$tray = [Windows.Forms.NotifyIcon]::new()
$icoPath = Join-Path $PSScriptRoot 'FatFish.ico'
$tray.Icon = [Drawing.Icon]::new($icoPath)
$window.Icon = [Windows.Media.Imaging.BitmapFrame]::Create([Uri]::new($icoPath))
$tray.Text = '肥鱼助手 · Work'
$tray.ContextMenuStrip = [Windows.Forms.ContextMenuStrip]::new()
$script:closing = $false
$script:current = $null
$script:checks = @{}
$script:connectionId = ''
function Send-WorkSetting($data) {
    [Console]::WriteLine(($data | ConvertTo-Json -Depth 4 -Compress))
    [Console]::Out.Flush()
}
function Show-WorkWindow {
    $window.Show()
    $window.WindowState = 'Normal'
    [void]$window.Activate()
}
function Update-WorkHelp {
    $uiRemote.Visibility = if ($uiMode.SelectedIndex -gt 0) {'Visible'} else {'Collapsed'}
    $uiHost.Visibility = if ($uiMode.SelectedIndex -eq 1) {'Visible'} else {'Collapsed'}
    $portNumber = $script:current.remotePort
    $uiHint.Text = switch ($uiMode.SelectedIndex) {
        0 {"使用此设备已配对的本机端口 $portNumber。更换实例时请使用对应的配对配置。"}
        1 {"使用已验证主机身份的 OpenSSH 配置，并启用免交互登录。转发到远程回环端口 $portNumber。"}
        2 {"请先将本地端口转发到远程实例的 127.0.0.1:$portNumber。隧道由你自行维护。"}
    }
}
function Switch-WorkPause {
    if ($script:current.paused) {Send-WorkSetting @{action='resume'}} else {Send-WorkSetting @{action='pause'}}
}
$uiMode.Add_SelectionChanged({Update-WorkHelp})
$uiPause.Add_Click({Switch-WorkPause})
$uiApply.Add_Click({
    $localPort = 0
    $modeValue = @('local','ssh','forward')[$uiMode.SelectedIndex]
    if ($modeValue -eq 'local') {$localPort = $script:current.remotePort}
    elseif (![int]::TryParse($uiPort.Text, [ref]$localPort) -or $localPort -lt 1024 -or $localPort -gt 65535) {
        $uiNotice.Text = '请填写 1024 至 65535 的本地端口。'
        return
    }
    Send-WorkSetting @{action='connection';mode=$modeValue;port=$localPort;alias=$uiAlias.Text.Trim()}
})
function Update-WorkView($data) {
    $script:current = $data
    $connected = if ($data.connected) {'已连接'} else {'等待连接'}
    $taking = if ($data.paused) {'已暂停'} elseif ($data.connected) {'正在接单'} else {'请检查实例与隧道'}
    $uiStatus.Text = "$($data.device)    ·    $connected    ·    $taking"
    $uiPause.Content = if ($data.paused) {'继续接单'} else {'暂停接单'}
    $menuPause.Text = $uiPause.Content
    $tray.Text = "肥鱼助手 · Work · $connected"
    if ($data.message) {$uiNotice.Text = $data.message}
    $nextId = $data.connection | ConvertTo-Json -Compress
    if ($script:connectionId -ne $nextId) {
        $script:connectionId = $nextId
        $uiMode.SelectedIndex = [array]::IndexOf(@('local','ssh','forward'), $data.connection.mode)
        $uiPort.Text = [string]$data.connection.port
        $uiAlias.Text = $data.connection.alias
        Update-WorkHelp
    }
    foreach ($item in $data.features) {
        if (!$script:checks.ContainsKey($item.key)) {
            if ($item.group -ne $script:groupName) {
                $script:groupName = $item.group
                $title = [Windows.Controls.TextBlock]::new()
                $title.Text = $item.group
                $title.FontWeight = 'SemiBold'
                $title.Margin = '0,15,0,7'
                [void]$uiGroups.Children.Add($title)
                $card = [Windows.Controls.Border]::new()
                $card.Background = 'White'
                $card.CornerRadius = '8'
                $card.BorderThickness = '1'
                $card.BorderBrush = '#DCE3EB'
                $script:rows = [Windows.Controls.StackPanel]::new()
                $card.Child = $script:rows
                [void]$uiGroups.Children.Add($card)
            }
            $box = [Windows.Controls.CheckBox]::new()
            $box.Content = $item.label
            $box.Tag = $item.key
            $box.Add_Click({
                param($sender, $eventArgs)
                $enabled = $sender.IsChecked
                $sender.IsChecked = !$enabled
                Send-WorkSetting @{action='feature';key=$sender.Tag;enabled=$enabled;revision=$script:current.revision}
            })
            $script:checks[$item.key] = $box
            [void]$script:rows.Children.Add($box)
        }
        $box = $script:checks[$item.key]
        $box.IsChecked = $item.enabled
        $box.IsEnabled = $item.available
    }
    if ($data.show) {Show-WorkWindow}
}
$tray.Add_DoubleClick({Show-WorkWindow})
$tray.ContextMenuStrip.Items.Add('设备设置').Add_Click({Show-WorkWindow})
$menuPause = $tray.ContextMenuStrip.Items.Add('暂停接单')
$menuPause.Add_Click({Switch-WorkPause})
$tray.ContextMenuStrip.Items.Add('退出 Work').Add_Click({
    if ([Windows.MessageBox]::Show('退出将停止接单并中断正在执行的任务，确定退出？','肥鱼助手 · Work','OKCancel','Question') -eq 'OK') {
        Send-WorkSetting @{action='shutdown'}
    }
})
$window.Add_Closing({param($sender,$eventArgs)
    if (!$script:closing) {$eventArgs.Cancel=$true; $window.Hide()}
})
$timer = [Windows.Threading.DispatcherTimer]::new()
$timer.Interval = [TimeSpan]::FromMilliseconds(160)
$script:pending = $reader.ReadLineAsync()
$timer.Add_Tick({
    if (!$script:pending.IsCompleted) {return}
    $line = $script:pending.GetAwaiter().GetResult()
    if ($null -eq $line) {
        $timer.Stop()
        $script:closing = $true
        $window.Close()
        [Windows.Threading.Dispatcher]::CurrentDispatcher.BeginInvokeShutdown('Background')
        return
    }
    $script:pending = $reader.ReadLineAsync()
    Update-WorkView ($line | ConvertFrom-Json)
})
try {
    $tray.Visible = $true
    $timer.Start()
    [Windows.Threading.Dispatcher]::Run()
} finally {
    $timer.Stop()
    $tray.Icon.Dispose()
    $tray.Dispose()
    $reader.Dispose()
}
