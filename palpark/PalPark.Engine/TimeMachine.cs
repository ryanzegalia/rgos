using Microsoft.Data.Sqlite;

namespace PalPark.Engine;

/// <summary>
/// Recovery tier T1: op snapshots only cover saves the bank touched -- this rings EVERY
/// known real save on a timer, so emulator-crash corruption, SD rot and in-game mistakes
/// have restore points too. Content-addressed: an unchanged save never archives twice, so
/// the timer can run often without churn. Sandbox copies are disposable and skipped.
/// </summary>
public static class TimeMachine
{
    public const int Keep = 10;

    public static string Run(SqliteConnection db, ParkPaths paths, TextWriter log)
    {
        // A running game holds its save in RAM; the file may be mid-flush. Skip the whole
        // tick (the timer comes back) rather than archive a torn write.
        if (Guard.RunningEmulator() is string game) return $"skipped: {game} is running";

        int archived = 0, unchanged = 0;
        foreach (var r in Db.Query(db, "SELECT id, source_path FROM region WHERE status='ok'"))
        {
            var src = (string)r["source_path"]!;
            if (Census.IsSandbox(src) || !File.Exists(src)) continue;
            byte[] bytes;
            try { bytes = File.ReadAllBytes(src); } catch { continue; }
            var sha = BlobStore.Sha(bytes);
            var dir = Path.Combine(paths.ArchiveDir, $"r{r["id"]}");
            Directory.CreateDirectory(dir);
            if (Directory.EnumerateFiles(dir).Any(f => Path.GetFileName(f).Contains(sha[..16], StringComparison.Ordinal)))
            { unchanged++; continue; }
            var name = $"{DateTime.UtcNow:yyyyMMdd-HHmmss}__{sha[..16]}{Path.GetExtension(src)}";
            BlobStore.WriteAtomic(Path.Combine(dir, name), bytes);
            archived++;
            log.WriteLine($"  archived {Path.GetFileName(src)} -> r{r["id"]}/{name}");
            // Ring: timestamp-first names sort chronologically; drop the oldest past Keep.
            var files = Directory.GetFiles(dir).OrderBy(Path.GetFileName).ToList();
            while (files.Count > Keep) { File.Delete(files[0]); files.RemoveAt(0); }
        }
        if (archived > 0)
            Db.Exec(db, "INSERT INTO ledger (ts_utc, op, detail) VALUES ($t,'timemachine',$d)",
                ("$t", Db.Now()), ("$d", $"archived {archived} save(s) ({unchanged} unchanged)"));
        return $"time machine: {archived} archived, {unchanged} unchanged (ring keeps {Keep} per save)";
    }
}
