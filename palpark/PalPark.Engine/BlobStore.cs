using System.Security.Cryptography;

namespace PalPark.Engine;

/// <summary>Content-addressed store for raw PKM bytes and save snapshots.</summary>
public static class BlobStore
{
    public static string Sha(byte[] data) => Convert.ToHexString(SHA256.HashData(data)).ToLowerInvariant();

    public static string PutBlob(ParkPaths paths, byte[] data, string ext)
    {
        var sha = Sha(data);
        var path = Path.Combine(paths.BlobDir, $"{sha}.{ext.TrimStart('.')}");
        if (!File.Exists(path)) WriteAtomic(path, data);
        return sha;
    }

    public static byte[] GetBlob(ParkPaths paths, string sha)
    {
        var hit = Directory.EnumerateFiles(paths.BlobDir, sha + ".*").FirstOrDefault()
                  ?? throw new FileNotFoundException($"blob {sha} not in store");
        return File.ReadAllBytes(hit);
    }

    public static (string sha, string path) PutSnapshot(ParkPaths paths, byte[] data, string tag)
    {
        var sha = Sha(data);
        var path = Path.Combine(paths.SnapshotDir, $"{sha}__{tag}.bin");
        if (!File.Exists(path)) WriteAtomic(path, data);
        return (sha, path);
    }

    public static void WriteAtomic(string path, byte[] data)
    {
        var tmp = path + ".tmp-" + Environment.ProcessId;
        File.WriteAllBytes(tmp, data);
        File.Move(tmp, path, overwrite: true);
    }
}