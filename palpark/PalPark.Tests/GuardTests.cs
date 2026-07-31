using Microsoft.Data.Sqlite;
using PalPark.Engine;
using Xunit;

namespace PalPark.Tests;

/// <summary>The two pre-write gates + vault backup (design sections 10/11/15).</summary>
public class GuardTests
{
    static string FixtureDir => Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, "../../../../fixtures"));
    static string? Fixture(string contains) =>
        Directory.Exists(FixtureDir)
            ? Directory.EnumerateFiles(FixtureDir).FirstOrDefault(f =>
                Path.GetFileName(f).Contains(contains, StringComparison.OrdinalIgnoreCase))
            : null;

    static (SqliteConnection db, ParkPaths paths, string work) Park()
    {
        var work = Path.Combine(Path.GetTempPath(), "palpark-guardtest-" + Guid.NewGuid().ToString("N")[..8]);
        Directory.CreateDirectory(work);
        var paths = new ParkPaths(Path.Combine(work, "data"));
        Directory.CreateDirectory(paths.DataDir);
        Directory.CreateDirectory(paths.BlobDir);
        Directory.CreateDirectory(paths.SnapshotDir);
        return (Db.Open(paths), paths, work);
    }

    [Fact]
    public void LockedRegion_RefusesWriteOps_WithPlainSentence()
    {
        var fx = Fixture("Emerald");
        if (fx is null) return;
        var (db, paths, work) = Park();
        var save = Path.Combine(work, Path.GetFileName(fx));
        File.Copy(fx, save);
        var regionId = Census.IndexRegion(db, SaveIO.Load(save)!);
        Db.Exec(db, "UPDATE region SET writable=0 WHERE id=$r", ("$r", regionId));

        var ex = Assert.Throws<InvalidOperationException>(
            () => Bank.Deposit(db, paths, regionId, 0, 0, dryRun: true));
        Assert.Contains("write-protected", ex.Message);
    }

    [Fact]
    public void RunningEmulator_RefusesWriteOps_AndSurfacesInSummaryHelper()
    {
        var fx = Fixture("Emerald");
        if (fx is null) return;
        var (db, paths, work) = Park();
        var save = Path.Combine(work, Path.GetFileName(fx));
        File.Copy(fx, save);
        var regionId = Census.IndexRegion(db, SaveIO.Load(save)!);

        Guard.ProcessesOverride = () => new[] { "retroarch" };
        try
        {
            var ex = Assert.Throws<InvalidOperationException>(
                () => Bank.Deposit(db, paths, regionId, 0, 0, dryRun: true));
            Assert.Contains("a game is running", ex.Message);
            Assert.Equal("retroarch", Guard.RunningEmulator());
        }
        finally { Guard.ProcessesOverride = null; }
    }

    [Fact]
    public void CensusPolicy_SandboxWritable_RealSavesLocked()
    {
        Assert.False(Census.DefaultWritable == null);
        // the on-device policy (TestPolicy overrides DefaultWritable, not IsSandbox):
        Assert.True(Census.IsSandbox("/storage/palpark-sandbox/saves/x.srm"));
        Assert.True(Census.IsSandbox("\\storage\\palpark-sandbox\\saves\\main"));
        Assert.False(Census.IsSandbox("/storage/roms/savestates/gba/x.srm"));
        Assert.False(Census.IsSandbox("/storage/roms/nds/x.dsv"));
    }

    [Fact]
    public void RomStatus_HackByName_VerifiedByBakedJson()
    {
        Assert.Equal("hack", Census.RomStatusOf("/roms/gba/Pokemon Unbound (Hack).srm"));
        var json = Path.Combine(Path.GetTempPath(), "palpark-romverify-" + Guid.NewGuid().ToString("N")[..8] + ".json");
        File.WriteAllText(json, "{\"Pokemon - Crystal Version (USA, Europe) (Rev 1)\": {\"status\": \"verified\"}}");
        Environment.SetEnvironmentVariable("PALPARK_ROM_VERIFIED", json);
        try
        {
            // private cache is per-process; a fresh lookup loads the env-pointed file
            typeof(Census).GetField("_romStatus",
                System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Static)!
                .SetValue(null, null);
            Assert.Equal("verified",
                Census.RomStatusOf("/x/Pokemon - Crystal Version (USA, Europe) (Rev 1).srm"));
            Assert.Equal("", Census.RomStatusOf("/x/main"));
        }
        finally
        {
            Environment.SetEnvironmentVariable("PALPARK_ROM_VERIFIED", null);
            typeof(Census).GetField("_romStatus",
                System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Static)!
                .SetValue(null, null);
        }
    }

    [Fact]
    public void Backup_ZipsVault_AndStampsMeta()
    {
        var (db, paths, work) = Park();
        File.WriteAllText(Path.Combine(paths.BlobDir, "aa.pk3"), "blob");
        var dest = Path.Combine(work, "bk");
        Environment.SetEnvironmentVariable("PALPARK_BACKUP_DIR", dest);
        try
        {
            var (zip, bytes) = Backup.Run(db, paths);
            Assert.True(File.Exists(zip));
            Assert.True(bytes > 0);
            Assert.NotNull(Db.Scalar(db, "SELECT v FROM meta WHERE k='last_backup_utc'"));
        }
        finally { Environment.SetEnvironmentVariable("PALPARK_BACKUP_DIR", null); }
    }
}