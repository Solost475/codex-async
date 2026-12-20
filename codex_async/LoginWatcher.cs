// Compiled in a short-lived Windows PowerShell process using the system UI Automation API.
using System;
using System.Diagnostics;
using System.Linq;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Automation;

public sealed class LoginWatcher
{
    private static readonly Condition Document = new PropertyCondition(
        AutomationElement.ControlTypeProperty, ControlType.Document);
    private static readonly Condition SelectedTab = new AndCondition(
        new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.TabItem),
        new PropertyCondition(SelectionItemPattern.IsSelectedProperty, true));
    private readonly AutoResetEvent changed = new AutoResetEvent(false);
    private readonly Uri origin;
    private readonly Uri target;
    private readonly string[] markers;
    private AutomationElement window;
    private int[] tabId;
    private IntPtr hwnd;

    public LoginWatcher(string loginOrigin, string targetUrl, string[] names)
    {
        if (!String.IsNullOrEmpty(targetUrl))
        {
            origin = new Uri(loginOrigin);
            target = new Uri(targetUrl);
        }
        markers = names;
    }

    private static Uri Location(AutomationElement document)
    {
        if (document == null || document.Current.IsOffscreen) return null;
        // Query only the top-level document's location. Never log a redirect URL.
        string value = document.GetCurrentPropertyValue(ValuePattern.ValueProperty) as string;
        Uri uri;
        return Uri.TryCreate(value, UriKind.Absolute, out uri) ? uri : null;
    }

    private static bool SameOrigin(Uri left, Uri right)
    {
        return left != null && left.Scheme == right.Scheme && left.Host == right.Host
            && left.Port == right.Port && left.UserInfo.Length == 0;
    }

    private bool AtTarget(Uri uri)
    {
        return SameOrigin(uri, target) && uri.AbsolutePath == target.AbsolutePath;
    }

    private static int[] Tab(AutomationElement browser)
    {
        // Web content can also contain ARIA tabs. Bind only to the browser's tab strip.
        foreach (AutomationElement tab in browser.FindAll(TreeScope.Descendants, SelectedTab))
        {
            var node = TreeWalker.RawViewWalker.GetParent(tab);
            while (node != null && node.Current.ControlType != ControlType.Document)
            {
                if (Automation.Compare(node, browser)) return tab.GetRuntimeId();
                node = TreeWalker.RawViewWalker.GetParent(node);
            }
        }
        return null;
    }

    private bool OnOriginalTab()
    {
        int[] current = Tab(window);
        return current != null && current.SequenceEqual(tabId);
    }

    private bool Ready()
    {
        if (target != null && !OnOriginalTab()) return false;
        var document = target == null ? window : window.FindFirst(TreeScope.Descendants, Document);
        if (target != null && !AtTarget(Location(document))) return false;
        foreach (string label in markers)
        {
            var condition = new AndCondition(
                new PropertyCondition(AutomationElement.NameProperty, label),
                new PropertyCondition(AutomationElement.IsPasswordProperty, false),
                new PropertyCondition(AutomationElement.IsEnabledProperty, true),
                new PropertyCondition(AutomationElement.IsOffscreenProperty, false),
                new NotCondition(new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit)));
            var match = document.FindFirst(TreeScope.Descendants, condition);
            if (match == null) return false;
            if (target == null) continue;
            // A matching control inside a third-party frame cannot establish readiness.
            var parent = TreeWalker.RawViewWalker.GetParent(match);
            while (parent != null && parent.Current.ControlType != ControlType.Document)
                parent = TreeWalker.RawViewWalker.GetParent(parent);
            if (parent == null || !Automation.Compare(parent, document)) return false;
        }
        return target == null || (OnOriginalTab() && AtTarget(Location(document)));
    }

    private void Subscribe(AutomationElement browser)
    {
        // Event callbacks only signal the waiter. All UIA reads stay on its MTA thread.
        Automation.AddStructureChangedEventHandler(browser, TreeScope.Subtree,
            delegate { changed.Set(); });
        Automation.AddAutomationPropertyChangedEventHandler(browser, TreeScope.Subtree,
            delegate { changed.Set(); }, AutomationElement.NameProperty,
            AutomationElement.IsOffscreenProperty, AutomationElement.IsEnabledProperty,
            SelectionItemPattern.IsSelectedProperty);
        Automation.AddAutomationEventHandler(WindowPattern.WindowClosedEvent, browser, TreeScope.Element,
            delegate { changed.Set(); });
    }

    private AutomationElement FirstDocument(AutomationElement candidate)
    {
        var document = candidate.FindFirst(TreeScope.Descendants, Document);
        if (document != null) return document;

        // Chromium may expose its first document only after UIA connects.
        StructureChangedEventHandler available = delegate { changed.Set(); };
        Automation.AddStructureChangedEventHandler(candidate, TreeScope.Subtree, available);
        try
        {
            var activation = Stopwatch.StartNew();
            do
            {
                document = candidate.FindFirst(TreeScope.Descendants, Document);
                if (document != null) return document;
                int left = 1500 - (int)activation.ElapsedMilliseconds;
                if (left <= 0 || !changed.WaitOne(left)) break;
            } while (true);
            return candidate.FindFirst(TreeScope.Descendants, Document);
        }
        finally { Automation.RemoveStructureChangedEventHandler(candidate, available); }
    }

    private bool Matches(AutomationElement candidate, string processName)
    {
        if (candidate.Current.ClassName != "Chrome_WidgetWin_1") return false;
        using (var process = Process.GetProcessById(candidate.Current.ProcessId))
            if (process.ProcessName != processName) return false;
        var uri = Location(FirstDocument(candidate));
        if (!SameOrigin(uri, origin) && !AtTarget(uri)) return false;
        var tab = Tab(candidate);
        if (tab == null) return false;
        hwnd = new IntPtr(candidate.Current.NativeWindowHandle);
        window = candidate;
        tabId = tab;
        return true;
    }

    private int Bind(string processName, long handle)
    {
        if (handle != 0)
        {
            var selected = new IntPtr(handle);
            if (!IsWindow(selected)) return 3;
            if (target == null)
            {
                window = AutomationElement.FromHandle(selected);
                // A browser requires a URL and a bound tab, even with an explicit handle.
                using (var process = Process.GetProcessById(window.Current.ProcessId))
                    if (process.ProcessName == "chrome" || process.ProcessName == "msedge") return 3;
                hwnd = selected;
                return 0;
            }
            return Matches(AutomationElement.FromHandle(selected), processName) ? 0 : 3;
        }
        if (target == null) return 3;

        var windows = AutomationElement.RootElement.FindAll(TreeScope.Children,
            new PropertyCondition(AutomationElement.ClassNameProperty, "Chrome_WidgetWin_1"));
        foreach (AutomationElement candidate in windows)
        {
            bool bound = window != null;
            try
            {
                if (Matches(candidate, processName) && bound) return 4;
            }
            // A different browser window may disappear during enumeration.
            catch (ElementNotAvailableException) { continue; }
            catch (ArgumentException) { continue; }
        }
        return window == null ? 3 : 0;
    }

    public int Wait(string browser, long handle, int timeoutSeconds, bool allowAlreadyReady)
    {
        try
        {
            int result = Bind(browser, handle);
            if (result != 0) return result;
            Subscribe(window);
            var clock = Stopwatch.StartNew();
            bool armed = false;
            while (true)
            {
                if (!IsWindow(hwnd)) return 5;
                try
                {
                    if (Ready())
                    {
                        // A pre-existing success banner is not a new user action.
                        if (!armed && !allowAlreadyReady) return 7;
                        // Check twice to reject transient redirects and tab switches.
                        Thread.Sleep(400);
                        if (clock.Elapsed.TotalSeconds < timeoutSeconds && Ready()) return 0;
                    }
                }
                catch (ElementNotAvailableException) { if (!IsWindow(hwnd)) return 5; }
                if (!armed)
                {
                    Console.WriteLine("WATCHING");
                    Console.Out.Flush();
                    armed = true;
                }
                int left = timeoutSeconds * 1000 - (int)clock.ElapsedMilliseconds;
                if (left <= 0 || !changed.WaitOne(left)) return 2;
            }
        }
        catch (ElementNotAvailableException) { return 5; }
        catch (COMException) { return 6; }
        finally { Automation.RemoveAllEventHandlers(); }
    }

    [DllImport("user32.dll")]
    private static extern bool IsWindow(IntPtr hwnd);
}
