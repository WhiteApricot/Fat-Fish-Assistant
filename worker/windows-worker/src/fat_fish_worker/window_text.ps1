# Only return visible text ranges of a single, bound document/editor.
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes,WindowsBase
$request = [Console]::In.ReadToEnd() | ConvertFrom-Json
$handle = [IntPtr][long]$request.handle
$root = [Windows.Automation.AutomationElement]::FromHandle($handle)
$walker = [Windows.Automation.TreeWalker]::ControlViewWalker
$type = [Windows.Automation.ControlType]

function Assert-Window {
    $info = $root.Current
    if ($info.ProcessId -ne $request.process_id -or $info.NativeWindowHandle -ne $handle.ToInt64() -or
        $info.IsOffscreen -or $info.IsPassword -or $info.BoundingRectangle.IsEmpty) { exit 3 }
    if ($request.start_time) {
        $app = Get-Process -Id $request.process_id
        if ($app.StartTime.ToFileTimeUtc() -ne [long]$request.start_time) { exit 3 }
    }
}

function Test-VisibleEditor($item) {
    $current = $item
    for ($depth = 0; $depth -lt 32 -and $current; $depth++) {
        if ([Windows.Automation.Automation]::Compare($current, $root)) { return $true }
        $info = $current.Current
        if ($info.ProcessId -ne $request.process_id -or $info.IsOffscreen -or $info.IsPassword -or
            $info.ControlType -in @($type::Menu, $type::MenuBar, $type::ToolBar, $type::TitleBar,
                                    $type::StatusBar, $type::Window, $type::TabItem)) { return $false }
        $current = $walker.GetParent($current)
    }
    return $false
}

Assert-Window
$area = $root.Current.BoundingRectangle
$doc = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::ControlTypeProperty, $type::Document)
$edit = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::ControlTypeProperty, $type::Edit)
$where = [Windows.Automation.OrCondition]::new($doc, $edit)
$all = $root.FindAll([Windows.Automation.TreeScope]::Descendants, $where)
$chosen = $null
$best = 0
foreach ($item in $all | Select-Object -First 48) {
    $info = $item.Current
    $bounds = $info.BoundingRectangle
    if ($bounds.IsEmpty -or !$area.IntersectsWith($bounds) -or !(Test-VisibleEditor $item)) { continue }
    $score = $bounds.Width * $bounds.Height
    if ($score -lt $area.Width * $area.Height * 0.08 -or $score -le $best) { continue }
    $pattern = $null
    if (!$item.TryGetCurrentPattern([Windows.Automation.TextPattern]::Pattern, [ref]$pattern)) { continue }
    $best = $score
    $chosen = $item
    $provider = $pattern
}
if (!$chosen) { exit 2 }
$protected = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::IsPasswordProperty, $true)
if ($chosen.FindFirst([Windows.Automation.TreeScope]::Descendants, $protected)) { exit 2 }
$bounds = $chosen.Current.BoundingRectangle
$lines = [Collections.Generic.List[string]]::new()
foreach ($range in $provider.GetVisibleRanges()) {
    if (!(Test-VisibleEditor $chosen)) { exit 3 }
    $rects = $range.GetBoundingRectangles()
    if (!$rects.Count) { continue }
    foreach ($rect in $rects) {
        if ($rect.IsEmpty -or !$bounds.IntersectsWith($rect) -or !$area.IntersectsWith($rect)) { exit 2 }
    }
    foreach ($line in ($range.GetText(1440) -split '\r\n|\n|\r')) {
        if (![string]::IsNullOrWhiteSpace($line)) {
            $lines.Add($line.Substring(0, [Math]::Min(120, $line.Length)))
            if ($lines.Count -ge 12) { break }
        }
    }
    if ($lines.Count -ge 12) { break }
}
Assert-Window
if (!(Test-VisibleEditor $chosen) -or $chosen.Current.BoundingRectangle -ne $bounds) { exit 3 }
ConvertTo-Json -InputObject $lines.ToArray() -Compress
