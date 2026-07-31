namespace PalPark.Engine;

/// <summary>Where Pal Park keeps its state. /storage/palpark on device; overridable for dev/tests.</summary>
public sealed class ParkPaths
{
    public string DataDir { get; }
    public string DbPath => Path.Combine(DataDir, "vault.db");
    public string BlobDir => Path.Combine(DataDir, "blobs");
    public string SnapshotDir => Path.Combine(DataDir, "snapshots");
    public string ArchiveDir => Path.Combine(DataDir, "archive");

    public ParkPaths(string? dataDir = null)
    {
        DataDir = dataDir
                  ?? Environment.GetEnvironmentVariable("PALPARK_DATA")
                  ?? (OperatingSystem.IsLinux() ? "/storage/palpark" : Path.Combine(AppContext.BaseDirectory, "palpark-data"));
        Directory.CreateDirectory(DataDir);
        Directory.CreateDirectory(BlobDir);
        Directory.CreateDirectory(SnapshotDir);
        Directory.CreateDirectory(ArchiveDir);
    }
}
