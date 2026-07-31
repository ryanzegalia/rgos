using System.IO.Compression;
using Microsoft.Data.Sqlite;

namespace PalPark.Engine;

/// <summary>One-tap Vault Backup (design section 11: card death must not be collection
/// death). Zips a consistent point-in-time DB copy + every blob + every snapshot, preferring
/// removable media so the backup survives the card.</summary>
public static class Backup
{
    public static (string path, long bytes) Run(SqliteConnection db, ParkPaths paths)
    {
        var destDir = PickDestDir();
        Directory.CreateDirectory(destDir);
        var stamp = DateTime.UtcNow.ToString("yyyyMMdd-HHmmss");
        var zipPath = Path.Combine(destDir, $"palpark-vault-{stamp}.zip");

        // VACUUM INTO yields a consistent copy while the WAL connection stays open.
        var tmpDb = Path.Combine(Path.GetTempPath(), $"palpark-backup-{stamp}.db");
        if (File.Exists(tmpDb)) File.Delete(tmpDb);
        Db.Exec(db, $"VACUUM INTO '{tmpDb.Replace("'", "''")}'");

        try
        {
            using var zip = ZipFile.Open(zipPath, ZipArchiveMode.Create);
            zip.CreateEntryFromFile(tmpDb, "vault.db");
            AddDir(zip, paths.BlobDir, "blobs");
            AddDir(zip, paths.SnapshotDir, "snapshots");
        }
        finally { File.Delete(tmpDb); }

        var bytes = new FileInfo(zipPath).Length;
        Db.Exec(db, "INSERT INTO meta (k, v) VALUES ('last_backup_utc',$t) ON CONFLICT(k) DO UPDATE SET v=$t", ("$t", Db.Now()));
        Db.Exec(db, "INSERT INTO meta (k, v) VALUES ('last_backup_path',$p) ON CONFLICT(k) DO UPDATE SET v=$p", ("$p", zipPath));
        return (zipPath, bytes);
    }

    static void AddDir(ZipArchive zip, string dir, string prefix)
    {
        if (!Directory.Exists(dir)) return;
        foreach (var f in Directory.EnumerateFiles(dir))
            zip.CreateEntryFromFile(f, prefix + "/" + Path.GetFileName(f));
    }

    /// <summary>Removable media first (a backup on the same card guards against bad ops,
    /// not card death), else a local dir -- better than nothing, and the caller reports
    /// which one it got.</summary>
    static string PickDestDir()
    {
        var env = Environment.GetEnvironmentVariable("PALPARK_BACKUP_DIR");
        if (!string.IsNullOrEmpty(env)) return env;
        if (Directory.Exists("/media"))
            foreach (var m in Directory.EnumerateDirectories("/media"))
            {
                try
                {
                    var probe = Path.Combine(m, ".palpark-write-probe");
                    File.WriteAllText(probe, "x");
                    File.Delete(probe);
                    return Path.Combine(m, "palpark-backups");
                }
                catch { /* mount not writable */ }
            }
        return "/storage/palpark-backups";
    }
}