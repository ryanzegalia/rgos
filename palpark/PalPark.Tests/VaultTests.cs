using PalPark.Engine;
using PKHeX.Core;
using Xunit;

namespace PalPark.Tests;

/// <summary>
/// Golden-file + end-to-end vault tests. Fixtures are real saves copied into palpark/fixtures/
/// (gitignored - personal saves). Tests skip gracefully when fixtures are absent.
///
/// Fidelity contract (measured 2026-07-07 via `palpark diag`):
///  - SAV3 (.srm): PKHeX export is byte-identical. Strict.
///  - SAV4 (.dsv): PKHeX recomputes 2 stale checksum bytes per save block; DraStic footer preserved.
///  - SAV2 (.srm): PKHeX canonicalizes the primary/backup dual-copy layout gambatte lets drift.
///  For the normalizing formats the contract is: same length, normalization is IDEMPOTENT
///  (export(load(export)) == export), and no mon bytes are gained/lost/changed.
/// </summary>
public class VaultTests
{
    static string FixtureDir => Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, "../../../../fixtures"));

    public static IEnumerable<object[]> Fixtures()
    {
        if (!Directory.Exists(FixtureDir)) yield break;
        foreach (var f in Directory.EnumerateFiles(FixtureDir).Where(SaveIO.LooksLikeSave))
            yield return new object[] { f };
    }

    [Theory]
    [MemberData(nameof(Fixtures))]
    public void GoldenRoundTrip_EnvelopeAndMonsPreserved_NormalizationIdempotent(string path)
    {
        var original = File.ReadAllBytes(path);
        var loaded = SaveIO.Load(path);
        Assert.NotNull(loaded);
        var exported = SaveIO.Export(loaded!.Sav);

        // 1. Envelope: same container size (footers/trailers intact).
        Assert.Equal(original.Length, exported.Length);

        // 2. Idempotence: a second load+export of the normalized bytes is a fixed point.
        var tmp = Path.Combine(Path.GetTempPath(), "palpark-golden-" + Guid.NewGuid().ToString("N")[..8] + Path.GetExtension(path));
        try
        {
            File.WriteAllBytes(tmp, exported);
            var reloaded = SaveIO.Load(tmp);
            Assert.NotNull(reloaded);
            var exported2 = SaveIO.Export(reloaded!.Sav);
            Assert.True(exported.AsSpan().SequenceEqual(exported2),
                $"export is not idempotent for {Path.GetFileName(path)}");

            // 3. Semantic: identical trainer + exact multiset of mon bytes.
            Assert.Equal(loaded.Sav.OT, reloaded.Sav.OT);
            Assert.Equal(loaded.Sav.TID16, reloaded.Sav.TID16);
            Assert.Equal(MonShas(loaded.Sav), MonShas(reloaded.Sav));
        }
        finally { File.Delete(tmp); }

        // 4. Strict byte-identity where the format supports it (Gen 3 today).
        if (loaded.Sav is SAV3)
            Assert.True(original.AsSpan().SequenceEqual(exported),
                $"SAV3 export must be byte-identical for {Path.GetFileName(path)}");
    }

    [Fact]
    public void DepositThenWithdraw_MonReturnsIntact_SaveStaysLoadable()
    {
        var fixture = Fixtures().Select(o => (string)o[0]).FirstOrDefault(HasBoxMon);
        if (fixture is null) return; // treat as skip

        using var tmp = new TempPark();
        var work = Path.Combine(tmp.Dir, Path.GetFileName(fixture));
        File.Copy(fixture, work);

        using var db = Db.Open(tmp.Paths);
        var loaded = SaveIO.Load(work)!;
        var regionId = Census.IndexRegion(db, loaded);

        var boxData = loaded.Sav.BoxData;
        int flat = Enumerable.Range(0, boxData.Count).First(i => boxData[i].Species > 0);
        int box = flat / loaded.Sav.BoxSlotCount, slot = flat % loaded.Sav.BoxSlotCount;
        var monKey = Bank.PresenceKeyOf(boxData[flat]);
        int countBefore = Bank.CountPresence(loaded.Sav, monKey);

        // deposit -> exactly one fewer occurrence on disk
        var dep = Bank.Deposit(db, tmp.Paths, regionId, box, slot, dryRun: false);
        var afterDeposit = SaveIO.Load(work)!;
        Assert.Equal(countBefore - 1, Bank.CountPresence(afterDeposit.Sav, monKey));

        // withdraw back -> occurrence restored (fingerprint = identity; Gen 1/2 fp IS the byte proof)
        var vaultId = (string)Db.Query(db, "SELECT id FROM vault_mon ORDER BY created_utc DESC LIMIT 1")[0]["id"]!;
        Assert.Equal("", HackOriginOf(db, vaultId)); // clean-origin deposit wears no badge
        Bank.Withdraw(db, tmp.Paths, vaultId, regionId, dryRun: false);
        var afterWithdraw = SaveIO.Load(work)!;
        Assert.Equal(countBefore, Bank.CountPresence(afterWithdraw.Sav, monKey));
        Assert.Equal("WITHDRAWN", (string)Db.Query(db, "SELECT state FROM vault_mon WHERE id=$id", ("$id", vaultId))[0]["state"]!);
    }

    [Fact]
    public void Census_IncludesPartyAsBoxMinusOne_DepositRefusesParty()
    {
        // Party mons are census/display inventory (box = -1); the write path stays box-only.
        var fixture = Fixtures().Select(o => (string)o[0])
            .FirstOrDefault(p => SaveIO.Load(p)?.Sav.PartyData.Any(m => m.Species > 0) == true);
        if (fixture is null) return; // treat as skip

        using var tmp = new TempPark();
        var work = Path.Combine(tmp.Dir, Path.GetFileName(fixture));
        File.Copy(fixture, work);

        using var db = Db.Open(tmp.Paths);
        var loaded = SaveIO.Load(work)!;
        var regionId = Census.IndexRegion(db, loaded);

        var expected = loaded.Sav.PartyData.Count(m => m.Species > 0);
        var partyRows = Db.Query(db,
            "SELECT COUNT(*) c FROM region_mon WHERE region_id=$r AND box=-1", ("$r", regionId));
        Assert.Equal(expected, Convert.ToInt32(partyRows[0]["c"]));

        var ex = Assert.Throws<InvalidOperationException>(
            () => Bank.Deposit(db, tmp.Paths, regionId, -1, 0, dryRun: false));
        Assert.Contains("party", ex.Message, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public void Deposit_FromHackNamedSave_StampsHackOrigin_AndLatchNeverDowngrades()
    {
        var fixture = Fixtures().Select(o => (string)o[0]).FirstOrDefault(HasBoxMon);
        if (fixture is null) return; // treat as skip

        using var tmp = new TempPark();
        var work = Path.Combine(tmp.Dir,
            Path.GetFileNameWithoutExtension(fixture) + " (Hack)" + Path.GetExtension(fixture));
        File.Copy(fixture, work);

        using var db = Db.Open(tmp.Paths);
        var loaded = SaveIO.Load(work)!;
        var regionId = Census.IndexRegion(db, loaded);
        Assert.Equal("hack", (string)Db.Query(db,
            "SELECT rom_status FROM region WHERE id=$id", ("$id", regionId))[0]["rom_status"]!);

        var boxData = loaded.Sav.BoxData;
        int flat = Enumerable.Range(0, boxData.Count).First(i => boxData[i].Species > 0);
        var monKey = Bank.PresenceKeyOf(boxData[flat]);
        var dep = Bank.Deposit(db, tmp.Paths, regionId,
            flat / loaded.Sav.BoxSlotCount, flat % loaded.Sav.BoxSlotCount, dryRun: false);
        Assert.Contains("ROM hack", dep.Summary); // deposit discloses the stamp on-ledger (plain copy)

        var vaultId = (string)Db.Query(db, "SELECT id FROM vault_mon ORDER BY created_utc DESC LIMIT 1")[0]["id"]!;
        Assert.Equal("hack", HackOriginOf(db, vaultId));

        // Latch: withdraw home (permissive path), flip the region's status clean, re-deposit
        // the same traveler. The source reads verified now, but the badge never launders.
        Bank.Withdraw(db, tmp.Paths, vaultId, regionId, dryRun: false);
        Db.Exec(db, "UPDATE region SET rom_status='verified' WHERE id=$id", ("$id", regionId));
        var reloaded = SaveIO.Load(work)!;
        var bd = reloaded.Sav.BoxData;
        int f2 = Enumerable.Range(0, bd.Count).First(i => bd[i].Species > 0 && Bank.PresenceKeyOf(bd[i]) == monKey);
        var dep2 = Bank.Deposit(db, tmp.Paths, regionId,
            f2 / reloaded.Sav.BoxSlotCount, f2 % reloaded.Sav.BoxSlotCount, dryRun: false);
        Assert.DoesNotContain("ROM hack", dep2.Summary); // source is clean this crossing
        Assert.Equal("hack", HackOriginOf(db, vaultId));    // returning-traveler UPDATE kept the latch
    }

    [Fact]
    public void HackOrigin_BackfillStampsPreExistingVaultRows()
    {
        using var tmp = new TempPark();
        using (var db = Db.Open(tmp.Paths))
        {
            Db.Exec(db, "INSERT INTO region (id, source_path, rom_status) VALUES (1, '/x/Rogue (Hack).srm', 'hack')");
            Db.Exec(db, """
                INSERT INTO vault_mon (id, species, blob_sha, state, home_region_id, created_utc, updated_utc)
                VALUES ('backfill01ab', 2, 'sha-x', 'BANKED', 1, $t, $t)
                """, ("$t", Db.Now()));
            Db.Exec(db, "DELETE FROM meta WHERE k='hack_origin_backfilled'");
        }
        using (var db = Db.Open(tmp.Paths)) // reopen re-runs the one-time backfill
            Assert.Equal("hack", HackOriginOf(db, "backfill01ab"));
    }

    static string HackOriginOf(Microsoft.Data.Sqlite.SqliteConnection db, string vaultId) =>
        (string)Db.Query(db, "SELECT hack_origin FROM vault_mon WHERE id=$id", ("$id", vaultId))[0]["hack_origin"]!;

    [Fact]
    public void Rollback_RestoresExactPreImage()
    {
        var fixture = Fixtures().Select(o => (string)o[0]).FirstOrDefault(HasBoxMon);
        if (fixture is null) return; // treat as skip

        using var tmp = new TempPark();
        var work = Path.Combine(tmp.Dir, Path.GetFileName(fixture));
        File.Copy(fixture, work);
        var original = File.ReadAllBytes(work);

        using var db = Db.Open(tmp.Paths);
        var loaded = SaveIO.Load(work)!;
        var regionId = Census.IndexRegion(db, loaded);
        var boxData = loaded.Sav.BoxData;
        int flat = Enumerable.Range(0, boxData.Count).First(i => boxData[i].Species > 0);

        var dep = Bank.Deposit(db, tmp.Paths, regionId, flat / loaded.Sav.BoxSlotCount, flat % loaded.Sav.BoxSlotCount, false);
        Assert.False(File.ReadAllBytes(work).AsSpan().SequenceEqual(original)); // changed

        Bank.Rollback(db, tmp.Paths, dep.LedgerId);
        Assert.True(File.ReadAllBytes(work).AsSpan().SequenceEqual(original), "rollback did not restore pre-image");
    }

    static List<string> MonShas(SaveFile sav) =>
        sav.BoxData.Where(p => p.Species > 0).Select(p => BlobStore.Sha(p.Data.ToArray())).OrderBy(s => s).ToList();

    static bool HasBoxMon(string path)
    {
        var l = SaveIO.Load(path);
        return l is not null && l.Sav.BoxData.Any(p => p.Species > 0);
    }

    sealed class TempPark : IDisposable
    {
        public string Dir { get; } = Path.Combine(Path.GetTempPath(), "palpark-test-" + Guid.NewGuid().ToString("N")[..8]);
        public ParkPaths Paths { get; }
        public TempPark() { Directory.CreateDirectory(Dir); Paths = new ParkPaths(Path.Combine(Dir, "data")); }
        public void Dispose() { try { Directory.Delete(Dir, true); } catch { } }
    }
}
