using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Threading.Tasks;
using System.Windows.Forms;

[assembly: AssemblyInformationalVersion("@VERSION@")]
[assembly: AssemblyFileVersion("@FILEVERSION@")]

sealed class Launcher : Form {
    const string VersionName = "@VERSION@";
    const string Digest = "@HASH@";
    static readonly string Root = Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA") ?? Environment.GetFolderPath(
        Environment.SpecialFolder.LocalApplicationData), "AgentLink", "Desktop");
    static readonly string Runtime = Path.Combine(Root, VersionName + "-" + Digest.Substring(0, 12));
    static readonly string Host = Path.Combine(Runtime, "AgentLinkHost.exe");
    static readonly string Log = Path.Combine(Root, "launcher.log");
    readonly Button open = new Button();
    readonly Button stop = new Button();
    readonly Label status = new Label();
    bool working;

    static void EnsureRuntime() {
        if (File.Exists(Host) && File.Exists(Path.Combine(Runtime, ".complete"))) return;
        Directory.CreateDirectory(Root);
        string temp = Path.Combine(Root, Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(temp);
        try {
            using (Stream stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("runtime.zip"))
            using (var sha = SHA256.Create()) {
                string actual = BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", "").ToLowerInvariant();
                if (actual != Digest) throw new InvalidDataException("内置运行文件校验失败，请重新获取安装包。");
                stream.Position = 0;
                using (var archive = new ZipArchive(stream, ZipArchiveMode.Read)) {
                    foreach (ZipArchiveEntry item in archive.Entries) {
                        string file = Path.GetFullPath(Path.Combine(temp, item.FullName));
                        if (!file.StartsWith(temp + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                            throw new InvalidDataException("无效的资源路径");
                        Directory.CreateDirectory(Path.GetDirectoryName(file));
                        item.ExtractToFile(file);
                    }
                }
            }
            File.WriteAllText(Path.Combine(temp, ".complete"), Digest);
            try { Directory.Move(temp, Runtime); }
            catch (IOException) {
                if (!File.Exists(Host) || !File.Exists(Path.Combine(Runtime, ".complete"))) throw;
            }
        } finally {
            if (Directory.Exists(temp)) Directory.Delete(temp, true);
        }
    }

    static int Run(string action) {
        EnsureRuntime();
        var settings = new ProcessStartInfo(Host, action) {
            WorkingDirectory = Runtime, CreateNoWindow = true, UseShellExecute = false,
            RedirectStandardError = true, RedirectStandardOutput = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
        };
        settings.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        using (var process = Process.Start(settings)) {
            var output = process.StandardOutput.ReadToEndAsync();
            var error = process.StandardError.ReadToEndAsync();
            process.WaitForExit();
            string report = output.Result + error.Result;
            File.WriteAllText(Log, DateTime.Now.ToString("s") + " " + action + Environment.NewLine + report);
            if (process.ExitCode != 0)
                throw new InvalidOperationException("操作失败，请检查 " + Log);
            return process.ExitCode;
        }
    }

    async void Perform(string action) {
        if (working) return;
        working = true;
        open.Enabled = stop.Enabled = false;
        status.Text = action == "stop" ? "正在停止服务…" :
            File.Exists(Host) ? "正在打开工作台…" : "正在校验并准备本地运行环境…";
        try {
            await Task.Run(() => Run(action));
            status.Text = action == "stop" ? "服务已停止。" : "已打开工作台。关闭此窗口后，服务会继续运行。";
        } catch (Exception ex) {
            status.Text = "未完成，请重试。";
            MessageBox.Show(this, ex.Message, "AgentLink", MessageBoxButtons.OK, MessageBoxIcon.Warning);
        } finally {
            working = false;
            open.Enabled = stop.Enabled = true;
        }
    }

    Label Caption(string text, int x, int y, int w, int h) {
        var label = new Label { Text = text, TextAlign = ContentAlignment.MiddleLeft };
        label.SetBounds(x, y, w, h);
        Controls.Add(label);
        return label;
    }

    Launcher() {
        Text = "AgentLink · 本地协作";
        StartPosition = FormStartPosition.CenterScreen;
        FormBorderStyle = FormBorderStyle.FixedSingle;
        MaximizeBox = false;
        Font = new Font("Microsoft YaHei UI", 10);
        AutoScaleDimensions = new SizeF(96, 96);
        AutoScaleMode = AutoScaleMode.Dpi;
        ClientSize = new Size(510, 290);
        BackColor = Color.FromArgb(244, 247, 241);
        ForeColor = Color.FromArgb(18, 54, 43);
        var header = Caption("    AgentLink", 0, 0, 510, 72);
        header.BackColor = Color.FromArgb(17, 44, 37);
        header.ForeColor = Color.White;
        header.Font = new Font(Font.FontFamily, 19, FontStyle.Bold);
        var ver = Caption("v" + VersionName, 397, 14, 110, 42);
        ver.BackColor = header.BackColor;
        ver.ForeColor = Color.FromArgb(200, 221, 170);
        ver.BringToFront();
        Caption("在浏览器中选择 Codex、DeepSeek 或 OpenCode。\n只有在管理页确认后，才会修改客户端配置。", 24, 84, 466, 59);
        status.SetBounds(24, 147, 462, 53);
        status.Text = File.Exists(Host) ? "准备就绪。" : "首次启动会将内置组件解压到当前用户的本地应用目录。";
        status.ForeColor = Color.FromArgb(74, 102, 90);
        Controls.Add(status);
        open.SetBounds(24, 215, 280, 46);
        open.Text = "启动并打开工作台";
        open.FlatStyle = FlatStyle.Flat;
        open.BackColor = Color.FromArgb(20, 88, 68);
        open.ForeColor = Color.White;
        open.Click += (s,e) => Perform("ui");
        stop.SetBounds(320, 215, 166, 46);
        stop.Text = "停止服务";
        stop.FlatStyle = FlatStyle.Flat;
        stop.Click += (s,e) => {
            if (MessageBox.Show(this, "请确认任务已结束。停止当前 AgentLink 服务？", Text,
                MessageBoxButtons.OKCancel, MessageBoxIcon.Question) == DialogResult.OK) Perform("stop");
        };
        Controls.Add(open);
        Controls.Add(stop);
        AcceptButton = open;
        FormClosing += (s,e) => e.Cancel = working;
    }

    [STAThread]
    static int Main(string[] args) {
        if (args.Length > 0) {
            try {
                switch (args[0]) {
                    case "--start": return Run("start");
                    case "--stop": return Run("stop");
                    case "--doctor": return Run("doctor");
                    default: return 2;
                }
            } catch (Exception) { return 1; }
        }
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        Application.Run(new Launcher());
        return 0;
    }
}
