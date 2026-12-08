// ALIAS.exe: starts ALIAS as a Windows app (SPEC section 6f.4). Built by scripts\build_launcher.ps1.
//
// - Environment ready (venv present and packages match requirements.txt):
//   start ".venv\Scripts\pythonw.exe -m alias app" with no console, and exit.
// - Otherwise (first run, or after an update changed requirements.txt): run the
//   bootstrap in a console window so you can see the setup, which then starts the app.
//
// The app itself is Python; this exe only gives ALIAS its icon, version info and a
// proper program to put in the Start menu. ALIAS is not frozen into the exe, because
// Python Runner and EXE builds need a real Python environment.

using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Windows.Forms;

[assembly: AssemblyTitle("ALIAS")]
[assembly: AssemblyProduct("ALIAS")]
[assembly: AssemblyDescription("ALIAS - local AI workstation")]
[assembly: AssemblyCompany("ALIAS (local build)")]
[assembly: AssemblyCopyright("Local build")]
[assembly: AssemblyVersion("@VERSION@.0")]
[assembly: AssemblyFileVersion("@VERSION@.0")]
[assembly: AssemblyInformationalVersion("@VERSION@")]

static class AliasLauncher
{
    [STAThread]
    static int Main(string[] args)
    {
        string app = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
        try
        {
            string pythonw = Path.Combine(app, @".venv\Scripts\pythonw.exe");
            if (EnvironmentReady(app, pythonw))
            {
                var psi = new ProcessStartInfo(pythonw, "-m alias app")
                {
                    WorkingDirectory = app,
                    UseShellExecute = false,
                    CreateNoWindow = true,
                };
                psi.EnvironmentVariables["PYTHONUTF8"] = "1";
                Process.Start(psi);
                return 0;
            }
            string bootstrap = Path.Combine(app, @"scripts\bootstrap.ps1");
            if (!File.Exists(bootstrap))
            {
                Fail("ALIAS's files are incomplete: scripts\\bootstrap.ps1 is missing in\n" + app);
                return 1;
            }
            var setup = new ProcessStartInfo("powershell.exe",
                "-NoProfile -ExecutionPolicy Bypass -File \"" + bootstrap + "\" -StartApp")
            {
                WorkingDirectory = app,
                UseShellExecute = false,
                CreateNoWindow = false,      // show the one-time setup in a console window
            };
            Process.Start(setup);
            return 0;
        }
        catch (Exception ex)
        {
            Fail("ALIAS could not start:\n" + ex.Message + "\n\nTry running ALIAS.bat in\n" + app);
            return 1;
        }
    }

    // Same check as scripts\bootstrap.ps1: the venv exists and its package stamp matches requirements.txt.
    static bool EnvironmentReady(string app, string pythonw)
    {
        string req = Path.Combine(app, "requirements.txt");
        string stamp = Path.Combine(app, @".venv\.alias-requirements.sha256");
        if (!File.Exists(pythonw) || !File.Exists(req) || !File.Exists(stamp)) return false;
        string want = File.ReadAllText(stamp).Trim().ToUpperInvariant();
        using (var sha = SHA256.Create())
        using (var stream = File.OpenRead(req))
        {
            var sb = new StringBuilder();
            foreach (byte b in sha.ComputeHash(stream)) sb.Append(b.ToString("X2"));
            return sb.ToString() == want;
        }
    }

    static void Fail(string message)
    {
        MessageBox.Show(message, "ALIAS", MessageBoxButtons.OK, MessageBoxIcon.Error);
    }
}
