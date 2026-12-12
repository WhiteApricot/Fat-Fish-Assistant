param([switch]$ValidateOnly)
$ErrorActionPreference = 'Stop'

Add-Type -Language CSharp -TypeDefinition @'
using System;
using System.IO;
using System.Runtime.InteropServices;

public static class WorkerTaskDialog
{
    private const int FirstButton = 100;
    private const int Closing = 0x0010;
    private const uint Timer = 4;
    private const uint Created = 0;
    private const uint NoActivation = 0x0010 | 0x0200;

    [StructLayout(LayoutKind.Sequential, Pack = 1, CharSet = CharSet.Unicode)]
    private struct Button { public int Id; public IntPtr Label; }

    [StructLayout(LayoutKind.Sequential, Pack = 1, CharSet = CharSet.Unicode)]
    private struct Config
    {
        public uint Size;
        public IntPtr Parent, Instance;
        public uint Flags, CommonButtons;
        public string Title;
        public IntPtr MainIcon;
        public string Instruction, Content;
        public uint ButtonCount;
        public IntPtr Buttons;
        public int DefaultButton;
        public uint RadioCount;
        public IntPtr Radios;
        public int DefaultRadio;
        public string Verification, Expanded, ExpandedLabel, CollapsedLabel;
        public IntPtr FooterIcon;
        public string Footer;
        public Callback OnNotify;
        public IntPtr CallbackData;
        public uint Width;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct ActCtx
    {
        public uint Size, Flags;
        public string Source;
        public ushort Architecture, Language;
        public string Directory;
        public IntPtr Resource;
        public string Application;
        public IntPtr Module;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct Rect { public int Left, Top, Right, Bottom; }

    [UnmanagedFunctionPointer(CallingConvention.Winapi)]
    private delegate int Callback(IntPtr window, uint notice, IntPtr argument, IntPtr value, IntPtr data);
    [UnmanagedFunctionPointer(CallingConvention.Winapi)]
    private delegate int ShowDialog(ref Config config, out int selected, IntPtr radio, IntPtr verify);
    private delegate IntPtr Hook(int code, IntPtr wParam, IntPtr lParam);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)] private static extern IntPtr CreateActCtx(ref ActCtx ctx);
    [DllImport("kernel32.dll", SetLastError = true)] private static extern bool ActivateActCtx(IntPtr ctx, out UIntPtr cookie);
    [DllImport("kernel32.dll")] private static extern bool DeactivateActCtx(uint flags, UIntPtr cookie);
    [DllImport("kernel32.dll")] private static extern void ReleaseActCtx(IntPtr ctx);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)] private static extern IntPtr LoadLibrary(string name);
    [DllImport("kernel32.dll", ExactSpelling = true)] private static extern IntPtr GetProcAddress(IntPtr dll, string name);
    [DllImport("kernel32.dll")] private static extern bool FreeLibrary(IntPtr dll);
    [DllImport("kernel32.dll")] private static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] private static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
    [DllImport("user32.dll")] private static extern uint GetDpiForSystem();
    [DllImport("user32.dll")] private static extern uint GetDpiForWindow(IntPtr window);
    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr CreateWindowEx(uint exStyle, string kind, string title, uint style,
        int x, int y, int width, int height, IntPtr parent, IntPtr menu, IntPtr module, IntPtr data);
    [DllImport("user32.dll")] private static extern bool DestroyWindow(IntPtr window);
    [DllImport("user32.dll")] private static extern int GetDialogBaseUnits();
    [DllImport("user32.dll")] private static extern bool GetWindowRect(IntPtr window, out Rect rect);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")] private static extern bool SetWindowPos(IntPtr window, IntPtr after, int x, int y, int width, int height, uint flags);
    [DllImport("user32.dll")] private static extern bool PostMessage(IntPtr window, int message, IntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll", SetLastError = true)] private static extern IntPtr SetWindowsHookEx(int type, Hook callback, IntPtr module, uint threadId);
    [DllImport("user32.dll")] private static extern IntPtr CallNextHookEx(IntPtr hook, int code, IntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll")] private static extern bool UnhookWindowsHookEx(IntPtr hook);

    private static string Manifest =
        "<assembly xmlns='urn:schemas-microsoft-com:asm.v1' manifestVersion='1.0'>" +
        "<assemblyIdentity type='win32' name='FatFishWorker.Popup' version='1.0.0.0'/>" +
        "<dependency><dependentAssembly><assemblyIdentity type='win32' name='Microsoft.Windows.Common-Controls' " +
        "version='6.0.0.0' processorArchitecture='*' publicKeyToken='6595b64144ccf1df' language='*'/>" +
        "</dependentAssembly></dependency></assembly>";

    public static IntPtr EnterPerMonitorDpi()
    {
        IntPtr previous = SetThreadDpiAwarenessContext(new IntPtr(-4));
        if (previous == IntPtr.Zero) throw new InvalidOperationException("Per-monitor DPI initialization failed.");
        return previous;
    }

    public static void RestoreDpi(IntPtr previous)
    {
        SetThreadDpiAwarenessContext(previous);
    }

    public static string Run(string title, string content, string[] buttons, string position,
                             int width, int height, int seconds, int left, int top, int right, int bottom,
                             bool validateOnly)
    {
        string manifest = null;
        IntPtr context = new IntPtr(-1), library = IntPtr.Zero, buttonData = IntPtr.Zero;
        IntPtr hook = IntPtr.Zero, dialogWindow = IntPtr.Zero, owner = IntPtr.Zero;
        UIntPtr cookie = UIntPtr.Zero;
        IntPtr[] labels = new IntPtr[buttons.Length];
        bool active = false, ready = false, timedOut = false;
        IntPtr previousDpi = EnterPerMonitorDpi();
        try
        {
            manifest = Path.GetTempFileName();
            File.WriteAllText(manifest, Manifest);
            var act = new ActCtx { Size = (uint)Marshal.SizeOf(typeof(ActCtx)), Source = manifest };
            context = CreateActCtx(ref act);
            active = context != new IntPtr(-1) && ActivateActCtx(context, out cookie);
            if (!active) throw new InvalidOperationException("Common controls activation failed.");
            library = LoadLibrary("comctl32.dll");
            IntPtr entry = library == IntPtr.Zero ? IntPtr.Zero : GetProcAddress(library, "TaskDialogIndirect");
            if (entry == IntPtr.Zero) throw new InvalidOperationException("Native task dialogs are unavailable.");
            if (validateOnly) return "validated";
            var show = (ShowDialog)Marshal.GetDelegateForFunctionPointer(entry, typeof(ShowDialog));

            // A hidden, non-activating owner makes Windows choose the requested monitor's
            // DPI at creation time, before laying out the dialog and native push buttons.
            owner = CreateWindowEx(0x08000080, "STATIC", "", 0x80000000,
                left + (right - left) / 2, top + (bottom - top) / 2, 1, 1,
                IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero);
            if (owner == IntPtr.Zero) throw new InvalidOperationException("Popup monitor anchor failed.");
            int monitorDpi = (int)GetDpiForWindow(owner);
            if (monitorDpi < 1) throw new InvalidOperationException("Popup monitor DPI is unavailable.");
            double dialogBase = Math.Max(1, GetDialogBaseUnits() & 0xffff) *
                (double)monitorDpi / Math.Max(1, (int)GetDpiForSystem());
            var config = new Config {
                Size = (uint)Marshal.SizeOf(typeof(Config)), Parent = owner, Flags = 0x1000 | 0x800 | 0x8,
                Title = title, Instruction = title, Content = content,
                Width = width > 0 ? (uint)Math.Max(1, Math.Round(Math.Min(width, right - left) * 4 / dialogBase)) : 0
            };
            if (buttons.Length > 0)
            {
                int stride = Marshal.SizeOf(typeof(Button));
                buttonData = Marshal.AllocHGlobal(stride * buttons.Length);
                for (int i = 0; i < buttons.Length; i++)
                {
                    labels[i] = Marshal.StringToHGlobalUni(buttons[i]);
                    Marshal.StructureToPtr(new Button { Id = FirstButton + i, Label = labels[i] },
                                           IntPtr.Add(buttonData, i * stride), false);
                }
                config.Buttons = buttonData;
                config.ButtonCount = (uint)buttons.Length;
            }
            else config.CommonButtons = 0x20; // Native Close

            Hook guard = (code, wParam, lParam) =>
            {
                // Only this thread's initial popup activation, never another app or a later user click.
                if (code == 5 && !ready && wParam == dialogWindow) return new IntPtr(1);
                return CallNextHookEx(hook, code, wParam, lParam);
            };
            hook = SetWindowsHookEx(5, guard, IntPtr.Zero, GetCurrentThreadId()); // WH_CBT
            if (hook == IntPtr.Zero) throw new InvalidOperationException("Popup activation guard failed.");
            config.OnNotify = (window, notice, argument, value, data) =>
            {
                if (notice == Created)
                {
                    dialogWindow = window;
                    Rect rect;
                    if (GetWindowRect(window, out rect))
                    {
                        int margin = Math.Max(1, (12 * monitorDpi + 48) / 96);
                        int w = Math.Min(right - left, Math.Max(rect.Right - rect.Left, width));
                        int h = Math.Min(bottom - top, Math.Max(rect.Bottom - rect.Top, height));
                        int x = position.EndsWith("-left", StringComparison.Ordinal) ? left + margin :
                            position.EndsWith("-right", StringComparison.Ordinal) ? right - w - margin : left + (right - left - w) / 2;
                        int y = position.StartsWith("top-", StringComparison.Ordinal) ? top + margin :
                            position.StartsWith("bottom-", StringComparison.Ordinal) ? bottom - h - margin : top + (bottom - top - h) / 2;
                        SetWindowPos(window, new IntPtr(-1), Math.Max(left, Math.Min(right - w, x)),
                                     Math.Max(top, Math.Min(bottom - h, y)), w, h, NoActivation);
                    }
                }
                if (notice == Timer)
                {
                    if (!ready && IsWindowVisible(window))
                    {
                        ready = true;
                        Console.WriteLine("FFA_EFFECT_READY");
                        Console.Out.Flush();
                    }
                    if (!timedOut && argument.ToInt64() >= seconds * 1000L)
                    {
                        timedOut = true;
                        PostMessage(window, Closing, IntPtr.Zero, IntPtr.Zero);
                    }
                }
                return 0;
            };
            int selected;
            int status = show(ref config, out selected, IntPtr.Zero, IntPtr.Zero);
            GC.KeepAlive(guard);
            GC.KeepAlive(config.OnNotify);
            if (status < 0 || !ready) throw new InvalidOperationException("Task dialog did not become visible.");
            if (selected >= FirstButton && selected < FirstButton + buttons.Length)
                return "selected:" + (selected - FirstButton + 1);
            return timedOut ? "timed_out" : "dismissed";
        }
        finally
        {
            if (hook != IntPtr.Zero) UnhookWindowsHookEx(hook);
            if (owner != IntPtr.Zero) DestroyWindow(owner);
            foreach (IntPtr label in labels) if (label != IntPtr.Zero) Marshal.FreeHGlobal(label);
            if (buttonData != IntPtr.Zero) Marshal.FreeHGlobal(buttonData);
            if (library != IntPtr.Zero) FreeLibrary(library);
            if (active) DeactivateActCtx(0, cookie);
            if (context != new IntPtr(-1)) ReleaseActCtx(context);
            RestoreDpi(previousDpi);
            if (manifest != null) File.Delete(manifest);
        }
    }
}
'@

if ($ValidateOnly) {
    [WorkerTaskDialog]::Run('', '', [string[]]@(), 'center', 0, 0, 1, 0, 0, 1, 1, $true)
    exit 0
}

$previousDpi = [WorkerTaskDialog]::EnterPerMonitorDpi()
try {
    Add-Type -AssemblyName System.Windows.Forms
    [Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
    $request = [Console]::In.ReadToEnd() | ConvertFrom-Json
    $screen = [Windows.Forms.Screen]::PrimaryScreen
    if ($request.target -match '^display:([1-9][0-9]{0,3})$') {
        $display = $Matches[1]
        $screen = [Windows.Forms.Screen]::AllScreens | Where-Object { $_.DeviceName -match ('DISPLAY' + $display + '$') } | Select-Object -First 1
    }
    if (!$screen) { exit 5 }
    $area = $screen.WorkingArea
    $buttons = [string[]]@($request.buttons | Where-Object { $_ })
    $outcome = [WorkerTaskDialog]::Run(
        $request.title, $request.texts[0], $buttons, $(if ($request.position) { $request.position } else { 'center' }),
        [int]$request.width, [int]$request.height, [int]$request.seconds,
        $area.Left, $area.Top, $area.Right, $area.Bottom, $false)
    [Console]::WriteLine('FFA_POPUP_RESULT ' + $outcome)
}
finally {
    [WorkerTaskDialog]::RestoreDpi($previousDpi)
}
