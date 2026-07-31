using PalPark.Engine;
using Xunit;

namespace PalPark.Tests;

/// <summary>Recovery tiers: the T3 integrity sentinel (census tripwire on a save that
/// stops parsing) and the T1 time machine (content-addressed ring archive of real saves).
/// Fixture-dependent like VaultTests; tests skip gracefully when fixtures are absent.</summary>
public class IntegrityTests
{
    static string FixtureDir => Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, "../../../../fixtures"));

    static string? FirstFixture() =>
        Directory.Exists(FixtureDir)
            ? Directory.EnumerateFiles(FixtureDir).FirstOrDefault(SaveIO.LooksLikeSave)
            : null;

    [Fact]
    public void Sentinel_KnownSaveStopsParsing_WriteLocksAndLedgers_ThenSelfHealsStatus()
    {
        var fixture = FirstFixture();
        if (fixture is null) return; // treat as skip

        using var tmp = new TempPark();
        var work = Path.Combine(tmp.Dir, Path.GetFileName(fixture));
        File.Copy(fixture, work);
        var original = File.ReadAllBytes(work);

        using var db = Db.Open(tmp.Paths);
        Census.Scan(db, tmp.Paths, new[] { tmp.Dir }, TextWriter.Null);
        var region = Db.Query(db, "SELECT id, status FROM region WHERE source_path=$p", ("$p", work))[0];
        Assert.Equal("ok", (string)region["status"]!);

        // Corrupt the file (truncate) -> next census trips the wire: corrupt + locked + ledgered.
        File.WriteAllBytes(work, original.Take(100).ToArray());
        Census.Scan(db, tmp.Paths, new[] { tmp.Dir }, TextWriter.Null);
        var after = Db.Query(db, "SELECT status, writable FROM region WHERE id=$i", ("$i", region["id"]))[0];
        Assert.Equal("corrupt", (string)after["status"]!);
        Assert.Equal(0L, (long)after["writable"]!);
        Assert.Single(Db.Query(db,
            "SELECT id FROM ledger WHERE op='integrity-tripwire' AND region_id=$i", ("$i", region["id"])));

        // Second corrupt census: no duplicate ledger spam.
        Census.Scan(db, tmp.Paths, new[] { tmp.Dir }, TextWriter.Null);
        Assert.Single(Db.Query(db,
            "SELECT id FROM ledger WHERE op='integrity-tripwire' AND region_id=$i", ("$i", region["id"])));

        // Restore the bytes -> status self-heals to ok, but the write lock STAYS (user's move).
        File.WriteAllBytes(work, original);
        Census.Scan(db, tmp.Paths, new[] { tmp.Dir }, TextWriter.Null);
        var healed = Db.Query(db, "SELECT status, writable FROM region WHERE id=$i", ("$i", region["id"]))[0];
        Assert.Equal("ok", (string)healed["status"]!);
        Assert.Equal(0L, (long)healed["writable"]!);
    }

    [Fact]
    public void TimeMachine_ArchivesOncePerContent_RingsOnChange()
    {
        var fixture = FirstFixture();
        if (fixture is null) return; // treat as skip

        using var tmp = new TempPark();
        var work = Path.Combine(tmp.Dir, Path.GetFileName(fixture));
        File.Copy(fixture, work);

        using var db = Db.Open(tmp.Paths);
        Census.Scan(db, tmp.Paths, new[] { tmp.Dir }, TextWriter.Null);
        var regionId = (long)Db.Scalar(db, "SELECT id FROM region WHERE source_path=$p", ("$p", work))!;
        var dir = Path.Combine(tmp.Paths.ArchiveDir, $"r{regionId}");

        Guard.ProcessesOverride = () => Array.Empty<string>();
        try
        {
            TimeMachine.Run(db, tmp.Paths, TextWriter.Null);
            Assert.Single(Directory.GetFiles(dir));

            // Same bytes -> no second copy.
            TimeMachine.Run(db, tmp.Paths, TextWriter.Null);
            Assert.Single(Directory.GetFiles(dir));

            // Changed bytes -> a second ring entry. (The archiver never parses; bytes are bytes.)
            var bytes = File.ReadAllBytes(work);
            bytes[bytes.Length / 2] ^= 0xFF;
            File.WriteAllBytes(work, bytes);
            TimeMachine.Run(db, tmp.Paths, TextWriter.Null);
            Assert.Equal(2, Directory.GetFiles(dir).Length);

            // A running game skips the whole tick.
            Guard.ProcessesOverride = () => new[] { "retroarch" };
            var msg = TimeMachine.Run(db, tmp.Paths, TextWriter.Null);
            Assert.StartsWith("skipped", msg);
            Assert.Equal(2, Directory.GetFiles(dir).Length);
        }
        finally { Guard.ProcessesOverride = null; }
    }

    sealed class TempPark : IDisposable
    {
        public string Dir { get; } = Path.Combine(Path.GetTempPath(), "palpark-integ-" + Guid.NewGuid().ToString("N")[..8]);
        public ParkPaths Paths { get; }
        public TempPark() { Directory.CreateDirectory(Dir); Paths = new ParkPaths(Path.Combine(Dir, "data")); }
        public void Dispose() { try { Directory.Delete(Dir, true); } catch { } }
    }
}