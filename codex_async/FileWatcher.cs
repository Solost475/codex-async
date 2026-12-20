// Watch the final filename, including atomic replacement and Windows writes to mounted drives.
using System;
using System.Diagnostics;
using System.IO;
using System.Threading;

public static class FileWatcher
{
    private static Tuple<long, long, long> Stamp(string path)
    {
        var file = new FileInfo(path);
        if (!file.Exists || (file.Attributes & FileAttributes.ReparsePoint) != 0 || file.Length == 0)
            return null;
        return Tuple.Create(file.CreationTimeUtc.Ticks, file.LastWriteTimeUtc.Ticks, file.Length);
    }

    public static int Wait(string path, int timeoutSeconds)
    {
        using (var changed = new AutoResetEvent(false))
        using (var watcher = new FileSystemWatcher(Path.GetDirectoryName(path), Path.GetFileName(path)))
        {
            bool lost = false;
            watcher.NotifyFilter = NotifyFilters.FileName | NotifyFilters.Size | NotifyFilters.LastWrite;
            watcher.Created += delegate { changed.Set(); };
            watcher.Changed += delegate { changed.Set(); };
            watcher.Deleted += delegate { changed.Set(); };
            watcher.Renamed += delegate { changed.Set(); };
            watcher.Error += delegate { lost = true; changed.Set(); };
            watcher.EnableRaisingEvents = true;

            var original = Stamp(path);
            var clock = Stopwatch.StartNew();
            long deadline = 1000L * timeoutSeconds;
            long stableAt = deadline;
            Tuple<long, long, long> candidate = null;
            Console.WriteLine("WATCHING");
            Console.Out.Flush();
            while (true)
            {
                long delay = Math.Min(deadline, stableAt) - clock.ElapsedMilliseconds;
                if (delay > 0) changed.WaitOne((int)delay);
                if (lost) return 6;
                if (clock.ElapsedMilliseconds >= deadline) return 2;
                var current = Stamp(path);
                if (current == null || current.Equals(original))
                {
                    candidate = null;
                    stableAt = deadline;
                }
                else if (!current.Equals(candidate))
                {
                    candidate = current;
                    stableAt = clock.ElapsedMilliseconds + 500;
                }
                else if (clock.ElapsedMilliseconds >= stableAt)
                {
                    return 0;
                }
            }
        }
    }
}
