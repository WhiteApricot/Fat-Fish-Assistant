param([switch]$RenderCheck)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms,System.Drawing
if (!$RenderCheck -and ![Windows.Forms.SystemInformation]::UIEffectsEnabled) { exit 3 }
Add-Type -ReferencedAssemblies System.Windows.Forms,System.Drawing -TypeDefinition @'
using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32.SafeHandles;

public sealed class FrameClock : IDisposable {
    [StructLayout(LayoutKind.Explicit, Size = 220)]
    private struct DisplayMode {
        [FieldOffset(68)] public ushort Size;
        [FieldOffset(184)] public uint Frequency;
    }

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern bool EnumDisplaySettings(string device, int mode, ref DisplayMode data);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr CreateWaitableTimerEx(IntPtr attrs, string name, uint flags, uint access);
    [DllImport("kernel32.dll")]
    private static extern bool SetWaitableTimer(SafeWaitHandle timer, ref long due, int period,
                                               IntPtr callback, IntPtr arg, bool resume);
    [DllImport("dwmapi.dll")]
    private static extern int DwmFlush();

    private readonly ManualResetEvent closed = new ManualResetEvent(false);
    private readonly Thread thread;

    public static int RefreshRate(string device) {
        DisplayMode mode = new DisplayMode { Size = (ushort)Marshal.SizeOf(typeof(DisplayMode)) };
        return EnumDisplaySettings(device, -1, ref mode) && mode.Frequency > 1 ? (int)mode.Frequency : 0;
    }

    public FrameClock(int frequency, Action frame) {
        thread = new Thread(delegate() { Run(frequency, frame); }) { IsBackground = true };
        thread.Start();
    }

    public static int SampleCadence(int frequency, int milliseconds) {
        int callbacks = 0;
        using (FrameClock monitor = new FrameClock(frequency, delegate { Interlocked.Increment(ref callbacks); }))
            Thread.Sleep(milliseconds);
        return callbacks;
    }

    private void Run(int frequency, Action frame) {
        if (frequency <= 1) {
            while (!closed.WaitOne(0) && DwmFlush() == 0) frame();
            return;
        }
        IntPtr handle = CreateWaitableTimerEx(IntPtr.Zero, null, 2, 0x100002);
        if (handle == IntPtr.Zero) handle = CreateWaitableTimerEx(IntPtr.Zero, null, 0, 0x100002);
        using (EventWaitHandle timer = new EventWaitHandle(false, EventResetMode.AutoReset)) {
            if (handle != IntPtr.Zero) timer.SafeWaitHandle = new SafeWaitHandle(handle, true);
            WaitHandle[] wait = { closed, timer };
            Stopwatch clock = Stopwatch.StartNew();
            double stride = (double)Stopwatch.Frequency / frequency, tick = stride;
            while (true) {
                double remaining = Math.Max(1, tick - clock.ElapsedTicks);
                long due = -(long)Math.Ceiling(remaining * 10000000 / Stopwatch.Frequency);
                if (handle != IntPtr.Zero && SetWaitableTimer(timer.SafeWaitHandle, ref due, 0,
                                                             IntPtr.Zero, IntPtr.Zero, false)) {
                    if (WaitHandle.WaitAny(wait) == 0) return;
                } else if (closed.WaitOne(Math.Max(1, (int)Math.Ceiling(remaining * 1000 / Stopwatch.Frequency)))) {
                    return;
                }
                frame();
                tick = (Math.Floor(clock.ElapsedTicks / stride) + 1) * stride;
            }
        }
    }

    public void Dispose() {
        closed.Set();
        thread.Join();
        closed.Dispose();
    }
}

public sealed class FfaEffectWindow : Form {
    private static readonly Color[] Sparks = { Color.HotPink, Color.Gold, Color.Aqua,
        Color.MediumPurple, Color.SpringGreen, Color.Orange };
    private readonly string effect, title, position;
    private readonly string[] texts;
    private readonly int seconds;
    private readonly bool popup;
    private readonly Color border, ink;
    private readonly Font font, heading;
    private readonly Bitmap[] captions;
    private struct ScrollSlot { public int Entry, Inset, Top; }
    private readonly ScrollSlot[] scroll;
    private readonly float scrollRate;
    private readonly Stopwatch clock;
    private readonly Action firstPaint;
    private bool painted;
    private FrameClock frames;
    private int framePending;
    private int floatingFrameIndex;
    private float lastPaint;

    [DllImport("user32.dll")]
    private static extern IntPtr SetThreadDpiAwarenessContext(IntPtr value);
    [DllImport("dwmapi.dll")]
    private static extern int DwmFlush();

    public static void UsePhysicalPixels() { SetThreadDpiAwarenessContext(new IntPtr(-4)); }

    public FfaEffectWindow(string effect, Rectangle screen, int seconds, string[] texts, string title,
            string position, string family, int size, int speed, Color ink, Color border,
            Stopwatch clock, Action firstPaint)
        : this(effect, screen, seconds, texts, title, position, family, size, speed, ink, border,
               clock, firstPaint, new Random(Guid.NewGuid().GetHashCode())) { }

    public FfaEffectWindow(string effect, Rectangle screen, int seconds, string[] texts, string title,
            string position, string family, int size, int speed, Color ink, Color border,
            Stopwatch clock, Action firstPaint, Random random) {
        this.effect = effect;
        this.seconds = seconds;
        this.texts = texts;
        this.title = title;
        this.position = position;
        this.border = border;
        this.clock = clock;
        this.firstPaint = firstPaint;
        popup = effect == "popup";
        this.ink = ink;
        font = LocalFont(family, size, FontStyle.Regular);
        heading = LocalFont(null, 17, FontStyle.Bold);
        DoubleBuffered = true;
        FormBorderStyle = FormBorderStyle.None;
        StartPosition = FormStartPosition.Manual;
        TopMost = true;
        ShowInTaskbar = false;
        BackColor = Color.FromArgb(1, 2, 3);
        if (ink.ToArgb() == BackColor.ToArgb() || border.ToArgb() == BackColor.ToArgb())
            BackColor = Color.FromArgb(4, 5, 6);
        if (ink.ToArgb() == BackColor.ToArgb() || border.ToArgb() == BackColor.ToArgb())
            BackColor = Color.FromArgb(7, 8, 9);
        if (!popup) TransparencyKey = BackColor;
        Bounds = popup ? new Rectangle(Math.Max(screen.Left, screen.Right - 430), screen.Top + 28,
            Math.Min(screen.Width, 404), Math.Max(1, Math.Min(screen.Height - 28, 174))) : screen;
        Duration = seconds;
        if (effect == "danmaku" || effect == "floating") {
            captions = new Bitmap[texts.Length];
            for (int i = 0; i < texts.Length; ++i)
                captions[i] = MakeCaption(texts[i], effect == "floating");
            if (effect == "danmaku") {
                int distance;
                float baseRate;
                scroll = LayoutScroll(ClientSize, speed, random, out distance, out baseRate);
                scrollRate = speed > 0 ? speed : Math.Max(baseRate, distance / 59.9f);
                Duration = Math.Min(60, distance / scrollRate);
            } else {
                Opacity = .07;
            }
        }
        AccessibleName = popup ? title : effect;
    }

    public float Duration { get; private set; }

    private ScrollSlot[] LayoutScroll(Size display, int requestedSpeed, Random random,
                                      out int distance, out float baseRate) {
        int tallest = 1, widest = 1;
        foreach (Bitmap caption in captions) {
            tallest = Math.Max(tallest, caption.Height);
            widest = Math.Max(widest, caption.Width);
        }
        int top = display.Height / 20, bottom = display.Height * 19 / 20;
        int step = tallest + Math.Max(3, (int)Math.Ceiling(tallest * .18));
        int lanes = Math.Max(1, (bottom - top + step - tallest) / step);
        int gutter = Math.Max(18, tallest / 2);
        baseRate = requestedSpeed > 0 ? requestedSpeed : (display.Width + widest) / (float)seconds;
        int[] available = new int[lanes];
        int[] bands = new int[Math.Min(6, lanes)];
        for (int i = 0; i < bands.Length; ++i) bands[i] = i;
        for (int i = bands.Length - 1; i > 0; --i) {
            int other = random.Next(i + 1), temp = bands[i];
            bands[i] = bands[other];
            bands[other] = temp;
        }
        ScrollSlot[] slots = new ScrollSlot[captions.Length];
        distance = 1;
        int nextEntry = 0;
        double pace = Math.Min(1, 18.0 / captions.Length);
        for (int i = 0; i < captions.Length; ++i) {
            int earliest = available[0];
            for (int row = 1; row < lanes; ++row) earliest = Math.Min(earliest, available[row]);
            int entry = Math.Max(nextEntry, earliest);
            int lane = FindSafeLane(available, bands, i, entry, random);
            int inset = i == 0 ? Math.Min(captions[i].Width, 40) : 0;
            int tail = captions[i].Width - inset;
            int y = Math.Max(0, Math.Min(display.Height - captions[i].Height,
                top + lane * step + (tallest - captions[i].Height) / 2));
            slots[i] = new ScrollSlot { Entry = entry, Inset = inset, Top = y };
            available[lane] = entry + tail + gutter;
            distance = Math.Max(distance, entry + display.Width + tail);
            nextEntry = entry + Math.Max(1, (int)Math.Round(baseRate * pace * (.095 + .245 * random.NextDouble())));
        }
        return slots;
    }

    private static int FindSafeLane(int[] available, int[] bands, int item, int entry, Random random) {
        for (int attempt = 0; attempt < bands.Length; ++attempt) {
            int band = bands[(item + attempt) % bands.Length];
            int lower = band * available.Length / bands.Length;
            int count = (band + 1) * available.Length / bands.Length - lower;
            int offset = random.Next(count);
            for (int row = 0; row < count; ++row) {
                int lane = lower + (offset + row) % count;
                if (available[lane] <= entry) return lane;
            }
        }
        throw new InvalidOperationException("No scroll lane is ready");
    }

    public double CommentStart(int index) { return scroll[index].Entry / (double)scrollRate; }

    public static int DefaultTextSize(string effect) {
        return effect == "floating" ? 96 : effect == "popup" ? 17 : 32;
    }

    public void StartFrames(string device) {
        frames = new FrameClock(FrameClock.RefreshRate(device), delegate {
            if (Interlocked.Exchange(ref framePending, 1) != 0) return;
            try {
                BeginInvoke((MethodInvoker)delegate {
                    try {
                        if (!IsDisposed && clock.IsRunning) Advance();
                    } finally {
                        Interlocked.Exchange(ref framePending, 0);
                    }
                });
            } catch (InvalidOperationException) {
                Interlocked.Exchange(ref framePending, 0);
            }
        });
    }

    private void Advance() {
        float t = Math.Min(Duration, (float)clock.Elapsed.TotalSeconds);
        if (t >= Duration) { if (Opacity > 0) Opacity = 0; return; }
        if (effect == "floating") {
            float progress;
            int index = FloatingIndex(t, out progress);
            double opacity = FloatingOpacity(t);
            if (Math.Abs(Opacity - opacity) >= .5 / 255) Opacity = opacity;
            if (index == floatingFrameIndex) return;
            floatingFrameIndex = index;
        } else if (effect == "danmaku") {
            int w = ClientSize.Width;
            for (int i = 0; i < captions.Length; ++i) {
                Rectangle past = CommentBounds(i, w, lastPaint);
                Rectangle next = CommentBounds(i, w, t);
                if (!past.IsEmpty) Invalidate(past);
                if (!next.IsEmpty) Invalidate(next);
            }
            Update();
            return;
        } else if (effect == "hearts") {
            Opacity = Math.Max(0, Math.Min(1, (1 - t / seconds) * 4));
        }
        Invalidate();
        Update();
    }

    private static Font LocalFont(string family, int size, FontStyle style) {
        if (!String.IsNullOrWhiteSpace(family)) {
            try {
                using (FontFamily requested = new FontFamily(family)) {
                    return new Font(requested, size, style, GraphicsUnit.Pixel);
                }
            } catch (ArgumentException) { }
        }
        return new Font(SystemFonts.MessageBoxFont.FontFamily, size, style, GraphicsUnit.Pixel);
    }

    protected override bool ShowWithoutActivation { get { return true; } }
    protected override CreateParams CreateParams {
        get {
            CreateParams value = base.CreateParams;
            value.ExStyle |= 0x08000000 | 0x00000080;
            if (!popup) value.ExStyle |= 0x00000020;
            return value;
        }
    }

    protected override void WndProc(ref Message message) {
        if (message.Msg == 0x0021) { message.Result = new IntPtr(3); return; }
        base.WndProc(ref message);
    }

    protected override void OnMouseUp(MouseEventArgs e) {
        base.OnMouseUp(e);
        if (popup && e.Button == MouseButtons.Left && e.X >= ClientSize.Width - 48 && e.Y < 48) Close();
    }

    protected override void Dispose(bool disposing) {
        if (disposing) {
            if (frames != null) { frames.Dispose(); frames = null; }
            font.Dispose();
            heading.Dispose();
            if (captions != null)
                foreach (Bitmap caption in captions) if (caption != null) caption.Dispose();
        }
        base.Dispose(disposing);
    }

    protected override void OnPaint(PaintEventArgs e) {
        base.OnPaint(e);
        lastPaint = Math.Min(Duration, (float)clock.Elapsed.TotalSeconds);
        DrawFrame(e.Graphics, lastPaint);
        if (painted || !Visible) return;
        painted = true;
        BeginInvoke((MethodInvoker)delegate {
            if (!IsDisposed && Visible) {
                DwmFlush();
                firstPaint();
            }
        });
    }

    public void DrawFrame(Graphics g, float t) {
        g.SmoothingMode = SmoothingMode.AntiAlias;
        g.TextRenderingHint = System.Drawing.Text.TextRenderingHint.AntiAliasGridFit;
        float w = ClientSize.Width, h = ClientSize.Height;
        switch (effect) {
            case "hearts": DrawHeart(g, w, h, t); break;
            case "fireworks": DrawFireworks(g, w, h, t); break;
            case "popup": DrawPopup(g, w, h); break;
            case "danmaku": DrawDanmaku(g, (int)w, t); break;
            case "floating": DrawFloating(g, w, h, t); break;
        }
    }

    private static int Alpha(float value) { return (int)(255 * Math.Max(0f, Math.Min(1f, value))); }

    private void DrawHeart(Graphics g, float w, float h, float t) {
        float fraction = t / seconds;
        float flutter = (float)Math.Sin(t * 9) * .035f;
        float size = Math.Min(w, h) * (.53f + .18f * (1 - (float)Math.Exp(-7 * fraction)) + flutter);
        GraphicsState transformed = g.Save();
        g.TranslateTransform(w / 2, h / 2);
        g.ScaleTransform(size, size);
        using (GraphicsPath heart = HeartPath(0, 0, 1))
        using (LinearGradientBrush jelly = new LinearGradientBrush(
                   new PointF(0, -.52f), new PointF(0, .54f), Color.FromArgb(255, 180, 212), Color.FromArgb(242, 54, 116)))
        using (Pen outline = new Pen(Color.FromArgb(162, 39, 87), .035f) { LineJoin = LineJoin.Round })
        using (Pen rim = new Pen(Color.FromArgb(255, 221, 235), .014f) { LineJoin = LineJoin.Round })
        using (SolidBrush eyes = new SolidBrush(Color.FromArgb(110, 25, 65)))
        using (SolidBrush cheek = new SolidBrush(Color.FromArgb(90, 255, 255, 255)))
        using (Pen gloss = new Pen(Color.FromArgb(220, 255, 255, 255), .026f) {
                   StartCap = LineCap.Round, EndCap = LineCap.Round })
        using (Pen smile = new Pen(eyes.Color, .012f) { StartCap = LineCap.Round, EndCap = LineCap.Round }) {
            g.DrawPath(outline, heart);
            g.FillPath(jelly, heart);
            g.DrawPath(rim, heart);
            g.DrawBezier(gloss, -.41f, -.23f, -.39f, -.32f, -.32f, -.36f, -.24f, -.36f);
            g.FillEllipse(Brushes.White, -.195f, -.365f, .025f, .025f);
            foreach (float eye in new float[] { -.13f, .08f }) {
                g.FillEllipse(eyes, eye, -.11f, .05f, .086f);
                g.FillEllipse(Brushes.White, eye + .009f, -.103f, .017f, .023f);
            }
            g.FillEllipse(cheek, -.246f, -.037f, .091f, .039f);
            g.FillEllipse(cheek, .155f, -.037f, .091f, .039f);
            g.DrawArc(smile, -.036f, -.043f, .072f, .059f, 12, 156);
        }
        for (int i = 0; i < 5; ++i) {
            double angle = i * Math.PI * 2 / 5 + .19;
            float distance = .64f + fraction * .07f;
            float x = (float)Math.Cos(angle) * distance, y = (float)Math.Sin(angle) * distance * .83f;
            float d = .034f + .014f * (float)Math.Sin(t * 8 + i * 1.9);
            g.FillPolygon(i % 2 == 0 ? Brushes.MistyRose : Brushes.LemonChiffon, new PointF[] {
                new PointF(x, y - d), new PointF(x + d * .22f, y - d * .22f),
                new PointF(x + d, y), new PointF(x + d * .22f, y + d * .22f),
                new PointF(x, y + d), new PointF(x - d * .22f, y + d * .22f),
                new PointF(x - d, y), new PointF(x - d * .22f, y - d * .22f)
            });
        }
        g.Restore(transformed);
    }

    private static GraphicsPath HeartPath(float cx, float cy, float size) {
        GraphicsPath heart = new GraphicsPath();
        heart.AddBezier(0, .44f, -.07f, .31f, -.5f, .09f, -.5f, -.19f);
        heart.AddBezier(-.5f, -.19f, -.5f, -.47f, -.15f, -.54f, 0, -.31f);
        heart.AddBezier(0, -.31f, .15f, -.54f, .5f, -.47f, .5f, -.19f);
        heart.AddBezier(.5f, -.19f, .5f, .09f, .07f, .31f, 0, .44f);
        heart.CloseFigure();
        using (Matrix transform = new Matrix(size, 0, 0, size, cx, cy)) heart.Transform(transform);
        return heart;
    }

    private void DrawFireworks(Graphics g, float w, float h, float t) {
        int launches = Math.Min(11, Math.Max(2, seconds * 2));
        float size = Math.Min(w, h);
        for (int burst = 0; burst < launches; ++burst) {
            float launch = burst * (seconds * .68f / launches);
            float ascent = Math.Min(.66f, seconds * .24f) * (1f + (burst % 3) * .12f);
            float after = t - launch;
            if (after < 0) continue;
            float x = w * (.15f + ((burst * 37 + 11) % 69) / 100f);
            float y = h * (.17f + ((burst * 19 + 3) % 39) / 100f);
            if (after < ascent) {
                float dy = (h * .93f - y) * (1 - after / ascent);
                using (Pen glow = new Pen(Color.Orange, Math.Max(3, size * .008f)))
                using (Pen core = new Pen(Color.White, Math.Max(2, size * .003f))) {
                    g.DrawLine(glow, x, y + dy, x + 3, y + dy + size * .065f);
                    g.DrawLine(core, x, y + dy, x, y + dy + size * .023f);
                }
                continue;
            }
            float life = Math.Max(.28f, Math.Min(1.8f, seconds - launch - ascent));
            float phase = (after - ascent) / life;
            if (phase >= 1) continue;
            float travel = 1 - (float)Math.Exp(-3.6f * phase);
            float previous = 1 - (float)Math.Exp(-3.6f * Math.Max(0, phase - .13f));
            float fall = phase * phase * size * .12f;
            Color color = Sparks[burst % Sparks.Length];
            using (Pen tail = new Pen(Color.FromArgb(Alpha((1 - phase) * .65f), color), Math.Max(1, size * .0025f)))
            using (SolidBrush glow = new SolidBrush(Color.FromArgb(Alpha(1 - phase * phase), color)))
            using (SolidBrush core = new SolidBrush(Color.FromArgb(Alpha((1 - phase) * .85f), Color.White))) {
                for (int i = 0; i < 58; ++i) {
                    double angle = i * 2.39996323 + burst;
                    float radius = size * (.07f + ((i * 29 + burst * 17) % 125) * .0012f);
                    float dx = (float)Math.Cos(angle) * radius, dy = (float)Math.Sin(angle) * radius;
                    float px = x + dx * travel, py = y + dy * travel + fall;
                    float d = Math.Max(1.3f, size * (.009f - phase * .006f));
                    g.DrawLine(tail, px, py, x + dx * previous, y + dy * previous + fall * .8f);
                    g.FillEllipse(glow, px - d / 2, py - d / 2, d, d);
                    if (i % 4 == 0) g.FillEllipse(core, px - d / 4, py - d / 4, d / 2, d / 2);
                }
            }
        }
    }

    private void DrawPopup(Graphics g, float w, float h) {
        g.Clear(Color.FromArgb(252, 251, 255));
        using (Pen outline = new Pen(Color.FromArgb(82, 66, 113), 2))
        using (SolidBrush header = new SolidBrush(Color.FromArgb(239, 232, 251)))
        using (SolidBrush foreground = new SolidBrush(Color.FromArgb(30, 24, 42)))
        using (StringFormat clip = new StringFormat { Trimming = StringTrimming.EllipsisCharacter }) {
            g.FillRectangle(header, 0, 0, w, 48);
            g.DrawRectangle(outline, 1, 1, w - 2, h - 2);
            g.DrawString(title, heading, foreground, new RectangleF(15, 13, w - 65, 26), clip);
            g.DrawLine(outline, w - 32, 18, w - 22, 28);
            g.DrawLine(outline, w - 22, 18, w - 32, 28);
            g.DrawString(texts[0], font, foreground, new RectangleF(15, 60, w - 30, h - 70), clip);
        }
    }

    private void DrawDanmaku(Graphics g, int w, float t) {
        for (int i = 0; i < captions.Length; ++i) {
            Rectangle where = CommentBounds(i, w, t);
            if (!where.IsEmpty && g.IsVisible(where))
                g.DrawImageUnscaled(captions[i], where.Location);
        }
    }

    public Rectangle CommentBounds(int i, int w, float t) {
        ScrollSlot slot = scroll[i];
        float travel = t * scrollRate - slot.Entry;
        if (travel < 0) return Rectangle.Empty;
        Bitmap item = captions[i];
        int x = (int)Math.Round(w - slot.Inset - travel);
        return x < w && x + item.Width > 0 ? new Rectangle(x, slot.Top, item.Width, item.Height) : Rectangle.Empty;
    }

    private void DrawFloating(Graphics g, float w, float h, float t) {
        float progress;
        Bitmap item = captions[FloatingIndex(t, out progress)];
        string[] anchor = (position == "center" ? "middle-center" : position).Split('-');
        float x = w * (anchor[1] == "left" ? 1f / 6 : anchor[1] == "right" ? 5f / 6 : .5f) - item.Width / 2f;
        float y = h * (anchor[0] == "top" ? 1f / 6 : anchor[0] == "bottom" ? 5f / 6 : .5f) - item.Height / 2f;
        g.DrawImageUnscaled(item, (int)Math.Round(x), (int)Math.Round(y));
    }

    private int FloatingIndex(float t, out float progress) {
        float length = (float)seconds / captions.Length;
        int index = Math.Min(captions.Length - 1, (int)(t / length));
        progress = (t - index * length) / length;
        return index;
    }

    public double FloatingOpacity(float t) {
        float progress;
        int index = FloatingIndex(t, out progress);
        float start = index == 0 ? .16f : 0f;
        float level = Math.Max(0, Math.Min(1, Math.Min(start + progress / .22f, (1 - progress) / .25f)));
        return level * level * (3 - 2 * level);
    }

    private Bitmap MakeCaption(string text, bool centered) {
        int stroke = Math.Max(2, (int)Math.Round(font.Size * .07));
        int inset = stroke + 2;
        using (StringFormat format = new StringFormat())
        using (Bitmap measure = new Bitmap(1, 1))
        using (Graphics context = Graphics.FromImage(measure)) {
            format.FormatFlags |= StringFormatFlags.NoWrap;
            SizeF measured = context.MeasureString(text, font, PointF.Empty, format);
            int width = (int)Math.Ceiling(measured.Width) + 2;
            int height = (int)Math.Ceiling(measured.Height) + 2;
            if (width < 1 || height < 1 || (long)(width + 2 * inset) * (height + 2 * inset) > 16000000)
                throw new InvalidOperationException("Text exceeds the rendering memory budget");
            if (centered) format.Alignment = StringAlignment.Center;
            Bitmap picture = new Bitmap(width + 2 * inset, height + 2 * inset,
                System.Drawing.Imaging.PixelFormat.Format32bppPArgb);
            using (Graphics canvas = Graphics.FromImage(picture))
            using (SolidBrush edge = new SolidBrush(border))
            using (SolidBrush face = new SolidBrush(ink)) {
                canvas.TextRenderingHint = System.Drawing.Text.TextRenderingHint.AntiAliasGridFit;
                for (int i = 0; i < 8; ++i) {
                    double angle = i * Math.PI / 4;
                    float dx = (float)Math.Cos(angle) * stroke;
                    float dy = (float)Math.Sin(angle) * stroke;
                    canvas.DrawString(text, font, edge, new RectangleF(inset + dx, inset + dy, width, height), format);
                }
                canvas.DrawString(text, font, face, new RectangleF(inset, inset, width, height), format);
            }
            return CropGlyphs(picture);
        }
    }

    public static Rectangle FindInk(Bitmap picture) {
        int left = picture.Width, top = picture.Height, right = -1, bottom = -1;
        Rectangle bounds = new Rectangle(Point.Empty, picture.Size);
        System.Drawing.Imaging.BitmapData scan = picture.LockBits(bounds, System.Drawing.Imaging.ImageLockMode.ReadOnly,
            System.Drawing.Imaging.PixelFormat.Format32bppPArgb);
        try {
            int[] row = new int[picture.Width];
            for (int y = 0; y < picture.Height; ++y) {
                Marshal.Copy(IntPtr.Add(scan.Scan0, y * scan.Stride), row, 0, row.Length);
                for (int x = 0; x < row.Length; ++x) {
                    if ((row[x] & unchecked((int)0xff000000)) == 0) continue;
                    left = Math.Min(left, x);
                    right = Math.Max(right, x);
                    top = Math.Min(top, y);
                    bottom = y;
                }
            }
        } finally {
            picture.UnlockBits(scan);
        }
        return right < left ? Rectangle.Empty : Rectangle.FromLTRB(left, top, right + 1, bottom + 1);
    }

    private static Bitmap CropGlyphs(Bitmap picture) {
        Rectangle ink = FindInk(picture);
        if (ink.IsEmpty) return picture;
        Bitmap cropped = picture.Clone(ink, picture.PixelFormat);
        picture.Dispose();
        return cropped;
    }

}
'@

if ($RenderCheck) {
    $clock = New-Object Diagnostics.Stopwatch
    foreach ($effect in @('hearts','fireworks','popup','danmaku','floating')) {
        $rectangle = New-Object Drawing.Rectangle(0, 0, 960, 540)
        $form = [FfaEffectWindow]::new($effect, $rectangle, 3, [string[]]@('visible text','next line'),
            'Sender title', 'center', 'NONEXISTENT_FFA_TEST_FONT', 32, 180,
            [Drawing.Color]::White, [Drawing.Color]::Black,
            $clock, [Action]{ throw 'Offscreen drawing must not report a display receipt' })
        $image = New-Object Drawing.Bitmap($form.ClientSize.Width, $form.ClientSize.Height)
        $graphics = [Drawing.Graphics]::FromImage($image)
        try {
            foreach ($time in @(0.0,1.0)) {
                $graphics.Clear([Drawing.Color]::Transparent)
                $form.DrawFrame($graphics, $time)
                $found = $false
                for ($x = 1; $x -lt $image.Width -and !$found; $x += 3) {
                    for ($y = 1; $y -lt $image.Height -and !$found; $y += 3) {
                        if ($image.GetPixel($x,$y).A -ne 0) { $found = $true }
                    }
                }
                if (!$found) { throw ("Effect drew no pixels: " + $effect) }
            }
            if ($effect -eq 'danmaku') {
                if ($form.Duration -le 3 -or $form.Duration -ge 60) { throw 'Scrolling must account for screen and text width' }
                $graphics.Clear([Drawing.Color]::Transparent)
                $form.DrawFrame($graphics, [single]($form.Duration - 0.22))
                $ink = [FfaEffectWindow]::FindInk($image)
                if ($ink.IsEmpty -or $ink.Right -gt 42) { throw 'Last comment never reached left edge' }
                $graphics.Clear([Drawing.Color]::Transparent)
                $form.DrawFrame($graphics, $form.Duration)
                if (![FfaEffectWindow]::FindInk($image).IsEmpty) { throw 'Comment remained at left after deadline' }
            }
            if ($effect -eq 'floating') {
                if ($form.FloatingOpacity(0) -ge .1 -or $form.FloatingOpacity(.5) -lt .95 -or
                        $form.FloatingOpacity(1.45) -ge .1) { throw 'Floating caption fade curve is incorrect' }
                $white = 0
                $black = 0
                $open = 0
                for ($x = 395; $x -lt 565; $x += 2) {
                    for ($y = 260; $y -lt 320; $y += 2) {
                        $pixel = $image.GetPixel($x,$y)
                        if ($pixel.A -eq 0) { $open++ }
                        elseif ($pixel.R -gt 220) { $white++ }
                        elseif ($pixel.R -lt 35) { $black++ }
                    }
                }
                if ($white -lt 20 -or $black -lt 20 -or $open -lt 1350) {
                    throw "Caption needs white ink, a dark outline and no background plate ($white / $black / $open)"
                }
            }
            [Console]::WriteLine($effect)
        } finally {
            $graphics.Dispose()
            $image.Dispose()
            $form.Dispose()
        }
    }
    $wide = [FfaEffectWindow]::new('danmaku', [Drawing.Rectangle]::new(0, 0, 3840, 1080), 6,
        [string[]]@('W' * 100), '', 'center', '', 96, 60,
        [Drawing.Color]::White, [Drawing.Color]::Black, $clock, [Action]{})
    try {
        if ($wide.Duration -ne 60) { throw 'Scrolling must stop at sixty seconds' }
    } finally { $wide.Dispose() }
    $batch = [string[]]@(1..40 | ForEach-Object {
        "$($_): " + ('弹幕' * (2 + ($_ % 11)))
    })
    $dense = [FfaEffectWindow]::new('danmaku', [Drawing.Rectangle]::new(0, 0, 1280, 540), 8,
        $batch, '', 'center', '', 32, 220,
        [Drawing.Color]::White, [Drawing.Color]::Black, $clock, [Action]{}, [Random]::new(5192))
    try {
        $simultaneous = 0
        $reuse = $false
        $seen = [System.Collections.Generic.HashSet[int]]::new()
        for ($t = 0.0; $t -lt $dense.Duration; $t += .12) {
            $active = [System.Collections.Generic.List[Drawing.Rectangle]]::new()
            for ($i = 0; $i -lt $batch.Count; $i++) {
                $rect = $dense.CommentBounds($i, 1280, $t)
                if ($rect.IsEmpty) { continue }
                [void]$seen.Add($i)
                foreach ($other in $active) {
                    if ($rect.IntersectsWith($other)) { throw "Two scrolling comments overlap at $t seconds" }
                    if ($rect.Top -lt $other.Bottom -and $other.Top -lt $rect.Bottom) { $reuse = $true }
                }
                $active.Add($rect)
            }
            $simultaneous = [Math]::Max($simultaneous, $active.Count)
        }
        if ($seen.Count -ne 40 -or $simultaneous -lt 15 -or !$reuse) {
            throw "Expected all 40 comments with dense reuse ($($seen.Count) total, $simultaneous simultaneous, shared row $reuse)"
        }
        [Console]::WriteLine("Dense comment layout: $($seen.Count) total, $simultaneous simultaneous, shared rows without overlap")
    } finally { $dense.Dispose() }
    $natural = [FfaEffectWindow]::new('danmaku', [Drawing.Rectangle]::new(0, 0, 1280, 720), 8,
        [string[]]$batch[0..11], '', 'center', '', 32, 240,
        [Drawing.Color]::White, [Drawing.Color]::Black, $clock, [Action]{}, [Random]::new(1036))
    try {
        $centers = @()
        $gaps = @()
        $last = 0
        for ($i = 0; $i -lt 12; $i++) {
            $when = $natural.CommentStart($i)
            if ($i -gt 0) { $gaps += $when - $last }
            $last = $when
            $where = $natural.CommentBounds($i, 1280, $when + .05)
            if ($where.IsEmpty) { throw 'Comment did not enter in the requested order' }
            $centers += $where.Top + $where.Height / 2.0
        }
        $spacing = $gaps | Measure-Object -Minimum -Maximum
        $spread = $centers | Measure-Object -Minimum -Maximum
        $height = $natural.ClientSize.Height
        if ($spacing.Minimum -lt .09 -or $spacing.Maximum -gt .345 -or
                $spacing.Maximum - $spacing.Minimum -lt .14 -or
                $spread.Minimum -gt $height * .20 -or $spread.Maximum -lt $height * .76 -or
                !($centers | Where-Object { $_ -gt $height * .38 -and $_ -lt $height * .62 })) {
            throw 'Expected twelve visibly staggered entries across the upper, middle and lower display'
        }
        [Console]::WriteLine(('Twelve staggered comments: entry gaps {0:0.00}-{1:0.00}s; rows span {2:0}-{3:0}% of screen' -f
            $spacing.Minimum, $spacing.Maximum, ($spread.Minimum * 100 / $height), ($spread.Maximum * 100 / $height)))
    } finally { $natural.Dispose() }
    $floatingSize = [FfaEffectWindow]::DefaultTextSize('floating')
    if ($floatingSize -lt 3 * [FfaEffectWindow]::DefaultTextSize('danmaku')) {
        throw 'Floating default font must be three times the comment size'
    }
    foreach ($anchor in @(@('top-left', 160, 90), @('center', 480, 270), @('bottom-right', 800, 450))) {
        $fixture = [FfaEffectWindow]::new('floating', [Drawing.Rectangle]::new(0, 0, 960, 540), 3,
            [string[]]@('Ab'), '', $anchor[0], '', $floatingSize, 0,
            [Drawing.Color]::White, [Drawing.Color]::Black, $clock, [Action]{})
        $image = [Drawing.Bitmap]::new(960, 540)
        $canvas = [Drawing.Graphics]::FromImage($image)
        try {
            $fixture.DrawFrame($canvas, 0.05)
            $start = [FfaEffectWindow]::FindInk($image)
            $canvas.Clear([Drawing.Color]::Transparent)
            $fixture.DrawFrame($canvas, 2.85)
            $end = [FfaEffectWindow]::FindInk($image)
            if ($start.IsEmpty -or $start -ne $end -or
                    [Math]::Abs(($start.X + $start.Width / 2.0) - $anchor[1]) -gt 1 -or
                    [Math]::Abs(($start.Y + $start.Height / 2.0) - $anchor[2]) -gt 1) {
                throw "Floating glyph bounds must stay centered on $($anchor[0]) ($start, $end)"
            }
        } finally {
            $canvas.Dispose()
            $image.Dispose()
            $fixture.Dispose()
        }
    }
    $measurements = @()
    foreach ($message in @('W', ('W' * 40), "W`nW")) {
        $fixture = [FfaEffectWindow]::new('floating', [Drawing.Rectangle]::new(0, 0, 960, 540), 3,
            [string[]]@($message), '', 'center', '', $floatingSize, 0,
            [Drawing.Color]::White, [Drawing.Color]::Black, $clock, [Action]{})
        $image = [Drawing.Bitmap]::new(960, 540)
        $canvas = [Drawing.Graphics]::FromImage($image)
        try {
            $fixture.DrawFrame($canvas, 0.5)
            $measurements += [FfaEffectWindow]::FindInk($image)
            if ([Math]::Abs(($measurements[-1].Y + $measurements[-1].Height / 2.0) - 270) -gt 1) {
                throw 'The visible caption block must remain vertically centered'
            }
        } finally {
            $canvas.Dispose()
            $image.Dispose()
            $fixture.Dispose()
        }
    }
    $single, $long, $explicitLines = $measurements
    if ($single.IsEmpty -or $long.Width -lt 900 -or $long.Height -ne $single.Height -or
            $explicitLines.Width -ne $single.Width -or $explicitLines.Height -le $single.Height * 2) {
        throw "Expected one unclamped line and a separate line only for explicit LF ($single / $long / $explicitLines)"
    }
    [Console]::WriteLine('Floating: full-size single line clips at screen edges, explicit LF creates a second line')
    [FfaEffectWindow]::UsePhysicalPixels()
    $frequency = [FrameClock]::RefreshRate([Windows.Forms.Screen]::PrimaryScreen.DeviceName)
    if ($frequency -gt 1) {
        $sample = [FrameClock]::SampleCadence($frequency, 1000)
        if ($sample -lt $frequency * .65 -or $sample -gt $frequency * 1.1) {
            throw "Frame clock dispatch outside expected range ($sample ticks at $frequency Hz)"
        }
        [Console]::WriteLine("Native display: $frequency Hz, $sample clock callbacks in approximately one second")
    }
    exit 0
}

$config = [Console]::In.ReadToEnd() | ConvertFrom-Json
[FfaEffectWindow]::UsePhysicalPixels()
$screens = switch ($config.target) {
    'primary' { [Windows.Forms.Screen]::PrimaryScreen }
    'all' { [Windows.Forms.Screen]::AllScreens }
    default {
        $number = $config.target.Substring(8)
        [Windows.Forms.Screen]::AllScreens | Where-Object { $_.DeviceName -match ('DISPLAY' + $number + '$') }
    }
}
$screens = @($screens | Where-Object { $null -ne $_ })
if (!$screens.Count) { exit 5 }
$color = if ($config.color) { [Drawing.ColorTranslator]::FromHtml($config.color) } else { [Drawing.Color]::White }
$border = if ($config.border) { [Drawing.ColorTranslator]::FromHtml($config.border) } else { [Drawing.Color]::Black }
$size = if ($config.size) { $config.size } else { [FfaEffectWindow]::DefaultTextSize($config.effect) }
$speed = if ($config.speed) { $config.speed } else { 0 }
$position = if ($config.position) { $config.position } else { 'center' }
$clock = New-Object Diagnostics.Stopwatch
$timer = New-Object Windows.Forms.Timer
$timer.Interval = 25
$application = New-Object Windows.Forms.ApplicationContext
$progress = @{ frames = 0; closed = 0 }
$onFrame = [Action]{
    $progress.frames++
    if ($progress.frames -eq $screens.Count) {
        $clock.Restart()
        [Console]::WriteLine('FFA_EFFECT_READY')
        [Console]::Out.Flush()
    }
}
$forms = @(
    foreach ($screen in $screens) {
        $form = [FfaEffectWindow]::new($config.effect, $screen.Bounds, $config.seconds,
            [string[]]$config.texts, [string]$config.title, $position, [string]$config.font, $size, $speed,
            $color, $border, $clock, $onFrame)
        $form.Add_FormClosed({
            $progress.closed++
            if ($progress.closed -eq $screens.Count) { $application.ExitThread() }
        })
        $form
    }
)
$startup = [Diagnostics.Stopwatch]::StartNew()
$duration = ($forms | Measure-Object -Property Duration -Maximum).Maximum
$timer.Add_Tick({
    if (($clock.IsRunning -and $clock.Elapsed.TotalSeconds -ge $duration) -or
            (!$clock.IsRunning -and $startup.Elapsed.TotalSeconds -ge 7)) {
        $application.ExitThread()
    }
})
try {
    for ($index = 0; $index -lt $forms.Count; $index++) {
        $forms[$index].Show()
        if ($config.effect -ne 'popup') { $forms[$index].StartFrames($screens[$index].DeviceName) }
    }
    $timer.Start()
    [Windows.Forms.Application]::Run($application)
    if ($progress.frames -ne $screens.Count) { exit 4 }
} finally {
    $application.Dispose()
    $timer.Dispose()
    foreach ($form in $forms) { $form.Dispose() }
}
