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
using System.Collections.Generic;
using System.Collections.Specialized;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.Drawing.Text;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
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

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);

    [DllImport("user32.dll")]
    private static extern bool SetForegroundWindow(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

    private delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern bool SetProcessDPIAware();

    static NativeOps()
    {
        try { SetProcessDPIAware(); } catch { }
    }

    public static Dictionary<string, object> CaptureScreen(int maxWidth, int quality)
    {
        return CaptureScreen(maxWidth, quality, false, null);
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

    public static Dictionary<string, object> CaptureScreen(int maxWidth, int quality, bool drawGrid, int[] region)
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

        using (Bitmap bmp = new Bitmap(rw, rh, PixelFormat.Format24bppRgb))
        {
            using (Graphics g = Graphics.FromImage(bmp))
            {
                g.CopyFromScreen(bounds.Left + rx, bounds.Top + ry, 0, 0, new Size(rw, rh), CopyPixelOperation.SourceCopy);

                POINT pt;
                if (GetCursorPos(out pt))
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

            Bitmap outputBmp = bmp;
            bool resized = false;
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
                resized = true;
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
                    result["image_base64"] = b64;
                    result["mime_type"] = "image/jpeg";
                    result["screen_width"] = origW;
                    result["screen_height"] = origH;
                    result["image_width"] = outW;
                    result["image_height"] = outH;
                    result["grid"] = drawGrid;
                    if (hasRegion)
                    {
                        result["region"] = new int[] { rx, ry, rw, rh };
                    }
                    return result;
                }
            }
            finally
            {
                if (resized) outputBmp.Dispose();
            }
        }
    }

    private static byte[] CaptureThumbnailBytes(int thumbW, int thumbH)
    {
        Rectangle bounds = SystemInformation.VirtualScreen;
        using (Bitmap full = new Bitmap(bounds.Width, bounds.Height, PixelFormat.Format24bppRgb))
        {
            using (Graphics g = Graphics.FromImage(full))
            {
                g.CopyFromScreen(bounds.Left, bounds.Top, 0, 0, new Size(bounds.Width, bounds.Height), CopyPixelOperation.SourceCopy);
            }
            using (Bitmap thumb = new Bitmap(thumbW, thumbH, PixelFormat.Format24bppRgb))
            {
                using (Graphics g2 = Graphics.FromImage(thumb))
                {
                    g2.InterpolationMode = InterpolationMode.Bilinear;
                    g2.DrawImage(full, 0, 0, thumbW, thumbH);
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
        int tMs = Math.Max(200, Math.Min(30000, timeoutMs));
        int sMs = Math.Max(100, Math.Min(tMs, stableMs));
        int iMs = Math.Max(50, Math.Min(2000, intervalMs));

        Stopwatch totalSw = Stopwatch.StartNew();
        Stopwatch stableSw = Stopwatch.StartNew();
        byte[] prev = CaptureThumbnailBytes(160, 90);
        bool sawChange = false;
        int frames = 1;

        while (totalSw.ElapsedMilliseconds < tMs)
        {
            Thread.Sleep(iMs);
            byte[] curr = CaptureThumbnailBytes(160, 90);
            frames++;
            double ratio = ComputeFrameDiffRatio(prev, curr);
            prev = curr;

            if (ratio > 0.002)
            {
                sawChange = true;
                stableSw.Restart();
            }
            else if (stableSw.ElapsedMilliseconds >= sMs)
            {
                var okRes = new Dictionary<string, object>();
                okRes["settled"] = true;
                okRes["saw_change"] = sawChange;
                okRes["elapsed_ms"] = totalSw.ElapsedMilliseconds;
                okRes["frames"] = frames;
                return okRes;
            }
        }

        var res = new Dictionary<string, object>();
        res["settled"] = false;
        res["saw_change"] = sawChange;
        res["elapsed_ms"] = totalSw.ElapsedMilliseconds;
        res["frames"] = frames;
        return res;
    }

    public static void MoveMouse(int x, int y)
    {
        SetCursorPos(x, y);
    }

    public static void ClickMouse(int x, int y, string button, int clicks)
    {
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
    }

    public static void DragMouse(int x1, int y1, int x2, int y2, int steps)
    {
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
    }

    public static void ScrollMouse(int x, int y, int delta)
    {
        if (x >= 0 && y >= 0) { SetCursorPos(x, y); Thread.Sleep(20); }
        INPUT[] inputs = new INPUT[1];
        inputs[0].type = INPUT_MOUSE;
        inputs[0].u.mi.dwFlags = MOUSEEVENTF_WHEEL;
        inputs[0].u.mi.mouseData = unchecked((uint)delta);
        SendInput(1, inputs, Marshal.SizeOf(typeof(INPUT)));
    }

    public static void TypeUnicode(string text, bool pressEnter)
    {
        if (!string.IsNullOrEmpty(text))
        {
            foreach (char c in text)
            {
                if (c == '\r') continue;
                if (c == '\n')
                {
                    SendHotkey(new[] { "enter" });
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
            SendHotkey(new[] { "enter" });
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

    public static void SendHotkey(string[] keys)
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
}
"@

Add-Type -TypeDefinition $csharpCode -ReferencedAssemblies System.Drawing, System.Windows.Forms, System.Core

function Send-JsonResponse {
    param($Response, $Data, [int]$StatusCode = 200)
    $Response.StatusCode = $StatusCode
    $Response.ContentType = "application/json; charset=utf-8"
    $json = $Data | ConvertTo-Json -Depth 8 -Compress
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

$listener = New-Object System.Net.HttpListener
$prefix = "http://+:$Port/"
$listener.Prefixes.Add($prefix)
$listener.Start()
Write-Host "[Worker] Remote CUA Worker listening on $prefix"

try {
    while ($listener.IsListening) {
        $ctx = $listener.GetContext()
        $req = $ctx.Request
        $res = $ctx.Response

        try {
            $auth = $req.Headers["Authorization"]
            if ($Token -and $auth -ne "Bearer $Token") {
                Send-JsonResponse -Response $res -StatusCode 401 -Data @{ error = "Unauthorized" }
                continue
            }

            $method = $req.HttpMethod.ToUpper()
            $path = $req.Url.AbsolutePath.ToLower()

            if ($method -eq "GET" -and $path -eq "/health") {
                $info = [NativeOps]::GetForegroundInfo()
                $info["status"] = "ok"
                $info["worker_version"] = "0.2.0"
                Send-JsonResponse -Response $res -Data $info
            }
            elseif ($method -eq "GET" -and $path -eq "/screenshot") {
                $mw = 1280
                $q = 80
                $gridFlag = $false
                $regionArr = $null
                if ($req.QueryString["max_width"]) { $mw = [int]$req.QueryString["max_width"] }
                if ($req.QueryString["quality"]) { $q = [int]$req.QueryString["quality"] }
                if ($req.QueryString["grid"]) {
                    $gv = $req.QueryString["grid"].ToLowerInvariant()
                    $gridFlag = ($gv -eq "true" -or $gv -eq "1" -or $gv -eq "yes")
                }
                if ($req.QueryString["region"]) {
                    $regionArr = Parse-RegionParam $req.QueryString["region"]
                }
                $shot = [NativeOps]::CaptureScreen($mw, $q, $gridFlag, $regionArr)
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
                            $settle = [NativeOps]::WaitSettle($tMs, $sMs, $iMs)
                            $stepInfo["settled"] = $settle["settled"]
                            $stepInfo["saw_change"] = $settle["saw_change"]
                            $stepInfo["elapsed_ms"] = $settle["elapsed_ms"]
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
                    $regionArr = Parse-RegionParam $b.region
                    $respData["screenshot"] = [NativeOps]::CaptureScreen($mw, $q, $gridFlag, $regionArr)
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
    $listener.Stop()
}
