$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Text;
public static class BoundWorkWindow {
    [StructLayout(LayoutKind.Explicit)]
    private struct SessionInfoLevelOne {
        [FieldOffset(0)] public uint SessionId;
        [FieldOffset(4)] public int State;
        [FieldOffset(8)] public int Flags;
        // WTSINFOEX_LEVEL_W contains LARGE_INTEGER members after this prefix.
        [FieldOffset(0)] private long alignment;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct SessionInfoPrefix {
        public uint Level;
        public SessionInfoLevelOne Data;
    }

    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
    [DllImport("user32.dll", CharSet=CharSet.Unicode, ExactSpelling=true)] private static extern int GetWindowTextW(IntPtr hwnd, StringBuilder text, int size);
    [DllImport("user32.dll")] private static extern IntPtr OpenInputDesktop(uint flags, bool inherit, uint access);
    [DllImport("user32.dll")] private static extern bool CloseDesktop(IntPtr desktop);
    [DllImport("user32.dll", CharSet=CharSet.Unicode, ExactSpelling=true)] private static extern bool GetUserObjectInformationW(IntPtr desktop, int index, StringBuilder text, uint size, out uint required);
    [DllImport("kernel32.dll")] private static extern bool ProcessIdToSessionId(uint process, out uint session);
    [DllImport("wtsapi32.dll", CharSet=CharSet.Unicode, ExactSpelling=true)] private static extern bool WTSQuerySessionInformationW(IntPtr server, uint session, int information, out IntPtr buffer, out uint size);
    [DllImport("wtsapi32.dll")] private static extern void WTSFreeMemory(IntPtr buffer);
    [DllImport("dwmapi.dll")] private static extern int DwmGetWindowAttribute(IntPtr hwnd, uint attribute, out uint value, uint size);

    public static bool ActiveDesktop(uint process, uint session) {
        uint ownSession;
        if (session == 0 || !ProcessIdToSessionId(process, out ownSession) || ownSession != session) return false;
        IntPtr status;
        uint size;
        // WTSSessionInfoEx. An interactive Windows 11 lock screen may be on Default.
        if (!WTSQuerySessionInformationW(IntPtr.Zero, session, 25, out status, out size)) return false;
        try {
            if (status == IntPtr.Zero || size < Marshal.SizeOf(typeof(SessionInfoPrefix))) return false;
            var info = (SessionInfoPrefix)Marshal.PtrToStructure(status, typeof(SessionInfoPrefix));
            if (info.Level != 1 || info.Data.SessionId != session || info.Data.State != 0 || info.Data.Flags != 1)
                return false;
        } finally { WTSFreeMemory(status); }
        IntPtr desktop = OpenInputDesktop(0, false, 1);
        if (desktop == IntPtr.Zero) return false;
        try {
            var name = new StringBuilder(256);
            uint required;
            return GetUserObjectInformationW(desktop, 2, name, 512, out required) &&
                string.Equals(name.ToString(), "Default", StringComparison.OrdinalIgnoreCase);
        } finally { CloseDesktop(desktop); }
    }

    public static bool Matches(IntPtr hwnd, string title, uint process, uint session) {
        uint owner, ownerSession;
        var caption = new StringBuilder(512);
        return hwnd != IntPtr.Zero && GetAncestor(hwnd, 2) == hwnd &&
            GetWindowThreadProcessId(hwnd, out owner) != 0 && owner == process &&
            ProcessIdToSessionId(owner, out ownerSession) && ownerSession == session &&
            GetWindowTextW(hwnd, caption, caption.Capacity) > 0 &&
            string.Equals(caption.ToString(), title, StringComparison.Ordinal);
    }

    public static bool Available(IntPtr hwnd) {
        uint flags;
        return IsWindowVisible(hwnd) && DwmGetWindowAttribute(hwnd, 14, out flags, 4) == 0 && flags == 0;
    }
}

public sealed class WorkUiaTypeLibrary : ITypeLibImporterNotifySink {
    [DllImport("oleaut32.dll", CharSet=CharSet.Unicode, ExactSpelling=true)]
    private static extern int LoadTypeLibEx(string file, int kind, out ITypeLib library);

    public void ReportEvent(ImporterEventKind kind, int code, string message) {}
    public Assembly ResolveRef(object library) { return Import(library); }

    private static Assembly Import(object library) {
        // Generate interop types in memory from the installed operating system library.
        var name = Marshal.GetTypeLibName((ITypeLib)library);
        return new TypeLibConverter().ConvertTypeLibToAssembly(library, "FfaWork." + name + ".dll",
            TypeLibImporterFlags.None, new WorkUiaTypeLibrary(), null, null, name, null);
    }

    public static Assembly Load() {
        ITypeLib library;
        Marshal.ThrowExceptionForHR(LoadTypeLibEx(Path.Combine(Environment.SystemDirectory,
            "UIAutomationCore.dll"), 2, out library));
        return Import(library);
    }
}

public sealed class BoundSemanticActions {
    private readonly Assembly library = WorkUiaTypeLibrary.Load();
    private readonly object client;
    private readonly Type automation;
    private readonly Type element;

    public BoundSemanticActions() {
        automation = TypeOf("IUIAutomation2");
        element = TypeOf("IUIAutomationElement");
        client = Activator.CreateInstance(TypeOf("CUIAutomation8Class"));
        // This client otherwise focuses elements before Invoke and SetValue.
        var focus = automation.GetProperty("AutoSetFocus");
        focus.SetValue(client, 0, null);
        if (Convert.ToInt32(focus.GetValue(client, null)) != 0)
            throw new InvalidOperationException("Could not disable UI Automation auto-focus.");
    }

    private Type TypeOf(string type) {
        return library.GetType("UIAutomationClient." + type, true);
    }

    private static object Call(Type type, object value, string member, params object[] args) {
        return type.GetMethod(member).Invoke(value, args);
    }

    private static object Read(Type type, object value, string member) {
        return type.GetProperty(member).GetValue(value, null);
    }

    public object FindControl(IntPtr hwnd, int process, string id) {
        var root = Call(automation, client, "ElementFromHandle", hwnd);
        if (root == null || Convert.ToInt32(Read(element, root, "CurrentProcessId")) != process) return null;
        // UIA_AutomationIdPropertyId and TreeScope_Descendants.
        var selector = Call(automation, client, "CreatePropertyCondition", 30011, id);
        var scope = Enum.ToObject(TypeOf("TreeScope"), 4);
        var items = Call(element, root, "FindAll", scope, selector);
        var array = TypeOf("IUIAutomationElementArray");
        int count = Convert.ToInt32(Read(array, items, "Length"));
        object found = null;
        for (int index = 0; index < count; index++) {
            var candidate = Call(array, items, "GetElement", index);
            if (Convert.ToInt32(Read(element, candidate, "CurrentProcessId")) != process ||
                !string.Equals((string)Read(element, candidate, "CurrentAutomationId"), id, StringComparison.Ordinal) ||
                Convert.ToInt32(Read(element, candidate, "CurrentIsPassword")) != 0 ||
                Convert.ToInt32(Read(element, candidate, "CurrentIsOffscreen")) != 0 ||
                Convert.ToInt32(Read(element, candidate, "CurrentIsEnabled")) == 0) continue;
            if (found != null) return null;
            found = candidate;
        }
        return found;
    }

    public bool SameControl(object first, object second) {
        return second != null && Convert.ToInt32(Call(automation, client, "CompareElements", first, second)) != 0;
    }

    public bool Execute(object control, string action, string value) {
        // Windows UI Automation pattern identifiers: Invoke, Value, Scroll.
        int id = action == "click" ? 10000 : action == "type" ? 10002 : 10004;
        var handler = Call(element, control, "GetCurrentPattern", id);
        if (handler == null) return false;
        if (action == "click") {
            Call(TypeOf("IUIAutomationInvokePattern"), handler, "Invoke");
        } else if (action == "type") {
            var type = TypeOf("IUIAutomationValuePattern");
            if (Convert.ToInt32(Read(type, handler, "CurrentIsReadOnly")) != 0) return false;
            Call(type, handler, "SetValue", value);
        } else {
            var type = TypeOf("IUIAutomationScrollPattern");
            if (Convert.ToInt32(Read(type, handler, "CurrentVerticallyScrollable")) == 0) return false;
            var amount = TypeOf("ScrollAmount");
            Call(type, handler, "Scroll", Enum.ToObject(amount, 2), Enum.ToObject(amount, value == "up" ? 1 : 4));
        }
        return true;
    }
}
'@
$request = [Console]::In.ReadToEnd() | ConvertFrom-Json
$handle = [IntPtr][long]$request.handle
function Assert-Bound {
    param([switch]$AfterAction)
    if (![BoundWorkWindow]::ActiveDesktop($PID, $request.session_id)) {
        if ($AfterAction) { exit 7 }; exit 4
    }
    if (![BoundWorkWindow]::Matches($handle, $request.title, $request.process_id, $request.session_id)) {
        if ($AfterAction) { exit 7 }; exit 3
    }
    $process = Get-Process -Id $request.process_id -ErrorAction SilentlyContinue
    if (!$process -or $process.StartTime.ToFileTimeUtc() -ne [long]$request.start_time) {
        if ($AfterAction) { exit 7 }; exit 3
    }
    if (![BoundWorkWindow]::Available($handle)) {
        if ($AfterAction) { exit 7 }; exit 5
    }
}
Assert-Bound
if ($request.action -eq 'observe') {
    $root = [Windows.Automation.AutomationElement]::FromHandle($handle)
    if ($root.Current.ProcessId -ne $request.process_id) { exit 3 }
    $all = $root.FindAll([Windows.Automation.TreeScope]::Descendants, [Windows.Automation.Condition]::TrueCondition)
    $found = @()
    foreach ($element in $all) {
        $info = $element.Current
        if ($info.ProcessId -ne $request.process_id -or $info.IsPassword -or $info.IsOffscreen -or
            [string]::IsNullOrWhiteSpace($info.AutomationId)) { continue }
        $found += @{id=$info.AutomationId; name=$info.Name.Substring(0,[Math]::Min($info.Name.Length,180)); role=$info.ControlType.ProgrammaticName}
        if ($found.Count -ge 40) { break }
    }
    Assert-Bound
    @{elements=$found} | ConvertTo-Json -Compress -Depth 3
    exit 0
}
if ($request.action -notin @('click', 'type', 'scroll')) { exit 3 }
try { $client = New-Object BoundSemanticActions } catch { exit 6 }
$target = $client.FindControl($handle, $request.process_id, $request.id)
if (!$target) { exit 3 }
Assert-Bound
$current = $client.FindControl($handle, $request.process_id, $request.id)
if (!$client.SameControl($target, $current)) { exit 3 }
Assert-Bound
$value = if ($request.action -eq 'scroll') { [string]$request.direction } else { [string]$request.text }
if (!$client.Execute($current, $request.action, $value)) { exit 6 }
Assert-Bound -AfterAction
@{executed=$true; action=$request.action} | ConvertTo-Json -Compress
