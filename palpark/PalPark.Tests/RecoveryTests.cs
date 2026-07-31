using PalPark.Engine;
using Xunit;

namespace PalPark.Tests;

/// <summary>Startup incomplete-op auto-verify (design section 15, power-yank row).
/// A write op stamps a 'pending' ledger row + pre-snapshot BEFORE it touches the save, then
/// flips to 'committed' inside the transaction that commits its DB mutations. A crash leaves a
/// 'pending' row; Recovery.VerifyIncompleteOps rolls the save back to the pre-snapshot next
/// start. The core tests are fixture-free (recovery never parses saves -- bytes are bytes);
/// the end-to-end tests are fixture-gated and skip gracefully.</summary>
public class RecoveryTests
{
    static string FixtureDir => Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, "../../../../fixtures"));
    static string? FirstBoxMonFixture() =>
        Directory.Exists(FixtureDir)
            ? Directory.EnumerateFiles(FixtureDir).Where(SaveIO.LooksLikeSave)
                .FirstOrDefault(p => SaveIO.Load(p)?.Sav.BoxData.Any(m => m.Species > 0) == true)
            : null;

    // Seed a 'pending' ledger row exactly as a power-yank mid-write would leave it: a durable
    // pre-snapshot on disk + a region row, with the save file left at whatever `onDisk` is.
    static long SeedInterruptedOp(Microsoft.Data.Sqlite.SqliteConnection db, ParkPaths paths,
        string savePath, byte[] preBytes, byte[] onDisk, string op = "deposit")
    {
        File.WriteAllBytes(savePath, onDisk);
        Db.Exec(db, "INSERT OR IGNORE INTO region (id, source_path) VALUES (1, $p)", ("$p", savePath));
        var (preSha, _) = BlobStore.PutSnapshot(paths, preBytes, $"r1_{op}__pre");
        Db.Exec(db, """
            INSERT INTO ledger (ts_utc, op, region_id, detail, snapshot_pre_sha, state)
            VALUES ($t,$op,1,'(in progress)',$pre,'pending')
            """, ("$t", Db.Now()), ("$op", op), ("$pre", preSha));
        return (long)Db.Scalar(db, "SELECT last_insert_rowid()")!;
    }

    static string LedgerState(Microsoft.Data.Sqlite.SqliteConnection db, long id) =>
        (string)Db.Query(db, "SELECT state FROM ledger WHERE id=$i", ("$i", id))[0]["state"]!;

    [Fact]
    public void CleanLedger_RecoveryIsNoOp()
    {
        using var tmp = new TempPark();
        using var db = Db.Open(tmp.Paths);
        Db.Exec(db, "INSERT INTO ledger (ts_utc, op, region_id, detail) VALUES ($t,'census',1,'clean')", ("$t", Db.Now()));
        var committed = (long)Db.Scalar(db, "SELECT last_insert_rowid()")!; // state defaults 'committed'
        Assert.Equal(0, Recovery.VerifyIncompleteOps(db, tmp.Paths, TextWriter.Null));
        Assert.Equal("committed", LedgerState(db, committed)); // untouched
    }

    [Fact]
    public void PendingWithChangedFile_RollsBackToPreSnapshot_MarksAborted()
    {
        using var tmp = new TempPark();
        using var db = Db.Open(tmp.Paths);
        var work = Path.Combine(tmp.Dir, "world.srm");
        var original = Enumerable.Range(0, 4096).Select(i => (byte)(i * 7)).ToArray();
        var landed = Enumerable.Range(0, 4096).Select(i => (byte)(i * 7 + 1)).ToArray(); // the interrupted write

        var id = SeedInterruptedOp(db, tmp.Paths, work, preBytes: original, onDisk: landed);

        Assert.Equal(1, Recovery.VerifyIncompleteOps(db, tmp.Paths, TextWriter.Null));
        Assert.True(File.ReadAllBytes(work).AsSpan().SequenceEqual(original), "save was not rolled back to pre-snapshot");
        Assert.Equal("aborted", LedgerState(db, id));

        // Idempotent: a second pass finds nothing pending.
        Assert.Equal(0, Recovery.VerifyIncompleteOps(db, tmp.Paths, TextWriter.Null));
    }

    [Fact]
    public void PendingWriteNeverLanded_FileUntouched_MarksAborted()
    {
        using var tmp = new TempPark();
        using var db = Db.Open(tmp.Paths);
        var work = Path.Combine(tmp.Dir, "world.srm");
        var original = Enumerable.Range(0, 2048).Select(i => (byte)(i % 251)).ToArray();

        // Crash before the atomic rename: file on disk still equals the pre bytes.
        var id = SeedInterruptedOp(db, tmp.Paths, work, preBytes: original, onDisk: original);

        Assert.Equal(1, Recovery.VerifyIncompleteOps(db, tmp.Paths, TextWriter.Null));
        Assert.True(File.ReadAllBytes(work).AsSpan().SequenceEqual(original));
        Assert.Equal("aborted", LedgerState(db, id));
    }

    [Fact]
    public void RunsAtOpen_ViaExplicitCall_LeavesLoadableRealSave()
    {
        var fixture = FirstBoxMonFixture();
        if (fixture is null) return; // treat as skip

        using var tmp = new TempPark();
        var work = Path.Combine(tmp.Dir, Path.GetFileName(fixture));
        File.Copy(fixture, work);

        using var db = Db.Open(tmp.Paths);
        var loaded = SaveIO.Load(work)!;
        var regionId = Census.IndexRegion(db, loaded);
        var boxData = loaded.Sav.BoxData;
        int flat = Enumerable.Range(0, boxData.Count).First(i => boxData[i].Species > 0);

        // A real deposit: proves the two-phase path stamps 'committed' with both snapshots.
        var dep = Bank.Deposit(db, tmp.Paths, regionId, flat / loaded.Sav.BoxSlotCount, flat % loaded.Sav.BoxSlotCount, false);
        var row = Db.Query(db, "SELECT state, snapshot_pre_sha, snapshot_post_sha FROM ledger WHERE id=$i", ("$i", dep.LedgerId))[0];
        Assert.Equal("committed", (string)row["state"]!);
        Assert.False(string.IsNullOrEmpty(row["snapshot_pre_sha"] as string));
        Assert.False(string.IsNullOrEmpty(row["snapshot_post_sha"] as string));

        // Now simulate a power-yank of a SECOND write: snapshot the good post-deposit save,
        // register a pending op, then corrupt the file as an interrupted write would.
        var good = File.ReadAllBytes(work);
        var (preSha, _) = BlobStore.PutSnapshot(tmp.Paths, good, "r_crash__pre");
        Db.Exec(db, """
            INSERT INTO ledger (ts_utc, op, region_id, detail, snapshot_pre_sha, state)
            VALUES ($t,'withdraw',$r,'(in progress)',$pre,'pending')
            """, ("$t", Db.Now()), ("$r", regionId), ("$pre", preSha));
        var pendingId = (long)Db.Scalar(db, "SELECT last_insert_rowid()")!;
        var corrupt = (byte[])good.Clone();
        corrupt[good.Length / 2] ^= 0xFF;
        File.WriteAllBytes(work, corrupt);

        Assert.Equal(1, Recovery.VerifyIncompleteOps(db, tmp.Paths, TextWriter.Null));
        Assert.Equal("aborted", LedgerState(db, pendingId));
        Assert.True(File.ReadAllBytes(work).AsSpan().SequenceEqual(good), "interrupted write was not rolled back");
        Assert.NotNull(SaveIO.Load(work)); // the restored save still parses
    }

    sealed class TempPark : IDisposable
    {
        public string Dir { get; } = Path.Combine(Path.GetTempPath(), "palpark-recov-" + Guid.NewGuid().ToString("N")[..8]);
        public ParkPaths Paths { get; }
        public TempPark() { Directory.CreateDirectory(Dir); Paths = new ParkPaths(Path.Combine(Dir, "data")); }
        public void Dispose() { try { Directory.Delete(Dir, true); } catch { } }
    }
}
