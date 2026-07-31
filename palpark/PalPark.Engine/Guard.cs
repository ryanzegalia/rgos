using Microsoft.Data.Sqlite;

namespace PalPark.Engine;

/// <summary>
/// Pre-write safety gates (design sections 10/15). Both throw the plain sentence the
/// deck's customs booth stamps as REFUSED -- guidance, never an error code.
/// </summary>
public static class Guard
{
    /// <summary>Emulators that can hold a Pokemon save in RAM. One game runs at a time on
    /// the handheld, so ANY live emulator process blocks bank writes: the copy in its RAM
    /// flushes later and would silently clobber whatever the Scribe injected. The file-sha
    /// check in WriteBack can't catch that case -- only this can.</summary>
    static readonly string[] EmulatorProcs = { "retroarch", "drastic", "azahar", "citra", "melonds", "mgba" };

    /// <summary>Test seam: replaces the /proc scan when set.</summary>
    public static Func<IEnumerable<string>>? ProcessesOverride;

    public static void RequireQuiet()
    {
        var running = RunningEmulator();
        if (running is not null)
            throw new InvalidOperationException($"a game is running ({running}) - close it before bank ops");
    }

    public static string? RunningEmulator()
    {
        foreach (var name in ProcessesOverride?.Invoke() ?? ProcComms())
        {
            var n = name.Trim().ToLowerInvariant();
            foreach (var e in EmulatorProcs)
                if (n.StartsWith(e, StringComparison.Ordinal))
                    return name.Trim();
        }
        return null;
    }

    static IEnumerable<string> ProcComms()
    {
        if (!Directory.Exists("/proc")) yield break;   // dev machines: nothing to scan
        foreach (var dir in Directory.EnumerateDirectories("/proc"))
        {
            if (!long.TryParse(Path.GetFileName(dir), out _)) continue;
            string comm;
            try { comm = File.ReadAllText(Path.Combine(dir, "comm")); }
            catch { continue; }
            yield return comm;
        }
    }

    /// <summary>Real saves are write-protected by default (census births them locked; the
    /// sandbox is born writable). The user unlocks per save via the deck's lock pill.</summary>
    public static void RequireWritable(SqliteConnection db, long regionId)
    {
        var row = Db.Query(db, "SELECT writable, source_path FROM region WHERE id=$id", ("$id", regionId)).FirstOrDefault()
                  ?? throw new InvalidOperationException($"region {regionId} not found");
        if ((long)row["writable"]! == 0)
            throw new InvalidOperationException(
                $"{Path.GetFileName((string)row["source_path"]!)} is write-protected - tap its lock in the saves list to allow bank ops");
    }
}
