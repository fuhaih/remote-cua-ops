param(
    [int]$Port = 18765,
    [string]$Token = "CHANGE_ME_LOCAL_TOKEN"
)

$ErrorActionPreference = "Stop"

# Ensure firewall allows inbound TCP on $Port
try {
    $ruleName = "RemoteCUA-Worker-$Port"
    $existing = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
    if (-not $existing) {
        New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow | Out-Null
        Write-Host "[Worker] Added firewall rule for TCP port $Port"
    }
} catch {
    Write-Warning "[Worker] Could not configure firewall rule (run as Administrator if needed): $_"
}

# Prevent display sleep / system standby while worker runs
try {
    powercfg /change monitor-timeout-ac 0 | Out-Null
    powercfg /change standby-timeout-ac 0 | Out-Null
} catch {}

$csharpCode = @"
using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Collections.Specialized;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.Drawing.Text;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.WebSockets;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

public static class NativeOps
{
    [StructLayout(LayoutKind.Sequential)]
    public struct INPUT
    {
        public uint type;
        public InputUnion u;
    }

    [StructLayout(LayoutKind.Explicit)]
    public struct InputUnion
    {
        [FieldOffset(0)] public MOUSEINPUT mi;
        [FieldOffset(0)] public KEYBDINPUT ki;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct MOUSEINPUT
    {
        public int dx;
        public int dy;
        public uint mouseData;
        public uint dwFlags;
        public uint time;
        public IntPtr dwExtraInfo;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct KEYBDINPUT
    {
        public ushort wVk;
        public ushort wScan;
        public uint dwFlags;
        public uint time;
        public IntPtr dwExtraInfo;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct POINT { public int X; public int Y; }

    [StructLayout(LayoutKind.Sequential)]
    public struct RECT { public int Left; public int Top; public int Right; public int Bottom; }

    private const uint INPUT_MOUSE = 0;
    private const uint INPUT_KEYBOARD = 1;

    private const uint MOUSEEVENTF_MOVE = 0x0001;
    private const uint MOUSEEVENTF_LEFTDOWN = 0x0002;
    private const uint MOUSEEVENTF_LEFTUP = 0x0004;
    private const uint MOUSEEVENTF_RIGHTDOWN = 0x0008;
    private const uint MOUSEEVENTF_RIGHTUP = 0x0010;
    private const uint MOUSEEVENTF_MIDDLEDOWN = 0x0020;
    private const uint MOUSEEVENTF_MIDDLEUP = 0x0040;
    private const uint MOUSEEVENTF_WHEEL = 0x0800;

    private const uint KEYEVENTF_EXTENDEDKEY = 0x0001;
    private const uint KEYEVENTF_KEYUP = 0x0002;
    private const uint KEYEVENTF_UNICODE = 0x0004;

    private const uint WM_SETTEXT = 0x000C;
    private const uint WM_COMMAND = 0x0111;
    private const uint BM_CLICK = 0x00F5;
    private const int EN_CHANGE = 0x0300;
    private const int CBN_EDITCHANGE = 5;
    private const int IDOK = 1;

    private static readonly object InputLock = new object();
    private static long _lastInputUtcTicks = DateTime.UtcNow.Ticks;

    private static readonly object ScreenCacheLock = new object();
    private static readonly Dictionary<string, byte[]> LastScreenThumbs = new Dictionary<string, byte[]>();

    private static readonly object KeepAliveLock = new object();
    private static System.Threading.Timer _keepAliveTimer = null;
    private static bool _keepAliveEnabled = false;
    private static int _keepAliveIntervalSec = 90;
    private static DateTime _keepAliveExpiresUtc = DateTime.MinValue;
    private static int _keepAliveX = -1;
    private static int _keepAliveY = -1;
    private static long _keepAliveTickCount = 0;
    private static string _keepAliveLastTickUtc = "";

    private struct DirtyEvent
    {
        public long Seq;
        public int X;
        public int Y;
        public int W;
        public int H;
        public int ChangedBlocks;
        public double DiffRatio;
        public long UtcTicks;
    }

    private static readonly object FrameMonitorLock = new object();
    private static bool _frameMonitorRunning = false;
    private static Thread _frameMonitorThread = null;
    private static long _frameSeq = 0;
    private static byte[] _lastFrameBytes = null;
    private static int _lastFrameW = 0;
    private static int _lastFrameH = 0;
    private static int _lastFrameStride = 0;
    private static int[] _lastDirtyRect = null;
    private static int _lastChangedBlocks = 0;
    private static int _lastTotalBlocks = 0;
    private static double _lastDiffRatio = 0.0;
    private static long _lastCaptureMs = 0;
    private static long _lastDiffMs = 0;
    private static long _lastChangeUtcTicks = 0;
    private static long _lastFrameActivityTicks = DateTime.UtcNow.Ticks;
    private static int _frameActiveFps = 8;
    private static int _frameIdleFps = 2;
    private static int _frameIdleAfterMs = 5000;
    private static readonly List<DirtyEvent> _recentDirtyEvents = new List<DirtyEvent>();
    private const int MaxDirtyEventHistory = 32;

    [DllImport("user32.dll", SetLastError = true)]
    private static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);

    [DllImport("user32.dll")]
    private static extern bool SetCursorPos(int X, int Y);

    [DllImport("user32.dll")]
    private static extern bool GetCursorPos(out POINT lpPoint);

    [DllImport("user32.dll")]
    private static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetClassName(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

    [DllImport("user32.dll")]
    private static extern bool IsWindow(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern bool IsWindowEnabled(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);

    [DllImport("user32.dll")]
    private static extern bool SetForegroundWindow(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

    [DllImport("user32.dll")]
    private static extern int GetDlgCtrlID(IntPtr hwndCtl);

    [DllImport("user32.dll")]
    private static extern IntPtr GetParent(IntPtr hWnd);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr SendMessage(IntPtr hWnd, uint Msg, IntPtr wParam, string lParam);

    [DllImport("user32.dll")]
    private static extern IntPtr SendMessage(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern bool PostMessage(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);

    private delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern bool EnumChildWindows(IntPtr hWndParent, EnumWindowsProc lpEnumFunc, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern bool SetProcessDPIAware();

    static NativeOps()
    {
        try { SetProcessDPIAware(); } catch { }
    }

    private static void TouchInputTimestamp()
    {
        long now = DateTime.UtcNow.Ticks;
        Interlocked.Exchange(ref _lastInputUtcTicks, now);
        Interlocked.Exchange(ref _lastFrameActivityTicks, now);
    }

    public static void TouchFrameActivity()
    {
        Interlocked.Exchange(ref _lastFrameActivityTicks, DateTime.UtcNow.Ticks);
    }

    private static void KeepAliveTick(object state)
    {
        bool shouldNudge = false;
        int targetX = -1;
        int targetY = -1;

        lock (KeepAliveLock)
        {
            if (!_keepAliveEnabled) return;
            if (DateTime.UtcNow >= _keepAliveExpiresUtc)
            {
                _keepAliveEnabled = false;
                if (_keepAliveTimer != null)
                {
                    try { _keepAliveTimer.Dispose(); } catch { }
                    _keepAliveTimer = null;
                }
                return;
            }

            long lastTicks = Interlocked.Read(ref _lastInputUtcTicks);
            double idleSec = (DateTime.UtcNow - new DateTime(lastTicks, DateTimeKind.Utc)).TotalSeconds;
            if (idleSec >= _keepAliveIntervalSec)
            {
                shouldNudge = true;
                targetX = _keepAliveX;
                targetY = _keepAliveY;
            }
        }

        if (!shouldNudge) return;
        if (!Monitor.TryEnter(InputLock, 0)) return;
        try
        {
            if (targetX >= 0 && targetY >= 0)
            {
                SetCursorPos(targetX, targetY);
                Thread.Sleep(15);
            }

            INPUT[] fwd = new INPUT[1];
            fwd[0].type = INPUT_MOUSE;
            fwd[0].u.mi.dx = 1;
            fwd[0].u.mi.dy = 0;
            fwd[0].u.mi.dwFlags = MOUSEEVENTF_MOVE;
            SendInput(1, fwd, Marshal.SizeOf(typeof(INPUT)));

            Thread.Sleep(30);

            INPUT[] back = new INPUT[1];
            back[0].type = INPUT_MOUSE;
            back[0].u.mi.dx = -1;
            back[0].u.mi.dy = 0;
            back[0].u.mi.dwFlags = MOUSEEVENTF_MOVE;
            SendInput(1, back, Marshal.SizeOf(typeof(INPUT)));

            TouchInputTimestamp();
            Interlocked.Increment(ref _keepAliveTickCount);
            lock (KeepAliveLock)
            {
                _keepAliveLastTickUtc = DateTime.UtcNow.ToString("o");
            }
        }
        catch { }
        finally
        {
            Monitor.Exit(InputLock);
        }
    }

    public static Dictionary<string, object> ConfigureKeepAlive(bool enabled, int intervalSec, int ttlMinutes, int x, int y)
    {
        lock (KeepAliveLock)
        {
            if (_keepAliveTimer != null)
            {
                try { _keepAliveTimer.Dispose(); } catch { }
                _keepAliveTimer = null;
            }

            if (!enabled)
            {
                _keepAliveEnabled = false;
                _keepAliveExpiresUtc = DateTime.MinValue;
            }
            else
            {
                int iv = Math.Max(15, Math.Min(1800, intervalSec));
                int ttl = Math.Max(1, Math.Min(720, ttlMinutes));
                _keepAliveEnabled = true;
                _keepAliveIntervalSec = iv;
                _keepAliveExpiresUtc = DateTime.UtcNow.AddMinutes(ttl);
                _keepAliveX = x;
                _keepAliveY = y;
                _keepAliveTimer = new System.Threading.Timer(KeepAliveTick, null, 5000, 5000);
            }
        }
        return GetKeepAliveStatus();
    }

    public static Dictionary<string, object> GetKeepAliveStatus()
    {
        lock (KeepAliveLock)
        {
            bool active = _keepAliveEnabled && (DateTime.UtcNow < _keepAliveExpiresUtc);
            if (_keepAliveEnabled && !active)
            {
                _keepAliveEnabled = false;
                if (_keepAliveTimer != null)
                {
                    try { _keepAliveTimer.Dispose(); } catch { }
                    _keepAliveTimer = null;
                }
            }

            var d = new Dictionary<string, object>();
            d["enabled"] = active;
            d["active"] = active;
            d["interval_sec"] = _keepAliveIntervalSec;
            d["expires_at_utc"] = active ? _keepAliveExpiresUtc.ToString("o") : "";
            d["x"] = _keepAliveX;
            d["y"] = _keepAliveY;
            d["tick_count"] = Interlocked.Read(ref _keepAliveTickCount);
            d["last_tick_utc"] = _keepAliveLastTickUtc;
            return d;
        }
    }

    public static Dictionary<string, object> CaptureScreen(int maxWidth, int quality)
    {
        return CaptureScreen(maxWidth, quality, false, null, false, false);
    }

    public static Dictionary<string, object> CaptureScreen(int maxWidth, int quality, bool drawGrid, int[] region)
    {
        return CaptureScreen(maxWidth, quality, drawGrid, region, false, false);
    }

    private static void DrawCoordinateGrid(Bitmap bmp, int rx, int ry, int rw, int rh)
    {
        int outW = bmp.Width;
        int outH = bmp.Height;
        double scaleX = (double)outW / rw;
        double scaleY = (double)outH / rh;
        const int step = 100;

        using (Graphics g = Graphics.FromImage(bmp))
        using (Pen minorPen = new Pen(Color.FromArgb(115, 0, 215, 255), 1f))
        using (Pen majorPen = new Pen(Color.FromArgb(155, 255, 215, 0), 1f))
        using (SolidBrush bgBrush = new SolidBrush(Color.FromArgb(175, 0, 0, 0)))
        using (SolidBrush minorTextBrush = new SolidBrush(Color.FromArgb(245, 160, 245, 255)))
        using (SolidBrush majorTextBrush = new SolidBrush(Color.FromArgb(255, 255, 235, 80)))
        using (Font font = new Font("Consolas", 8.5f, FontStyle.Bold, GraphicsUnit.Point))
        {
            g.TextRenderingHint = TextRenderingHint.ClearTypeGridFit;

            int startX = ((rx + step - 1) / step) * step;
            for (int sx = startX; sx < rx + rw; sx += step)
            {
                int ix = (int)Math.Round((sx - rx) * scaleX);
                if (ix < 0 || ix >= outW) continue;
                bool major = (sx % 200 == 0);
                g.DrawLine(major ? majorPen : minorPen, ix, 0, ix, outH - 1);

                if (ix >= 30 && ix <= outW - 34)
                {
                    string label = sx.ToString();
                    SizeF sz = g.MeasureString(label, font);
                    int lx = Math.Max(1, Math.Min(outW - (int)sz.Width - 2, ix + 2));
                    g.FillRectangle(bgBrush, lx - 1, 1, sz.Width + 2, sz.Height);
                    g.DrawString(label, font, major ? majorTextBrush : minorTextBrush, lx, 1);
                }
            }

            int startY = ((ry + step - 1) / step) * step;
            for (int sy = startY; sy < ry + rh; sy += step)
            {
                int iy = (int)Math.Round((sy - ry) * scaleY);
                if (iy < 0 || iy >= outH) continue;
                bool major = (sy % 200 == 0);
                g.DrawLine(major ? majorPen : minorPen, 0, iy, outW - 1, iy);

                if (iy >= 14 && iy <= outH - 18)
                {
                    string label = sy.ToString();
                    SizeF sz = g.MeasureString(label, font);
                    int ly = Math.Max(1, Math.Min(outH - (int)sz.Height - 2, iy + 2));
                    g.FillRectangle(bgBrush, 1, ly - 1, sz.Width + 2, sz.Height);
                    g.DrawString(label, font, major ? majorTextBrush : minorTextBrush, 2, ly);
                }
            }
        }
    }

    private static byte[] ExtractThumbnailBytes(Bitmap source, int thumbW, int thumbH)
    {
        using (Bitmap thumb = new Bitmap(thumbW, thumbH, PixelFormat.Format24bppRgb))
        {
            using (Graphics g2 = Graphics.FromImage(thumb))
            {
                g2.InterpolationMode = InterpolationMode.Bilinear;
                g2.DrawImage(source, 0, 0, thumbW, thumbH);
            }
            BitmapData data = thumb.LockBits(new Rectangle(0, 0, thumbW, thumbH), ImageLockMode.ReadOnly, PixelFormat.Format24bppRgb);
            try
            {
                int bytes = Math.Abs(data.Stride) * thumbH;
                byte[] buffer = new byte[bytes];
                Marshal.Copy(data.Scan0, buffer, 0, bytes);
                return buffer;
            }
            finally
            {
                thumb.UnlockBits(data);
            }
        }
    }

    private static Bitmap ConvertToGrayscaleBitmap(Bitmap source)
    {
        Bitmap grayBmp = new Bitmap(source.Width, source.Height, PixelFormat.Format24bppRgb);
        using (Graphics g = Graphics.FromImage(grayBmp))
        using (ImageAttributes attrs = new ImageAttributes())
        {
            ColorMatrix cm = new ColorMatrix(new float[][]
            {
                new float[] { 0.299f, 0.299f, 0.299f, 0f, 0f },
                new float[] { 0.587f, 0.587f, 0.587f, 0f, 0f },
                new float[] { 0.114f, 0.114f, 0.114f, 0f, 0f },
                new float[] { 0f,     0f,     0f,     1f, 0f },
                new float[] { 0f,     0f,     0f,     0f, 1f }
            });
            attrs.SetColorMatrix(cm);
            g.DrawImage(source, new Rectangle(0, 0, source.Width, source.Height), 0, 0, source.Width, source.Height, GraphicsUnit.Pixel, attrs);
        }
        return grayBmp;
    }

    public static Dictionary<string, object> CaptureScreen(int maxWidth, int quality, bool drawGrid, int[] region, bool grayscale, bool skipIfUnchanged)
    {
        Rectangle bounds = SystemInformation.VirtualScreen;
        int origW = bounds.Width;
        int origH = bounds.Height;

        int rx = 0;
        int ry = 0;
        int rw = origW;
        int rh = origH;
        bool hasRegion = false;

        if (region != null && region.Length == 4)
        {
            rx = Math.Max(0, Math.Min(origW - 1, region[0]));
            ry = Math.Max(0, Math.Min(origH - 1, region[1]));
            rw = Math.Max(1, Math.Min(origW - rx, region[2]));
            rh = Math.Max(1, Math.Min(origH - ry, region[3]));
            hasRegion = true;
        }

        string cacheKey = hasRegion ? (rx.ToString() + "," + ry.ToString() + "," + rw.ToString() + "," + rh.ToString()) : "full";

        using (Bitmap bmp = new Bitmap(rw, rh, PixelFormat.Format24bppRgb))
        {
            using (Graphics g = Graphics.FromImage(bmp))
            {
                g.CopyFromScreen(bounds.Left + rx, bounds.Top + ry, 0, 0, new Size(rw, rh), CopyPixelOperation.SourceCopy);

                POINT pt;
                if (!skipIfUnchanged && GetCursorPos(out pt))
                {
                    int cx = pt.X - bounds.Left - rx;
                    int cy = pt.Y - bounds.Top - ry;
                    if (cx >= 0 && cx < rw && cy >= 0 && cy < rh)
                    {
                        using (Pen pen = new Pen(Color.Red, 2))
                        {
                            g.DrawEllipse(pen, cx - 8, cy - 8, 16, 16);
                            g.DrawLine(pen, cx - 12, cy, cx + 12, cy);
                            g.DrawLine(pen, cx, cy - 12, cx, cy + 12);
                        }
                    }
                }
            }

            byte[] currThumb = ExtractThumbnailBytes(bmp, 160, 90);
            double diffRatio = 1.0;
            bool hasPrev = false;
            lock (ScreenCacheLock)
            {
                byte[] prevThumb;
                if (LastScreenThumbs.TryGetValue(cacheKey, out prevThumb) && prevThumb != null)
                {
                    hasPrev = true;
                    diffRatio = ComputeFrameDiffRatio(prevThumb, currThumb);
                }
                LastScreenThumbs[cacheKey] = currThumb;
            }

            if (skipIfUnchanged && hasPrev && diffRatio < 0.001)
            {
                var unchangedRes = new Dictionary<string, object>();
                unchangedRes["unchanged"] = true;
                unchangedRes["diff_ratio"] = Math.Round(diffRatio, 6);
                unchangedRes["screen_width"] = origW;
                unchangedRes["screen_height"] = origH;
                unchangedRes["image_width"] = (maxWidth > 0 && rw > maxWidth) ? maxWidth : rw;
                unchangedRes["image_height"] = (maxWidth > 0 && rw > maxWidth) ? Math.Max(1, (int)Math.Round(rh * ((double)maxWidth / rw))) : rh;
                unchangedRes["grid"] = drawGrid;
                unchangedRes["grayscale"] = grayscale;
                if (hasRegion)
                {
                    unchangedRes["region"] = new int[] { rx, ry, rw, rh };
                }
                return unchangedRes;
            }

            Bitmap outputBmp = bmp;
            bool ownsOutputBmp = false;
            int outW = rw;
            int outH = rh;

            if (maxWidth > 0 && rw > maxWidth)
            {
                double scale = (double)maxWidth / rw;
                outW = maxWidth;
                outH = Math.Max(1, (int)Math.Round(rh * scale));
                Bitmap scaled = new Bitmap(outW, outH, PixelFormat.Format24bppRgb);
                using (Graphics g2 = Graphics.FromImage(scaled))
                {
                    g2.InterpolationMode = InterpolationMode.HighQualityBicubic;
                    g2.DrawImage(bmp, 0, 0, outW, outH);
                }
                outputBmp = scaled;
                ownsOutputBmp = true;
            }

            if (grayscale)
            {
                Bitmap grayBmp = ConvertToGrayscaleBitmap(outputBmp);
                if (ownsOutputBmp) outputBmp.Dispose();
                outputBmp = grayBmp;
                ownsOutputBmp = true;
            }

            try
            {
                if (drawGrid)
                {
                    DrawCoordinateGrid(outputBmp, rx, ry, rw, rh);
                }

                using (MemoryStream ms = new MemoryStream())
                {
                    ImageCodecInfo jpgEncoder = ImageCodecInfo.GetImageEncoders().First(c => c.FormatID == ImageFormat.Jpeg.Guid);
                    EncoderParameters encParams = new EncoderParameters(1);
                    encParams.Param[0] = new EncoderParameter(System.Drawing.Imaging.Encoder.Quality, (long)Math.Max(20, Math.Min(100, quality)));
                    outputBmp.Save(ms, jpgEncoder, encParams);
                    string b64 = Convert.ToBase64String(ms.ToArray());

                    var result = new Dictionary<string, object>();
                    result["unchanged"] = false;
                    result["image_base64"] = b64;
                    result["mime_type"] = "image/jpeg";
                    result["screen_width"] = origW;
                    result["screen_height"] = origH;
                    result["image_width"] = outW;
                    result["image_height"] = outH;
                    result["grid"] = drawGrid;
                    result["grayscale"] = grayscale;
                    if (hasRegion)
                    {
                        result["region"] = new int[] { rx, ry, rw, rh };
                    }
                    return result;
                }
            }
            finally
            {
                if (ownsOutputBmp) outputBmp.Dispose();
            }
        }
    }

    private static byte[] CaptureThumbnailBytes(int thumbW, int thumbH, int[] region)
    {
        Rectangle bounds = SystemInformation.VirtualScreen;
        int rx = 0;
        int ry = 0;
        int rw = bounds.Width;
        int rh = bounds.Height;

        if (region != null && region.Length == 4)
        {
            rx = Math.Max(0, Math.Min(bounds.Width - 1, region[0]));
            ry = Math.Max(0, Math.Min(bounds.Height - 1, region[1]));
            rw = Math.Max(1, Math.Min(bounds.Width - rx, region[2]));
            rh = Math.Max(1, Math.Min(bounds.Height - ry, region[3]));
        }

        using (Bitmap area = new Bitmap(rw, rh, PixelFormat.Format24bppRgb))
        {
            using (Graphics g = Graphics.FromImage(area))
            {
                g.CopyFromScreen(bounds.Left + rx, bounds.Top + ry, 0, 0, new Size(rw, rh), CopyPixelOperation.SourceCopy);
            }
            return ExtractThumbnailBytes(area, thumbW, thumbH);
        }
    }

    private static double ComputeFrameDiffRatio(byte[] a, byte[] b)
    {
        if (a == null || b == null || a.Length != b.Length || a.Length < 3) return 1.0;
        int changed = 0;
        int totalPixels = a.Length / 3;
        for (int i = 0; i + 2 < a.Length; i += 3)
        {
            int diff = Math.Abs(a[i] - b[i]) + Math.Abs(a[i + 1] - b[i + 1]) + Math.Abs(a[i + 2] - b[i + 2]);
            if (diff > 24) changed++;
        }
        return (double)changed / Math.Max(1, totalPixels);
    }

    public static Dictionary<string, object> WaitSettle(int timeoutMs, int stableMs, int intervalMs)
    {
        return WaitSettle(timeoutMs, stableMs, intervalMs, null, false, 5000, 0.002);
    }

    public static Dictionary<string, object> WaitSettle(
        int timeoutMs,
        int stableMs,
        int intervalMs,
        int[] region,
        bool requireChangeFirst,
        int changeStartTimeoutMs,
        double noiseThreshold)
    {
        int tMs = Math.Max(200, Math.Min(30000, timeoutMs));
        int sMs = Math.Max(100, Math.Min(tMs, stableMs));
        int iMs = Math.Max(50, Math.Min(2000, intervalMs));
        int changeWaitMs = Math.Max(200, Math.Min(tMs, changeStartTimeoutMs));
        double thresh = (noiseThreshold > 0.0 && noiseThreshold < 0.5) ? noiseThreshold : 0.002;

        Stopwatch totalSw = Stopwatch.StartNew();
        Stopwatch stableSw = Stopwatch.StartNew();
        byte[] prev = CaptureThumbnailBytes(160, 90, region);
        bool sawChange = false;
        bool changeTimedOut = false;
        int frames = 1;

        while (totalSw.ElapsedMilliseconds < tMs)
        {
            Thread.Sleep(iMs);
            byte[] curr = CaptureThumbnailBytes(160, 90, region);
            frames++;
            double ratio = ComputeFrameDiffRatio(prev, curr);
            prev = curr;

            if (ratio > thresh)
            {
                sawChange = true;
                stableSw.Restart();
            }
            else if (requireChangeFirst && !sawChange)
            {
                if (totalSw.ElapsedMilliseconds >= changeWaitMs)
                {
                    changeTimedOut = true;
                    var earlyRes = new Dictionary<string, object>();
                    earlyRes["settled"] = true;
                    earlyRes["saw_change"] = false;
                    earlyRes["change_timed_out"] = true;
                    earlyRes["elapsed_ms"] = totalSw.ElapsedMilliseconds;
                    earlyRes["frames"] = frames;
                    return earlyRes;
                }
                stableSw.Restart();
            }
            else if (stableSw.ElapsedMilliseconds >= sMs)
            {
                var okRes = new Dictionary<string, object>();
                okRes["settled"] = true;
                okRes["saw_change"] = sawChange;
                okRes["change_timed_out"] = changeTimedOut;
                okRes["elapsed_ms"] = totalSw.ElapsedMilliseconds;
                okRes["frames"] = frames;
                return okRes;
            }
        }

        var res = new Dictionary<string, object>();
        res["settled"] = false;
        res["saw_change"] = sawChange;
        res["change_timed_out"] = changeTimedOut;
        res["elapsed_ms"] = totalSw.ElapsedMilliseconds;
        res["frames"] = frames;
        return res;
    }

    public static void MoveMouse(int x, int y)
    {
        lock (InputLock)
        {
            TouchInputTimestamp();
            SetCursorPos(x, y);
            TouchInputTimestamp();
        }
    }

    public static void ClickMouse(int x, int y, string button, int clicks)
    {
        lock (InputLock)
        {
            TouchInputTimestamp();
            if (x >= 0 && y >= 0)
            {
                SetCursorPos(x, y);
                Thread.Sleep(25);
            }

            uint downFlag = MOUSEEVENTF_LEFTDOWN;
            uint upFlag = MOUSEEVENTF_LEFTUP;
            if (button == "right") { downFlag = MOUSEEVENTF_RIGHTDOWN; upFlag = MOUSEEVENTF_RIGHTUP; }
            else if (button == "middle") { downFlag = MOUSEEVENTF_MIDDLEDOWN; upFlag = MOUSEEVENTF_MIDDLEUP; }

            int count = Math.Max(1, Math.Min(3, clicks));
            for (int i = 0; i < count; i++)
            {
                INPUT[] inputs = new INPUT[2];
                inputs[0].type = INPUT_MOUSE;
                inputs[0].u.mi.dwFlags = downFlag;
                inputs[1].type = INPUT_MOUSE;
                inputs[1].u.mi.dwFlags = upFlag;
                SendInput(2, inputs, Marshal.SizeOf(typeof(INPUT)));
                if (i < count - 1) Thread.Sleep(50);
            }
            TouchInputTimestamp();
        }
    }

    public static void DragMouse(int x1, int y1, int x2, int y2, int steps)
    {
        lock (InputLock)
        {
            TouchInputTimestamp();
            SetCursorPos(x1, y1);
            Thread.Sleep(30);
            INPUT[] down = new INPUT[1];
            down[0].type = INPUT_MOUSE;
            down[0].u.mi.dwFlags = MOUSEEVENTF_LEFTDOWN;
            SendInput(1, down, Marshal.SizeOf(typeof(INPUT)));

            int s = Math.Max(5, Math.Min(60, steps));
            for (int i = 1; i <= s; i++)
            {
                int nx = x1 + (int)Math.Round((x2 - x1) * (double)i / s);
                int ny = y1 + (int)Math.Round((y2 - y1) * (double)i / s);
                SetCursorPos(nx, ny);
                Thread.Sleep(12);
            }

            INPUT[] up = new INPUT[1];
            up[0].type = INPUT_MOUSE;
            up[0].u.mi.dwFlags = MOUSEEVENTF_LEFTUP;
            SendInput(1, up, Marshal.SizeOf(typeof(INPUT)));
            TouchInputTimestamp();
        }
    }

    public static void ScrollMouse(int x, int y, int delta)
    {
        lock (InputLock)
        {
            TouchInputTimestamp();
            if (x >= 0 && y >= 0) { SetCursorPos(x, y); Thread.Sleep(20); }
            INPUT[] inputs = new INPUT[1];
            inputs[0].type = INPUT_MOUSE;
            inputs[0].u.mi.dwFlags = MOUSEEVENTF_WHEEL;
            inputs[0].u.mi.mouseData = unchecked((uint)delta);
            SendInput(1, inputs, Marshal.SizeOf(typeof(INPUT)));
            TouchInputTimestamp();
        }
    }

    public static void TypeUnicode(string text, bool pressEnter)
    {
        lock (InputLock)
        {
            TouchInputTimestamp();
            if (!string.IsNullOrEmpty(text))
            {
                foreach (char c in text)
                {
                    if (c == '\r') continue;
                    if (c == '\n')
                    {
                        SendHotkeyInternal(new[] { "enter" });
                        continue;
                    }
                    INPUT[] inputs = new INPUT[2];
                    inputs[0].type = INPUT_KEYBOARD;
                    inputs[0].u.ki.wScan = (ushort)c;
                    inputs[0].u.ki.dwFlags = KEYEVENTF_UNICODE;
                    inputs[1].type = INPUT_KEYBOARD;
                    inputs[1].u.ki.wScan = (ushort)c;
                    inputs[1].u.ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP;
                    SendInput(2, inputs, Marshal.SizeOf(typeof(INPUT)));
                    Thread.Sleep(5);
                }
            }
            if (pressEnter)
            {
                Thread.Sleep(20);
                SendHotkeyInternal(new[] { "enter" });
            }
            TouchInputTimestamp();
        }
    }

    private static readonly Dictionary<string, ushort> KeyMap = new Dictionary<string, ushort>(StringComparer.OrdinalIgnoreCase)
    {
        {"ctrl", 0x11}, {"control", 0x11}, {"lctrl", 0xA2}, {"rctrl", 0xA3},
        {"alt", 0x12}, {"menu", 0x12}, {"shift", 0x10}, {"lshift", 0xA0}, {"rshift", 0xA1},
        {"win", 0x5B}, {"lwin", 0x5B}, {"meta", 0x5B},
        {"enter", 0x0D}, {"return", 0x0D}, {"tab", 0x09}, {"esc", 0x1B}, {"escape", 0x1B},
        {"space", 0x20}, {"backspace", 0x08}, {"delete", 0x2E}, {"del", 0x2E}, {"insert", 0x2D}, {"ins", 0x2D},
        {"home", 0x24}, {"end", 0x23}, {"pageup", 0x21}, {"pgup", 0x21}, {"pagedown", 0x22}, {"pgdn", 0x22},
        {"left", 0x25}, {"up", 0x26}, {"right", 0x27}, {"down", 0x28},
        {"f1", 0x70}, {"f2", 0x71}, {"f3", 0x72}, {"f4", 0x73}, {"f5", 0x74}, {"f6", 0x75},
        {"f7", 0x76}, {"f8", 0x77}, {"f9", 0x78}, {"f10", 0x79}, {"f11", 0x7A}, {"f12", 0x7B},
        {"printscreen", 0x2C}, {"capslock", 0x14}
    };

    private static ushort ResolveVk(string key)
    {
        if (KeyMap.ContainsKey(key)) return KeyMap[key];
        if (key.Length == 1)
        {
            char c = char.ToUpperInvariant(key[0]);
            if ((c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9')) return (ushort)c;
        }
        throw new ArgumentException("Unknown key: " + key);
    }

    private static bool IsExtended(ushort vk)
    {
        return vk == 0x21 || vk == 0x22 || vk == 0x23 || vk == 0x24 ||
               vk == 0x25 || vk == 0x26 || vk == 0x27 || vk == 0x28 ||
               vk == 0x2D || vk == 0x2E || vk == 0x5B || vk == 0x5C;
    }

    private static void SendHotkeyInternal(string[] keys)
    {
        ushort[] vks = keys.Select(ResolveVk).ToArray();
        var list = new List<INPUT>();
        foreach (ushort vk in vks)
        {
            INPUT inp = new INPUT();
            inp.type = INPUT_KEYBOARD;
            inp.u.ki.wVk = vk;
            inp.u.ki.dwFlags = IsExtended(vk) ? KEYEVENTF_EXTENDEDKEY : 0;
            list.Add(inp);
        }
        for (int i = vks.Length - 1; i >= 0; i--)
        {
            ushort vk = vks[i];
            INPUT inp = new INPUT();
            inp.type = INPUT_KEYBOARD;
            inp.u.ki.wVk = vk;
            inp.u.ki.dwFlags = KEYEVENTF_KEYUP | (IsExtended(vk) ? KEYEVENTF_EXTENDEDKEY : 0);
            list.Add(inp);
        }
        SendInput((uint)list.Count, list.ToArray(), Marshal.SizeOf(typeof(INPUT)));
    }

    public static void SendHotkey(string[] keys)
    {
        lock (InputLock)
        {
            TouchInputTimestamp();
            SendHotkeyInternal(keys);
            TouchInputTimestamp();
        }
    }

    public static string GetClipboardText()
    {
        string result = "";
        Exception ex = null;
        Thread t = new Thread(() =>
        {
            try { if (Clipboard.ContainsText()) result = Clipboard.GetText(); }
            catch (Exception e) { ex = e; }
        });
        t.SetApartmentState(ApartmentState.STA);
        t.Start();
        t.Join(2000);
        if (ex != null) throw ex;
        return result;
    }

    public static void SetClipboardText(string text)
    {
        Exception ex = null;
        Thread t = new Thread(() =>
        {
            try
            {
                if (string.IsNullOrEmpty(text)) Clipboard.Clear();
                else Clipboard.SetText(text);
            }
            catch (Exception e) { ex = e; }
        });
        t.SetApartmentState(ApartmentState.STA);
        t.Start();
        t.Join(2000);
        if (ex != null) throw ex;
    }

    public static string[] SetClipboardFileDropList(string[] paths)
    {
        if (paths == null || paths.Length == 0)
            throw new ArgumentException("paths must not be empty");

        var resolved = new List<string>();
        foreach (string raw in paths)
        {
            if (string.IsNullOrWhiteSpace(raw)) continue;
            string full = Path.GetFullPath(raw.Trim());
            if (!File.Exists(full) && !Directory.Exists(full))
                throw new FileNotFoundException("VM path not found: " + full);
            resolved.Add(full);
        }
        if (resolved.Count == 0)
            throw new ArgumentException("No valid paths provided");

        Exception ex = null;
        Thread t = new Thread(() =>
        {
            try
            {
                var sc = new StringCollection();
                foreach (string p in resolved) sc.Add(p);
                Clipboard.SetFileDropList(sc);
            }
            catch (Exception e) { ex = e; }
        });
        t.SetApartmentState(ApartmentState.STA);
        t.Start();
        if (!t.Join(3000)) throw new TimeoutException("STA clipboard thread timed out");
        if (ex != null) throw ex;
        return resolved.ToArray();
    }

    public static Dictionary<string, object> SaveStreamWithSha256(Stream input, string destPath)
    {
        string fullPath = Path.GetFullPath(destPath);
        string dir = Path.GetDirectoryName(fullPath);
        if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);

        string tmpPath = fullPath + ".cua_upload_" + Guid.NewGuid().ToString("N").Substring(0, 8);
        long total = 0;
        string shaHex;

        try
        {
            using (var sha = SHA256.Create())
            using (var fs = new FileStream(tmpPath, FileMode.Create, FileAccess.Write, FileShare.None, 262144))
            {
                byte[] buffer = new byte[262144];
                int read;
                while ((read = input.Read(buffer, 0, buffer.Length)) > 0)
                {
                    fs.Write(buffer, 0, read);
                    sha.TransformBlock(buffer, 0, read, null, 0);
                    total += read;
                }
                sha.TransformFinalBlock(new byte[0], 0, 0);
                shaHex = BitConverter.ToString(sha.Hash).Replace("-", "").ToLowerInvariant();
            }

            if (File.Exists(fullPath)) File.Delete(fullPath);
            File.Move(tmpPath, fullPath);
        }
        catch
        {
            try { if (File.Exists(tmpPath)) File.Delete(tmpPath); } catch { }
            throw;
        }

        var res = new Dictionary<string, object>();
        res["ok"] = true;
        res["path"] = fullPath;
        res["size"] = total;
        res["sha256"] = shaHex;
        return res;
    }

    public static string ComputeFileSha256(string filePath)
    {
        using (var sha = SHA256.Create())
        using (var fs = new FileStream(filePath, FileMode.Open, FileAccess.Read, FileShare.ReadWrite, 262144))
        {
            byte[] hash = sha.ComputeHash(fs);
            return BitConverter.ToString(hash).Replace("-", "").ToLowerInvariant();
        }
    }

    public static void CopyFileToStream(string filePath, Stream output)
    {
        using (var fs = new FileStream(filePath, FileMode.Open, FileAccess.Read, FileShare.ReadWrite, 262144))
        {
            byte[] buffer = new byte[262144];
            int read;
            while ((read = fs.Read(buffer, 0, buffer.Length)) > 0)
            {
                output.Write(buffer, 0, read);
            }
        }
    }

    public static Dictionary<string, object> GetForegroundInfo()
    {
        IntPtr hwnd = GetForegroundWindow();
        StringBuilder sb = new StringBuilder(512);
        GetWindowText(hwnd, sb, sb.Capacity);
        uint pid = 0;
        GetWindowThreadProcessId(hwnd, out pid);
        string procName = "";
        try { procName = Process.GetProcessById((int)pid).ProcessName; } catch { }
        Rectangle bounds = SystemInformation.VirtualScreen;

        var info = new Dictionary<string, object>();
        info["hostname"] = Environment.MachineName;
        info["os"] = Environment.OSVersion.VersionString;
        info["screen_width"] = bounds.Width;
        info["screen_height"] = bounds.Height;
        info["foreground_title"] = sb.ToString();
        info["foreground_process"] = procName;
        info["foreground_pid"] = (int)pid;
        return info;
    }

    public static List<Dictionary<string, object>> ListWindows()
    {
        var results = new List<Dictionary<string, object>>();
        EnumWindows((hwnd, lParam) =>
        {
            if (!IsWindowVisible(hwnd)) return true;
            StringBuilder sb = new StringBuilder(256);
            GetWindowText(hwnd, sb, sb.Capacity);
            string title = sb.ToString().Trim();
            if (string.IsNullOrEmpty(title)) return true;

            uint pid = 0;
            GetWindowThreadProcessId(hwnd, out pid);
            string procName = "";
            try { procName = Process.GetProcessById((int)pid).ProcessName; } catch { }

            RECT r;
            GetWindowRect(hwnd, out r);
            if ((r.Right - r.Left) <= 0 || (r.Bottom - r.Top) <= 0) return true;

            var item = new Dictionary<string, object>();
            item["hwnd"] = hwnd.ToInt64();
            item["pid"] = (int)pid;
            item["process"] = procName;
            item["title"] = title;
            item["left"] = r.Left;
            item["top"] = r.Top;
            item["width"] = r.Right - r.Left;
            item["height"] = r.Bottom - r.Top;
            results.Add(item);
            return true;
        }, IntPtr.Zero);
        return results;
    }

    public static bool FocusWindow(string titleContains, int pid)
    {
        IntPtr target = IntPtr.Zero;
        EnumWindows((hwnd, lParam) =>
        {
            if (!IsWindowVisible(hwnd)) return true;
            StringBuilder sb = new StringBuilder(256);
            GetWindowText(hwnd, sb, sb.Capacity);
            string title = sb.ToString();
            uint wpid = 0;
            GetWindowThreadProcessId(hwnd, out wpid);

            bool matchPid = (pid > 0 && (int)wpid == pid);
            bool matchTitle = (!string.IsNullOrEmpty(titleContains) && title.IndexOf(titleContains, StringComparison.OrdinalIgnoreCase) >= 0);

            if (matchPid || matchTitle)
            {
                target = hwnd;
                return false;
            }
            return true;
        }, IntPtr.Zero);

        if (target == IntPtr.Zero) return false;
        ShowWindow(target, 9); // SW_RESTORE
        SetForegroundWindow(target);
        return true;
    }

    private static string GetWinClass(IntPtr hWnd)
    {
        if (hWnd == IntPtr.Zero) return "";
        StringBuilder sb = new StringBuilder(128);
        GetClassName(hWnd, sb, sb.Capacity);
        return sb.ToString();
    }

    private static string GetWinText(IntPtr hWnd)
    {
        if (hWnd == IntPtr.Zero) return "";
        StringBuilder sb = new StringBuilder(512);
        GetWindowText(hWnd, sb, sb.Capacity);
        return sb.ToString();
    }

    private static bool HasAncestorClass(IntPtr hWnd, IntPtr rootStop, string targetClass)
    {
        IntPtr cur = GetParent(hWnd);
        int guard = 0;
        while (cur != IntPtr.Zero && cur != rootStop && guard < 16)
        {
            if (string.Equals(GetWinClass(cur), targetClass, StringComparison.OrdinalIgnoreCase))
                return true;
            cur = GetParent(cur);
            guard++;
        }
        return false;
    }

    private static IntPtr FindPrimaryFileDialog(out List<IntPtr> allDialogs)
    {
        var dialogs = new List<IntPtr>();
        EnumWindows((hwnd, lParam) =>
        {
            if (!IsWindowVisible(hwnd)) return true;
            if (string.Equals(GetWinClass(hwnd), "#32770", StringComparison.OrdinalIgnoreCase))
            {
                dialogs.Add(hwnd);
            }
            return true;
        }, IntPtr.Zero);

        allDialogs = dialogs;
        IntPtr fallbackWithEdit = IntPtr.Zero;

        foreach (IntPtr dlg in dialogs)
        {
            bool hasFileShell = false;
            bool hasEdit = false;
            EnumChildWindows(dlg, (child, lp) =>
            {
                string cls = GetWinClass(child);
                if (string.Equals(cls, "ComboBoxEx32", StringComparison.OrdinalIgnoreCase) ||
                    string.Equals(cls, "DUIViewWndClassName", StringComparison.OrdinalIgnoreCase))
                {
                    hasFileShell = true;
                }
                else if (string.Equals(cls, "Edit", StringComparison.OrdinalIgnoreCase) && IsWindowVisible(child) && IsWindowEnabled(child))
                {
                    hasEdit = true;
                }
                return true;
            }, IntPtr.Zero);

            if (hasFileShell && hasEdit)
                return dlg;
            if (hasEdit && fallbackWithEdit == IntPtr.Zero)
                fallbackWithEdit = dlg;
        }
        return fallbackWithEdit;
    }

    public static Dictionary<string, object> FillFileDialog(string filePath, int timeoutMs)
    {
        if (string.IsNullOrWhiteSpace(filePath))
            throw new ArgumentException("filePath must not be empty");

        string targetPath = filePath.Trim();
        int limitMs = Math.Max(500, Math.Min(30000, timeoutMs));
        Stopwatch sw = Stopwatch.StartNew();

        IntPtr hDlg = IntPtr.Zero;
        List<IntPtr> initialDialogs = new List<IntPtr>();

        while (sw.ElapsedMilliseconds < limitMs)
        {
            hDlg = FindPrimaryFileDialog(out initialDialogs);
            if (hDlg != IntPtr.Zero)
                break;
            Thread.Sleep(120);
        }

        var res = new Dictionary<string, object>();
        if (hDlg == IntPtr.Zero)
        {
            res["ok"] = false;
            res["error"] = "No visible #32770 file dialog found within " + limitMs.ToString() + "ms";
            res["elapsed_ms"] = sw.ElapsedMilliseconds;
            return res;
        }

        string dlgTitle = GetWinText(hDlg);
        IntPtr edit1148 = IntPtr.Zero;
        IntPtr editDui = IntPtr.Zero;
        IntPtr editAny = IntPtr.Zero;
        IntPtr okBtn = IntPtr.Zero;
        IntPtr namedBtn = IntPtr.Zero;

        EnumChildWindows(hDlg, (child, lp) =>
        {
            string cls = GetWinClass(child);
            int cid = GetDlgCtrlID(child);

            if (string.Equals(cls, "Edit", StringComparison.OrdinalIgnoreCase) && IsWindowVisible(child) && IsWindowEnabled(child))
            {
                if (cid == 1148 || HasAncestorClass(child, hDlg, "ComboBoxEx32"))
                {
                    if (edit1148 == IntPtr.Zero) edit1148 = child;
                }
                else if (cid == 1001 || HasAncestorClass(child, hDlg, "DUIViewWndClassName") || HasAncestorClass(child, hDlg, "FloatNotifySink"))
                {
                    if (editDui == IntPtr.Zero) editDui = child;
                }
                else if (editAny == IntPtr.Zero)
                {
                    editAny = child;
                }
            }
            else if (string.Equals(cls, "Button", StringComparison.OrdinalIgnoreCase) && IsWindowVisible(child) && IsWindowEnabled(child))
            {
                if (cid == IDOK && okBtn == IntPtr.Zero)
                {
                    okBtn = child;
                }
                else if (namedBtn == IntPtr.Zero)
                {
                    string btxt = GetWinText(child).Replace("&", "").Trim();
                    if (btxt.IndexOf("打开", StringComparison.OrdinalIgnoreCase) >= 0 ||
                        btxt.IndexOf("保存", StringComparison.OrdinalIgnoreCase) >= 0 ||
                        string.Equals(btxt, "Open", StringComparison.OrdinalIgnoreCase) ||
                        string.Equals(btxt, "Save", StringComparison.OrdinalIgnoreCase))
                    {
                        namedBtn = child;
                    }
                }
            }
            return true;
        }, IntPtr.Zero);

        IntPtr hEdit = edit1148 != IntPtr.Zero ? edit1148 : (editDui != IntPtr.Zero ? editDui : editAny);
        if (hEdit == IntPtr.Zero)
        {
            res["ok"] = false;
            res["dialog_title"] = dlgTitle;
            res["error"] = "Filename Edit control not found inside #32770 dialog";
            res["elapsed_ms"] = sw.ElapsedMilliseconds;
            return res;
        }

        lock (InputLock)
        {
            TouchInputTimestamp();
            ShowWindow(hDlg, 9);
            SetForegroundWindow(hDlg);
            Thread.Sleep(40);

            SendMessage(hEdit, WM_SETTEXT, IntPtr.Zero, targetPath);

            int editId = GetDlgCtrlID(hEdit) & 0xFFFF;
            IntPtr editParent = GetParent(hEdit);
            if (editParent != IntPtr.Zero)
            {
                IntPtr wpEdit = (IntPtr)((EN_CHANGE << 16) | editId);
                SendMessage(editParent, WM_COMMAND, wpEdit, hEdit);

                string parentCls = GetWinClass(editParent);
                if (string.Equals(parentCls, "ComboBox", StringComparison.OrdinalIgnoreCase))
                {
                    int cbId = GetDlgCtrlID(editParent) & 0xFFFF;
                    IntPtr cbParent = GetParent(editParent);
                    if (cbParent != IntPtr.Zero)
                    {
                        IntPtr wpCb = (IntPtr)((CBN_EDITCHANGE << 16) | cbId);
                        SendMessage(cbParent, WM_COMMAND, wpCb, editParent);
                    }
                }
            }

            Thread.Sleep(60);
            IntPtr hConfirm = okBtn != IntPtr.Zero ? okBtn : namedBtn;
            if (hConfirm != IntPtr.Zero)
            {
                PostMessage(hConfirm, BM_CLICK, IntPtr.Zero, IntPtr.Zero);
            }
            else
            {
                PostMessage(hDlg, WM_COMMAND, (IntPtr)IDOK, IntPtr.Zero);
            }
            TouchInputTimestamp();
        }

        Stopwatch closeSw = Stopwatch.StartNew();
        while (closeSw.ElapsedMilliseconds < 2500)
        {
            Thread.Sleep(100);
            if (!IsWindow(hDlg) || !IsWindowVisible(hDlg))
            {
                res["ok"] = true;
                res["closed"] = true;
                res["dialog_title"] = dlgTitle;
                res["path"] = targetPath;
                res["elapsed_ms"] = sw.ElapsedMilliseconds;
                return res;
            }

            // Detect child alert/confirmation #32770 popup (e.g. file not found or overwrite prompt)
            string alertTitle = "";
            string alertMsg = "";
            EnumWindows((hwnd, lp) =>
            {
                if (hwnd == hDlg || !IsWindowVisible(hwnd)) return true;
                if (!string.Equals(GetWinClass(hwnd), "#32770", StringComparison.OrdinalIgnoreCase)) return true;
                if (initialDialogs.Contains(hwnd)) return true;

                alertTitle = GetWinText(hwnd);
                var statics = new List<string>();
                EnumChildWindows(hwnd, (ch, lp2) =>
                {
                    if (string.Equals(GetWinClass(ch), "Static", StringComparison.OrdinalIgnoreCase) && IsWindowVisible(ch))
                    {
                        string st = GetWinText(ch).Trim();
                        if (!string.IsNullOrEmpty(st)) statics.Add(st);
                    }
                    return true;
                }, IntPtr.Zero);
                alertMsg = string.Join(" ", statics.ToArray());
                return false;
            }, IntPtr.Zero);

            if (!string.IsNullOrEmpty(alertTitle) || !string.IsNullOrEmpty(alertMsg))
            {
                res["ok"] = false;
                res["closed"] = false;
                res["dialog_title"] = dlgTitle;
                res["alert_title"] = alertTitle;
                res["alert_text"] = alertMsg;
                res["error"] = "File dialog spawned alert popup: " + (string.IsNullOrEmpty(alertMsg) ? alertTitle : alertMsg);
                res["elapsed_ms"] = sw.ElapsedMilliseconds;
                return res;
            }
        }

        bool finallyClosed = (!IsWindow(hDlg) || !IsWindowVisible(hDlg));
        res["ok"] = finallyClosed;
        res["closed"] = finallyClosed;
        res["dialog_title"] = dlgTitle;
        res["path"] = targetPath;
        res["elapsed_ms"] = sw.ElapsedMilliseconds;
        if (!finallyClosed)
        {
            res["error"] = "File dialog remained open after submitting path";
        }
        return res;
    }

    private static bool RectsIntersect(int[] a, int[] b)
    {
        if (a == null || b == null || a.Length != 4 || b.Length != 4) return true;
        int ax2 = a[0] + a[2];
        int ay2 = a[1] + a[3];
        int bx2 = b[0] + b[2];
        int by2 = b[1] + b[3];
        return !(ax2 <= b[0] || bx2 <= a[0] || ay2 <= b[1] || by2 <= a[1]);
    }

    private static int[] IntersectRect(int[] a, int[] b)
    {
        if (a == null || a.Length != 4) return b;
        if (b == null || b.Length != 4) return a;
        int x1 = Math.Max(a[0], b[0]);
        int y1 = Math.Max(a[1], b[1]);
        int x2 = Math.Min(a[0] + a[2], b[0] + b[2]);
        int y2 = Math.Min(a[1] + a[3], b[1] + b[3]);
        if (x2 <= x1 || y2 <= y1) return null;
        return new int[] { x1, y1, x2 - x1, y2 - y1 };
    }

    private static int[] UnionRect(int[] a, int[] b)
    {
        if (a == null || a.Length != 4) return b;
        if (b == null || b.Length != 4) return a;
        int x1 = Math.Min(a[0], b[0]);
        int y1 = Math.Min(a[1], b[1]);
        int x2 = Math.Max(a[0] + a[2], b[0] + b[2]);
        int y2 = Math.Max(a[1] + a[3], b[1] + b[3]);
        return new int[] { x1, y1, x2 - x1, y2 - y1 };
    }

    private static int[] PadAndClampRect(int[] rect, int pad, int maxW, int maxH, int[] clampRegion)
    {
        if (rect == null || rect.Length != 4 || maxW <= 0 || maxH <= 0) return null;
        int x1 = Math.Max(0, rect[0] - pad);
        int y1 = Math.Max(0, rect[1] - pad);
        int x2 = Math.Min(maxW, rect[0] + rect[2] + pad);
        int y2 = Math.Min(maxH, rect[1] + rect[3] + pad);
        int[] padded = new int[] { x1, y1, Math.Max(1, x2 - x1), Math.Max(1, y2 - y1) };
        if (clampRegion != null && clampRegion.Length == 4)
        {
            int[] inter = IntersectRect(padded, clampRegion);
            if (inter != null) return inter;
        }
        return padded;
    }

    private static byte[] CaptureRawFrame24(out int width, out int height, out int stride)
    {
        Rectangle bounds = SystemInformation.VirtualScreen;
        width = Math.Max(1, bounds.Width);
        height = Math.Max(1, bounds.Height);
        using (Bitmap bmp = new Bitmap(width, height, PixelFormat.Format24bppRgb))
        {
            using (Graphics g = Graphics.FromImage(bmp))
            {
                g.CopyFromScreen(bounds.Left, bounds.Top, 0, 0, new Size(width, height), CopyPixelOperation.SourceCopy);
            }
            BitmapData data = bmp.LockBits(new Rectangle(0, 0, width, height), ImageLockMode.ReadOnly, PixelFormat.Format24bppRgb);
            try
            {
                stride = Math.Abs(data.Stride);
                byte[] buf = new byte[stride * height];
                Marshal.Copy(data.Scan0, buf, 0, buf.Length);
                return buf;
            }
            finally
            {
                bmp.UnlockBits(data);
            }
        }
    }

    private static int[] ComputeDirtyRectBlocks(
        byte[] prev,
        byte[] curr,
        int width,
        int height,
        int stride,
        out int changedBlocks,
        out int totalBlocks)
    {
        const int blockSize = 32;
        const int sampleStep = 4;
        const int pixelDiffThreshold = 28;
        const int minChangedSamplesPerBlock = 2;

        int cols = (width + blockSize - 1) / blockSize;
        int rows = (height + blockSize - 1) / blockSize;
        totalBlocks = cols * rows;
        changedBlocks = 0;

        if (prev == null || curr == null || prev.Length != curr.Length)
        {
            changedBlocks = totalBlocks;
            return new int[] { 0, 0, width, height };
        }

        int minX = width;
        int minY = height;
        int maxX = -1;
        int maxY = -1;

        for (int by = 0; by < rows; by++)
        {
            int y0 = by * blockSize;
            int y1 = Math.Min(height, y0 + blockSize);
            for (int bx = 0; bx < cols; bx++)
            {
                int x0 = bx * blockSize;
                int x1 = Math.Min(width, x0 + blockSize);
                int hits = 0;
                bool blockDirty = false;

                for (int y = y0; y < y1 && !blockDirty; y += sampleStep)
                {
                    int rowOff = y * stride;
                    for (int x = x0; x < x1; x += sampleStep)
                    {
                        int off = rowOff + x * 3;
                        int d = Math.Abs(prev[off] - curr[off]) +
                                Math.Abs(prev[off + 1] - curr[off + 1]) +
                                Math.Abs(prev[off + 2] - curr[off + 2]);
                        if (d > pixelDiffThreshold)
                        {
                            hits++;
                            if (hits >= minChangedSamplesPerBlock)
                            {
                                blockDirty = true;
                                break;
                            }
                        }
                    }
                }

                if (blockDirty)
                {
                    changedBlocks++;
                    if (x0 < minX) minX = x0;
                    if (y0 < minY) minY = y0;
                    if (x1 > maxX) maxX = x1;
                    if (y1 > maxY) maxY = y1;
                }
            }
        }

        if (changedBlocks == 0 || maxX <= minX || maxY <= minY)
        {
            return null;
        }
        return new int[] { minX, minY, maxX - minX, maxY - minY };
    }

    private static Dictionary<string, object> EncodeFrameCrop(
        byte[] frameBytes,
        int frameW,
        int frameH,
        int frameStride,
        int[] cropRect,
        int quality,
        int maxWidth,
        bool grayscale)
    {
        int rx = 0;
        int ry = 0;
        int rw = frameW;
        int rh = frameH;
        bool hasRegion = false;

        if (cropRect != null && cropRect.Length == 4)
        {
            rx = Math.Max(0, Math.Min(frameW - 1, cropRect[0]));
            ry = Math.Max(0, Math.Min(frameH - 1, cropRect[1]));
            rw = Math.Max(1, Math.Min(frameW - rx, cropRect[2]));
            rh = Math.Max(1, Math.Min(frameH - ry, cropRect[3]));
            hasRegion = true;
        }

        using (Bitmap cropBmp = new Bitmap(rw, rh, PixelFormat.Format24bppRgb))
        {
            BitmapData dst = cropBmp.LockBits(new Rectangle(0, 0, rw, rh), ImageLockMode.WriteOnly, PixelFormat.Format24bppRgb);
            try
            {
                int dstStride = Math.Abs(dst.Stride);
                int copyBytes = rw * 3;
                for (int row = 0; row < rh; row++)
                {
                    int srcOff = (ry + row) * frameStride + rx * 3;
                    IntPtr dstPtr = new IntPtr(dst.Scan0.ToInt64() + (long)row * dstStride);
                    Marshal.Copy(frameBytes, srcOff, dstPtr, copyBytes);
                }
            }
            finally
            {
                cropBmp.UnlockBits(dst);
            }

            Bitmap outputBmp = cropBmp;
            bool ownsOutput = false;
            int outW = rw;
            int outH = rh;

            if (maxWidth > 0 && rw > maxWidth)
            {
                double scale = (double)maxWidth / rw;
                outW = maxWidth;
                outH = Math.Max(1, (int)Math.Round(rh * scale));
                Bitmap scaled = new Bitmap(outW, outH, PixelFormat.Format24bppRgb);
                using (Graphics g2 = Graphics.FromImage(scaled))
                {
                    g2.InterpolationMode = InterpolationMode.HighQualityBicubic;
                    g2.DrawImage(cropBmp, 0, 0, outW, outH);
                }
                outputBmp = scaled;
                ownsOutput = true;
            }

            if (grayscale)
            {
                Bitmap grayBmp = ConvertToGrayscaleBitmap(outputBmp);
                if (ownsOutput) outputBmp.Dispose();
                outputBmp = grayBmp;
                ownsOutput = true;
            }

            try
            {
                using (MemoryStream ms = new MemoryStream())
                {
                    ImageCodecInfo jpgEncoder = ImageCodecInfo.GetImageEncoders().First(c => c.FormatID == ImageFormat.Jpeg.Guid);
                    EncoderParameters encParams = new EncoderParameters(1);
                    encParams.Param[0] = new EncoderParameter(System.Drawing.Imaging.Encoder.Quality, (long)Math.Max(20, Math.Min(100, quality)));
                    outputBmp.Save(ms, jpgEncoder, encParams);
                    string b64 = Convert.ToBase64String(ms.ToArray());

                    var result = new Dictionary<string, object>();
                    result["unchanged"] = false;
                    result["image_base64"] = b64;
                    result["mime_type"] = "image/jpeg";
                    result["screen_width"] = frameW;
                    result["screen_height"] = frameH;
                    result["image_width"] = outW;
                    result["image_height"] = outH;
                    result["grid"] = false;
                    result["grayscale"] = grayscale;
                    if (hasRegion)
                    {
                        result["region"] = new int[] { rx, ry, rw, rh };
                    }
                    return result;
                }
            }
            finally
            {
                if (ownsOutput) outputBmp.Dispose();
            }
        }
    }

    private static void FrameMonitorLoop()
    {
        while (true)
        {
            bool running;
            int activeFps;
            int idleFps;
            int idleAfterMs;
            lock (FrameMonitorLock)
            {
                running = _frameMonitorRunning;
                activeFps = _frameActiveFps;
                idleFps = _frameIdleFps;
                idleAfterMs = _frameIdleAfterMs;
            }
            if (!running) break;

            Stopwatch loopSw = Stopwatch.StartNew();
            try
            {
                Stopwatch capSw = Stopwatch.StartNew();
                int w, h, stride;
                byte[] curr = CaptureRawFrame24(out w, out h, out stride);
                capSw.Stop();

                byte[] prev;
                int prevW, prevH;
                lock (FrameMonitorLock)
                {
                    prev = _lastFrameBytes;
                    prevW = _lastFrameW;
                    prevH = _lastFrameH;
                }

                Stopwatch diffSw = Stopwatch.StartNew();
                int changedBlocks = 0;
                int totalBlocks = 1;
                int[] dirty = null;

                if (prev == null || prevW != w || prevH != h)
                {
                    dirty = new int[] { 0, 0, w, h };
                    changedBlocks = ((w + 31) / 32) * ((h + 31) / 32);
                    totalBlocks = Math.Max(1, changedBlocks);
                }
                else
                {
                    dirty = ComputeDirtyRectBlocks(prev, curr, w, h, stride, out changedBlocks, out totalBlocks);
                }
                diffSw.Stop();

                lock (FrameMonitorLock)
                {
                    _lastCaptureMs = capSw.ElapsedMilliseconds;
                    _lastDiffMs = diffSw.ElapsedMilliseconds;
                    _lastFrameBytes = curr;
                    _lastFrameW = w;
                    _lastFrameH = h;
                    _lastFrameStride = stride;
                    _lastTotalBlocks = totalBlocks;

                    if (dirty != null)
                    {
                        _frameSeq++;
                        long nowTicks = DateTime.UtcNow.Ticks;
                        double ratio = (double)changedBlocks / Math.Max(1, totalBlocks);
                        _lastDirtyRect = dirty;
                        _lastChangedBlocks = changedBlocks;
                        _lastDiffRatio = Math.Round(ratio, 6);
                        _lastChangeUtcTicks = nowTicks;

                        var ev = new DirtyEvent();
                        ev.Seq = _frameSeq;
                        ev.X = dirty[0];
                        ev.Y = dirty[1];
                        ev.W = dirty[2];
                        ev.H = dirty[3];
                        ev.ChangedBlocks = changedBlocks;
                        ev.DiffRatio = _lastDiffRatio;
                        ev.UtcTicks = nowTicks;
                        _recentDirtyEvents.Add(ev);
                        if (_recentDirtyEvents.Count > MaxDirtyEventHistory)
                        {
                            _recentDirtyEvents.RemoveAt(0);
                        }
                        Monitor.PulseAll(FrameMonitorLock);
                    }
                }
            }
            catch
            {
                Thread.Sleep(250);
            }

            long actTicks = Interlocked.Read(ref _lastFrameActivityTicks);
            double sinceActMs = (DateTime.UtcNow - new DateTime(actTicks, DateTimeKind.Utc)).TotalMilliseconds;
            int targetFps = (sinceActMs <= idleAfterMs) ? activeFps : idleFps;
            int targetPeriodMs = Math.Max(50, 1000 / Math.Max(1, targetFps));
            int sleepMs = targetPeriodMs - (int)loopSw.ElapsedMilliseconds;
            if (sleepMs > 5)
            {
                Thread.Sleep(sleepMs);
            }
        }
    }

    public static Dictionary<string, object> StartFrameMonitor(int activeFps, int idleFps, int idleAfterMs)
    {
        lock (FrameMonitorLock)
        {
            _frameActiveFps = Math.Max(2, Math.Min(15, activeFps));
            _frameIdleFps = Math.Max(1, Math.Min(_frameActiveFps, idleFps));
            _frameIdleAfterMs = Math.Max(1000, Math.Min(60000, idleAfterMs));

            if (!_frameMonitorRunning)
            {
                _frameMonitorRunning = true;
                _frameMonitorThread = new Thread(FrameMonitorLoop);
                _frameMonitorThread.IsBackground = true;
                _frameMonitorThread.Name = "CuaFrameMonitor";
                _frameMonitorThread.Start();
            }
        }
        TouchFrameActivity();
        return GetFrameState();
    }

    public static void StopFrameMonitor()
    {
        Thread t = null;
        lock (FrameMonitorLock)
        {
            _frameMonitorRunning = false;
            t = _frameMonitorThread;
            _frameMonitorThread = null;
            Monitor.PulseAll(FrameMonitorLock);
        }
        if (t != null)
        {
            try { t.Join(1000); } catch { }
        }
    }

    public static Dictionary<string, object> GetFrameState()
    {
        lock (FrameMonitorLock)
        {
            var d = new Dictionary<string, object>();
            d["running"] = _frameMonitorRunning;
            d["frame_seq"] = _frameSeq;
            d["screen_width"] = _lastFrameW;
            d["screen_height"] = _lastFrameH;
            d["dirty_rect"] = _lastDirtyRect != null ? (object)new int[] { _lastDirtyRect[0], _lastDirtyRect[1], _lastDirtyRect[2], _lastDirtyRect[3] } : null;
            d["changed_blocks"] = _lastChangedBlocks;
            d["total_blocks"] = _lastTotalBlocks;
            d["diff_ratio"] = _lastDiffRatio;
            d["active_fps"] = _frameActiveFps;
            d["idle_fps"] = _frameIdleFps;
            d["capture_ms"] = _lastCaptureMs;
            d["diff_ms"] = _lastDiffMs;
            d["last_change_utc"] = _lastChangeUtcTicks > 0 ? new DateTime(_lastChangeUtcTicks, DateTimeKind.Utc).ToString("o") : "";
            return d;
        }
    }

    private static bool RectInside(int[] inner, int[] outer)
    {
        if (inner == null || outer == null || inner.Length != 4 || outer.Length != 4) return false;
        return inner[0] >= outer[0] &&
               inner[1] >= outer[1] &&
               (inner[0] + inner[2]) <= (outer[0] + outer[2]) &&
               (inner[1] + inner[3]) <= (outer[1] + outer[3]);
    }

    private static bool IsIgnorableDirtyRect(
        int[] dirtyRect,
        int screenW,
        int screenH,
        int[] watchRegion,
        bool ignoreClock,
        bool ignoreCursorNoise,
        int minArea)
    {
        if (dirtyRect == null || dirtyRect.Length != 4) return false;
        int dw = dirtyRect[2];
        int dh = dirtyRect[3];
        if (dw <= 0 || dh <= 0) return true;

        if (ignoreClock && screenW >= 640 && screenH >= 480)
        {
            // Cover bottom-right taskbar clock strip including 32px block alignment margin
            int[] clockStrip = new int[] { Math.Max(0, screenW - 192), Math.Max(0, screenH - 64), 192, 64 };
            bool watchTargetsClock = (watchRegion != null && RectsIntersect(watchRegion, clockStrip));
            if (!watchTargetsClock && RectInside(dirtyRect, clockStrip))
            {
                return true;
            }
        }

        if (ignoreCursorNoise)
        {
            if (dw * dh < minArea) return true;
            if (dw <= 12 && dh <= 28) return true;
        }

        return false;
    }

    private static int[] GetMergedDirtyRectLocked(long sinceSeq, int[] watchRegion, out int totalChangedBlocks, out double maxDiffRatio)
    {
        int ignoredNoise;
        long matchedSeq;
        return GetMergedDirtyRectLocked(sinceSeq, watchRegion, false, false, out totalChangedBlocks, out maxDiffRatio, out ignoredNoise, out matchedSeq);
    }

    private static int[] GetMergedDirtyRectLocked(
        long sinceSeq,
        int[] watchRegion,
        bool ignoreClock,
        bool ignoreCursorNoise,
        out int totalChangedBlocks,
        out double maxDiffRatio,
        out int skippedNoiseEvents,
        out long lastMatchedSeq)
    {
        totalChangedBlocks = 0;
        maxDiffRatio = 0.0;
        skippedNoiseEvents = 0;
        lastMatchedSeq = sinceSeq;
        int[] merged = null;
        bool matchedAny = false;

        foreach (DirtyEvent ev in _recentDirtyEvents)
        {
            if (ev.Seq <= sinceSeq) continue;
            int[] r = new int[] { ev.X, ev.Y, ev.W, ev.H };
            if (watchRegion != null && !RectsIntersect(r, watchRegion)) continue;
            if (IsIgnorableDirtyRect(r, _lastFrameW, _lastFrameH, watchRegion, ignoreClock, ignoreCursorNoise, 128))
            {
                skippedNoiseEvents++;
                continue;
            }
            matchedAny = true;
            merged = UnionRect(merged, r);
            totalChangedBlocks += ev.ChangedBlocks;
            if (ev.DiffRatio > maxDiffRatio) maxDiffRatio = ev.DiffRatio;
            if (ev.Seq > lastMatchedSeq) lastMatchedSeq = ev.Seq;
        }

        if (!matchedAny && _frameSeq > sinceSeq && _recentDirtyEvents.Count > 0 && sinceSeq < _recentDirtyEvents[0].Seq)
        {
            merged = watchRegion != null ? new int[] { watchRegion[0], watchRegion[1], watchRegion[2], watchRegion[3] } : new int[] { 0, 0, _lastFrameW, _lastFrameH };
            totalChangedBlocks = _lastTotalBlocks;
            maxDiffRatio = 1.0;
            lastMatchedSeq = _frameSeq;
        }
        return merged;
    }

    public static Dictionary<string, object> WaitForFrameChange(
        long sinceSeq,
        int timeoutMs,
        int settleMs,
        int[] watchRegion,
        bool includeImage,
        int quality,
        int maxWidth,
        bool grayscale)
    {
        return WaitForFrameChange(sinceSeq, timeoutMs, settleMs, watchRegion, includeImage, quality, maxWidth, grayscale, 0, true, true);
    }

    public static Dictionary<string, object> WaitForFrameChange(
        long sinceSeq,
        int timeoutMs,
        int settleMs,
        int[] watchRegion,
        bool includeImage,
        int quality,
        int maxWidth,
        bool grayscale,
        int maxCoalesceMs,
        bool ignoreClock,
        bool ignoreCursorNoise)
    {
        if (!_frameMonitorRunning)
        {
            StartFrameMonitor(_frameActiveFps, _frameIdleFps, _frameIdleAfterMs);
        }
        TouchFrameActivity();

        int tMs = Math.Max(100, Math.Min(60000, timeoutMs));
        int sMs = Math.Max(0, Math.Min(5000, settleMs));
        int effectiveMaxCoalesce = 0;
        if (sMs > 0)
        {
            if (maxCoalesceMs > 0)
            {
                effectiveMaxCoalesce = Math.Max(sMs, Math.Min(tMs, maxCoalesceMs));
            }
            else
            {
                effectiveMaxCoalesce = Math.Min(tMs, Math.Max(sMs * 4, 1500));
            }
        }
        Stopwatch sw = Stopwatch.StartNew();

        long baseSeq = sinceSeq;
        bool changed = false;
        bool coalesceCapped = false;
        int[] mergedDirty = null;
        int changedBlocks = 0;
        double diffRatio = 0.0;
        int skippedNoiseCount = 0;
        long finalSeq = 0;
        byte[] snapBytes = null;
        int snapW = 0;
        int snapH = 0;
        int snapStride = 0;
        long lastCapMs = 0;
        long lastDiffMs = 0;

        lock (FrameMonitorLock)
        {
            if (baseSeq < 0) baseSeq = _frameSeq;
            if (baseSeq == 0) baseSeq = _frameSeq;

            long observedSeq = baseSeq;
            long firstChangeSeenMs = -1;
            long lastChangeSeenMs = -1;

            while (true)
            {
                int cb;
                double dr;
                int skippedNoise;
                long matchedSeq;
                int[] dirty = GetMergedDirtyRectLocked(baseSeq, watchRegion, ignoreClock, ignoreCursorNoise, out cb, out dr, out skippedNoise, out matchedSeq);
                skippedNoiseCount = skippedNoise;
                if (dirty != null)
                {
                    long nowMs = sw.ElapsedMilliseconds;
                    if (firstChangeSeenMs < 0)
                    {
                        firstChangeSeenMs = nowMs;
                    }
                    if (matchedSeq > observedSeq)
                    {
                        observedSeq = matchedSeq;
                        lastChangeSeenMs = nowMs;
                    }
                    changed = true;
                    mergedDirty = dirty;
                    changedBlocks = cb;
                    diffRatio = dr;

                    if (sMs <= 0)
                    {
                        break;
                    }
                    long quietMs = nowMs - lastChangeSeenMs;
                    if (quietMs >= sMs)
                    {
                        break;
                    }
                    long coalesceElapsedMs = nowMs - firstChangeSeenMs;
                    if (effectiveMaxCoalesce > 0 && coalesceElapsedMs >= effectiveMaxCoalesce)
                    {
                        coalesceCapped = true;
                        break;
                    }
                    long remTotal = tMs - nowMs;
                    if (remTotal <= 0)
                    {
                        break;
                    }
                    long remQuiet = Math.Max(10, sMs - quietMs);
                    long remCoalesce = effectiveMaxCoalesce > 0 ? Math.Max(10, effectiveMaxCoalesce - coalesceElapsedMs) : remTotal;
                    int waitStep = (int)Math.Min(remTotal, Math.Min(remQuiet, remCoalesce));
                    Monitor.Wait(FrameMonitorLock, Math.Max(10, waitStep));
                }
                else
                {
                    long rem = tMs - sw.ElapsedMilliseconds;
                    if (rem <= 0)
                    {
                        break;
                    }
                    Monitor.Wait(FrameMonitorLock, (int)Math.Min(rem, 500));
                }
            }

            finalSeq = _frameSeq;
            snapW = _lastFrameW;
            snapH = _lastFrameH;
            snapStride = _lastFrameStride;
            lastCapMs = _lastCaptureMs;
            lastDiffMs = _lastDiffMs;
            if (includeImage && changed && _lastFrameBytes != null && mergedDirty != null)
            {
                snapBytes = _lastFrameBytes;
            }
        }

        Dictionary<string, object> res;
        if (includeImage && changed && snapBytes != null && mergedDirty != null)
        {
            int[] crop = PadAndClampRect(mergedDirty, 10, snapW, snapH, watchRegion);
            res = EncodeFrameCrop(snapBytes, snapW, snapH, snapStride, crop, quality, maxWidth, grayscale);
        }
        else
        {
            res = new Dictionary<string, object>();
            res["unchanged"] = !changed;
            res["screen_width"] = snapW;
            res["screen_height"] = snapH;
        }

        res["ok"] = true;
        res["changed"] = changed;
        res["timed_out"] = !changed;
        res["coalesce_capped"] = coalesceCapped;
        res["worker_ignored_noise_events"] = skippedNoiseCount;
        res["frame_seq"] = finalSeq;
        res["since_seq"] = baseSeq;
        res["dirty_rect"] = mergedDirty;
        res["changed_blocks"] = changedBlocks;
        res["diff_ratio"] = Math.Round(diffRatio, 6);
        res["elapsed_ms"] = sw.ElapsedMilliseconds;
        res["capture_ms"] = lastCapMs;
        res["diff_ms"] = lastDiffMs;
        return res;
    }

    public static Dictionary<string, object> WaitForFrameMetaEvent(
        long sinceSeq,
        int timeoutMs,
        int[] watchRegion,
        bool ignoreClock,
        bool ignoreCursorNoise)
    {
        if (!_frameMonitorRunning)
        {
            StartFrameMonitor(_frameActiveFps, _frameIdleFps, _frameIdleAfterMs);
        }
        // Intentionally do NOT call TouchFrameActivity() here so passive SSE subscribers
        // allow FrameMonitorLoop to drop to idle_fps (2 FPS) when the VM is idle.

        int tMs = Math.Max(100, Math.Min(30000, timeoutMs));
        Stopwatch sw = Stopwatch.StartNew();

        long baseSeq = sinceSeq;
        bool changed = false;
        int[] mergedDirty = null;
        int changedBlocks = 0;
        double diffRatio = 0.0;
        int skippedNoiseCount = 0;
        long finalSeq = 0;
        int snapW = 0;
        int snapH = 0;

        lock (FrameMonitorLock)
        {
            if (baseSeq <= 0) baseSeq = _frameSeq;

            while (true)
            {
                int cb;
                double dr;
                int skippedNoise;
                long matchedSeq;
                int[] dirty = GetMergedDirtyRectLocked(baseSeq, watchRegion, ignoreClock, ignoreCursorNoise, out cb, out dr, out skippedNoise, out matchedSeq);
                skippedNoiseCount = skippedNoise;
                if (dirty != null)
                {
                    changed = true;
                    mergedDirty = dirty;
                    changedBlocks = cb;
                    diffRatio = dr;
                    break;
                }
                long rem = tMs - sw.ElapsedMilliseconds;
                if (rem <= 0)
                {
                    break;
                }
                Monitor.Wait(FrameMonitorLock, (int)Math.Min(rem, 500));
            }

            finalSeq = _frameSeq;
            snapW = _lastFrameW;
            snapH = _lastFrameH;
        }

        var res = new Dictionary<string, object>();
        res["ok"] = true;
        res["changed"] = changed;
        res["frame_seq"] = finalSeq;
        res["since_seq"] = baseSeq;
        res["screen_width"] = snapW;
        res["screen_height"] = snapH;
        res["dirty_rect"] = mergedDirty;
        res["changed_blocks"] = changedBlocks;
        res["diff_ratio"] = Math.Round(diffRatio, 6);
        res["worker_ignored_noise_events"] = skippedNoiseCount;
        res["utc"] = DateTime.UtcNow.ToString("o");
        return res;
    }

    public static Dictionary<string, object> CaptureDirtyRegion(
        long sinceSeq,
        int[] fallbackRegion,
        int quality,
        int maxWidth,
        bool grayscale)
    {
        if (!_frameMonitorRunning)
        {
            StartFrameMonitor(_frameActiveFps, _frameIdleFps, _frameIdleAfterMs);
        }
        TouchFrameActivity();

        byte[] snapBytes = null;
        int snapW = 0;
        int snapH = 0;
        int snapStride = 0;
        int[] dirty = null;
        long seq = 0;
        int cb = 0;
        double dr = 0.0;

        lock (FrameMonitorLock)
        {
            seq = _frameSeq;
            snapBytes = _lastFrameBytes;
            snapW = _lastFrameW;
            snapH = _lastFrameH;
            snapStride = _lastFrameStride;
            if (sinceSeq > 0)
            {
                dirty = GetMergedDirtyRectLocked(sinceSeq, fallbackRegion, out cb, out dr);
            }
            else if (_lastDirtyRect != null)
            {
                dirty = new int[] { _lastDirtyRect[0], _lastDirtyRect[1], _lastDirtyRect[2], _lastDirtyRect[3] };
                cb = _lastChangedBlocks;
                dr = _lastDiffRatio;
                if (fallbackRegion != null && !RectsIntersect(dirty, fallbackRegion))
                {
                    dirty = null;
                }
            }
        }

        if (snapBytes == null || snapW <= 0 || snapH <= 0)
        {
            var fresh = CaptureScreen(maxWidth, quality, false, fallbackRegion, grayscale, false);
            fresh["frame_seq"] = seq;
            fresh["dirty_rect"] = fallbackRegion;
            return fresh;
        }

        if (dirty == null && sinceSeq > 0)
        {
            var unchangedRes = new Dictionary<string, object>();
            unchangedRes["ok"] = true;
            unchangedRes["unchanged"] = true;
            unchangedRes["changed"] = false;
            unchangedRes["frame_seq"] = seq;
            unchangedRes["since_seq"] = sinceSeq;
            unchangedRes["screen_width"] = snapW;
            unchangedRes["screen_height"] = snapH;
            unchangedRes["dirty_rect"] = null;
            unchangedRes["diff_ratio"] = 0.0;
            if (fallbackRegion != null) unchangedRes["region"] = fallbackRegion;
            return unchangedRes;
        }

        int[] crop = dirty != null ? PadAndClampRect(dirty, 10, snapW, snapH, fallbackRegion) : fallbackRegion;
        var res = EncodeFrameCrop(snapBytes, snapW, snapH, snapStride, crop, quality, maxWidth, grayscale);
        res["ok"] = true;
        res["changed"] = (dirty != null);
        res["frame_seq"] = seq;
        res["dirty_rect"] = dirty;
        res["changed_blocks"] = cb;
        res["diff_ratio"] = Math.Round(dr, 6);
        return res;
    }
}
"@

$cdpCsharpCode = @'
public sealed class CdpSession : IDisposable
{
    private ClientWebSocket _ws;
    private int _nextId;
    private readonly List<Dictionary<string, object>> _eventQueue = new List<Dictionary<string, object>>();

    private static JavaScriptSerializer CreateSerializer()
    {
        var ser = new JavaScriptSerializer();
        ser.MaxJsonLength = int.MaxValue;
        ser.RecursionLimit = 128;
        return ser;
    }

    public CdpSession(string wsUrl, int connectTimeoutMs)
    {
        if (string.IsNullOrWhiteSpace(wsUrl))
            throw new ArgumentException("Missing webSocketDebuggerUrl for CDP target");

        Uri uri = new Uri(wsUrl);
        if (!string.Equals(uri.Scheme, "ws", StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("Unsupported CDP WebSocket scheme: " + uri.Scheme);
        if (!string.Equals(uri.Host, "127.0.0.1", StringComparison.OrdinalIgnoreCase) &&
            !string.Equals(uri.Host, "localhost", StringComparison.OrdinalIgnoreCase))
        {
            throw new InvalidOperationException("CDP WebSocket host must be local loopback: " + uri.Host);
        }

        _ws = new ClientWebSocket();
        _ws.Options.Proxy = null;
        _ws.Options.KeepAliveInterval = TimeSpan.FromSeconds(30);

        int tMs = Math.Max(1000, Math.Min(30000, connectTimeoutMs));
        using (var cts = new CancellationTokenSource(tMs))
        {
            _ws.ConnectAsync(uri, cts.Token).GetAwaiter().GetResult();
        }
    }

    public void ClearEvents()
    {
        _eventQueue.Clear();
    }

    public bool IsOpen
    {
        get { return _ws != null && _ws.State == WebSocketState.Open; }
    }

    private void EnqueueEventIfPresent(Dictionary<string, object> msg)
    {
        if (msg == null) return;
        if (msg.ContainsKey("method") && msg["method"] != null)
        {
            if (_eventQueue.Count >= 200)
                _eventQueue.RemoveAt(0);
            _eventQueue.Add(msg);
        }
    }

    private string ReceiveSingleMessage(byte[] buffer, CancellationToken token)
    {
        using (var ms = new MemoryStream())
        {
            while (true)
            {
                WebSocketReceiveResult recv = _ws.ReceiveAsync(new ArraySegment<byte>(buffer), token).GetAwaiter().GetResult();
                if (recv.MessageType == WebSocketMessageType.Close)
                    throw new InvalidOperationException("CDP WebSocket closed unexpectedly");
                if (recv.Count > 0)
                    ms.Write(buffer, 0, recv.Count);
                if (recv.EndOfMessage)
                    break;
            }
            return Encoding.UTF8.GetString(ms.ToArray());
        }
    }

    public Dictionary<string, object> Call(string method, Dictionary<string, object> parameters, int timeoutMs)
    {
        if (_ws == null || _ws.State != WebSocketState.Open)
            throw new InvalidOperationException("CDP WebSocket session is not open");

        int callId = Interlocked.Increment(ref _nextId);
        var payload = new Dictionary<string, object>();
        payload["id"] = callId;
        payload["method"] = method;
        payload["params"] = parameters != null ? parameters : new Dictionary<string, object>();

        JavaScriptSerializer ser = CreateSerializer();
        byte[] sendBytes = Encoding.UTF8.GetBytes(ser.Serialize(payload));
        int tMs = Math.Max(1000, Math.Min(120000, timeoutMs));

        using (var cts = new CancellationTokenSource(tMs))
        {
            _ws.SendAsync(new ArraySegment<byte>(sendBytes), WebSocketMessageType.Text, true, cts.Token).GetAwaiter().GetResult();

            byte[] buffer = new byte[16384];
            while (true)
            {
                string rawMsg = ReceiveSingleMessage(buffer, cts.Token);
                if (string.IsNullOrWhiteSpace(rawMsg))
                    continue;

                var msg = ser.Deserialize<Dictionary<string, object>>(rawMsg);
                if (msg == null)
                    continue;

                if (!msg.ContainsKey("id") || msg["id"] == null)
                {
                    EnqueueEventIfPresent(msg);
                    continue;
                }

                int msgId = Convert.ToInt32(msg["id"]);
                if (msgId != callId)
                    continue;

                if (msg.ContainsKey("error") && msg["error"] != null)
                {
                    string errText = ser.Serialize(msg["error"]);
                    var errDict = msg["error"] as Dictionary<string, object>;
                    if (errDict != null && errDict.ContainsKey("message") && errDict["message"] != null)
                    {
                        errText = errDict["message"].ToString();
                        if (errDict.ContainsKey("data") && errDict["data"] != null)
                            errText = errText + " (" + errDict["data"].ToString() + ")";
                    }
                    throw new InvalidOperationException("CDP " + method + " error: " + errText);
                }

                if (msg.ContainsKey("result") && msg["result"] is Dictionary<string, object>)
                    return (Dictionary<string, object>)msg["result"];

                return new Dictionary<string, object>();
            }
        }
    }

    public Dictionary<string, object> WaitForEvent(string methodName, int timeoutMs)
    {
        if (_ws == null || _ws.State != WebSocketState.Open)
            throw new InvalidOperationException("CDP WebSocket session is not open");

        for (int i = 0; i < _eventQueue.Count; i++)
        {
            var cached = _eventQueue[i];
            if (string.Equals(cached["method"].ToString(), methodName, StringComparison.Ordinal))
            {
                _eventQueue.RemoveAt(i);
                if (cached.ContainsKey("params") && cached["params"] is Dictionary<string, object>)
                    return (Dictionary<string, object>)cached["params"];
                return new Dictionary<string, object>();
            }
        }

        JavaScriptSerializer ser = CreateSerializer();
        int tMs = Math.Max(500, Math.Min(60000, timeoutMs));
        byte[] buffer = new byte[16384];

        using (var cts = new CancellationTokenSource(tMs))
        {
            while (true)
            {
                string rawMsg = ReceiveSingleMessage(buffer, cts.Token);
                if (string.IsNullOrWhiteSpace(rawMsg))
                    continue;

                var msg = ser.Deserialize<Dictionary<string, object>>(rawMsg);
                if (msg == null)
                    continue;

                if (msg.ContainsKey("method") && msg["method"] != null)
                {
                    if (string.Equals(msg["method"].ToString(), methodName, StringComparison.Ordinal))
                    {
                        if (msg.ContainsKey("params") && msg["params"] is Dictionary<string, object>)
                            return (Dictionary<string, object>)msg["params"];
                        return new Dictionary<string, object>();
                    }
                    EnqueueEventIfPresent(msg);
                }
            }
        }
    }

    public void Dispose()
    {
        if (_ws != null)
        {
            try
            {
                if (_ws.State == WebSocketState.Open)
                {
                    using (var cts = new CancellationTokenSource(500))
                    {
                        _ws.CloseOutputAsync(WebSocketCloseStatus.NormalClosure, "done", cts.Token).GetAwaiter().GetResult();
                    }
                }
            }
            catch { }
            try { _ws.Dispose(); } catch { }
            _ws = null;
        }
    }
}

public static class CdpOps
{
    private struct KeySpec
    {
        public string Key;
        public string Code;
        public int Vk;
        public bool Shift;

        public KeySpec(string key, string code, int vk, bool shift)
        {
            Key = key;
            Code = code;
            Vk = vk;
            Shift = shift;
        }
    }

    private static readonly Dictionary<char, KeySpec> AsciiKeyMap = BuildAsciiKeyMap();

    private static Dictionary<char, KeySpec> BuildAsciiKeyMap()
    {
        var m = new Dictionary<char, KeySpec>();
        for (char c = 'a'; c <= 'z'; c++)
        {
            char upper = char.ToUpperInvariant(c);
            string code = "Key" + upper;
            int vk = (int)upper;
            m[c] = new KeySpec(c.ToString(), code, vk, false);
            m[upper] = new KeySpec(upper.ToString(), code, vk, true);
        }

        string shiftedDigits = ")!@#$%^&*(";
        for (int d = 0; d <= 9; d++)
        {
            char dc = (char)('0' + d);
            string code = "Digit" + d.ToString();
            int vk = 0x30 + d;
            m[dc] = new KeySpec(dc.ToString(), code, vk, false);
            m[shiftedDigits[d]] = new KeySpec(shiftedDigits[d].ToString(), code, vk, true);
        }

        m[' '] = new KeySpec(" ", "Space", 0x20, false);
        m['-'] = new KeySpec("-", "Minus", 0xBD, false);
        m['_'] = new KeySpec("_", "Minus", 0xBD, true);
        m['='] = new KeySpec("=", "Equal", 0xBB, false);
        m['+'] = new KeySpec("+", "Equal", 0xBB, true);
        m['['] = new KeySpec("[", "BracketLeft", 0xDB, false);
        m['{'] = new KeySpec("{", "BracketLeft", 0xDB, true);
        m[']'] = new KeySpec("]", "BracketRight", 0xDD, false);
        m['}'] = new KeySpec("}", "BracketRight", 0xDD, true);
        m['\\'] = new KeySpec("\\", "Backslash", 0xDC, false);
        m['|'] = new KeySpec("|", "Backslash", 0xDC, true);
        m[';'] = new KeySpec(";", "Semicolon", 0xBA, false);
        m[':'] = new KeySpec(":", "Semicolon", 0xBA, true);
        m['\''] = new KeySpec("'", "Quote", 0xDE, false);
        m['"'] = new KeySpec("\"", "Quote", 0xDE, true);
        m['`'] = new KeySpec("`", "Backquote", 0xC0, false);
        m['~'] = new KeySpec("~", "Backquote", 0xC0, true);
        m[','] = new KeySpec(",", "Comma", 0xBC, false);
        m['<'] = new KeySpec("<", "Comma", 0xBC, true);
        m['.'] = new KeySpec(".", "Period", 0xBE, false);
        m['>'] = new KeySpec(">", "Period", 0xBE, true);
        m['/'] = new KeySpec("/", "Slash", 0xBF, false);
        m['?'] = new KeySpec("?", "Slash", 0xBF, true);
        return m;
    }

    private static JavaScriptSerializer CreateSerializer()
    {
        var ser = new JavaScriptSerializer();
        ser.MaxJsonLength = int.MaxValue;
        ser.RecursionLimit = 128;
        return ser;
    }

    public static void ValidatePort(int port)
    {
        if (port < 1 || port > 65535)
            throw new ArgumentOutOfRangeException("port", "CDP port must be between 1 and 65535");
    }

    private static string HttpRaw(string method, string url, int timeoutMs)
    {
        HttpWebRequest req = (HttpWebRequest)WebRequest.Create(url);
        req.Method = method;
        req.Proxy = null;
        req.KeepAlive = false;
        req.Timeout = timeoutMs;
        req.ReadWriteTimeout = timeoutMs;
        if (string.Equals(method, "PUT", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(method, "POST", StringComparison.OrdinalIgnoreCase))
        {
            req.ContentLength = 0;
        }

        using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
        using (Stream s = resp.GetResponseStream())
        using (StreamReader sr = new StreamReader(s, Encoding.UTF8))
        {
            return sr.ReadToEnd();
        }
    }

    public static Dictionary<string, object> TryGetVersion(int port, int timeoutMs)
    {
        ValidatePort(port);
        try
        {
            string raw = HttpRaw("GET", "http://127.0.0.1:" + port.ToString() + "/json/version", timeoutMs);
            return CreateSerializer().Deserialize<Dictionary<string, object>>(raw);
        }
        catch
        {
            return null;
        }
    }

    public static List<Dictionary<string, object>> ListPageTargets(int port)
    {
        return ListPageTargets(port, false);
    }

    public static List<Dictionary<string, object>> ListPageTargets(int port, bool includeIframes)
    {
        ValidatePort(port);
        string raw = HttpRaw("GET", "http://127.0.0.1:" + port.ToString() + "/json/list", 5000);
        var items = CreateSerializer().Deserialize<List<Dictionary<string, object>>>(raw);
        var pages = new List<Dictionary<string, object>>();
        if (items == null) return pages;

        foreach (var item in items)
        {
            if (item == null) continue;
            string t = item.ContainsKey("type") && item["type"] != null ? item["type"].ToString() : "";
            bool isPage = string.Equals(t, "page", StringComparison.OrdinalIgnoreCase);
            bool isIframe = includeIframes && string.Equals(t, "iframe", StringComparison.OrdinalIgnoreCase);
            if (!isPage && !isIframe)
                continue;

            var clean = new Dictionary<string, object>();
            clean["id"] = item.ContainsKey("id") && item["id"] != null ? item["id"].ToString() : "";
            clean["type"] = t.ToLowerInvariant();
            clean["title"] = item.ContainsKey("title") && item["title"] != null ? item["title"].ToString() : "";
            clean["url"] = item.ContainsKey("url") && item["url"] != null ? item["url"].ToString() : "";
            clean["webSocketDebuggerUrl"] = item.ContainsKey("webSocketDebuggerUrl") && item["webSocketDebuggerUrl"] != null
                ? item["webSocketDebuggerUrl"].ToString()
                : "";
            pages.Add(clean);
        }
        return pages;
    }

    public static List<Dictionary<string, object>> SanitizeTabs(List<Dictionary<string, object>> pages)
    {
        var list = new List<Dictionary<string, object>>();
        if (pages == null) return list;
        foreach (var p in pages)
        {
            var d = new Dictionary<string, object>();
            d["id"] = p["id"];
            if (p.ContainsKey("type")) d["type"] = p["type"];
            d["title"] = p["title"];
            d["url"] = p["url"];
            list.Add(d);
        }
        return list;
    }

    public static Dictionary<string, object> SanitizeTab(Dictionary<string, object> page)
    {
        if (page == null) return null;
        var d = new Dictionary<string, object>();
        d["id"] = page.ContainsKey("id") ? page["id"] : "";
        if (page.ContainsKey("type")) d["type"] = page["type"];
        d["title"] = page.ContainsKey("title") ? page["title"] : "";
        d["url"] = page.ContainsKey("url") ? page["url"] : "";
        return d;
    }

    public static Dictionary<string, object> CreateNewTab(int port, string targetUrl)
    {
        ValidatePort(port);
        string actualUrl = string.IsNullOrWhiteSpace(targetUrl) ? "about:blank" : targetUrl.Trim();
        string endpoint = "http://127.0.0.1:" + port.ToString() + "/json/new?" + Uri.EscapeDataString(actualUrl);
        string raw;
        try
        {
            raw = HttpRaw("PUT", endpoint, 8000);
        }
        catch
        {
            raw = HttpRaw("GET", endpoint, 8000);
        }
        return CreateSerializer().Deserialize<Dictionary<string, object>>(raw);
    }

    public static Dictionary<string, object> ResolveTarget(int port, string targetId, string urlContains, string titleContains, bool createIfEmpty)
    {
        return ResolveTarget(port, targetId, urlContains, titleContains, createIfEmpty, false);
    }

    public static Dictionary<string, object> ResolveTarget(int port, string targetId, string urlContains, string titleContains, bool createIfEmpty, bool includeIframes)
    {
        bool allowIframes = includeIframes || !string.IsNullOrWhiteSpace(targetId);
        List<Dictionary<string, object>> pages = ListPageTargets(port, allowIframes);
        if (pages.Count == 0 && createIfEmpty)
        {
            CreateNewTab(port, "about:blank");
            Thread.Sleep(150);
            pages = ListPageTargets(port, allowIframes);
        }
        if (pages.Count == 0)
            throw new InvalidOperationException("No open browser page tabs found on CDP port " + port.ToString());

        if (!string.IsNullOrWhiteSpace(targetId))
        {
            string tid = targetId.Trim();
            foreach (var p in pages)
            {
                if (string.Equals(p["id"].ToString(), tid, StringComparison.OrdinalIgnoreCase))
                    return p;
            }
            foreach (var p in pages)
            {
                if (p["id"].ToString().IndexOf(tid, StringComparison.OrdinalIgnoreCase) >= 0)
                    return p;
            }
            throw new InvalidOperationException("No CDP tab matched target_id: " + tid);
        }

        if (!string.IsNullOrWhiteSpace(urlContains) || !string.IsNullOrWhiteSpace(titleContains))
        {
            foreach (var p in pages)
            {
                bool urlOk = string.IsNullOrWhiteSpace(urlContains) ||
                             p["url"].ToString().IndexOf(urlContains.Trim(), StringComparison.OrdinalIgnoreCase) >= 0;
                bool titleOk = string.IsNullOrWhiteSpace(titleContains) ||
                               p["title"].ToString().IndexOf(titleContains.Trim(), StringComparison.OrdinalIgnoreCase) >= 0;
                if (urlOk && titleOk)
                    return p;
            }
            // Second chance: if urlContains was aimed at an OOPIF iframe without includeIframes=true
            if (!allowIframes)
            {
                foreach (var p in ListPageTargets(port, true))
                {
                    bool urlOk = string.IsNullOrWhiteSpace(urlContains) ||
                                 p["url"].ToString().IndexOf(urlContains.Trim(), StringComparison.OrdinalIgnoreCase) >= 0;
                    bool titleOk = string.IsNullOrWhiteSpace(titleContains) ||
                                   p["title"].ToString().IndexOf(titleContains.Trim(), StringComparison.OrdinalIgnoreCase) >= 0;
                    if (urlOk && titleOk)
                        return p;
                }
            }
            throw new InvalidOperationException("No CDP tab matched url_contains/title_contains filter");
        }

        foreach (var p in pages)
        {
            if (p.ContainsKey("type") && string.Equals(p["type"].ToString(), "page", StringComparison.OrdinalIgnoreCase))
                return p;
        }
        return pages[0];
    }

    private static string ResolveBrowserExecutable(string preferredPath)
    {
        if (!string.IsNullOrWhiteSpace(preferredPath))
        {
            string full = Path.GetFullPath(preferredPath.Trim());
            if (!File.Exists(full))
                throw new FileNotFoundException("Browser executable not found: " + full);
            return full;
        }

        string localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        string[] candidates = new string[]
        {
            @"C:\Program Files\Google\Chrome\Application\chrome.exe",
            @"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            Path.Combine(localAppData, @"Google\Chrome\Application\chrome.exe"),
            @"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            @"C:\Program Files\Microsoft\Edge\Application\msedge.exe"
        };

        foreach (string c in candidates)
        {
            if (!string.IsNullOrEmpty(c) && File.Exists(c))
                return c;
        }
        throw new FileNotFoundException("Neither Chrome nor Edge executable was found inside the VM");
    }

    private static string WaitReadyState(CdpSession session, int waitMs)
    {
        return WaitReadyState(session, waitMs, true);
    }

    private static string WaitReadyState(CdpSession session, int waitMs, bool expectNonBlank)
    {
        int limit = Math.Max(0, Math.Min(20000, waitMs));
        Stopwatch sw = Stopwatch.StartNew();
        string lastState = "unknown";
        string probeJs = @"(function() {
            var href = location.href || '';
            var st = document.readyState || 'loading';
            var framesReady = true;
            try {
                var ifs = document.querySelectorAll('iframe, frame');
                for (var i = 0; i < ifs.length; i++) {
                    try {
                        var fd = ifs[i].contentDocument;
                        var fh = ifs[i].contentWindow ? (ifs[i].contentWindow.location.href || '') : '';
                        var src = ifs[i].getAttribute('src') || '';
                        if (fd) {
                            if (fd.readyState !== 'complete') framesReady = false;
                            if (src && src !== 'about:blank' && fh === 'about:blank') framesReady = false;
                        }
                    } catch(e) {}
                }
            } catch(e) {}
            return href + '|' + st + '|' + (framesReady ? '1' : '0');
        })()";

        while (true)
        {
            try
            {
                var p = new Dictionary<string, object>();
                p["expression"] = probeJs;
                p["returnByValue"] = true;
                var res = session.Call("Runtime.evaluate", p, 3000);
                var rObj = res.ContainsKey("result") ? res["result"] as Dictionary<string, object> : null;
                if (rObj != null && rObj.ContainsKey("value") && rObj["value"] != null)
                {
                    string[] parts = rObj["value"].ToString().Split('|');
                    if (parts.Length >= 3)
                    {
                        string href = parts[0];
                        lastState = parts[1];
                        bool framesReady = (parts[2] == "1");
                        bool urlReady = (!expectNonBlank) || (!string.Equals(href, "about:blank", StringComparison.OrdinalIgnoreCase));
                        if (urlReady && framesReady && (lastState == "complete" || (lastState == "interactive" && sw.ElapsedMilliseconds >= 800)))
                            return lastState;
                    }
                }
            }
            catch { }

            if (sw.ElapsedMilliseconds >= limit)
                break;
            Thread.Sleep(150);
        }
        return lastState;
    }

    public static Dictionary<string, object> LaunchBrowser(int port, string url, bool newTab, string userDataDir, string browserPath, int waitMs)
    {
        ValidatePort(port);
        string profileDir = string.IsNullOrWhiteSpace(userDataDir) ? @"C:\cua_chrome_profile" : Path.GetFullPath(userDataDir.Trim());
        var ver = TryGetVersion(port, 1200);
        bool alreadyRunning = (ver != null);
        string resolvedExe = "";

        if (!alreadyRunning)
        {
            resolvedExe = ResolveBrowserExecutable(browserPath);
            Directory.CreateDirectory(profileDir);
            string initUrl = string.IsNullOrWhiteSpace(url) ? "about:blank" : url.Trim();

            string args = string.Format(
                "--remote-debugging-port={0} --remote-debugging-address=127.0.0.1 --user-data-dir=\"{1}\" --remote-allow-origins=* --ignore-certificate-errors --no-first-run --no-default-browser-check --disable-popup-blocking --start-maximized --do-not-de-elevate \"{2}\"",
                port,
                profileDir,
                initUrl
            );

            var psi = new ProcessStartInfo();
            psi.FileName = resolvedExe;
            psi.Arguments = args;
            psi.UseShellExecute = false;
            Process.Start(psi);

            Stopwatch sw = Stopwatch.StartNew();
            while (sw.ElapsedMilliseconds < 12000)
            {
                Thread.Sleep(200);
                ver = TryGetVersion(port, 1000);
                if (ver != null)
                    break;
            }
            if (ver == null)
                throw new TimeoutException("Timed out waiting for Chrome CDP listener on 127.0.0.1:" + port.ToString());
        }

        Dictionary<string, object> activeTarget = null;
        bool wantRealUrl = !string.IsNullOrWhiteSpace(url) && !string.Equals(url.Trim(), "about:blank", StringComparison.OrdinalIgnoreCase);

        if (alreadyRunning && !string.IsNullOrWhiteSpace(url))
        {
            string navUrl = url.Trim();
            if (newTab)
            {
                var created = CreateNewTab(port, navUrl);
                string createdId = created != null && created.ContainsKey("id") && created["id"] != null ? created["id"].ToString() : "";
                Thread.Sleep(150);
                activeTarget = ResolveTarget(port, createdId, "", "", true);
                if (waitMs > 0)
                {
                    using (var session = new CdpSession(activeTarget["webSocketDebuggerUrl"].ToString(), 5000))
                    {
                        WaitReadyState(session, waitMs, wantRealUrl);
                    }
                    activeTarget = ResolveTarget(port, createdId, "", "", true);
                }
            }
            else
            {
                List<Dictionary<string, object>> existing = ListPageTargets(port);
                Dictionary<string, object> chosen = null;
                foreach (var p in existing)
                {
                    string u = p["url"].ToString();
                    if (u == "about:blank" || u.StartsWith("chrome://newtab", StringComparison.OrdinalIgnoreCase) || u.StartsWith("edge://newtab", StringComparison.OrdinalIgnoreCase))
                    {
                        chosen = p;
                        break;
                    }
                }
                if (chosen == null)
                    chosen = ResolveTarget(port, "", "", "", true);

                using (var session = new CdpSession(chosen["webSocketDebuggerUrl"].ToString(), 5000))
                {
                    var navParams = new Dictionary<string, object>();
                    navParams["url"] = navUrl;
                    session.Call("Page.navigate", navParams, 10000);
                    if (waitMs > 0)
                        WaitReadyState(session, waitMs, wantRealUrl);
                }
                try { HttpRaw("GET", "http://127.0.0.1:" + port.ToString() + "/json/activate/" + chosen["id"].ToString(), 3000); } catch { }
                activeTarget = ResolveTarget(port, chosen["id"].ToString(), "", "", true);
            }
        }
        else
        {
            activeTarget = ResolveTarget(port, "", "", "", true);
            if (!alreadyRunning && !string.IsNullOrWhiteSpace(url) && waitMs > 0)
            {
                using (var session = new CdpSession(activeTarget["webSocketDebuggerUrl"].ToString(), 5000))
                {
                    WaitReadyState(session, waitMs, wantRealUrl);
                }
                activeTarget = ResolveTarget(port, activeTarget["id"].ToString(), "", "", true);
            }
        }

        List<Dictionary<string, object>> allTabs = ListPageTargets(port);
        var outRes = new Dictionary<string, object>();
        outRes["ok"] = true;
        outRes["already_running"] = alreadyRunning;
        outRes["cdp_port"] = port;
        outRes["user_data_dir"] = profileDir;
        outRes["browser"] = ver != null && ver.ContainsKey("Browser") ? ver["Browser"] : resolvedExe;
        outRes["active_target"] = SanitizeTab(activeTarget);
        outRes["tabs"] = SanitizeTabs(allTabs);
        return outRes;
    }

    public static Dictionary<string, object> ManageTabs(int port, string action, string targetId, string urlContains, string titleContains, string url, int waitMs)
    {
        return ManageTabs(port, action, targetId, urlContains, titleContains, url, waitMs, false);
    }

    public static Dictionary<string, object> ManageTabs(int port, string action, string targetId, string urlContains, string titleContains, string url, int waitMs, bool includeIframes)
    {
        ValidatePort(port);
        string act = string.IsNullOrWhiteSpace(action) ? "list" : action.Trim().ToLowerInvariant();
        var res = new Dictionary<string, object>();
        res["ok"] = true;
        res["action"] = act;

        if (act == "list")
        {
            res["tabs"] = SanitizeTabs(ListPageTargets(port, includeIframes));
            return res;
        }
        else if (act == "new")
        {
            var created = CreateNewTab(port, url);
            string cid = created != null && created.ContainsKey("id") && created["id"] != null ? created["id"].ToString() : "";
            Thread.Sleep(150);
            var target = ResolveTarget(port, cid, "", "", false);
            if (!string.IsNullOrWhiteSpace(url) && waitMs > 0)
            {
                using (var session = new CdpSession(target["webSocketDebuggerUrl"].ToString(), 5000))
                {
                    res["ready_state"] = WaitReadyState(session, waitMs);
                }
                target = ResolveTarget(port, cid, "", "", false);
            }
            res["target"] = SanitizeTab(target);
            res["tabs"] = SanitizeTabs(ListPageTargets(port));
            return res;
        }
        else if (act == "activate")
        {
            var target = ResolveTarget(port, targetId, urlContains, titleContains, false);
            HttpRaw("GET", "http://127.0.0.1:" + port.ToString() + "/json/activate/" + target["id"].ToString(), 4000);
            try
            {
                using (var session = new CdpSession(target["webSocketDebuggerUrl"].ToString(), 4000))
                {
                    session.Call("Page.bringToFront", null, 3000);
                }
            }
            catch { }
            res["target"] = SanitizeTab(target);
            res["tabs"] = SanitizeTabs(ListPageTargets(port));
            return res;
        }
        else if (act == "navigate")
        {
            if (string.IsNullOrWhiteSpace(url))
                throw new ArgumentException("url is required for tabs action 'navigate'");
            var target = ResolveTarget(port, targetId, urlContains, titleContains, true);
            using (var session = new CdpSession(target["webSocketDebuggerUrl"].ToString(), 5000))
            {
                var navParams = new Dictionary<string, object>();
                navParams["url"] = url.Trim();
                session.Call("Page.navigate", navParams, 10000);
                if (waitMs > 0)
                    res["ready_state"] = WaitReadyState(session, waitMs);
            }
            var refreshed = ResolveTarget(port, target["id"].ToString(), "", "", false);
            res["target"] = SanitizeTab(refreshed);
            res["tabs"] = SanitizeTabs(ListPageTargets(port));
            return res;
        }
        else if (act == "close")
        {
            var target = ResolveTarget(port, targetId, urlContains, titleContains, false);
            string closeUrl = "http://127.0.0.1:" + port.ToString() + "/json/close/" + target["id"].ToString();
            try
            {
                HttpRaw("GET", closeUrl, 4000);
            }
            catch
            {
                HttpRaw("PUT", closeUrl, 4000);
            }
            Thread.Sleep(120);
            res["closed_id"] = target["id"];
            try
            {
                res["tabs"] = SanitizeTabs(ListPageTargets(port, includeIframes));
            }
            catch
            {
                res["tabs"] = new List<Dictionary<string, object>>();
                res["browser_closed"] = true;
            }
            return res;
        }
        else
        {
            throw new ArgumentException("Unsupported tabs action: " + act);
        }
    }

    private const string InspectJsBody = @"
(function(opts) {
    function cssEsc(s) {
        if (window.CSS && CSS.escape) return CSS.escape(s);
        return String(s).replace(/([^\w-])/g, '\\$1');
    }
    function attrEsc(s) {
        return String(s).replace(/\\/g, '\\\\').replace(/""/g, '\\""');
    }
    function getWin(el) {
        return (el && el.ownerDocument && el.ownerDocument.defaultView) ? el.ownerDocument.defaultView : window;
    }
    function isVisible(el) {
        if (!el || !el.getBoundingClientRect) return false;
        var st = getWin(el).getComputedStyle(el);
        if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) return false;
        var r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    }
    function collectRoots(startRoot) {
        var acc = [];
        function walk(r, ox, oy, win, inIframe, depth) {
            if (!r || depth > 5) return;
            acc.push({ root: r, ox: ox, oy: oy, win: win || window, inIframe: !!inIframe });
            var all = [];
            try { all = r.querySelectorAll('*'); } catch(e) { all = []; }
            for (var i = 0; i < all.length; i++) {
                var n = all[i];
                if (n.shadowRoot) {
                    walk(n.shadowRoot, ox, oy, win, inIframe, depth + 1);
                }
                var tag = (n.tagName || '').toLowerCase();
                if (tag === 'iframe' || tag === 'frame') {
                    try {
                        var cdoc = n.contentDocument;
                        var cwin = n.contentWindow;
                        if (cdoc) {
                            var ir = n.getBoundingClientRect();
                            walk(cdoc, ox + ir.left, oy + ir.top, cwin || win, true, depth + 1);
                        }
                    } catch(e) {}
                }
            }
        }
        walk(startRoot, 0, 0, window, false, 0);
        return acc;
    }
    function buildSelector(el) {
        if (!el || el.nodeType !== 1) return '';
        var doc = el.ownerDocument || document;
        var tag = el.tagName.toLowerCase();
        if (el.id) {
            var idSel = '#' + cssEsc(el.id);
            try { if (doc.querySelectorAll(idSel).length === 1) return idSel; } catch(e) {}
        }
        if (el.name) {
            var nameSel = tag + '[name=""' + attrEsc(el.name) + '""]';
            try { if (doc.querySelectorAll(nameSel).length === 1) return nameSel; } catch(e) {}
        }
        var ph = el.getAttribute('placeholder');
        if (ph) {
            var phSel = tag + '[placeholder=""' + attrEsc(ph) + '""]';
            try { if (doc.querySelectorAll(phSel).length === 1) return phSel; } catch(e) {}
        }
        if (tag === 'input' && (el.type || '').toLowerCase() === 'file') {
            var allFiles = doc.querySelectorAll('input[type=""file""]');
            if (allFiles.length === 1) return 'input[type=""file""]';
        }
        var parts = [];
        var cur = el;
        while (cur && cur.nodeType === 1 && cur !== doc.documentElement) {
            var t = cur.tagName.toLowerCase();
            if (cur.id) {
                var anchor = '#' + cssEsc(cur.id);
                parts.unshift(anchor);
                var candAnchor = parts.join(' > ');
                try { if (doc.querySelector(candAnchor) === el) return candAnchor; } catch(e) {}
            } else {
                var idx = 1;
                var sib = cur.previousElementSibling;
                while (sib) {
                    if (sib.tagName === cur.tagName) idx++;
                    sib = sib.previousElementSibling;
                }
                parts.unshift(t + ':nth-of-type(' + idx + ')');
                var cand = parts.join(' > ');
                try { if (doc.querySelectorAll(cand).length === 1) return cand; } catch(e) {}
            }
            cur = cur.parentElement;
        }
        return parts.join(' > ');
    }
    function extractBufferLines(buf) {
        try {
            var len = buf.length || 0;
            var start = Math.max(0, len - 120);
            var lines = [];
            for (var i = start; i < len; i++) {
                var lineObj = buf.getLine(i);
                if (lineObj && typeof lineObj.translateToString === 'function') {
                    lines.push(lineObj.translateToString(true));
                }
            }
            while (lines.length > 0 && !lines[lines.length - 1].trim()) {
                lines.pop();
            }
            return lines.join('\n');
        } catch(e) {
            return '';
        }
    }
    function findXtermInRoots(roots) {
        function scanObj(obj, depth) {
            if (!obj || typeof obj !== 'object' || depth > 3) return null;
            try {
                if (obj.buffer && obj.buffer.active && typeof obj.buffer.active.getLine === 'function') return obj;
            } catch(e) {}
            if (depth === 3) return null;
            var keys;
            try { keys = Object.keys(obj); } catch(e) { return null; }
            for (var i = 0; i < Math.min(keys.length, 40); i++) {
                var k = keys[i];
                if (k === '$parent' || k === '$root' || k === 'parent' || k === 'vnode' || k === 'subTree') continue;
                var child = null;
                try { child = obj[k]; } catch(e) {}
                if (child && typeof child === 'object') {
                    var hit = scanObj(child, depth + 1);
                    if (hit) return hit;
                }
            }
            return null;
        }

        for (var rIdx = 0; rIdx < roots.length; rIdx++) {
            var ri = roots[rIdx];
            var w = ri.win;
            var candidates = [];
            try {
                if (w.term) candidates.push(w.term);
                if (w.terminal) candidates.push(w.terminal);
                if (w._term) candidates.push(w._term);
            } catch(e) {}

            for (var c = 0; c < candidates.length; c++) {
                var hit0 = scanObj(candidates[c], 0);
                if (hit0) return extractBufferLines(hit0.buffer.active);
            }

            var xEls = [];
            try { xEls = ri.root.querySelectorAll('.xterm, [class*=""xterm""]'); } catch(e) {}
            for (var i = 0; i < xEls.length; i++) {
                var cur = xEls[i];
                var steps = 0;
                while (cur && steps < 6) {
                    if (cur._xterm || cur.term || cur.terminal) {
                        var t0 = scanObj(cur._xterm || cur.term || cur.terminal, 0);
                        if (t0) return extractBufferLines(t0.buffer.active);
                    }
                    if (cur.__vue__) {
                        var tv2 = scanObj(cur.__vue__.$refs, 0) || scanObj(cur.__vue__.$data, 0) || scanObj(cur.__vue__, 1);
                        if (tv2) return extractBufferLines(tv2.buffer.active);
                    }
                    if (cur.__vueParentComponent) {
                        var vc = cur.__vueParentComponent;
                        var tv3 = scanObj(vc.refs, 0) || scanObj(vc.setupState, 0) || scanObj(vc.ctx, 1);
                        if (tv3) return extractBufferLines(tv3.buffer.active);
                    }
                    cur = cur.parentElement;
                    steps++;
                }
            }

            try {
                var rowsEl = ri.root.querySelector('.xterm-rows');
                if (rowsEl && rowsEl.innerText) return rowsEl.innerText;
            } catch(e) {}
        }
        return '';
    }

    var allRoots = collectRoots(document);
    var roots = allRoots;
    if (opts.selector) {
        var scoped = null;
        for (var sr = 0; sr < allRoots.length; sr++) {
            try {
                var hitRoot = allRoots[sr].root.querySelector(opts.selector);
                if (hitRoot) {
                    scoped = { root: hitRoot, ox: allRoots[sr].ox, oy: allRoots[sr].oy, win: allRoots[sr].win, inIframe: allRoots[sr].inIframe };
                    break;
                }
            } catch(e) {}
        }
        if (!scoped) {
            return {
                ok: false,
                error: 'Scope selector not found: ' + opts.selector,
                url: location.href,
                title: document.title,
                ready_state: document.readyState
            };
        }
        roots = [scoped];
    }

    var hasCanvas = false;
    for (var cr = 0; cr < roots.length; cr++) {
        try { if (roots[cr].root.querySelectorAll('canvas').length > 0) { hasCanvas = true; break; } } catch(e) {}
    }

    var out = {
        ok: true,
        url: location.href,
        title: document.title,
        ready_state: document.readyState,
        has_canvas: hasCanvas,
        iframe_roots: Math.max(0, allRoots.length - 1)
    };

    if (opts.include_elements) {
        var maxEl = opts.max_elements || 80;
        var seen = [];
        var list = [];

        for (var rf = 0; rf < roots.length && list.length < maxEl; rf++) {
            var rInfoF = roots[rf];
            var fileInputs = [];
            try { fileInputs = rInfoF.root.querySelectorAll('input[type=""file""]'); } catch(e) {}
            for (var f = 0; f < fileInputs.length && list.length < maxEl; f++) {
                var fel = fileInputs[f];
                seen.push(fel);
                var fvis = isVisible(fel);
                var fr = fel.getBoundingClientRect();
                var fitem = {
                    index: list.length,
                    tag: 'input',
                    type: 'file',
                    selector: buildSelector(fel),
                    hidden: !fvis
                };
                if (rInfoF.inIframe) fitem.in_iframe = true;
                if (fel.multiple) fitem.multiple = true;
                if (fel.accept) fitem.accept = fel.accept;
                if (fel.name) fitem.name = fel.name;
                if (fel.id) fitem.id = fel.id;
                if (fvis) fitem.rect = [Math.round(fr.left + rInfoF.ox), Math.round(fr.top + rInfoF.oy), Math.round(fr.width), Math.round(fr.height)];
                list.push(fitem);
            }
        }

        var query = 'input:not([type=""hidden""]):not([type=""file""]), textarea, select, button, a[href], [role=""button""], [role=""tab""], [role=""menuitem""], [role=""option""], [role=""checkbox""], [role=""radio""], [role=""switch""], .el-button, .el-select-dropdown__item, .el-dropdown-menu__item, .el-menu-item, .el-tabs__item, .el-checkbox, .el-radio';
        for (var rn = 0; rn < roots.length && list.length < maxEl; rn++) {
            var rInfo = roots[rn];
            var nodes = [];
            try { nodes = rInfo.root.querySelectorAll(query); } catch(e) {}
            for (var i = 0; i < nodes.length && list.length < maxEl; i++) {
                var el = nodes[i];
                if (seen.indexOf(el) >= 0) continue;
                if (!isVisible(el)) continue;

                var skipNested = false;
                for (var s = 0; s < seen.length; s++) {
                    var prev = seen[s];
                    if (prev.contains && prev.contains(el)) {
                        var pTag = prev.tagName.toLowerCase();
                        if (pTag === 'button' || pTag === 'a' || prev.classList.contains('el-button') || prev.classList.contains('el-select-dropdown__item')) {
                            skipNested = true;
                            break;
                        }
                    }
                }
                if (skipNested) continue;
                seen.push(el);

                var tag = el.tagName.toLowerCase();
                var r = el.getBoundingClientRect();
                var item = {
                    index: list.length,
                    tag: tag,
                    selector: buildSelector(el),
                    rect: [Math.round(r.left + rInfo.ox), Math.round(r.top + rInfo.oy), Math.round(r.width), Math.round(r.height)]
                };
                if (rInfo.inIframe) item.in_iframe = true;

                var typeAttr = (el.getAttribute('type') || '').toLowerCase();
                if (typeAttr) item.type = typeAttr;
                if (el.id) item.id = el.id;
                if (el.name) item.name = el.name;
                var ph = el.getAttribute('placeholder');
                if (ph) item.placeholder = ph;
                var aria = el.getAttribute('aria-label');
                if (aria) item.aria_label = aria;

                var txt = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
                if (txt) item.text = txt.length > 80 ? txt.slice(0, 80) + '...' : txt;

                if (tag === 'input' || tag === 'textarea' || tag === 'select') {
                    var val = el.value || '';
                    if (typeAttr === 'password') {
                        item.value = val ? ('***(' + val.length + ')') : '';
                    } else if (val) {
                        item.value = val.length > 80 ? val.slice(0, 80) + '...' : val;
                    }
                    if (typeAttr === 'checkbox' || typeAttr === 'radio') {
                        item.checked = !!el.checked;
                    }
                }
                if (el.disabled || el.getAttribute('aria-disabled') === 'true' || el.classList.contains('is-disabled')) {
                    item.disabled = true;
                }
                list.push(item);
            }
        }
        out.elements = list;
    }

    if (opts.include_text) {
        var maxLen = opts.max_text_len || 4000;
        var termTxt = findXtermInRoots(roots);
        if (termTxt) {
            out.terminal_text = termTxt.length > maxLen ? termTxt.slice(termTxt.length - maxLen) : termTxt;
        }
        for (var rc = 0; rc < roots.length; rc++) {
            try {
                var clipEl = roots[rc].root.querySelector('#guac-clipboard, #clipboard, textarea[class*=""clipboard""], textarea[id*=""clipboard""]');
                if (clipEl) {
                    out.clipboard_box_selector = buildSelector(clipEl);
                    var cv = clipEl.value || '';
                    if (cv) out.clipboard_box_text = cv.length > maxLen ? cv.slice(0, maxLen) : cv;
                    break;
                }
            } catch(e) {}
        }
        var textChunks = [];
        for (var rt = 0; rt < roots.length; rt++) {
            try {
                var bEl = roots[rt].root.body ? roots[rt].root.body : roots[rt].root;
                if (bEl && bEl.innerText) {
                    var chunk = bEl.innerText.replace(/\r/g, '').replace(/\n{3,}/g, '\n\n').trim();
                    if (chunk) textChunks.push(chunk);
                }
            } catch(e) {}
        }
        var rawText = textChunks.join('\n---\n');
        out.text = rawText.length > maxLen ? rawText.slice(0, maxLen) : rawText;
    }
    return out;
})";

    private static Dictionary<string, object> EvalJsJson(CdpSession session, string expression, bool awaitPromise, int timeoutMs)
    {
        var p = new Dictionary<string, object>();
        p["expression"] = expression;
        p["returnByValue"] = true;
        p["awaitPromise"] = awaitPromise;
        var res = session.Call("Runtime.evaluate", p, timeoutMs);

        if (res.ContainsKey("exceptionDetails") && res["exceptionDetails"] != null)
        {
            string exJson = CreateSerializer().Serialize(res["exceptionDetails"]);
            throw new InvalidOperationException("JS evaluation exception: " + exJson);
        }

        var rObj = res.ContainsKey("result") ? res["result"] as Dictionary<string, object> : null;
        if (rObj != null && rObj.ContainsKey("value"))
        {
            var dict = rObj["value"] as Dictionary<string, object>;
            if (dict != null) return dict;
            var wrapped = new Dictionary<string, object>();
            wrapped["value"] = rObj["value"];
            return wrapped;
        }
        return new Dictionary<string, object>();
    }

    public static Dictionary<string, object> InspectTarget(
        int port,
        string targetId,
        string urlContains,
        string titleContains,
        string selector,
        bool includeElements,
        bool includeText,
        int maxElements,
        int maxTextLen)
    {
        var target = ResolveTarget(port, targetId, urlContains, titleContains, false);
        var opts = new Dictionary<string, object>();
        opts["selector"] = selector ?? "";
        opts["include_elements"] = includeElements;
        opts["include_text"] = includeText;
        opts["max_elements"] = Math.Max(1, Math.Min(300, maxElements));
        opts["max_text_len"] = Math.Max(100, Math.Min(50000, maxTextLen));

        string expr = InspectJsBody + "(" + CreateSerializer().Serialize(opts) + ")";
        using (var session = new CdpSession(target["webSocketDebuggerUrl"].ToString(), 5000))
        {
            var data = EvalJsJson(session, expr, false, 10000);
            data["target"] = SanitizeTab(target);
            return data;
        }
    }

    private static void DispatchMouseClickAt(CdpSession session, double x, double y)
    {
        var move = new Dictionary<string, object>();
        move["type"] = "mouseMoved";
        move["x"] = x;
        move["y"] = y;
        session.Call("Input.dispatchMouseEvent", move, 3000);

        var down = new Dictionary<string, object>();
        down["type"] = "mousePressed";
        down["x"] = x;
        down["y"] = y;
        down["button"] = "left";
        down["clickCount"] = 1;
        session.Call("Input.dispatchMouseEvent", down, 3000);

        Thread.Sleep(20);

        var up = new Dictionary<string, object>();
        up["type"] = "mouseReleased";
        up["x"] = x;
        up["y"] = y;
        up["button"] = "left";
        up["clickCount"] = 1;
        session.Call("Input.dispatchMouseEvent", up, 3000);
    }

    private static void DispatchSingleChar(CdpSession session, char ch)
    {
        if (ch == '\r') return;
        if (ch == '\n')
        {
            DispatchNamedKey(session, "Enter");
            return;
        }

        KeySpec spec;
        if (AsciiKeyMap.TryGetValue(ch, out spec))
        {
            int mods = spec.Shift ? 8 : 0;
            var down = new Dictionary<string, object>();
            down["type"] = "keyDown";
            down["key"] = spec.Key;
            down["code"] = spec.Code;
            down["windowsVirtualKeyCode"] = spec.Vk;
            down["nativeVirtualKeyCode"] = spec.Vk;
            down["modifiers"] = mods;
            down["text"] = ch.ToString();
            down["unmodifiedText"] = ch.ToString();
            session.Call("Input.dispatchKeyEvent", down, 3000);

            var up = new Dictionary<string, object>();
            up["type"] = "keyUp";
            up["key"] = spec.Key;
            up["code"] = spec.Code;
            up["windowsVirtualKeyCode"] = spec.Vk;
            up["nativeVirtualKeyCode"] = spec.Vk;
            up["modifiers"] = mods;
            session.Call("Input.dispatchKeyEvent", up, 3000);
        }
        else
        {
            var ins = new Dictionary<string, object>();
            ins["text"] = ch.ToString();
            session.Call("Input.insertText", ins, 3000);
        }
    }

    private static void DispatchNamedKey(CdpSession session, string rawCombo)
    {
        if (string.IsNullOrWhiteSpace(rawCombo))
            throw new ArgumentException("Key name must not be empty");

        string[] parts = rawCombo.Split(new char[] { '+' }, StringSplitOptions.RemoveEmptyEntries);
        int modifiers = 0;
        string mainToken = parts[parts.Length - 1].Trim();

        for (int i = 0; i < parts.Length - 1; i++)
        {
            string mod = parts[i].Trim().ToLowerInvariant();
            if (mod == "alt") modifiers |= 1;
            else if (mod == "ctrl" || mod == "control") modifiers |= 2;
            else if (mod == "meta" || mod == "cmd" || mod == "win") modifiers |= 4;
            else if (mod == "shift") modifiers |= 8;
        }

        string key = mainToken;
        string code = "";
        int vk = 0;
        string text = "";

        string low = mainToken.ToLowerInvariant();
        if (low == "enter" || low == "return") { key = "Enter"; code = "Enter"; vk = 0x0D; text = "\r"; }
        else if (low == "tab") { key = "Tab"; code = "Tab"; vk = 0x09; }
        else if (low == "esc" || low == "escape") { key = "Escape"; code = "Escape"; vk = 0x1B; }
        else if (low == "backspace") { key = "Backspace"; code = "Backspace"; vk = 0x08; }
        else if (low == "delete" || low == "del") { key = "Delete"; code = "Delete"; vk = 0x2E; }
        else if (low == "space") { key = " "; code = "Space"; vk = 0x20; text = " "; }
        else if (low == "arrowup" || low == "up") { key = "ArrowUp"; code = "ArrowUp"; vk = 0x26; }
        else if (low == "arrowdown" || low == "down") { key = "ArrowDown"; code = "ArrowDown"; vk = 0x28; }
        else if (low == "arrowleft" || low == "left") { key = "ArrowLeft"; code = "ArrowLeft"; vk = 0x25; }
        else if (low == "arrowright" || low == "right") { key = "ArrowRight"; code = "ArrowRight"; vk = 0x27; }
        else if (low == "home") { key = "Home"; code = "Home"; vk = 0x24; }
        else if (low == "end") { key = "End"; code = "End"; vk = 0x23; }
        else if (low == "pageup" || low == "pgup") { key = "PageUp"; code = "PageUp"; vk = 0x21; }
        else if (low == "pagedown" || low == "pgdn") { key = "PageDown"; code = "PageDown"; vk = 0x22; }
        else if (mainToken.Length == 1 && AsciiKeyMap.ContainsKey(mainToken[0]))
        {
            KeySpec ks = AsciiKeyMap[mainToken[0]];
            key = ks.Key;
            code = ks.Code;
            vk = ks.Vk;
            if (ks.Shift) modifiers |= 8;
            if ((modifiers & 7) == 0) text = mainToken;
        }
        else if (low.StartsWith("f") && low.Length <= 3)
        {
            int fn;
            if (int.TryParse(low.Substring(1), out fn) && fn >= 1 && fn <= 12)
            {
                key = "F" + fn.ToString();
                code = key;
                vk = 0x6F + fn;
            }
        }

        if (vk == 0)
            throw new ArgumentException("Unsupported CDP key: " + rawCombo);

        bool hasControlMod = (modifiers & 7) != 0;
        var down = new Dictionary<string, object>();
        down["type"] = (hasControlMod || string.IsNullOrEmpty(text)) ? "rawKeyDown" : "keyDown";
        down["key"] = key;
        down["code"] = code;
        down["windowsVirtualKeyCode"] = vk;
        down["nativeVirtualKeyCode"] = vk;
        down["modifiers"] = modifiers;
        if (!hasControlMod && !string.IsNullOrEmpty(text))
        {
            down["text"] = text;
            down["unmodifiedText"] = text;
        }
        session.Call("Input.dispatchKeyEvent", down, 3000);

        var up = new Dictionary<string, object>();
        up["type"] = "keyUp";
        up["key"] = key;
        up["code"] = code;
        up["windowsVirtualKeyCode"] = vk;
        up["nativeVirtualKeyCode"] = vk;
        up["modifiers"] = modifiers;
        session.Call("Input.dispatchKeyEvent", up, 3000);
    }

    private const string DomActionJsBody = @"
(function(act) {
    function getWin(el) {
        return (el && el.ownerDocument && el.ownerDocument.defaultView) ? el.ownerDocument.defaultView : window;
    }
    function isVisible(el) {
        if (!el || !el.getBoundingClientRect) return false;
        var st = getWin(el).getComputedStyle(el);
        if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) return false;
        var r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    }
    function collectRoots(startRoot) {
        var acc = [];
        function walk(r, ox, oy, win, depth) {
            if (!r || depth > 5) return;
            acc.push({ root: r, ox: ox, oy: oy, win: win || window });
            var all = [];
            try { all = r.querySelectorAll('*'); } catch(e) { all = []; }
            for (var i = 0; i < all.length; i++) {
                var n = all[i];
                if (n.shadowRoot) {
                    walk(n.shadowRoot, ox, oy, win, depth + 1);
                }
                var tag = (n.tagName || '').toLowerCase();
                if (tag === 'iframe' || tag === 'frame') {
                    try {
                        var cdoc = n.contentDocument;
                        var cwin = n.contentWindow;
                        if (cdoc) {
                            var ir = n.getBoundingClientRect();
                            walk(cdoc, ox + ir.left, oy + ir.top, cwin || win, depth + 1);
                        }
                    } catch(e) {}
                }
            }
        }
        walk(startRoot, 0, 0, window, 0);
        return acc;
    }
    function setNativeValue(el, val) {
        var w = getWin(el);
        var proto = (el.tagName.toLowerCase() === 'textarea')
            ? w.HTMLTextAreaElement.prototype
            : w.HTMLInputElement.prototype;
        var desc = Object.getOwnPropertyDescriptor(proto, 'value');
        if (desc && desc.set) {
            desc.set.call(el, val);
        } else {
            el.value = val;
        }
        el.dispatchEvent(new w.Event('input', { bubbles: true }));
        el.dispatchEvent(new w.Event('change', { bubbles: true }));
    }

    var roots = collectRoots(document);

    if (act.mode === 'fill') {
        var el = null;
        if (act.selector) {
            var fallbackHidden = null;
            for (var rs = 0; rs < roots.length && !el; rs++) {
                var all = [];
                try { all = roots[rs].root.querySelectorAll(act.selector); } catch(e) {}
                for (var i = 0; i < all.length; i++) {
                    if (!fallbackHidden) fallbackHidden = all[i];
                    if (isVisible(all[i])) { el = all[i]; break; }
                }
            }
            if (!el && fallbackHidden) el = fallbackHidden;
        } else {
            for (var ri = 0; ri < roots.length && !el; ri++) {
                var inputs = [];
                try { inputs = roots[ri].root.querySelectorAll('input:not([type=""hidden""]):not([type=""file""]), textarea'); } catch(e) {}
                for (var j = 0; j < inputs.length; j++) {
                    var cand = inputs[j];
                    if (!isVisible(cand)) continue;
                    var ph = cand.getAttribute('placeholder') || '';
                    var nm = cand.name || '';
                    var ar = cand.getAttribute('aria-label') || '';
                    if (act.placeholder && ph.indexOf(act.placeholder) >= 0) { el = cand; break; }
                    if (act.name && nm === act.name) { el = cand; break; }
                    if (act.placeholder && ar.indexOf(act.placeholder) >= 0) { el = cand; break; }
                }
            }
        }
        if (!el) return { ok: false, error: 'Fill target input not found' };
        el.scrollIntoView({ block: 'center', inline: 'center' });
        el.focus();
        setNativeValue(el, act.text || '');
        return { ok: true, tag: el.tagName.toLowerCase() };
    }

    if (act.mode === 'click') {
        var matches = [];
        var idx = act.index || 0;
        if (act.selector) {
            for (var rc = 0; rc < roots.length; rc++) {
                var rInfo = roots[rc];
                var nodes = [];
                try { nodes = rInfo.root.querySelectorAll(act.selector); } catch(e) {}
                for (var k = 0; k < nodes.length; k++) {
                    if (!isVisible(nodes[k])) continue;
                    var nt = (nodes[k].innerText || nodes[k].textContent || '').replace(/\s+/g, ' ').trim();
                    if (act.text && nt !== act.text) continue;
                    if (act.text_contains && nt.indexOf(act.text_contains) < 0) continue;
                    matches.push({ el: nodes[k], ox: rInfo.ox, oy: rInfo.oy, win: rInfo.win });
                }
            }
        } else {
            var q = act.tag ? act.tag : 'button, a, [role=""button""], [role=""option""], [role=""menuitem""], [role=""tab""], .el-button, .el-select-dropdown__item, .el-dropdown-menu__item, .el-menu-item, .el-tabs__item, .el-radio, .el-checkbox, label, li, span, div';
            for (var rm = 0; rm < roots.length; rm++) {
                var rmInfo = roots[rm];
                var cands = [];
                try { cands = rmInfo.root.querySelectorAll(q); } catch(e) {}
                var prelim = [];
                for (var m = 0; m < cands.length; m++) {
                    var ce = cands[m];
                    if (!isVisible(ce)) continue;
                    var ct = (ce.innerText || ce.textContent || ce.value || '').replace(/\s+/g, ' ').trim();
                    if (!ct) continue;
                    if (act.text && ct === act.text) prelim.push(ce);
                    else if (!act.text && act.text_contains && ct.indexOf(act.text_contains) >= 0) prelim.push(ce);
                }
                for (var p = 0; p < prelim.length; p++) {
                    var hasDesc = false;
                    for (var q2 = 0; q2 < prelim.length; q2++) {
                        if (p !== q2 && prelim[p].contains(prelim[q2])) {
                            var pTag = prelim[p].tagName.toLowerCase();
                            if (pTag !== 'button' && pTag !== 'a' && !prelim[p].classList.contains('el-button') && !prelim[p].classList.contains('el-select-dropdown__item')) {
                                hasDesc = true;
                                break;
                            }
                        }
                    }
                    if (!hasDesc) matches.push({ el: prelim[p], ox: rmInfo.ox, oy: rmInfo.oy, win: rmInfo.win });
                }
            }
        }
        if (matches.length <= idx) {
            return { ok: false, error: 'Click target not found (matched=' + matches.length + ', index=' + idx + ')' };
        }
        var hit = matches[idx];
        var target = hit.el;
        target.scrollIntoView({ block: 'center', inline: 'center' });
        var r = target.getBoundingClientRect();
        var localCx = r.left + r.width / 2.0;
        var localCy = r.top + r.height / 2.0;
        var topCx = hit.ox + localCx;
        var topCy = hit.oy + localCy;
        if (!act.native_mouse) {
            var mw = hit.win || window;
            target.dispatchEvent(new mw.MouseEvent('mousedown', { bubbles: true, cancelable: true, clientX: localCx, clientY: localCy }));
            target.dispatchEvent(new mw.MouseEvent('mouseup', { bubbles: true, cancelable: true, clientX: localCx, clientY: localCy }));
            if (typeof target.click === 'function') target.click();
            else target.dispatchEvent(new mw.MouseEvent('click', { bubbles: true, cancelable: true, clientX: localCx, clientY: localCy }));
        }
        var label = (target.innerText || target.textContent || '').replace(/\s+/g, ' ').trim();
        return {
            ok: true,
            tag: target.tagName.toLowerCase(),
            text: label.length > 60 ? label.slice(0, 60) : label,
            x: Math.round(topCx),
            y: Math.round(topCy)
        };
    }

    if (act.mode === 'select') {
        var sel = null;
        var selWin = window;
        for (var rsel = 0; rsel < roots.length; rsel++) {
            try {
                var candSel = roots[rsel].root.querySelector(act.selector);
                if (candSel && candSel.tagName.toLowerCase() === 'select') {
                    sel = candSel;
                    selWin = roots[rsel].win || window;
                    break;
                }
            } catch(e) {}
        }
        if (!sel) {
            return { ok: false, error: 'Native <select> not found for selector: ' + act.selector };
        }
        var chosen = false;
        for (var o = 0; o < sel.options.length; o++) {
            var opt = sel.options[o];
            var ot = (opt.text || '').trim();
            if ((act.value && opt.value === act.value) || (act.text && ot === act.text) || (act.text_contains && ot.indexOf(act.text_contains) >= 0)) {
                sel.selectedIndex = o;
                opt.selected = true;
                chosen = true;
                break;
            }
        }
        if (!chosen) return { ok: false, error: 'Option not found in <select>' };
        sel.dispatchEvent(new selWin.Event('input', { bubbles: true }));
        sel.dispatchEvent(new selWin.Event('change', { bubbles: true }));
        return { ok: true, value: sel.value };
    }

    if (act.mode === 'focus') {
        var fel = null;
        var fox = 0;
        var foy = 0;
        for (var rfoc = 0; rfoc < roots.length; rfoc++) {
            try {
                var candFoc = roots[rfoc].root.querySelector(act.selector);
                if (candFoc) {
                    fel = candFoc;
                    fox = roots[rfoc].ox;
                    foy = roots[rfoc].oy;
                    break;
                }
            } catch(e) {}
        }
        if (!fel) return { ok: false, error: 'Focus selector not found: ' + act.selector };
        fel.scrollIntoView({ block: 'center', inline: 'center' });
        if (typeof fel.focus === 'function') fel.focus();
        var fr = fel.getBoundingClientRect();
        return { ok: true, x: Math.round(fox + fr.left + fr.width / 2.0), y: Math.round(foy + fr.top + fr.height / 2.0) };
    }

    if (act.mode === 'check_wait') {
        if (act.selector) {
            for (var rw = 0; rw < roots.length; rw++) {
                var wNodes = [];
                try { wNodes = roots[rw].root.querySelectorAll(act.selector); } catch(e) {}
                for (var w = 0; w < wNodes.length; w++) {
                    if (isVisible(wNodes[w]) || (wNodes[w].tagName.toLowerCase() === 'input' && wNodes[w].type === 'file')) {
                        return { matched: true };
                    }
                }
            }
            return { matched: false };
        }
        if (act.text_contains) {
            for (var rt = 0; rt < roots.length; rt++) {
                try {
                    var bEl = roots[rt].root.body ? roots[rt].root.body : roots[rt].root;
                    var bt = bEl && bEl.innerText ? bEl.innerText : '';
                    if (bt.indexOf(act.text_contains) >= 0) return { matched: true };
                } catch(e) {}
            }
            return { matched: false };
        }
        return { matched: true };
    }

    return { ok: false, error: 'Unknown DOM helper mode' };
})";

    private static string GetStr(Dictionary<string, object> d, string key, string fallback)
    {
        if (d != null && d.ContainsKey(key) && d[key] != null)
            return d[key].ToString();
        return fallback;
    }

    private static int GetInt(Dictionary<string, object> d, string key, int fallback)
    {
        if (d != null && d.ContainsKey(key) && d[key] != null)
            return Convert.ToInt32(d[key]);
        return fallback;
    }

    private static bool GetBool(Dictionary<string, object> d, string key, bool fallback)
    {
        if (d != null && d.ContainsKey(key) && d[key] != null)
            return Convert.ToBoolean(d[key]);
        return fallback;
    }

    public static Dictionary<string, object> ExecuteActions(
        int port,
        string targetId,
        string urlContains,
        string titleContains,
        List<Dictionary<string, object>> actions,
        bool inspectAfter,
        int maxElements,
        int maxTextLen)
    {
        if (actions == null || actions.Count == 0)
            throw new ArgumentException("actions list must not be empty");

        var target = ResolveTarget(port, targetId, urlContains, titleContains, false);
        JavaScriptSerializer ser = CreateSerializer();
        var stepResults = new List<Dictionary<string, object>>();

        using (var session = new CdpSession(target["webSocketDebuggerUrl"].ToString(), 5000))
        {
            for (int i = 0; i < actions.Count; i++)
            {
                var act = actions[i];
                string actType = GetStr(act, "type", "").Trim().ToLowerInvariant();
                var stepInfo = new Dictionary<string, object>();
                stepInfo["index"] = i;
                stepInfo["type"] = actType;

                if (actType == "fill")
                {
                    var jsArg = new Dictionary<string, object>();
                    jsArg["mode"] = "fill";
                    jsArg["selector"] = GetStr(act, "selector", "");
                    jsArg["placeholder"] = GetStr(act, "placeholder", "");
                    jsArg["name"] = GetStr(act, "name", "");
                    jsArg["text"] = GetStr(act, "text", "");
                    var r = EvalJsJson(session, DomActionJsBody + "(" + ser.Serialize(jsArg) + ")", false, 8000);
                    bool ok = GetBool(r, "ok", false);
                    stepInfo["ok"] = ok;
                    if (!ok) throw new InvalidOperationException("Step " + i.ToString() + " (fill) failed: " + GetStr(r, "error", "unknown"));
                    if (GetBool(act, "press_enter", false))
                    {
                        Thread.Sleep(40);
                        DispatchNamedKey(session, "Enter");
                    }
                }
                else if (actType == "click")
                {
                    bool nativeMouse = GetBool(act, "native_mouse", false);
                    var jsArg = new Dictionary<string, object>();
                    jsArg["mode"] = "click";
                    jsArg["selector"] = GetStr(act, "selector", "");
                    jsArg["text"] = GetStr(act, "text", "");
                    jsArg["text_contains"] = GetStr(act, "text_contains", "");
                    jsArg["tag"] = GetStr(act, "tag", "");
                    jsArg["index"] = GetInt(act, "index", 0);
                    jsArg["native_mouse"] = nativeMouse;
                    var r = EvalJsJson(session, DomActionJsBody + "(" + ser.Serialize(jsArg) + ")", false, 8000);
                    bool ok = GetBool(r, "ok", false);
                    if (!ok) throw new InvalidOperationException("Step " + i.ToString() + " (click) failed: " + GetStr(r, "error", "unknown"));
                    if (nativeMouse)
                    {
                        DispatchMouseClickAt(session, Convert.ToDouble(r["x"]), Convert.ToDouble(r["y"]));
                    }
                    stepInfo["ok"] = true;
                    stepInfo["tag"] = GetStr(r, "tag", "");
                    stepInfo["text"] = GetStr(r, "text", "");
                    stepInfo["x"] = GetInt(r, "x", 0);
                    stepInfo["y"] = GetInt(r, "y", 0);
                }
                else if (actType == "select")
                {
                    var jsArg = new Dictionary<string, object>();
                    jsArg["mode"] = "select";
                    jsArg["selector"] = GetStr(act, "selector", "");
                    jsArg["value"] = GetStr(act, "value", "");
                    jsArg["text"] = GetStr(act, "text", "");
                    jsArg["text_contains"] = GetStr(act, "text_contains", "");
                    var r = EvalJsJson(session, DomActionJsBody + "(" + ser.Serialize(jsArg) + ")", false, 8000);
                    bool ok = GetBool(r, "ok", false);
                    if (!ok) throw new InvalidOperationException("Step " + i.ToString() + " (select) failed: " + GetStr(r, "error", "unknown"));
                    stepInfo["ok"] = true;
                    stepInfo["value"] = GetStr(r, "value", "");
                }
                else if (actType == "type")
                {
                    string sel = GetStr(act, "selector", "");
                    if (!string.IsNullOrWhiteSpace(sel))
                    {
                        var fArg = new Dictionary<string, object>();
                        fArg["mode"] = "focus";
                        fArg["selector"] = sel;
                        var fr = EvalJsJson(session, DomActionJsBody + "(" + ser.Serialize(fArg) + ")", false, 5000);
                        if (!GetBool(fr, "ok", false))
                            throw new InvalidOperationException("Step " + i.ToString() + " (type) focus failed: " + GetStr(fr, "error", "unknown"));
                        if (GetBool(act, "click_focus", false))
                            DispatchMouseClickAt(session, Convert.ToDouble(fr["x"]), Convert.ToDouble(fr["y"]));
                        Thread.Sleep(30);
                    }

                    string txt = GetStr(act, "text", "");
                    int delayMs = Math.Max(0, Math.Min(200, GetInt(act, "delay_ms", 6)));
                    foreach (char ch in txt)
                    {
                        DispatchSingleChar(session, ch);
                        if (delayMs > 0) Thread.Sleep(delayMs);
                    }
                    if (GetBool(act, "press_enter", false))
                    {
                        Thread.Sleep(30);
                        DispatchNamedKey(session, "Enter");
                    }
                    stepInfo["ok"] = true;
                    stepInfo["chars"] = txt.Length;
                }
                else if (actType == "key")
                {
                    string keyName = GetStr(act, "key", "");
                    DispatchNamedKey(session, keyName);
                    stepInfo["ok"] = true;
                    stepInfo["key"] = keyName;
                }
                else if (actType == "wait")
                {
                    string wSel = GetStr(act, "selector", "");
                    string wTxt = GetStr(act, "text_contains", "");
                    if (string.IsNullOrWhiteSpace(wSel) && string.IsNullOrWhiteSpace(wTxt))
                    {
                        int ms = Math.Max(0, Math.Min(30000, GetInt(act, "ms", 500)));
                        Thread.Sleep(ms);
                        stepInfo["ok"] = true;
                        stepInfo["slept_ms"] = ms;
                    }
                    else
                    {
                        int tMs = Math.Max(200, Math.Min(30000, GetInt(act, "timeout_ms", 5000)));
                        Stopwatch sw = Stopwatch.StartNew();
                        bool matched = false;
                        var wArg = new Dictionary<string, object>();
                        wArg["mode"] = "check_wait";
                        wArg["selector"] = wSel;
                        wArg["text_contains"] = wTxt;
                        string wExpr = DomActionJsBody + "(" + ser.Serialize(wArg) + ")";

                        while (sw.ElapsedMilliseconds < tMs)
                        {
                            var wr = EvalJsJson(session, wExpr, false, 4000);
                            if (GetBool(wr, "matched", false))
                            {
                                matched = true;
                                break;
                            }
                            Thread.Sleep(150);
                        }
                        if (!matched && GetBool(act, "required", true))
                        {
                            throw new TimeoutException("Step " + i.ToString() + " (wait) timed out after " + tMs.ToString() + "ms");
                        }
                        stepInfo["ok"] = matched;
                        stepInfo["matched"] = matched;
                        stepInfo["elapsed_ms"] = sw.ElapsedMilliseconds;
                    }
                }
                else if (actType == "eval")
                {
                    string expr = GetStr(act, "expression", "");
                    bool awaitP = GetBool(act, "await_promise", true);
                    var p = new Dictionary<string, object>();
                    p["expression"] = expr;
                    p["returnByValue"] = true;
                    p["awaitPromise"] = awaitP;
                    var res = session.Call("Runtime.evaluate", p, 15000);
                    if (res.ContainsKey("exceptionDetails") && res["exceptionDetails"] != null)
                    {
                        throw new InvalidOperationException("Step " + i.ToString() + " (eval) exception: " + ser.Serialize(res["exceptionDetails"]));
                    }
                    var rObj = res.ContainsKey("result") ? res["result"] as Dictionary<string, object> : null;
                    stepInfo["ok"] = true;
                    stepInfo["value"] = (rObj != null && rObj.ContainsKey("value")) ? rObj["value"] : null;
                }
                else
                {
                    throw new ArgumentException("Unsupported CDP action type: " + actType);
                }

                stepResults.Add(stepInfo);
            }
        }

        var finalTabs = ListPageTargets(port);
        Dictionary<string, object> refreshedTarget = null;
        foreach (var ft in finalTabs)
        {
            if (string.Equals(ft["id"].ToString(), target["id"].ToString(), StringComparison.OrdinalIgnoreCase))
            {
                refreshedTarget = ft;
                break;
            }
        }

        var outData = new Dictionary<string, object>();
        outData["ok"] = true;
        outData["executed"] = stepResults.Count;
        outData["results"] = stepResults;
        outData["target"] = SanitizeTab(refreshedTarget != null ? refreshedTarget : target);
        outData["tabs"] = SanitizeTabs(finalTabs);

        if (inspectAfter && refreshedTarget != null)
        {
            outData["inspect"] = InspectTarget(port, refreshedTarget["id"].ToString(), "", "", "", true, true, maxElements, maxTextLen);
        }
        return outData;
    }

    public static Dictionary<string, object> SetFileInputFiles(
        int port,
        string targetId,
        string urlContains,
        string titleContains,
        string selector,
        int index,
        string[] paths)
    {
        return SetFileInputFiles(port, targetId, urlContains, titleContains, selector, index, paths, "", "");
    }

    public static Dictionary<string, object> SetFileInputFiles(
        int port,
        string targetId,
        string urlContains,
        string titleContains,
        string selector,
        int index,
        string[] paths,
        string triggerSelector,
        string triggerText)
    {
        if (paths == null || paths.Length == 0)
            throw new ArgumentException("paths must not be empty");

        var resolved = new List<string>();
        foreach (string raw in paths)
        {
            if (string.IsNullOrWhiteSpace(raw)) continue;
            string full = Path.GetFullPath(raw.Trim());
            if (!File.Exists(full))
                throw new FileNotFoundException("VM file not found for upload injection: " + full);
            resolved.Add(full);
        }
        if (resolved.Count == 0)
            throw new ArgumentException("No valid VM file paths provided");

        var target = ResolveTarget(port, targetId, urlContains, titleContains, false, true);
        JavaScriptSerializer ser = CreateSerializer();

        using (var session = new CdpSession(target["webSocketDebuggerUrl"].ToString(), 5000))
        {
            session.Call("DOM.enable", null, 5000);

            bool useChooser = !string.IsNullOrWhiteSpace(triggerSelector) || !string.IsNullOrWhiteSpace(triggerText);
            if (useChooser)
            {
                session.Call("Page.enable", null, 5000);
                var onParams = new Dictionary<string, object>();
                onParams["enabled"] = true;
                session.Call("Page.setInterceptFileChooserDialog", onParams, 5000);
                session.ClearEvents();

                try
                {
                    var clickArg = new Dictionary<string, object>();
                    clickArg["mode"] = "click";
                    clickArg["selector"] = triggerSelector ?? "";
                    clickArg["text"] = "";
                    clickArg["text_contains"] = triggerText ?? "";
                    clickArg["tag"] = "";
                    clickArg["index"] = Math.Max(0, index);
                    clickArg["native_mouse"] = true;

                    var clickRes = EvalJsJson(session, DomActionJsBody + "(" + ser.Serialize(clickArg) + ")", false, 8000);
                    if (!GetBool(clickRes, "ok", false))
                        throw new InvalidOperationException("FileChooser trigger target not found: " + GetStr(clickRes, "error", "unknown"));

                    DispatchMouseClickAt(session, Convert.ToDouble(clickRes["x"]), Convert.ToDouble(clickRes["y"]));

                    var chooserEv = session.WaitForEvent("Page.fileChooserOpened", 8000);
                    if (!chooserEv.ContainsKey("backendNodeId") || chooserEv["backendNodeId"] == null)
                        throw new InvalidOperationException("Page.fileChooserOpened did not expose backendNodeId");

                    int backendNodeId = Convert.ToInt32(chooserEv["backendNodeId"]);
                    var setParams = new Dictionary<string, object>();
                    setParams["files"] = resolved.ToArray();
                    setParams["backendNodeId"] = backendNodeId;
                    session.Call("DOM.setFileInputFiles", setParams, 15000);

                    var outChooser = new Dictionary<string, object>();
                    outChooser["ok"] = true;
                    outChooser["mode"] = "file_chooser_intercept";
                    outChooser["count"] = resolved.Count;
                    outChooser["paths"] = resolved.ToArray();
                    outChooser["backend_node_id"] = backendNodeId;
                    outChooser["trigger_x"] = GetInt(clickRes, "x", 0);
                    outChooser["trigger_y"] = GetInt(clickRes, "y", 0);
                    outChooser["target"] = SanitizeTab(target);
                    return outChooser;
                }
                finally
                {
                    try
                    {
                        var offParams = new Dictionary<string, object>();
                        offParams["enabled"] = false;
                        session.Call("Page.setInterceptFileChooserDialog", offParams, 3000);
                    }
                    catch { }
                }
            }

            var findOpts = new Dictionary<string, object>();
            findOpts["selector"] = selector ?? "";
            findOpts["index"] = Math.Max(0, index);

            string findJs = @"
(function(opts) {
    function collectFileInputs(root, acc, depth) {
        if (!root || depth > 5) return;
        var nodes = [];
        try { nodes = root.querySelectorAll(opts.selector ? opts.selector : 'input[type=""file""]'); } catch(e) {}
        for (var i = 0; i < nodes.length; i++) acc.push(nodes[i]);
        var all = [];
        try { all = root.querySelectorAll('*'); } catch(e) {}
        for (var j = 0; j < all.length; j++) {
            var n = all[j];
            if (n.shadowRoot) collectFileInputs(n.shadowRoot, acc, depth + 1);
            var tag = (n.tagName || '').toLowerCase();
            if (tag === 'iframe' || tag === 'frame') {
                try {
                    if (n.contentDocument) collectFileInputs(n.contentDocument, acc, depth + 1);
                } catch(e) {}
            }
        }
    }
    var list = [];
    collectFileInputs(document, list, 0);
    if (list.length <= opts.index) return null;
    return list[opts.index];
})(" + ser.Serialize(findOpts) + ")";

            var evalParams = new Dictionary<string, object>();
            evalParams["expression"] = findJs;
            evalParams["returnByValue"] = false;
            var evalRes = session.Call("Runtime.evaluate", evalParams, 5000);

            var rObj = evalRes.ContainsKey("result") ? evalRes["result"] as Dictionary<string, object> : null;
            string objectId = (rObj != null && rObj.ContainsKey("objectId") && rObj["objectId"] != null)
                ? rObj["objectId"].ToString()
                : "";

            if (string.IsNullOrEmpty(objectId))
                throw new InvalidOperationException("No matching <input type='file'> found on page (selector='" + (selector ?? "input[type=\"file\"]") + "', index=" + index.ToString() + ")");

            try
            {
                var setParams = new Dictionary<string, object>();
                setParams["files"] = resolved.ToArray();
                setParams["objectId"] = objectId;
                session.Call("DOM.setFileInputFiles", setParams, 15000);

                var verifyParams = new Dictionary<string, object>();
                verifyParams["objectId"] = objectId;
                verifyParams["functionDeclaration"] = "function() { var names = []; if (this.files) { for (var i = 0; i < this.files.length; i++) names.push(this.files[i].name); } return { count: names.length, names: names }; }";
                verifyParams["returnByValue"] = true;
                var verifyRes = session.Call("Runtime.callFunctionOn", verifyParams, 5000);
                var vrObj = verifyRes.ContainsKey("result") ? verifyRes["result"] as Dictionary<string, object> : null;
                var vrVal = (vrObj != null && vrObj.ContainsKey("value")) ? vrObj["value"] as Dictionary<string, object> : null;

                var outRes = new Dictionary<string, object>();
                outRes["ok"] = true;
                outRes["mode"] = "dom_input";
                outRes["count"] = resolved.Count;
                outRes["paths"] = resolved.ToArray();
                outRes["bound_count"] = vrVal != null && vrVal.ContainsKey("count") ? vrVal["count"] : resolved.Count;
                outRes["bound_names"] = vrVal != null && vrVal.ContainsKey("names") ? vrVal["names"] : null;
                outRes["target"] = SanitizeTab(target);
                return outRes;
            }
            finally
            {
                try
                {
                    var rel = new Dictionary<string, object>();
                    rel["objectId"] = objectId;
                    session.Call("Runtime.releaseObject", rel, 2000);
                }
                catch { }
            }
        }
    }

    private static bool IsTempDownloadName(string name)
    {
        if (string.IsNullOrEmpty(name)) return true;
        string low = name.ToLowerInvariant();
        return low.EndsWith(".crdownload") || low.EndsWith(".tmp") || low.EndsWith(".part");
    }

    private static readonly object DownloadSessionLock = new object();
    private static CdpSession _persistentDownloadSession = null;
    private static string _persistentDownloadWsUrl = "";

    private static void ConfigureBrowserDownloadBehavior(int port, string dir)
    {
        var ver = TryGetVersion(port, 3000);
        string browserWs = (ver != null && ver.ContainsKey("webSocketDebuggerUrl") && ver["webSocketDebuggerUrl"] != null)
            ? ver["webSocketDebuggerUrl"].ToString()
            : "";

        bool configured = false;
        if (!string.IsNullOrWhiteSpace(browserWs))
        {
            lock (DownloadSessionLock)
            {
                for (int attempt = 0; attempt < 2 && !configured; attempt++)
                {
                    try
                    {
                        if (_persistentDownloadSession == null ||
                            !_persistentDownloadSession.IsOpen ||
                            !string.Equals(_persistentDownloadWsUrl, browserWs, StringComparison.OrdinalIgnoreCase))
                        {
                            if (_persistentDownloadSession != null)
                            {
                                try { _persistentDownloadSession.Dispose(); } catch { }
                                _persistentDownloadSession = null;
                            }
                            _persistentDownloadSession = new CdpSession(browserWs, 4000);
                            _persistentDownloadWsUrl = browserWs;
                        }

                        var bp = new Dictionary<string, object>();
                        bp["behavior"] = "allow";
                        bp["downloadPath"] = dir;
                        bp["eventsEnabled"] = true;
                        _persistentDownloadSession.Call("Browser.setDownloadBehavior", bp, 4000);
                        configured = true;
                    }
                    catch
                    {
                        if (_persistentDownloadSession != null)
                        {
                            try { _persistentDownloadSession.Dispose(); } catch { }
                            _persistentDownloadSession = null;
                        }
                        _persistentDownloadWsUrl = "";
                    }
                }
            }
        }

        if (!configured)
        {
            var page = ResolveTarget(port, "", "", "", false);
            using (var pSession = new CdpSession(page["webSocketDebuggerUrl"].ToString(), 4000))
            {
                var pp = new Dictionary<string, object>();
                pp["behavior"] = "allow";
                pp["downloadPath"] = dir;
                pSession.Call("Page.setDownloadBehavior", pp, 4000);
            }
        }
    }

    public static Dictionary<string, object> ManageDownloads(int port, string action, string downloadDir, string filenameContains, int timeoutMs, long sinceUtcTicks)
    {
        ValidatePort(port);
        string act = string.IsNullOrWhiteSpace(action) ? "configure" : action.Trim().ToLowerInvariant();
        string dir = string.IsNullOrWhiteSpace(downloadDir) ? @"C:\cua_tmp\downloads" : Path.GetFullPath(downloadDir.Trim());
        Directory.CreateDirectory(dir);

        ConfigureBrowserDownloadBehavior(port, dir);

        var res = new Dictionary<string, object>();
        res["ok"] = true;
        res["action"] = act;
        res["download_dir"] = dir;
        res["baseline_utc_ticks"] = DateTime.UtcNow.Ticks;

        if (act == "configure")
        {
            return res;
        }

        string filter = string.IsNullOrWhiteSpace(filenameContains) ? "" : filenameContains.Trim();

        if (act == "latest")
        {
            FileInfo newest = null;
            foreach (string fp in Directory.GetFiles(dir))
            {
                string fn = Path.GetFileName(fp);
                if (IsTempDownloadName(fn)) continue;
                if (!string.IsNullOrEmpty(filter) && fn.IndexOf(filter, StringComparison.OrdinalIgnoreCase) < 0) continue;
                FileInfo fi = new FileInfo(fp);
                if (sinceUtcTicks > 0 && fi.LastWriteTimeUtc.Ticks < sinceUtcTicks) continue;
                if (newest == null || fi.LastWriteTimeUtc > newest.LastWriteTimeUtc)
                    newest = fi;
            }
            if (newest == null)
            {
                res["found"] = false;
                return res;
            }
            res["found"] = true;
            res["path"] = newest.FullName;
            res["name"] = newest.Name;
            res["size"] = newest.Length;
            res["sha256"] = NativeOps.ComputeFileSha256(newest.FullName);
            return res;
        }

        if (act == "wait")
        {
            int limitMs = Math.Max(1000, Math.Min(180000, timeoutMs));
            long cutoffTicks = sinceUtcTicks > 0 ? sinceUtcTicks : DateTime.UtcNow.AddSeconds(-2).Ticks;
            Stopwatch sw = Stopwatch.StartNew();

            while (sw.ElapsedMilliseconds < limitMs)
            {
                bool hasInProgress = false;
                FileInfo candidate = null;

                foreach (string fp in Directory.GetFiles(dir))
                {
                    string fn = Path.GetFileName(fp);
                    if (IsTempDownloadName(fn))
                    {
                        hasInProgress = true;
                        continue;
                    }
                    if (!string.IsNullOrEmpty(filter) && fn.IndexOf(filter, StringComparison.OrdinalIgnoreCase) < 0)
                        continue;
                    FileInfo fi = new FileInfo(fp);
                    if (fi.LastWriteTimeUtc.Ticks < cutoffTicks)
                        continue;
                    if (candidate == null || fi.LastWriteTimeUtc > candidate.LastWriteTimeUtc)
                        candidate = fi;
                }

                if (!hasInProgress && candidate != null)
                {
                    long size1 = candidate.Length;
                    Thread.Sleep(250);
                    candidate.Refresh();
                    if (candidate.Exists && candidate.Length == size1)
                    {
                        res["found"] = true;
                        res["path"] = candidate.FullName;
                        res["name"] = candidate.Name;
                        res["size"] = candidate.Length;
                        res["sha256"] = NativeOps.ComputeFileSha256(candidate.FullName);
                        res["elapsed_ms"] = sw.ElapsedMilliseconds;
                        return res;
                    }
                }
                Thread.Sleep(300);
            }

            res["ok"] = false;
            res["found"] = false;
            res["timed_out"] = true;
            res["elapsed_ms"] = sw.ElapsedMilliseconds;
            res["error"] = "Timed out waiting for completed download in " + dir;
            return res;
        }

        throw new ArgumentException("Unsupported download action: " + act);
    }
}

public static class WorkerHttpHost
{
    private static HttpListener _listener = null;
    private static Thread _acceptThread = null;
    private static BlockingCollection<HttpListenerContext> _psQueue = null;
    private static volatile bool _running = false;
    private static string _token = "";
    private static string _workerScriptSha256 = "";
    private static string _workerVersion = "0.4.0";
    private static readonly object SessionStateLock = new object();
    private static string _sessionStateJsonCache = null;
    private static int _activeSseClients = 0;
    private const int MaxSseClients = 4;

    private static readonly string[] Capabilities = new string[]
    {
        "native",
        "cdp",
        "cdp_iframe",
        "cdp_file_chooser",
        "cdp_download",
        "file_dialog",
        "keepalive",
        "session_state",
        "region_settle",
        "grayscale_diff",
        "concurrent_read",
        "frame_monitor",
        "dirty_rect_wait",
        "dirty_rect_noise_filter",
        "frame_coalesce_cap",
        "frame_stream_sse"
    };

    private static JavaScriptSerializer CreateSerializer()
    {
        var ser = new JavaScriptSerializer();
        ser.MaxJsonLength = int.MaxValue;
        return ser;
    }

    public static void SetSessionStateCacheJson(string stateJson)
    {
        lock (SessionStateLock)
        {
            _sessionStateJsonCache = string.IsNullOrWhiteSpace(stateJson) ? "{}" : stateJson;
        }
    }

    private static bool ParseBool(string val)
    {
        if (string.IsNullOrWhiteSpace(val)) return false;
        string v = val.Trim().ToLowerInvariant();
        return v == "true" || v == "1" || v == "yes";
    }

    private static int ParseInt(string val, int fallback)
    {
        int parsed;
        if (!string.IsNullOrWhiteSpace(val) && int.TryParse(val.Trim(), out parsed)) return parsed;
        return fallback;
    }

    private static long ParseLong(string val, long fallback)
    {
        long parsed;
        if (!string.IsNullOrWhiteSpace(val) && long.TryParse(val.Trim(), out parsed)) return parsed;
        return fallback;
    }

    private static int[] ParseRegion(string raw)
    {
        if (string.IsNullOrWhiteSpace(raw)) return null;
        string[] parts = raw.Split(',');
        if (parts.Length != 4) throw new ArgumentException("Invalid region format, expected x,y,w,h");
        return new int[]
        {
            int.Parse(parts[0].Trim()),
            int.Parse(parts[1].Trim()),
            int.Parse(parts[2].Trim()),
            int.Parse(parts[3].Trim())
        };
    }

    private static void WriteSseChunk(Stream output, string text)
    {
        byte[] bytes = Encoding.UTF8.GetBytes(text);
        output.Write(bytes, 0, bytes.Length);
        output.Flush();
    }

    private static void ServeFrameSseStream(
        HttpListenerResponse res,
        long sinceSeq,
        int minPushMs,
        int heartbeatMs,
        int[] region,
        bool ignoreClock,
        bool ignoreCursorNoise)
    {
        try
        {
            res.StatusCode = 200;
            res.KeepAlive = true;
            res.SendChunked = true;
            res.ContentType = "text/event-stream; charset=utf-8";
            res.Headers["Cache-Control"] = "no-cache";
            res.Headers["X-Accel-Buffering"] = "no";

            var ser = CreateSerializer();
            Stream output = res.OutputStream;
            var initState = NativeOps.GetFrameState();
            long cursorSeq = sinceSeq > 0 ? sinceSeq : Convert.ToInt64(initState["frame_seq"]);

            var readyPayload = new Dictionary<string, object>();
            readyPayload["ok"] = true;
            readyPayload["frame_seq"] = cursorSeq;
            readyPayload["screen_width"] = initState["screen_width"];
            readyPayload["screen_height"] = initState["screen_height"];
            readyPayload["min_push_ms"] = minPushMs;
            readyPayload["utc"] = DateTime.UtcNow.ToString("o");
            WriteSseChunk(output, "event: ready\ndata: " + ser.Serialize(readyPayload) + "\n\n");

            Stopwatch heartbeatSw = Stopwatch.StartNew();
            Stopwatch pushSw = Stopwatch.StartNew();
            bool pushedOnce = false;

            while (_running)
            {
                if (pushedOnce && pushSw.ElapsedMilliseconds < minPushMs)
                {
                    int sleepMs = (int)Math.Min(minPushMs - pushSw.ElapsedMilliseconds, 500);
                    if (sleepMs > 0) Thread.Sleep(sleepMs);
                    continue;
                }

                int sliceMs = Math.Min(heartbeatMs, 2000);
                var ev = NativeOps.WaitForFrameMetaEvent(cursorSeq, sliceMs, region, ignoreClock, ignoreCursorNoise);
                bool changed = ev.ContainsKey("changed") && Convert.ToBoolean(ev["changed"]);
                long newSeq = ev.ContainsKey("frame_seq") ? Convert.ToInt64(ev["frame_seq"]) : cursorSeq;

                if (changed)
                {
                    cursorSeq = Math.Max(cursorSeq + 1, newSeq);
                    WriteSseChunk(output, "id: " + cursorSeq.ToString() + "\nevent: frame_change\ndata: " + ser.Serialize(ev) + "\n\n");
                    heartbeatSw.Restart();
                    pushSw.Restart();
                    pushedOnce = true;
                }
                else if (heartbeatSw.ElapsedMilliseconds >= heartbeatMs)
                {
                    WriteSseChunk(output, ": ping " + DateTime.UtcNow.ToString("o") + "\n\n");
                    heartbeatSw.Restart();
                }
            }
        }
        catch
        {
            // Client disconnected or listener stopping
        }
        finally
        {
            Interlocked.Decrement(ref _activeSseClients);
            try { res.OutputStream.Close(); } catch { }
            try { res.Close(); } catch { }
        }
    }

    public static void SendRawJson(HttpListenerResponse res, int statusCode, string json)
    {
        try
        {
            res.StatusCode = statusCode;
            res.KeepAlive = true;
            res.ContentType = "application/json; charset=utf-8";
            byte[] bytes = Encoding.UTF8.GetBytes(json);
            res.ContentLength64 = bytes.Length;
            res.OutputStream.Write(bytes, 0, bytes.Length);
            res.OutputStream.Close();
        }
        catch { }
    }

    public static void SendJson(HttpListenerResponse res, int statusCode, object data)
    {
        string json = CreateSerializer().Serialize(data);
        SendRawJson(res, statusCode, json);
    }

    public static void Start(int port, string token, string scriptSha256)
    {
        _token = token ?? "";
        _workerScriptSha256 = scriptSha256 ?? "";
        _psQueue = new BlockingCollection<HttpListenerContext>(256);
        _listener = new HttpListener();
        _listener.Prefixes.Add("http://+:" + port.ToString() + "/");
        _listener.Start();
        _running = true;

        _acceptThread = new Thread(AcceptLoop);
        _acceptThread.IsBackground = true;
        _acceptThread.Name = "CuaHttpAcceptLoop";
        _acceptThread.Start();
    }

    public static void Stop()
    {
        _running = false;
        try { if (_psQueue != null) _psQueue.CompleteAdding(); } catch { }
        try { if (_listener != null && _listener.IsListening) _listener.Stop(); } catch { }
        try { if (_listener != null) _listener.Close(); } catch { }
        if (_acceptThread != null)
        {
            try { _acceptThread.Join(1000); } catch { }
            _acceptThread = null;
        }
    }

    public static HttpListenerContext TakeNextContext()
    {
        if (_psQueue == null) return null;
        try
        {
            HttpListenerContext ctx;
            if (_psQueue.TryTake(out ctx, Timeout.Infinite))
            {
                return ctx;
            }
            return null;
        }
        catch (InvalidOperationException)
        {
            return null;
        }
        catch (OperationCanceledException)
        {
            return null;
        }
    }

    private static void AcceptLoop()
    {
        while (_running && _listener != null && _listener.IsListening)
        {
            HttpListenerContext ctx = null;
            try
            {
                ctx = _listener.GetContext();
            }
            catch
            {
                if (!_running) break;
                continue;
            }
            ThreadPool.QueueUserWorkItem(DispatchContext, ctx);
        }
    }

    private static void DispatchContext(object state)
    {
        HttpListenerContext ctx = (HttpListenerContext)state;
        HttpListenerRequest req = ctx.Request;
        HttpListenerResponse res = ctx.Response;

        try
        {
            string auth = req.Headers["Authorization"];
            if (!string.IsNullOrEmpty(_token) && auth != "Bearer " + _token)
            {
                var err = new Dictionary<string, object>();
                err["error"] = "Unauthorized";
                SendJson(res, 401, err);
                return;
            }

            string method = req.HttpMethod.ToUpperInvariant();
            string path = req.Url.AbsolutePath.ToLowerInvariant();

            if (method == "GET")
            {
                if (path == "/health")
                {
                    var info = NativeOps.GetForegroundInfo();
                    info["status"] = "ok";
                    info["worker_version"] = _workerVersion;
                    info["script_sha256"] = _workerScriptSha256;
                    info["cdp_supported"] = true;
                    info["capabilities"] = Capabilities;
                    info["keepalive"] = NativeOps.GetKeepAliveStatus();
                    info["frame_monitor"] = NativeOps.GetFrameState();
                    SendJson(res, 200, info);
                    return;
                }
                if (path == "/frame/state")
                {
                    SendJson(res, 200, NativeOps.GetFrameState());
                    return;
                }
                if (path == "/frame/wait")
                {
                    long sinceSeq = ParseLong(req.QueryString["since_seq"], 0L);
                    int timeoutMs = ParseInt(req.QueryString["timeout_ms"], 10000);
                    int settleMs = ParseInt(req.QueryString["settle_ms"], 250);
                    int maxCoalesceMs = ParseInt(req.QueryString["max_coalesce_ms"], 0);
                    int[] region = ParseRegion(req.QueryString["region"]);
                    bool includeImage = string.IsNullOrWhiteSpace(req.QueryString["include_image"]) ? true : ParseBool(req.QueryString["include_image"]);
                    int quality = ParseInt(req.QueryString["quality"], 88);
                    int maxWidth = ParseInt(req.QueryString["max_width"], 0);
                    bool grayscale = ParseBool(req.QueryString["grayscale"]);
                    bool ignoreClock = string.IsNullOrWhiteSpace(req.QueryString["ignore_clock"]) ? true : ParseBool(req.QueryString["ignore_clock"]);
                    bool ignoreCursorNoise = string.IsNullOrWhiteSpace(req.QueryString["ignore_cursor_noise"]) ? true : ParseBool(req.QueryString["ignore_cursor_noise"]);
                    var waitRes = NativeOps.WaitForFrameChange(sinceSeq, timeoutMs, settleMs, region, includeImage, quality, maxWidth, grayscale, maxCoalesceMs, ignoreClock, ignoreCursorNoise);
                    SendJson(res, 200, waitRes);
                    return;
                }
                if (path == "/frame/dirty")
                {
                    long sinceSeq = ParseLong(req.QueryString["since_seq"], 0L);
                    int[] region = ParseRegion(req.QueryString["region"]);
                    int quality = ParseInt(req.QueryString["quality"], 88);
                    int maxWidth = ParseInt(req.QueryString["max_width"], 0);
                    bool grayscale = ParseBool(req.QueryString["grayscale"]);
                    var dirtyRes = NativeOps.CaptureDirtyRegion(sinceSeq, region, quality, maxWidth, grayscale);
                    SendJson(res, 200, dirtyRes);
                    return;
                }
                if (path == "/frame/stream")
                {
                    if (Interlocked.Increment(ref _activeSseClients) > MaxSseClients)
                    {
                        Interlocked.Decrement(ref _activeSseClients);
                        var busyErr = new Dictionary<string, object>();
                        busyErr["ok"] = false;
                        busyErr["error"] = "Too many active /frame/stream SSE subscribers (max " + MaxSseClients.ToString() + ")";
                        SendJson(res, 429, busyErr);
                        return;
                    }

                    long sinceSeq = ParseLong(req.QueryString["since_seq"], 0L);
                    int minPushMs = Math.Max(100, Math.Min(5000, ParseInt(req.QueryString["min_push_ms"], 250)));
                    int heartbeatMs = Math.Max(2000, Math.Min(60000, ParseInt(req.QueryString["heartbeat_ms"], 15000)));
                    int[] region = ParseRegion(req.QueryString["region"]);
                    bool ignoreClock = string.IsNullOrWhiteSpace(req.QueryString["ignore_clock"]) ? true : ParseBool(req.QueryString["ignore_clock"]);
                    bool ignoreCursorNoise = string.IsNullOrWhiteSpace(req.QueryString["ignore_cursor_noise"]) ? true : ParseBool(req.QueryString["ignore_cursor_noise"]);

                    Thread sseThread = new Thread(() =>
                    {
                        ServeFrameSseStream(res, sinceSeq, minPushMs, heartbeatMs, region, ignoreClock, ignoreCursorNoise);
                    });
                    sseThread.IsBackground = true;
                    sseThread.Name = "CuaFrameSse";
                    sseThread.Start();
                    return;
                }
                if (path == "/keepalive")
                {
                    SendJson(res, 200, NativeOps.GetKeepAliveStatus());
                    return;
                }
                if (path == "/windows")
                {
                    var d = new Dictionary<string, object>();
                    d["windows"] = NativeOps.ListWindows();
                    SendJson(res, 200, d);
                    return;
                }
                if (path == "/screenshot")
                {
                    int mw = ParseInt(req.QueryString["max_width"], 1280);
                    int q = ParseInt(req.QueryString["quality"], 80);
                    bool gridFlag = ParseBool(req.QueryString["grid"]);
                    bool grayFlag = ParseBool(req.QueryString["grayscale"]);
                    bool skipFlag = ParseBool(req.QueryString["skip_if_unchanged"]);
                    int[] regionArr = ParseRegion(req.QueryString["region"]);
                    var shot = NativeOps.CaptureScreen(mw, q, gridFlag, regionArr, grayFlag, skipFlag);
                    SendJson(res, 200, shot);
                    return;
                }
                if (path == "/session/state")
                {
                    string cached = null;
                    lock (SessionStateLock)
                    {
                        cached = _sessionStateJsonCache;
                    }
                    if (cached != null)
                    {
                        SendRawJson(res, 200, "{\"ok\":true,\"action\":\"get\",\"state\":" + cached + "}");
                        return;
                    }
                }
            }

            if (_psQueue != null && !_psQueue.IsAddingCompleted)
            {
                _psQueue.Add(ctx);
            }
            else
            {
                var err = new Dictionary<string, object>();
                err["error"] = "Worker shutting down";
                SendJson(res, 503, err);
            }
        }
        catch (Exception ex)
        {
            var err = new Dictionary<string, object>();
            err["error"] = ex.Message;
            SendJson(res, 500, err);
        }
    }
}
'@

Add-Type -TypeDefinition ($csharpCode + "`r`n" + $cdpCsharpCode) -ReferencedAssemblies System.dll, System.Drawing, System.Windows.Forms, System.Core, System.Web.Extensions

function Send-JsonResponse {
    param($Response, $Data, [int]$StatusCode = 200)
    $Response.StatusCode = $StatusCode
    $Response.KeepAlive = $true
    $Response.ContentType = "application/json; charset=utf-8"
    $json = $Data | ConvertTo-Json -Depth 12 -Compress
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($json)
    $Response.ContentLength64 = $bytes.Length
    $Response.OutputStream.Write($bytes, 0, $bytes.Length)
    $Response.OutputStream.Close()
}

function Read-JsonBody {
    param($Request)
    $reader = New-Object System.IO.StreamReader($Request.InputStream, [System.Text.Encoding]::UTF8)
    $raw = $reader.ReadToEnd()
    $reader.Close()
    if ([string]::IsNullOrWhiteSpace($raw)) { return @{} }
    return $raw | ConvertFrom-Json
}

function Parse-RegionParam {
    param($RawRegion)
    if ($null -eq $RawRegion) { return $null }
    if ($RawRegion -is [string]) {
        if ([string]::IsNullOrWhiteSpace($RawRegion)) { return $null }
        $parts = $RawRegion.Split(",")
        if ($parts.Length -ne 4) { throw "Invalid region format, expected x,y,w,h" }
        return [int[]]@([int]$parts[0], [int]$parts[1], [int]$parts[2], [int]$parts[3])
    }
    $arr = @($RawRegion | ForEach-Object { [int]$_ })
    if ($arr.Length -ne 4) { throw "Invalid region array, expected [x, y, w, h]" }
    return [int[]]$arr
}

function Invoke-PasteAction {
    param(
        [string]$Text,
        [string]$Shortcut = "ctrl+v",
        [bool]$PressEnter = $false,
        [int]$X = -1,
        [int]$Y = -1
    )
    [NativeOps]::SetClipboardText($Text)
    Start-Sleep -Milliseconds 50

    $sc = if ($Shortcut) { $Shortcut.ToLowerInvariant() } else { "ctrl+v" }
    if ($sc -eq "right_click") {
        [NativeOps]::ClickMouse($X, $Y, "right", 1)
    }
    elseif ($sc -eq "shift+insert") {
        if ($X -ge 0 -and $Y -ge 0) {
            [NativeOps]::ClickMouse($X, $Y, "left", 1)
            Start-Sleep -Milliseconds 40
        }
        [NativeOps]::SendHotkey(@("shift", "insert"))
    }
    else {
        if ($X -ge 0 -and $Y -ge 0) {
            [NativeOps]::ClickMouse($X, $Y, "left", 1)
            Start-Sleep -Milliseconds 40
        }
        [NativeOps]::SendHotkey(@("ctrl", "v"))
    }

    if ($PressEnter) {
        Start-Sleep -Milliseconds 60
        [NativeOps]::SendHotkey(@("enter"))
    }
}

$scriptSelfPath = $MyInvocation.MyCommand.Path
$workerScriptSha256 = if ($scriptSelfPath -and (Test-Path -LiteralPath $scriptSelfPath -PathType Leaf)) {
    [NativeOps]::ComputeFileSha256($scriptSelfPath)
} else {
    ""
}

$sessionStatePath = "C:\cua_tmp\session_state.json"
$sessionStateCache = $null

function ConvertTo-HashtableRecursive {
    param($InputObject)
    if ($null -eq $InputObject) { return $null }
    if ($InputObject -is [System.Collections.IDictionary]) {
        $h = @{}
        foreach ($k in $InputObject.Keys) {
            $h[[string]$k] = ConvertTo-HashtableRecursive $InputObject[$k]
        }
        return $h
    }
    if ($InputObject -is [System.Management.Automation.PSCustomObject]) {
        $h = @{}
        foreach ($p in $InputObject.PSObject.Properties) {
            $h[$p.Name] = ConvertTo-HashtableRecursive $p.Value
        }
        return $h
    }
    if (($InputObject -is [System.Collections.IEnumerable]) -and -not ($InputObject -is [string])) {
        $arr = @()
        foreach ($item in $InputObject) {
            $arr += ,(ConvertTo-HashtableRecursive $item)
        }
        return $arr
    }
    return $InputObject
}

function Invoke-SessionStateOp {
    param(
        [string]$Action = "get",
        $Patch = $null
    )
    if ($null -eq $script:sessionStateCache) {
        if (Test-Path -LiteralPath $sessionStatePath -PathType Leaf) {
            try {
                $rawJson = Get-Content -LiteralPath $sessionStatePath -Raw -Encoding UTF8
                if (-not [string]::IsNullOrWhiteSpace($rawJson)) {
                    $parsed = $rawJson | ConvertFrom-Json
                    $script:sessionStateCache = ConvertTo-HashtableRecursive $parsed
                }
            } catch {
                $script:sessionStateCache = @{}
            }
        }
        if ($null -eq $script:sessionStateCache -or -not ($script:sessionStateCache -is [hashtable])) {
            $script:sessionStateCache = @{}
        }
    }

    $act = if ([string]::IsNullOrWhiteSpace($Action)) { "get" } else { $Action.Trim().ToLowerInvariant() }
    if ($act -eq "get") {
        return @{
            ok = $true
            action = "get"
            state = $script:sessionStateCache
        }
    }

    if ($act -eq "clear") {
        $script:sessionStateCache = @{}
    }
    elseif ($act -eq "set") {
        $converted = ConvertTo-HashtableRecursive $Patch
        $script:sessionStateCache = if ($converted -is [hashtable]) { $converted } else { @{} }
        $script:sessionStateCache["updated_at_utc"] = [DateTime]::UtcNow.ToString("o")
    }
    elseif ($act -eq "merge") {
        $converted = ConvertTo-HashtableRecursive $Patch
        if ($converted -is [hashtable]) {
            foreach ($k in $converted.Keys) {
                if ($null -eq $converted[$k]) {
                    [void]$script:sessionStateCache.Remove([string]$k)
                } else {
                    $script:sessionStateCache[[string]$k] = $converted[$k]
                }
            }
        }
        $script:sessionStateCache["updated_at_utc"] = [DateTime]::UtcNow.ToString("o")
    }
    else {
        throw "Unsupported session state action: $act"
    }

    $parentDir = Split-Path -Parent $sessionStatePath
    if ($parentDir -and -not (Test-Path -LiteralPath $parentDir)) {
        New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
    }
    $tmpFile = "$sessionStatePath.tmp"
    $outJson = $script:sessionStateCache | ConvertTo-Json -Depth 10 -Compress
    [System.IO.File]::WriteAllText($tmpFile, $outJson, (New-Object System.Text.UTF8Encoding($false)))
    if (Test-Path -LiteralPath $sessionStatePath) {
        Remove-Item -LiteralPath $sessionStatePath -Force
    }
    Move-Item -LiteralPath $tmpFile -Destination $sessionStatePath -Force
    [WorkerHttpHost]::SetSessionStateCacheJson($outJson)

    return @{
        ok = $true
        action = $act
        state = $script:sessionStateCache
    }
}

function Parse-BoolQuery {
    param([string]$Val)
    if ([string]::IsNullOrWhiteSpace($Val)) { return $false }
    $v = $Val.Trim().ToLowerInvariant()
    return ($v -eq "true" -or $v -eq "1" -or $v -eq "yes")
}

# Warm session state cache for concurrent read-only GET /session/state
try {
    $initState = Invoke-SessionStateOp -Action "get"
    $initJson = $initState.state | ConvertTo-Json -Depth 10 -Compress
    [WorkerHttpHost]::SetSessionStateCacheJson($initJson)
} catch {
    [WorkerHttpHost]::SetSessionStateCacheJson("{}")
}

# Start background GDI+ dirty-rect frame monitor (8 FPS active, 2 FPS idle)
[void][NativeOps]::StartFrameMonitor(8, 2, 5000)

$prefix = "http://+:$Port/"
[WorkerHttpHost]::Start($Port, $Token, $workerScriptSha256)
Write-Host "[Worker] Remote CUA Worker v0.4.0 listening on $prefix (concurrent read-only routes + frame monitor active)"

try {
    while ($true) {
        $ctx = [WorkerHttpHost]::TakeNextContext()
        if ($null -eq $ctx) { break }
        $req = $ctx.Request
        $res = $ctx.Response

        try {
            $method = $req.HttpMethod.ToUpper()
            $path = $req.Url.AbsolutePath.ToLower()

            if ($method -eq "GET" -and $path -eq "/health") {
                $info = [NativeOps]::GetForegroundInfo()
                $info["status"] = "ok"
                $info["worker_version"] = "0.4.0"
                $info["script_sha256"] = $workerScriptSha256
                $info["cdp_supported"] = $true
                $info["capabilities"] = @(
                    "native",
                    "cdp",
                    "cdp_iframe",
                    "cdp_file_chooser",
                    "cdp_download",
                    "file_dialog",
                    "keepalive",
                    "session_state",
                    "region_settle",
                    "grayscale_diff",
                    "concurrent_read",
                    "frame_monitor",
                    "dirty_rect_wait",
                    "dirty_rect_noise_filter",
                    "frame_coalesce_cap",
                    "frame_stream_sse"
                )
                $info["keepalive"] = [NativeOps]::GetKeepAliveStatus()
                $info["frame_monitor"] = [NativeOps]::GetFrameState()
                Send-JsonResponse -Response $res -Data $info
            }
            elseif ($method -eq "POST" -and $path -eq "/frame/monitor") {
                $b = Read-JsonBody $req
                $en = if ($null -ne $b.enabled) { [bool]$b.enabled } else { $true }
                if ($en) {
                    $afps = if ($null -ne $b.active_fps) { [int]$b.active_fps } else { 8 }
                    $ifps = if ($null -ne $b.idle_fps) { [int]$b.idle_fps } else { 2 }
                    $iafter = if ($null -ne $b.idle_after_ms) { [int]$b.idle_after_ms } else { 5000 }
                    $fmRes = [NativeOps]::StartFrameMonitor($afps, $ifps, $iafter)
                } else {
                    [NativeOps]::StopFrameMonitor()
                    $fmRes = [NativeOps]::GetFrameState()
                }
                Send-JsonResponse -Response $res -Data $fmRes
            }
            elseif ($method -eq "GET" -and $path -eq "/screenshot") {
                $mw = 1280
                $q = 80
                $gridFlag = $false
                $grayFlag = $false
                $skipUnchangedFlag = $false
                $regionArr = $null
                if ($req.QueryString["max_width"]) { $mw = [int]$req.QueryString["max_width"] }
                if ($req.QueryString["quality"]) { $q = [int]$req.QueryString["quality"] }
                if ($req.QueryString["grid"]) { $gridFlag = Parse-BoolQuery $req.QueryString["grid"] }
                if ($req.QueryString["grayscale"]) { $grayFlag = Parse-BoolQuery $req.QueryString["grayscale"] }
                if ($req.QueryString["skip_if_unchanged"]) { $skipUnchangedFlag = Parse-BoolQuery $req.QueryString["skip_if_unchanged"] }
                if ($req.QueryString["region"]) {
                    $regionArr = Parse-RegionParam $req.QueryString["region"]
                }
                $shot = [NativeOps]::CaptureScreen($mw, $q, $gridFlag, $regionArr, $grayFlag, $skipUnchangedFlag)
                Send-JsonResponse -Response $res -Data $shot
            }
            elseif ($method -eq "POST" -and $path -eq "/mouse/move") {
                $b = Read-JsonBody $req
                [NativeOps]::MoveMouse([int]$b.x, [int]$b.y)
                Send-JsonResponse -Response $res -Data @{ ok = $true }
            }
            elseif ($method -eq "POST" -and $path -eq "/mouse/click") {
                $b = Read-JsonBody $req
                $btn = if ($b.button) { [string]$b.button } else { "left" }
                $clicks = if ($b.clicks) { [int]$b.clicks } else { 1 }
                [NativeOps]::ClickMouse([int]$b.x, [int]$b.y, $btn, $clicks)
                Send-JsonResponse -Response $res -Data @{ ok = $true }
            }
            elseif ($method -eq "POST" -and $path -eq "/mouse/drag") {
                $b = Read-JsonBody $req
                $steps = if ($b.steps) { [int]$b.steps } else { 20 }
                [NativeOps]::DragMouse([int]$b.x1, [int]$b.y1, [int]$b.x2, [int]$b.y2, $steps)
                Send-JsonResponse -Response $res -Data @{ ok = $true }
            }
            elseif ($method -eq "POST" -and $path -eq "/mouse/scroll") {
                $b = Read-JsonBody $req
                $x = if ($null -ne $b.x) { [int]$b.x } else { -1 }
                $y = if ($null -ne $b.y) { [int]$b.y } else { -1 }
                [NativeOps]::ScrollMouse($x, $y, [int]$b.delta)
                Send-JsonResponse -Response $res -Data @{ ok = $true }
            }
            elseif ($method -eq "POST" -and $path -eq "/keyboard/type") {
                $b = Read-JsonBody $req
                $enter = [bool]$b.press_enter
                [NativeOps]::TypeUnicode([string]$b.text, $enter)
                Send-JsonResponse -Response $res -Data @{ ok = $true }
            }
            elseif ($method -eq "POST" -and $path -eq "/keyboard/paste") {
                $b = Read-JsonBody $req
                $shortcut = if ($b.shortcut) { [string]$b.shortcut } else { "ctrl+v" }
                $x = if ($null -ne $b.x) { [int]$b.x } else { -1 }
                $y = if ($null -ne $b.y) { [int]$b.y } else { -1 }
                Invoke-PasteAction -Text ([string]$b.text) -Shortcut $shortcut -PressEnter ([bool]$b.press_enter) -X $x -Y $y
                Send-JsonResponse -Response $res -Data @{ ok = $true }
            }
            elseif ($method -eq "POST" -and $path -eq "/keyboard/hotkey") {
                $b = Read-JsonBody $req
                [string[]]$keys = @($b.keys | ForEach-Object { [string]$_ })
                [NativeOps]::SendHotkey($keys)
                Send-JsonResponse -Response $res -Data @{ ok = $true }
            }
            elseif ($method -eq "POST" -and $path -eq "/actions/batch") {
                $b = Read-JsonBody $req
                $actions = @($b.actions)
                $stepResults = New-Object System.Collections.Generic.List[object]
                $idx = 0

                foreach ($act in $actions) {
                    $type = ([string]$act.type).Trim().ToLowerInvariant()
                    $stepInfo = @{ index = $idx; type = $type; ok = $true }

                    switch ($type) {
                        "click" {
                            $btn = if ($act.button) { [string]$act.button } else { "left" }
                            $clicks = if ($act.clicks) { [int]$act.clicks } else { 1 }
                            [NativeOps]::ClickMouse([int]$act.x, [int]$act.y, $btn, $clicks)
                        }
                        "move" {
                            [NativeOps]::MoveMouse([int]$act.x, [int]$act.y)
                        }
                        "drag" {
                            $steps = if ($act.steps) { [int]$act.steps } else { 20 }
                            [NativeOps]::DragMouse([int]$act.x1, [int]$act.y1, [int]$act.x2, [int]$act.y2, $steps)
                        }
                        "scroll" {
                            $x = if ($null -ne $act.x) { [int]$act.x } else { -1 }
                            $y = if ($null -ne $act.y) { [int]$act.y } else { -1 }
                            [NativeOps]::ScrollMouse($x, $y, [int]$act.delta)
                        }
                        "focus_window" {
                            $title = if ($act.title_contains) { [string]$act.title_contains } else { "" }
                            $pidVal = if ($act.pid) { [int]$act.pid } else { 0 }
                            $stepInfo["ok"] = [NativeOps]::FocusWindow($title, $pidVal)
                        }
                        "hotkey" {
                            [string[]]$keys = @($act.keys | ForEach-Object { [string]$_ })
                            [NativeOps]::SendHotkey($keys)
                        }
                        "type" {
                            [NativeOps]::TypeUnicode([string]$act.text, [bool]$act.press_enter)
                        }
                        "paste" {
                            $sc = if ($act.shortcut) { [string]$act.shortcut } else { "ctrl+v" }
                            $px = if ($null -ne $act.x) { [int]$act.x } else { -1 }
                            $py = if ($null -ne $act.y) { [int]$act.y } else { -1 }
                            Invoke-PasteAction -Text ([string]$act.text) -Shortcut $sc -PressEnter ([bool]$act.press_enter) -X $px -Y $py
                        }
                        "sleep" {
                            $ms = [int]$act.ms
                            if ($ms -lt 0) { $ms = 0 }
                            if ($ms -gt 15000) { $ms = 15000 }
                            Start-Sleep -Milliseconds $ms
                            $stepInfo["slept_ms"] = $ms
                        }
                        "wait_settle" {
                            $tMs = if ($null -ne $act.timeout_ms) { [int]$act.timeout_ms } else { 6000 }
                            $sMs = if ($null -ne $act.stable_ms) { [int]$act.stable_ms } else { 800 }
                            $iMs = if ($null -ne $act.interval_ms) { [int]$act.interval_ms } else { 250 }
                            $wRegion = Parse-RegionParam $act.region
                            $reqChange = if ($null -ne $act.require_change_first) { [bool]$act.require_change_first } else { $false }
                            $chgTimeout = if ($null -ne $act.change_start_timeout_ms) { [int]$act.change_start_timeout_ms } else { 5000 }
                            $noiseThresh = if ($null -ne $act.noise_threshold) { [double]$act.noise_threshold } else { 0.002 }
                            $settle = [NativeOps]::WaitSettle($tMs, $sMs, $iMs, $wRegion, $reqChange, $chgTimeout, $noiseThresh)
                            $stepInfo["settled"] = $settle["settled"]
                            $stepInfo["saw_change"] = $settle["saw_change"]
                            $stepInfo["change_timed_out"] = $settle["change_timed_out"]
                            $stepInfo["elapsed_ms"] = $settle["elapsed_ms"]
                        }
                        "fill_file_dialog" {
                            $fdPath = [string]$act.path
                            $fdTimeout = if ($null -ne $act.timeout_ms) { [int]$act.timeout_ms } else { 8000 }
                            $fdRes = [NativeOps]::FillFileDialog($fdPath, $fdTimeout)
                            foreach ($fk in $fdRes.Keys) {
                                $stepInfo[$fk] = $fdRes[$fk]
                            }
                            if (-not [bool]$fdRes["ok"]) {
                                throw ([string]$fdRes["error"])
                            }
                        }
                        default {
                            throw "Unsupported batch action type: $type"
                        }
                    }

                    $stepResults.Add($stepInfo)
                    $idx++
                }

                $respData = @{
                    ok = $true
                    executed = $stepResults.Count
                    results = $stepResults
                }

                $wantShot = if ($null -ne $b.screenshot_after) { [bool]$b.screenshot_after } else { $true }
                if ($wantShot) {
                    $mw = if ($b.max_width) { [int]$b.max_width } else { 1280 }
                    $q = if ($b.quality) { [int]$b.quality } else { 80 }
                    $gridFlag = [bool]$b.grid
                    $grayFlag = [bool]$b.grayscale
                    $skipUnchangedFlag = [bool]$b.skip_if_unchanged
                    $regionArr = Parse-RegionParam $b.region
                    $respData["screenshot"] = [NativeOps]::CaptureScreen($mw, $q, $gridFlag, $regionArr, $grayFlag, $skipUnchangedFlag)
                }

                Send-JsonResponse -Response $res -Data $respData
            }
            elseif ($method -eq "GET" -and $path -eq "/clipboard") {
                $txt = [NativeOps]::GetClipboardText()
                Send-JsonResponse -Response $res -Data @{ text = $txt }
            }
            elseif ($method -eq "POST" -and $path -eq "/clipboard") {
                $b = Read-JsonBody $req
                [NativeOps]::SetClipboardText([string]$b.text)
                Send-JsonResponse -Response $res -Data @{ ok = $true }
            }
            elseif ($method -eq "POST" -and $path -eq "/clipboard/files") {
                $b = Read-JsonBody $req
                [string[]]$paths = @($b.paths | ForEach-Object { [string]$_ })
                $resolved = [NativeOps]::SetClipboardFileDropList($paths)
                Send-JsonResponse -Response $res -Data @{
                    ok = $true
                    count = $resolved.Length
                    paths = $resolved
                }
            }
            elseif ($method -eq "POST" -and $path -eq "/rdp/exec") {
                $b = Read-JsonBody $req
                $cmd = [string]$b.command
                $clickX = [int]$b.click_x
                $clickY = [int]$b.click_y
                $timeoutSec = if ($null -ne $b.timeout_sec) { [int]$b.timeout_sec } else { 20 }
                if ($timeoutSec -lt 2) { $timeoutSec = 2 }
                if ($timeoutSec -gt 180) { $timeoutSec = 180 }
                $expectBack = if ($null -ne $b.expect_clipboard_back) { [bool]$b.expect_clipboard_back } else { $true }
                $fallbackShot = if ($null -ne $b.fallback_screenshot) { [bool]$b.fallback_screenshot } else { $true }

                $guid = [Guid]::NewGuid().ToString("N").Substring(0, 12)
                $startTag = "__CUA_BEGIN_${guid}__"
                $endTag = "__CUA_DONE_${guid}__"
                $cmdB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($cmd))

                # Construct sentinels via concatenation at runtime so pasted command text never self-matches.
                $clipClause = if ($expectBack) { "try { Set-Clipboard -Value `$__r } catch { `$__r | clip.exe }" } else { "" }
                $wrapped = "& { `$ErrorActionPreference='Continue'; `$__g='$guid'; `$__f=Join-Path `$env:TEMP ('cua_rdp_'+`$__g+'.log'); `$__o=''; try { `$__c=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('$cmdB64')); `$__o=(& ([scriptblock]::Create(`$__c)) 2>&1 | Out-String) } catch { `$__o=(`$_ | Out-String) }; `$__r=('__CUA_BEGIN_'+`$__g+'__' + [Environment]::NewLine + `$__o + [Environment]::NewLine + '__CUA_DONE_'+`$__g+'__'); Set-Content -Path `$__f -Value `$__r -Encoding UTF8; $clipClause }"

                [NativeOps]::SetClipboardText($wrapped)
                Start-Sleep -Milliseconds 60
                [NativeOps]::ClickMouse($clickX, $clickY, "right", 1)
                Start-Sleep -Milliseconds 120
                [NativeOps]::SendHotkey(@("enter"))

                $sw = [System.Diagnostics.Stopwatch]::StartNew()
                $remoteLogHint = "%TEMP%\cua_rdp_${guid}.log"

                if (-not $expectBack) {
                    Start-Sleep -Milliseconds 300
                    $outData = @{
                        ok = $true
                        sentinel = $endTag
                        output = ""
                        remote_log_hint = $remoteLogHint
                        clipboard_return_timed_out = $false
                        elapsed_ms = $sw.ElapsedMilliseconds
                    }
                    if ($fallbackShot) {
                        $outData["screenshot"] = [NativeOps]::CaptureScreen(1280, 80, $false, $null)
                    }
                    Send-JsonResponse -Response $res -Data $outData
                }
                else {
                    $deadlineMs = $timeoutSec * 1000
                    $captured = $null
                    while ($sw.ElapsedMilliseconds -lt $deadlineMs) {
                        Start-Sleep -Milliseconds 250
                        try {
                            $clip = [NativeOps]::GetClipboardText()
                            if ($clip -and $clip.Contains($startTag) -and $clip.Contains($endTag)) {
                                $sIdx = $clip.IndexOf($startTag) + $startTag.Length
                                $eIdx = $clip.IndexOf($endTag, $sIdx)
                                if ($eIdx -ge $sIdx) {
                                    $captured = $clip.Substring($sIdx, $eIdx - $sIdx).Trim("`r", "`n")
                                    break
                                }
                            }
                        } catch {}
                    }

                    if ($null -ne $captured) {
                        Send-JsonResponse -Response $res -Data @{
                            ok = $true
                            sentinel = $endTag
                            output = $captured
                            remote_log_hint = $remoteLogHint
                            clipboard_return_timed_out = $false
                            elapsed_ms = $sw.ElapsedMilliseconds
                        }
                    }
                    else {
                        $timeoutData = @{
                            ok = $false
                            sentinel = $endTag
                            output = ""
                            remote_log_hint = $remoteLogHint
                            clipboard_return_timed_out = $true
                            elapsed_ms = $sw.ElapsedMilliseconds
                            note = "Reverse clipboard timed out (bastion/RDP may restrict remote-to-VM clipboard). Inspect screenshot or remote log."
                        }
                        if ($fallbackShot) {
                            $timeoutData["screenshot"] = [NativeOps]::CaptureScreen(1280, 80, $false, $null)
                        }
                        Send-JsonResponse -Response $res -Data $timeoutData
                    }
                }
            }
            elseif ($method -eq "POST" -and $path -eq "/file/upload") {
                $destPath = $req.QueryString["path"]
                if ([string]::IsNullOrWhiteSpace($destPath)) {
                    Send-JsonResponse -Response $res -StatusCode 400 -Data @{ error = "Missing query parameter: path" }
                    continue
                }
                $uploadRes = [NativeOps]::SaveStreamWithSha256($req.InputStream, $destPath)
                Send-JsonResponse -Response $res -Data $uploadRes
            }
            elseif ($method -eq "GET" -and $path -eq "/file/download") {
                $srcPath = $req.QueryString["path"]
                if ([string]::IsNullOrWhiteSpace($srcPath) -or -not (Test-Path -LiteralPath $srcPath -PathType Leaf)) {
                    Send-JsonResponse -Response $res -StatusCode 404 -Data @{ error = "File not found: $srcPath" }
                    continue
                }
                $fi = Get-Item -LiteralPath $srcPath
                $sha = [NativeOps]::ComputeFileSha256($fi.FullName)
                $res.StatusCode = 200
                $res.ContentType = "application/octet-stream"
                $res.Headers.Add("X-File-SHA256", $sha)
                $res.Headers.Add("X-File-Size", [string]$fi.Length)
                $res.ContentLength64 = $fi.Length
                [NativeOps]::CopyFileToStream($fi.FullName, $res.OutputStream)
                $res.OutputStream.Close()
            }
            elseif ($method -eq "GET" -and $path -eq "/windows") {
                $wins = [NativeOps]::ListWindows()
                Send-JsonResponse -Response $res -Data @{ windows = $wins }
            }
            elseif ($method -eq "POST" -and $path -eq "/windows/focus") {
                $b = Read-JsonBody $req
                $title = if ($b.title_contains) { [string]$b.title_contains } else { "" }
                $pidVal = if ($b.pid) { [int]$b.pid } else { 0 }
                $ok = [NativeOps]::FocusWindow($title, $pidVal)
                Send-JsonResponse -Response $res -Data @{ ok = $ok }
            }
            elseif ($method -eq "POST" -and $path -eq "/shell/exec") {
                $b = Read-JsonBody $req
                $cmd = [string]$b.command
                $shell = if ($b.shell) { [string]$b.shell } else { "powershell" }
                $timeoutSec = if ($b.timeout) { [int]$b.timeout } else { 20 }

                $psi = New-Object System.Diagnostics.ProcessStartInfo
                if ($shell -eq "cmd") {
                    $psi.FileName = "cmd.exe"
                    $psi.Arguments = "/c $cmd"
                } else {
                    $psi.FileName = "powershell.exe"
                    $encoded = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($cmd))
                    $psi.Arguments = "-NoProfile -NonInteractive -EncodedCommand $encoded"
                }
                $psi.RedirectStandardOutput = $true
                $psi.RedirectStandardError = $true
                $psi.UseShellExecute = $false
                $psi.CreateNoWindow = $true
                $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
                $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8

                $proc = New-Object System.Diagnostics.Process
                $proc.StartInfo = $psi
                $proc.Start() | Out-Null

                $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
                $stderrTask = $proc.StandardError.ReadToEndAsync()
                $finished = $proc.WaitForExit($timeoutSec * 1000)

                if (-not $finished) {
                    try { $proc.Kill() } catch {}
                    Send-JsonResponse -Response $res -Data @{
                        ok = $false
                        timed_out = $true
                        stdout = $stdoutTask.Result
                        stderr = $stderrTask.Result
                        exit_code = -1
                    }
                } else {
                    Send-JsonResponse -Response $res -Data @{
                        ok = ($proc.ExitCode -eq 0)
                        timed_out = $false
                        stdout = $stdoutTask.Result
                        stderr = $stderrTask.Result
                        exit_code = $proc.ExitCode
                    }
                }
            }
            elseif ($method -eq "GET" -and $path -eq "/log/tail") {
                $targetPath = $req.QueryString["path"]
                $lines = if ($req.QueryString["lines"]) { [int]$req.QueryString["lines"] } else { 100 }
                if (-not $targetPath -or -not (Test-Path $targetPath)) {
                    Send-JsonResponse -Response $res -StatusCode 404 -Data @{ error = "Path not found: $targetPath" }
                } else {
                    $item = Get-Item $targetPath
                    if ($item.PSIsContainer) {
                        $latest = Get-ChildItem -Path $targetPath -File | Sort-Object LastWriteTime -Descending | Select-Object -First 1
                        if (-not $latest) {
                            Send-JsonResponse -Response $res -StatusCode 404 -Data @{ error = "No log files in $targetPath" }
                            continue
                        }
                        $targetPath = $latest.FullName
                    }
                    $content = (Get-Content -Path $targetPath -Tail $lines -ErrorAction Stop) -join "`n"
                    Send-JsonResponse -Response $res -Data @{
                        file = $targetPath
                        lines = $lines
                        content = $content
                    }
                }
            }
            elseif ($method -eq "POST" -and $path -eq "/cdp/launch") {
                $b = Read-JsonBody $req
                $cdpPort = if ($null -ne $b.cdp_port) { [int]$b.cdp_port } else { 9222 }
                $url = if ($b.url) { [string]$b.url } else { "" }
                $newTab = if ($null -ne $b.new_tab) { [bool]$b.new_tab } else { $false }
                $userDataDir = if ($b.user_data_dir) { [string]$b.user_data_dir } else { "C:\cua_chrome_profile" }
                $browserPath = if ($b.browser_path) { [string]$b.browser_path } else { "" }
                $waitMs = if ($null -ne $b.wait_ms) { [int]$b.wait_ms } else { 2500 }
                $launchRes = [CdpOps]::LaunchBrowser($cdpPort, $url, $newTab, $userDataDir, $browserPath, $waitMs)
                Send-JsonResponse -Response $res -Data $launchRes
            }
            elseif ($method -eq "POST" -and $path -eq "/cdp/tabs") {
                $b = Read-JsonBody $req
                $cdpPort = if ($null -ne $b.cdp_port) { [int]$b.cdp_port } else { 9222 }
                $action = if ($b.action) { [string]$b.action } else { "list" }
                $targetId = if ($b.target_id) { [string]$b.target_id } else { "" }
                $urlContains = if ($b.url_contains) { [string]$b.url_contains } else { "" }
                $titleContains = if ($b.title_contains) { [string]$b.title_contains } else { "" }
                $url = if ($b.url) { [string]$b.url } else { "" }
                $waitMs = if ($null -ne $b.wait_ms) { [int]$b.wait_ms } else { 2000 }
                $incIframes = if ($null -ne $b.include_iframes) { [bool]$b.include_iframes } else { $false }
                $tabsRes = [CdpOps]::ManageTabs($cdpPort, $action, $targetId, $urlContains, $titleContains, $url, $waitMs, $incIframes)
                Send-JsonResponse -Response $res -Data $tabsRes
            }
            elseif ($method -eq "POST" -and $path -eq "/cdp/inspect") {
                $b = Read-JsonBody $req
                $cdpPort = if ($null -ne $b.cdp_port) { [int]$b.cdp_port } else { 9222 }
                $targetId = if ($b.target_id) { [string]$b.target_id } else { "" }
                $urlContains = if ($b.url_contains) { [string]$b.url_contains } else { "" }
                $titleContains = if ($b.title_contains) { [string]$b.title_contains } else { "" }
                $selector = if ($b.selector) { [string]$b.selector } else { "" }
                $incEl = if ($null -ne $b.include_elements) { [bool]$b.include_elements } else { $true }
                $incTxt = if ($null -ne $b.include_text) { [bool]$b.include_text } else { $true }
                $maxEl = if ($null -ne $b.max_elements) { [int]$b.max_elements } else { 80 }
                $maxTxt = if ($null -ne $b.max_text_len) { [int]$b.max_text_len } else { 4000 }
                $inspRes = [CdpOps]::InspectTarget($cdpPort, $targetId, $urlContains, $titleContains, $selector, $incEl, $incTxt, $maxEl, $maxTxt)
                Send-JsonResponse -Response $res -Data $inspRes
            }
            elseif ($method -eq "POST" -and $path -eq "/cdp/act") {
                $b = Read-JsonBody $req
                $cdpPort = if ($null -ne $b.cdp_port) { [int]$b.cdp_port } else { 9222 }
                $targetId = if ($b.target_id) { [string]$b.target_id } else { "" }
                $urlContains = if ($b.url_contains) { [string]$b.url_contains } else { "" }
                $titleContains = if ($b.title_contains) { [string]$b.title_contains } else { "" }
                $inspectAfter = if ($null -ne $b.inspect_after) { [bool]$b.inspect_after } else { $false }
                $maxEl = if ($null -ne $b.max_elements) { [int]$b.max_elements } else { 80 }
                $maxTxt = if ($null -ne $b.max_text_len) { [int]$b.max_text_len } else { 4000 }

                $actList = New-Object 'System.Collections.Generic.List[System.Collections.Generic.Dictionary[string,object]]'
                foreach ($item in @($b.actions)) {
                    if ($null -eq $item) { continue }
                    $d = New-Object 'System.Collections.Generic.Dictionary[string,object]'
                    foreach ($prop in $item.PSObject.Properties) {
                        $d[$prop.Name] = $prop.Value
                    }
                    $actList.Add($d)
                }

                $actRes = [CdpOps]::ExecuteActions($cdpPort, $targetId, $urlContains, $titleContains, $actList, $inspectAfter, $maxEl, $maxTxt)
                Send-JsonResponse -Response $res -Data $actRes
            }
            elseif ($method -eq "POST" -and $path -eq "/cdp/files") {
                $b = Read-JsonBody $req
                $cdpPort = if ($null -ne $b.cdp_port) { [int]$b.cdp_port } else { 9222 }
                $targetId = if ($b.target_id) { [string]$b.target_id } else { "" }
                $urlContains = if ($b.url_contains) { [string]$b.url_contains } else { "" }
                $titleContains = if ($b.title_contains) { [string]$b.title_contains } else { "" }
                $selector = if ($b.selector) { [string]$b.selector } else { "" }
                $index = if ($null -ne $b.index) { [int]$b.index } else { 0 }
                $trigSel = if ($b.trigger_selector) { [string]$b.trigger_selector } else { "" }
                $trigTxt = if ($b.trigger_text) { [string]$b.trigger_text } else { "" }
                [string[]]$paths = @($b.paths | ForEach-Object { [string]$_ })
                $filesRes = [CdpOps]::SetFileInputFiles($cdpPort, $targetId, $urlContains, $titleContains, $selector, $index, $paths, $trigSel, $trigTxt)
                Send-JsonResponse -Response $res -Data $filesRes
            }
            elseif ($method -eq "POST" -and $path -eq "/cdp/download") {
                $b = Read-JsonBody $req
                $cdpPort = if ($null -ne $b.cdp_port) { [int]$b.cdp_port } else { 9222 }
                $action = if ($b.action) { [string]$b.action } else { "configure" }
                $dlDir = if ($b.download_dir) { [string]$b.download_dir } else { "C:\cua_tmp\downloads" }
                $fnContains = if ($b.filename_contains) { [string]$b.filename_contains } else { "" }
                $tMs = if ($null -ne $b.timeout_ms) { [int]$b.timeout_ms } else { 30000 }
                $sinceTicks = if ($null -ne $b.since_utc_ticks) { [long]$b.since_utc_ticks } else { 0L }
                $dlRes = [CdpOps]::ManageDownloads($cdpPort, $action, $dlDir, $fnContains, $tMs, $sinceTicks)
                Send-JsonResponse -Response $res -Data $dlRes
            }
            elseif ($method -eq "GET" -and $path -eq "/keepalive") {
                Send-JsonResponse -Response $res -Data ([NativeOps]::GetKeepAliveStatus())
            }
            elseif ($method -eq "POST" -and $path -eq "/keepalive") {
                $b = Read-JsonBody $req
                $en = if ($null -ne $b.enabled) { [bool]$b.enabled } else { $true }
                $iv = if ($null -ne $b.interval_sec) { [int]$b.interval_sec } else { 90 }
                $ttl = if ($null -ne $b.ttl_minutes) { [int]$b.ttl_minutes } else { 120 }
                $kx = if ($null -ne $b.x) { [int]$b.x } else { -1 }
                $ky = if ($null -ne $b.y) { [int]$b.y } else { -1 }
                $kaRes = [NativeOps]::ConfigureKeepAlive($en, $iv, $ttl, $kx, $ky)
                Send-JsonResponse -Response $res -Data $kaRes
            }
            elseif ($method -eq "GET" -and $path -eq "/session/state") {
                $stRes = Invoke-SessionStateOp -Action "get"
                Send-JsonResponse -Response $res -Data $stRes
            }
            elseif ($method -eq "POST" -and $path -eq "/session/state") {
                $b = Read-JsonBody $req
                $act = if ($b.action) { [string]$b.action } else { "get" }
                $stRes = Invoke-SessionStateOp -Action $act -Patch $b.state
                Send-JsonResponse -Response $res -Data $stRes
            }
            else {
                Send-JsonResponse -Response $res -StatusCode 404 -Data @{ error = "Not Found: $method $path" }
            }
        }
        catch {
            Send-JsonResponse -Response $res -StatusCode 500 -Data @{ error = $_.Exception.Message }
        }
    }
}
finally {
    [NativeOps]::StopFrameMonitor()
    [WorkerHttpHost]::Stop()
}
