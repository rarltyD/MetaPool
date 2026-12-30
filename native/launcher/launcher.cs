// MetaPool.exe, MetaCleaner.exe and MetaGenus.exe of the portable Windows folder.
//
// Each does what its .cmd did and nothing more: it starts the folder's own Python with the folder check
// (scripts/portable_bootstrap.py), which opens the window, and ends. The program itself is the Python in src/.
// scripts/windows_launchers.py compiles this file with the C# compiler that is part of Windows; /define:METACLEANER
// and /define:METAGENUS make the other two. Only the .NET Framework 4 of Windows 10/11 is needed.
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;

#if METACLEANER
[assembly: AssemblyTitle("MetaCleaner")]
[assembly: AssemblyProduct("MetaCleaner")]
#elif METAGENUS
[assembly: AssemblyTitle("MetaGenus")]
[assembly: AssemblyProduct("MetaGenus")]
#else
[assembly: AssemblyTitle("MetaPool")]
[assembly: AssemblyProduct("MetaPool")]
#endif
[assembly: AssemblyCopyright("Copyright © 2026 rarltyD, GPL-3.0-or-later")]
// The launcher's own version, not MetaPool's: the file stays the same from release to release, as long as this source does.
[assembly: AssemblyVersion("1.0.0.0")]
[assembly: AssemblyFileVersion("1.0.0.0")]

internal static class Launcher
{
#if METACLEANER
    private const string App = "MetaCleaner";
#elif METAGENUS
    private const string App = "MetaGenus";
#else
    private const string App = "MetaPool";
#endif

    [DllImport("user32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int MessageBoxW(IntPtr owner, string text, string caption, uint type);

    private static int Fail(string text)
    {
        MessageBoxW(IntPtr.Zero, text, App, 0x10);  // MB_ICONERROR
        return 1;
    }

    [STAThread]
    private static int Main()
    {
        string folder = AppDomain.CurrentDomain.BaseDirectory;
        string python = Path.Combine(folder, @"runtime\python\pythonw.exe");
        string check = Path.Combine(folder, @"scripts\portable_bootstrap.py");
        if (!File.Exists(python) || !File.Exists(check))
        {
            return Fail(App + " cannot find the rest of its folder.\n\n" +
                        "Unpack the whole ZIP into an empty folder first, then open " + App + ".exe from that folder. " +
                        "Do not move this file out of it: make a shortcut instead.\n\nLooked in: " + folder);
        }
        // No path of a file ends with a backslash, and a Windows path holds no quotation mark: plain quotes are enough.
        var start = new ProcessStartInfo(python, "-I -B \"" + check + "\" --launch --app " + App)
        {
            UseShellExecute = false,
            WorkingDirectory = folder,
        };
        // A Python or Tcl installed on this PC must not lend its files to the folder's own (the check sets Tcl's again).
        foreach (string name in new[] { "PYTHONPATH", "PYTHONHOME", "TCLLIBPATH" })
        {
            start.EnvironmentVariables.Remove(name);
        }
        start.EnvironmentVariables["TCL_LIBRARY"] = Path.Combine(folder, @"runtime\python\tcl\tcl8.6");
        start.EnvironmentVariables["TK_LIBRARY"] = Path.Combine(folder, @"runtime\python\tcl\tk8.6");
        try
        {
            using (Process.Start(start)) { }
            return 0;
        }
        catch (Win32Exception error)
        {
            return Fail("Windows did not start " + App + ": " + error.Message + "\n\n" + python);
        }
    }
}
