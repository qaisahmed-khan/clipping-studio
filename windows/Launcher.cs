using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Net;
using System.Reflection;
using System.Security.Cryptography;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;

[assembly: AssemblyTitle("Clipping Studio")]
[assembly: AssemblyVersion("1.0.0.0")]

internal static class Launcher
{
    const string PythonUrl = "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.12.16%2B20261215-x86_64-pc-windows-msvc-install_only_stripped.tar.gz";
    const string PythonHash = "51ce1061f62891598a63d3adefd55d4e6381ac82f2d2dbc7fe352511789831da";
    static string home, root, log, ready;

    static bool Verified(string file)
    {
        if (!File.Exists(file)) return false;
        using (var stream = File.OpenRead(file))
        using (var sha = SHA256.Create())
            return BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", "").ToLowerInvariant() == PythonHash;
    }

    static ProcessStartInfo Command(string file, string args)
    {
        var cmd = new ProcessStartInfo(file, args) {
            WorkingDirectory = root, UseShellExecute = false, CreateNoWindow = true
        };
        cmd.EnvironmentVariables["CLIPPING_HOME"] = home;
        cmd.EnvironmentVariables["CLIPPING_RESOURCES"] = root;
        cmd.EnvironmentVariables["PATH"] = Path.Combine(root, "tools") + ";" + cmd.EnvironmentVariables["PATH"];
        return cmd;
    }

    static void Run(string file, string args)
    {
        var cmd = Command(file, args);
        cmd.RedirectStandardError = cmd.RedirectStandardOutput = true;
        using (var proc = Process.Start(cmd))
        {
            var errors = proc.StandardError.ReadToEndAsync();
            var output = proc.StandardOutput.ReadToEnd();
            proc.WaitForExit();
            File.AppendAllText(log, output + errors.Result);
            if (proc.ExitCode != 0) throw new Exception(Path.GetFileName(file) + " failed. See " + log);
        }
    }

    static void Install(Action<string> status)
    {
        Directory.CreateDirectory(root);
        File.WriteAllText(log, "Setting up Clipping Studio\r\n");
        status("Preparing the Python runtime...");
        var cache = Directory.CreateDirectory(Path.Combine(home, "downloads"));
        string archive = Path.Combine(cache.FullName, "python-3.12.16.tar.gz");
        if (!Verified(archive))
        {
            ServicePointManager.SecurityProtocol = SecurityProtocolType.Tls12;
            using (var web = new WebClient())
            {
                web.Headers["User-Agent"] = "ClippingStudio/1.0";
                web.DownloadFile(PythonUrl, archive);
            }
            if (!Verified(archive)) throw new Exception("Python download failed verification. Please try again.");
        }
        Run(Path.Combine(Environment.SystemDirectory, "tar.exe"), "-xzf \"" + archive + "\"");
        using (var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("app.zip"))
        using (var zip = new ZipArchive(stream, ZipArchiveMode.Read))
        {
            foreach (var item in zip.Entries)
            {
                string path = Path.GetFullPath(Path.Combine(root, item.FullName));
                if (!path.StartsWith(root + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                    throw new InvalidDataException("Invalid package path.");
                Directory.CreateDirectory(Path.GetDirectoryName(path));
                item.ExtractToFile(path, true);
            }
        }
        status("Installing video tools, speech recognition and libraries...");
        Run(Path.Combine(root, @"python\python.exe"), "-I -u install.py");
        File.WriteAllText(ready, "ok");
    }

    static void SetupWindow()
    {
        Exception failure = null;
        using (var form = new Form {
            Text = "Clipping Studio", ClientSize = new Size(480, 128),
            StartPosition = FormStartPosition.CenterScreen, FormBorderStyle = FormBorderStyle.FixedDialog,
            ControlBox = false, Font = SystemFonts.MessageBoxFont,
            Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath)
        })
        {
            var label = new Label { Left = 20, Top = 18, Width = 440 };
            form.Controls.Add(label);
            form.Controls.Add(new ProgressBar { Left = 20, Top = 47, Width = 440, Style = ProgressBarStyle.Marquee });
            form.Controls.Add(new Label { Left = 20, Top = 83, Width = 440, Height = 42,
                Text = "First setup downloads about 1 GB. Stay connected.\r\nClipping Studio will open automatically when ready." });
            form.Shown += async delegate {
                try { await Task.Run(() => Install(s => form.BeginInvoke(new Action(() => label.Text = s)))); }
                catch (Exception ex) { failure = ex; }
                form.Close();
            };
            Application.Run(form);
        }
        if (failure != null) throw failure;
    }

    [STAThread]
    static int Main(string[] args)
    {
        bool check = args.Length == 1 && args[0] == "--check";
        home = check ? Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "installer-test")
            : Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "ClippingStudio");
        root = Path.Combine(home, "app-1.0.0");
        log = Path.Combine(home, "installer.log");
        ready = Path.Combine(root, "installed");
        string desktop = Path.Combine(root, @"python\pythonw.exe");
        try
        {
            bool acquired;
            using (var gate = new Mutex(true, check ? "ClippingStudioTest" : "ClippingStudioSetup", out acquired))
            {
                if (!acquired) throw new Exception("Setup is already in progress.");
                if (check) { Install(delegate { }); return 0; }
                Application.EnableVisualStyles();
                if (!File.Exists(ready) || !File.Exists(desktop) || !File.Exists(Path.Combine(root, "desktop_entry.py")))
                    SetupWindow();
                Process.Start(Command(desktop, "-E -s desktop_entry.py"));
            }
            return 0;
        }
        catch (Exception ex)
        {
            try { File.AppendAllText(log, ex.Message + Environment.NewLine); }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
            if (!check) MessageBox.Show(ex.Message, "Clipping Studio", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
