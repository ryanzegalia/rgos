using PKHeX.Core;

namespace PalPark.Engine;

public sealed record LoadedSave(SaveFile Sav, byte[] OriginalBytes, string Path, string DisplayVersion);

/// <summary>Load saves (with the FRLG filename-hint fix) and write them back via the Scribe protocol.</summary>
public static class SaveIO
{
    public static readonly string[] SaveExtensions = { ".srm", ".sav", ".dsv", ".gci", ".bnk" };

    public static bool LooksLikeSave(string path)
    {
        var name = Path.GetFileName(path);
        if (name.Contains(".sync-conflict-", StringComparison.OrdinalIgnoreCase)) return false;
        if (name.EndsWith(".tmp") || name.EndsWith(".bak")) return false;
        if (!SaveExtensions.Contains(Path.GetExtension(path).ToLowerInvariant()) && name != "main") return false;
        var len = new FileInfo(path).Length;
        return len is >= 8 * 1024 and <= 6 * 1024 * 1024;
    }

    public static LoadedSave? Load(string path)
    {
        byte[] data;
        try { data = File.ReadAllBytes(path); }
        catch { return null; }
        SaveFile? sav;
        // Hand PKHeX its own copy: some SaveFile types keep (and mutate) the buffer they were
        // constructed from, which would silently corrupt OriginalBytes and break the Scribe's
        // quiescence check and rollback guarantees.
        try { sav = SaveUtil.GetSaveFile((byte[])data.Clone(), path); }
        catch { return null; }
        if (sav is null) return null;
        return new LoadedSave(sav, data, path, DisplayVersion(sav, path));
    }

    /// <summary>FatterDex's FRLG disambiguation: PKHeX can't tell FR from LG by bytes alone;
    /// normalize the filename and trust it for display.</summary>
    static string DisplayVersion(SaveFile sav, string path)
    {
        var v = sav.Version.ToString();
        if (v is "FR" or "LG" or "FRLG")
        {
            var norm = Path.GetFileNameWithoutExtension(path).ToLowerInvariant()
                .Replace(" ", "").Replace("-", "").Replace("_", "");
            if (norm.Contains("leafgreen")) return "LG";
            if (norm.Contains("firered")) return "FR";
        }
        return v;
    }

    /// <summary>
    /// The Scribe: the ONLY code path that writes a save file.
    /// quiesce -> snapshot pre -> export -> envelope check -> atomic replace -> verify reload -> snapshot post.
    /// Returns (preSha, postSha). Throws (with the original file untouched or restored) on any failure.
    /// </summary>
    public static (string preSha, string postSha) WriteBack(
        ParkPaths paths, LoadedSave loaded, string tag, Func<SaveFile, bool> verify)
    {
        var path = loaded.Path;

        // Quiescence: the file on disk must still be exactly what we loaded (no emulator/sync writes since).
        var current = File.ReadAllBytes(path);
        if (BlobStore.Sha(current) != BlobStore.Sha(loaded.OriginalBytes))
            throw new InvalidOperationException("save changed on disk since it was read - aborting (rerun census)");

        var (preSha, _) = BlobStore.PutSnapshot(paths, loaded.OriginalBytes, tag + "__pre");

        byte[] newBytes = Export(loaded.Sav);

        // Envelope check: same container size (footers/trailers preserved). Strict in the Vault phase.
        if (newBytes.Length != loaded.OriginalBytes.Length)
            throw new InvalidOperationException(
                $"envelope size changed on export ({loaded.OriginalBytes.Length} -> {newBytes.Length} bytes) - refusing to write");

        BlobStore.WriteAtomic(path, newBytes);

        // Verify: reload from disk through the same parser and let the op assert its expectation.
        var reread = Load(path);
        if (reread is null || !verify(reread.Sav))
        {
            BlobStore.WriteAtomic(path, loaded.OriginalBytes); // rollback
            throw new InvalidOperationException("post-write verification failed - original bytes restored");
        }

        var (postSha, _) = BlobStore.PutSnapshot(paths, newBytes, tag + "__post");
        return (preSha, postSha);
    }

    public static byte[] Export(SaveFile sav) => sav.Write().ToArray();
}