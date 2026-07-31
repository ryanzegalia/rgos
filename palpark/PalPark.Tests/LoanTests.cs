using PalPark.Engine;
using PKHeX.Core;
using Xunit;

namespace PalPark.Tests;

/// <summary>
/// Lease machine coverage: loan round-trips with merged gains, level caps, LOST/write-off,
/// echo detection, and the fingerprint-identity guards on deposit. Same gitignored
/// real-save fixtures as the other suites; tests skip gracefully when absent.
/// </summary>
public class LoanTests
{
    static string FixtureDir => Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, "../../../../fixtures"));
    static string? Fixture(string contains) =>
        Directory.Exists(FixtureDir)
            ? Directory.EnumerateFiles(FixtureDir).FirstOrDefault(f => Path.GetFileName(f).Contains(contains, StringComparison.OrdinalIgnoreCase))
            : null;

    // ---------------------------------------------------------------- helpers

    sealed class Park : IDisposable
    {
        public string Dir { get; } = Path.Combine(Path.GetTempPath(), "palpark-loan-" + Guid.NewGuid().ToString("N")[..8]);
        public ParkPaths Paths { get; }
        public Microsoft.Data.Sqlite.SqliteConnection Db { get; }
        public Park() { Directory.CreateDirectory(Dir); Paths = new ParkPaths(Path.Combine(Dir, "data")); Db = Engine.Db.Open(Paths); }
        public string Stage(string fixture) { var p = Path.Combine(Dir, Path.GetFileName(fixture)); File.Copy(fixture, p); return p; }
        public long Index(string savePath) => Census.IndexRegion(Db, SaveIO.Load(savePath)!);
        public void Dispose() { Db.Dispose(); try { Directory.Delete(Dir, true); } catch { } }
    }

    /// <summary>Deposit the first (or a specific-species) box mon of a save; returns its vault id.</summary>
    static string DepositFirst(Park park, string savePath, long regionId, ushort species = 0)
    {
        var sav = SaveIO.Load(savePath)!.Sav;
        int flat = Enumerable.Range(0, sav.BoxData.Count)
            .First(i => sav.BoxData[i].Species > 0 && (species == 0 || sav.BoxData[i].Species == species));
        Bank.Deposit(park.Db, park.Paths, regionId, flat / sav.BoxSlotCount, flat % sav.BoxSlotCount, dryRun: false);
        return (string)Db.Query(park.Db, "SELECT id FROM vault_mon ORDER BY updated_utc DESC, rowid DESC LIMIT 1")[0]["id"]!;
    }

    /// <summary>Find the traveler of a lease in the loan save and mutate it like gameplay would.</summary>
    static void PlayWithTraveler(Park park, long leaseId, Action<PKM> play)
    {
        var lease = Db.Query(park.Db, "SELECT * FROM lease WHERE id=$id", ("$id", leaseId))[0];
        var region = Db.Query(park.Db, "SELECT * FROM region WHERE id=$id", ("$id", lease["region_id"]))[0];
        var loaded = SaveIO.Load((string)region["source_path"]!)!;
        var key = (string)lease["projection_pkey"]!;
        int flat = Enumerable.Range(0, loaded.Sav.BoxData.Count).First(i =>
        {
            var p = loaded.Sav.BoxData[i];
            return p.Species > 0 && Bank.PresenceKeyOf(p) == key;
        });
        var pk = loaded.Sav.BoxData[flat].Clone();
        play(pk);
        pk.RefreshChecksum();
        loaded.Sav.SetBoxSlotAtIndex(pk, flat);
        SaveIO.WriteBack(park.Paths, loaded, "test_gameplay", _ => true);
    }

    static Dictionary<string, object?> VaultRow(Park park, string vaultId) =>
        Db.Query(park.Db, "SELECT * FROM vault_mon WHERE id=$id", ("$id", vaultId))[0];
    static Dictionary<string, object?> LeaseRow(Park park, long leaseId) =>
        Db.Query(park.Db, "SELECT * FROM lease WHERE id=$id", ("$id", leaseId))[0];
    static long LastLeaseId(Park park) => (long)Db.Scalar(park.Db, "SELECT MAX(id) FROM lease")!;

    // ---------------------------------------------------------------- tests

    [Fact]
    public void Return_PacksSuitcase_ItemAndMoves_NotSilentlyDropped()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version");
        if (crystal is null || emerald is null) return; // skip

        using var park = new Park();
        var src = park.Stage(crystal); var dst = park.Stage(emerald);
        var srcId = park.Index(src); var dstId = park.Index(dst);
        var vaultId = DepositFirst(park, src, srcId);
        Loans.Loan(park.Db, park.Paths, vaultId, dstId, new LoanTerms(), dryRun: false);
        var leaseId = LastLeaseId(park);

        // Gameplay: the traveler picks up an item and learns a move it wasn't sent with.
        PlayWithTraveler(park, leaseId, pk =>
        {
            pk.HeldItem = 1;
            Span<ushort> m = stackalloc ushort[4];
            pk.GetMoves(m);
            m[3] = 90; // Fissure -- distinctive enough to never be in the sent moveset
            pk.SetMoves(m);
        });

        var ret = Loans.Return(park.Db, park.Paths, leaseId, dryRun: false);
        Assert.Contains("suitcase", ret.Summary); // homecoming report tells the story (ledger doctrine)

        var rows = Db.Query(park.Db,
            "SELECT * FROM suitcase WHERE vault_mon_id=$v AND lease_id=$l", ("$v", vaultId), ("$l", leaseId));
        Assert.Contains(rows, r => (string)r["category"]! == "item");
        Assert.Contains(rows, r => (string)r["category"]! == "moves"
            && ((string)r["payload_json"]!).Contains("90"));
        Assert.All(rows, r => Assert.Equal("PACKED", (string)r["state"]!));
        Assert.All(rows, r => Assert.Equal("", (string)r["src_rom_status"]!)); // clean loan region
    }

    [Fact]
    public void Deposit_ReturningEmigrant_AdoptsLivedRecord_ShelvesEveryEra()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version");
        if (crystal is null || emerald is null) return; // skip

        using var park = new Park();
        var src = park.Stage(emerald); var dst = park.Stage(crystal);
        var srcId = park.Index(src); var dstId = park.Index(dst);
        if (!SaveIO.Load(src)!.Sav.BoxData.Any(p => p.Species == 60)) return; // needs a cross-era species

        // Canon is a pk3 Poliwag. Withdraw = EMIGRATE: a pk2 embodiment now lives in Crystal.
        var vaultId = DepositFirst(park, src, srcId, species: 60);
        Assert.Equal("pk3", (string)VaultRow(park, vaultId)["format"]!);
        var occupied = SaveIO.Load(dst)!.Sav.BoxData.Select(p => (int)p.Species).ToArray();
        Bank.Withdraw(park.Db, park.Paths, vaultId, dstId, dryRun: false);

        // Deposit back from the Gen 2 world: the lived embodiment becomes the ACTIVE record
        // (the mon is an entity; the pill shows the era it lives as) and NOTHING is lost --
        // the Gen 3 record stays on the shelf next to the new Gen 2 one.
        var sav2 = SaveIO.Load(dst)!.Sav;
        int flat = Enumerable.Range(0, sav2.BoxData.Count)
            .First(i => occupied[i] == 0 && sav2.BoxData[i].Species > 0);
        var dep = Bank.Deposit(park.Db, park.Paths, dstId,
            flat / sav2.BoxSlotCount, flat % sav2.BoxSlotCount, dryRun: false);
        Assert.Contains("record is kept", dep.Summary);
        Assert.Contains("Gen III", dep.Summary);       // ledger copy speaks eras, not pk-codes
        Assert.Contains("returning traveler", dep.Summary);
        var row = VaultRow(park, vaultId);
        Assert.Equal("pk2", (string)row["format"]!);   // it lives as its Crystal self now
        Assert.Equal("BANKED", (string)row["state"]!);
        var shelf = Db.Query(park.Db,
            "SELECT format FROM vault_record WHERE vault_mon_id=$v", ("$v", vaultId))
            .Select(r => (string)r["format"]!).ToHashSet();
        Assert.Contains("pk3", shelf);                 // the original is preserved forever
        Assert.Contains("pk2", shelf);
    }

    [Fact]
    public void Loan_RoundTrip_GainsMergeHome_CanonFormatPreserved()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version");
        if (crystal is null || emerald is null) return; // skip

        using var park = new Park();
        var src = park.Stage(crystal); var dst = park.Stage(emerald);
        var srcId = park.Index(src); var dstId = park.Index(dst);

        var vaultId = DepositFirst(park, src, srcId);
        var canonBefore = VaultRow(park, vaultId);
        var levelBefore = (long)canonBefore["level"]!;

        var loan = Loans.Loan(park.Db, park.Paths, vaultId, dstId, new LoanTerms(), dryRun: false);
        Assert.Equal("ON_LOAN", (string)VaultRow(park, vaultId)["state"]!);
        var leaseId = LastLeaseId(park);
        Assert.Equal("ACTIVE", (string)LeaseRow(park, leaseId)["state"]!);

        // Gameplay: the traveler levels up and bonds.
        PlayWithTraveler(park, leaseId, pk =>
        {
            pk.CurrentLevel = (byte)Math.Min(100, pk.CurrentLevel + 3);
            if (pk.Format >= 2) pk.CurrentFriendship = (byte)Math.Min(255, pk.CurrentFriendship + 50);
        });

        var ret = Loans.Return(park.Db, park.Paths, leaseId, dryRun: false);
        Assert.Contains("HOMECOMING", ret.Summary);
        Assert.Contains("gained on loan", ret.Summary);

        var canonAfter = VaultRow(park, vaultId);
        Assert.Equal("BANKED", (string)canonAfter["state"]!);
        Assert.Equal("RETURNED", (string)LeaseRow(park, leaseId)["state"]!);
        Assert.Equal(levelBefore + 3, (long)canonAfter["level"]!);           // real gains only (delta vs projection)
        Assert.Equal(canonBefore["format"], canonAfter["format"]);           // canon format never degrades
        Assert.DoesNotContain(SaveIO.Load(dst)!.Sav.BoxData, p =>            // traveler removed
            p.Species > 0 && p.Species == (ushort)(long)canonBefore["species"]!);

        // Regression (found live on device): the homecoming-rewritten canon blob must still be
        // withdrawable - Gen 1/2 byte-shas drift when the blob is rewritten, presence keys don't.
        var wd = Bank.Withdraw(park.Db, park.Paths, vaultId, srcId, dryRun: false);
        Assert.Contains("withdraw", wd.Summary);
        Assert.Equal("WITHDRAWN", (string)VaultRow(park, vaultId)["state"]!);
        Assert.Contains(SaveIO.Load(src)!.Sav.BoxData, p => p.Species == (ushort)(long)canonBefore["species"]!);
    }

    [Fact]
    public void Loan_LevelCap_NeverLowersCanon()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version");
        if (crystal is null || emerald is null) return;

        using var park = new Park();
        var src = park.Stage(crystal); var dst = park.Stage(emerald);
        var srcId = park.Index(src); var dstId = park.Index(dst);
        var vaultId = DepositFirst(park, src, srcId);
        var levelBefore = (long)VaultRow(park, vaultId)["level"]!;
        if (levelBefore < 3) return; // nothing to cap

        int cap = (int)levelBefore - 1;
        try
        {
            var loan = Loans.Loan(park.Db, park.Paths, vaultId, dstId,
                new LoanTerms { LevelCap = cap }, dryRun: false);
            var leaseId = LastLeaseId(park);
            var ret = Loans.Return(park.Db, park.Paths, leaseId, dryRun: false);
            // Homecoming takes max(canon, returned): a capped trip can never lower canon.
            Assert.Equal(levelBefore, (long)VaultRow(park, vaultId)["level"]!);
            Assert.Equal("BANKED", (string)VaultRow(park, vaultId)["state"]!);
        }
        catch (InvalidOperationException ex)
        {
            // Era's minimum legal encounter may sit above the cap - blocking is the other legal outcome.
            Assert.Contains("customs blocked", ex.Message);
            Assert.Equal("BANKED", (string)VaultRow(park, vaultId)["state"]!); // nothing left half-done
        }
    }

    [Fact]
    public void Return_TravelerMissing_MarksLost_WriteOffUnlocksCanon()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version");
        if (crystal is null || emerald is null) return;

        using var park = new Park();
        var src = park.Stage(crystal); var dst = park.Stage(emerald);
        var srcId = park.Index(src); var dstId = park.Index(dst);
        var vaultId = DepositFirst(park, src, srcId);
        Loans.Loan(park.Db, park.Paths, vaultId, dstId, new LoanTerms(), dryRun: false);
        var leaseId = LastLeaseId(park);

        // Catastrophe: the mon is released in-game (slot zeroed behind the bank's back).
        PlayWithTraveler(park, leaseId, pk => pk.Species = 0);

        var ret = Loans.Return(park.Db, park.Paths, leaseId, dryRun: false);
        Assert.Contains("LOST", ret.Summary);
        Assert.Equal("LOST", (string)LeaseRow(park, leaseId)["state"]!);
        Assert.Equal("ON_LOAN", (string)VaultRow(park, vaultId)["state"]!); // canon still locked

        var off = Loans.WriteOff(park.Db, leaseId);
        Assert.Contains("no-dupe exception", off.Summary);
        Assert.Equal("WRITTEN_OFF", (string)LeaseRow(park, leaseId)["state"]!);
        Assert.Equal("BANKED", (string)VaultRow(park, vaultId)["state"]!);   // unlocked again
    }

    /// <summary>Emerald's fixture boxes are empty; a real crystal->emerald Transfer seeds a
    /// legal PK3 resident (and leaves its vault row WITHDRAWN at emerald). Returns (vaultId, flat).</summary>
    static (string vaultId, int flat) SeedEmeraldResident(Park park, string src, string dst, long srcId, long dstId)
    {
        Bank.Transfer(park.Db, park.Paths, srcId, 0, 0, dstId, dryRun: false);
        var vaultId = (string)Db.Query(park.Db, "SELECT id FROM vault_mon")[0]["id"]!;
        var sav = SaveIO.Load(dst)!.Sav;
        int flat = Enumerable.Range(0, sav.BoxData.Count).First(i => sav.BoxData[i].Species > 0);
        return (vaultId, flat);
    }

    [Fact]
    public void EchoSweep_CatchesStaleSaveStateResurrection_DissolveClearsIt()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version");
        if (crystal is null || emerald is null) return;

        using var park = new Park();
        var src = park.Stage(crystal); var dst = park.Stage(emerald);
        var srcId = park.Index(src); var dstId = park.Index(dst);
        var (vaultId, flat) = SeedEmeraldResident(park, src, dst, srcId, dstId);
        var sav = SaveIO.Load(dst)!.Sav;

        var preDeposit = File.ReadAllBytes(dst); // "save-state" taken before the deposit
        Bank.Deposit(park.Db, park.Paths, dstId, flat / sav.BoxSlotCount, flat % sav.BoxSlotCount, dryRun: false);
        Assert.Equal("BANKED", (string)VaultRow(park, vaultId)["state"]!);
        Assert.Empty(Loans.EchoSweep(park.Db));

        // The player loads the old save-state: the banked mon is resident again.
        File.WriteAllBytes(dst, preDeposit);
        park.Index(dst);

        var echoes = Loans.EchoSweep(park.Db);
        var echo = Assert.Single(echoes, e => e.VaultId == vaultId);
        Assert.Contains("BANKED", echo.Why);

        var res = Loans.Dissolve(park.Db, park.Paths, echo.RegionId, (int)echo.Box, (int)echo.Slot);
        Assert.Contains("echo dissolved", res.Summary);
        Assert.Empty(Loans.EchoSweep(park.Db));
    }

    [Fact]
    public void Dissolve_RefusesLegitimateResident()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version");
        if (crystal is null || emerald is null) return;

        using var park = new Park();
        var src = park.Stage(crystal); var dst = park.Stage(emerald);
        var srcId = park.Index(src); var dstId = park.Index(dst);
        // A WITHDRAWN mon living at its withdrawal home is exactly where canon says it is.
        var (_, flat) = SeedEmeraldResident(park, src, dst, srcId, dstId);
        var sav = SaveIO.Load(dst)!.Sav;

        var ex = Assert.Throws<InvalidOperationException>(() =>
            Loans.Dissolve(park.Db, park.Paths, dstId, flat / sav.BoxSlotCount, flat % sav.BoxSlotCount));
        Assert.Contains("not a quarantined echo", ex.Message);
    }

    [Fact]
    public void Deposit_ActiveLeaseTraveler_IsRefusedTowardHomecoming()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version");
        if (crystal is null || emerald is null) return;

        using var park = new Park();
        var src = park.Stage(crystal); var dst = park.Stage(emerald);
        var srcId = park.Index(src); var dstId = park.Index(dst);
        var (vaultId, flat) = SeedEmeraldResident(park, src, dst, srcId, dstId);
        var sav = SaveIO.Load(dst)!.Sav;
        Bank.Deposit(park.Db, park.Paths, dstId, flat / sav.BoxSlotCount, flat % sav.BoxSlotCount, dryRun: false);

        // Loan it right back into its own save (a legal projection - e.g. a capped nuzlocke run).
        Loans.Loan(park.Db, park.Paths, vaultId, dstId, new LoanTerms(), dryRun: false);
        var leaseId = LastLeaseId(park);

        var rm = Db.Query(park.Db, """
            SELECT rm.box, rm.slot FROM region_mon rm JOIN lease l ON l.projection_fp = rm.fp
            WHERE l.id=$id AND rm.region_id=$r
            """, ("$id", leaseId), ("$r", dstId))[0];

        var ex = Assert.Throws<InvalidOperationException>(() =>
            Bank.Deposit(park.Db, park.Paths, dstId, (int)(long)rm["box"]!, (int)(long)rm["slot"]!, dryRun: false));
        Assert.Contains($"lease #{leaseId}", ex.Message);
        Assert.Contains("return", ex.Message);
    }

    [Fact]
    public void Withdraw_ThenRedeposit_ReusesTheVaultRow()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version");
        if (crystal is null || emerald is null) return;

        using var park = new Park();
        var src = park.Stage(crystal); var dst = park.Stage(emerald);
        var srcId = park.Index(src); var dstId = park.Index(dst);
        // Transfer = deposit + customs-withdraw: the mon now lives in emerald as a PK3,
        // its vault row WITHDRAWN, its as-withdrawn fingerprint on record.
        var (vaultId, flat) = SeedEmeraldResident(park, src, dst, srcId, dstId);
        Assert.Equal("WITHDRAWN", (string)VaultRow(park, vaultId)["state"]!);
        var sav = SaveIO.Load(dst)!.Sav;

        // Re-deposit the same mon: the fingerprint table recognizes it - one identity, one row.
        var res = Bank.Deposit(park.Db, park.Paths, dstId, flat / sav.BoxSlotCount, flat % sav.BoxSlotCount, dryRun: false);

        Assert.Contains("returning traveler", res.Summary);
        Assert.Equal("BANKED", (string)VaultRow(park, vaultId)["state"]!);
        Assert.Equal(1L, (long)Db.Scalar(park.Db, "SELECT COUNT(*) FROM vault_mon")!); // no second identity
    }

    [Fact]
    public void Homecoming_EvolutionOnLoan_CanonAdvances()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version");
        if (crystal is null || emerald is null) return;

        using var park = new Park();
        var src = park.Stage(crystal); var dst = park.Stage(emerald);
        var srcId = park.Index(src); var dstId = park.Index(dst);

        // Needs a POLIWAG (evolves to POLIWHIRL at 25 - both exist in Gen 2); skip without one.
        var srcSav = SaveIO.Load(src)!.Sav;
        if (!srcSav.BoxData.Any(p => p.Species == 60)) return;

        var vaultId = DepositFirst(park, src, srcId, species: 60);
        Loans.Loan(park.Db, park.Paths, vaultId, dstId, new LoanTerms(), dryRun: false);
        var leaseId = LastLeaseId(park);

        // Gameplay: it grinds past 25 and evolves.
        PlayWithTraveler(park, leaseId, pk =>
        {
            pk.CurrentLevel = Math.Max((byte)26, pk.CurrentLevel);
            pk.Species = 61; // Poliwhirl
        });

        var ret = Loans.Return(park.Db, park.Paths, leaseId, dryRun: false);
        Assert.Contains("evolution", ret.Summary);

        var canon = VaultRow(park, vaultId);
        Assert.Equal(61L, (long)canon["species"]!);
        Assert.Equal("pk2", (string)canon["format"]!);   // Poliwhirl exists in Gen 2: still home
        Assert.Equal("BANKED", (string)canon["state"]!);
    }

    [Fact]
    public void TradeEvoKnob_SpeciesWithoutPlainTradeEvo_NotesAndProceeds()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version");
        if (crystal is null || emerald is null) return;

        using var park = new Park();
        var src = park.Stage(crystal); var dst = park.Stage(emerald);
        var srcId = park.Index(src); var dstId = park.Index(dst);
        var vaultId = DepositFirst(park, src, srcId);
        var speciesBefore = (long)VaultRow(park, vaultId)["species"]!;
        if (speciesBefore is 64 or 67 or 75 or 93) return; // would actually evolve - not this test

        var loan = Loans.Loan(park.Db, park.Paths, vaultId, dstId, new LoanTerms { TradeEvo = true }, dryRun: false);
        Assert.Contains("no plain trade evolution", loan.Summary);

        var ret = Loans.Return(park.Db, park.Paths, LastLeaseId(park), dryRun: false);
        Assert.Equal(speciesBefore, (long)VaultRow(park, vaultId)["species"]!);
    }
    [Fact]
    public void Loan_DryRun_CarriesStructuredDeclaration()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version");
        if (crystal is null || emerald is null) return; // skip

        using var park = new Park();
        var src = park.Stage(crystal); var dst = park.Stage(emerald);
        var srcId = park.Index(src); var dstId = park.Index(dst);
        var vaultId = DepositFirst(park, src, srcId);

        var dry = Loans.Loan(park.Db, park.Paths, vaultId, dstId,
            new LoanTerms { LevelCap = 10 }, dryRun: true);

        // D2: the structured CustomsDecl rides the OpResult so the deck's declaration
        // screen can render sections + verdict instead of parsing the flat string.
        Assert.NotNull(dry.Decl);
        Assert.True(dry.Decl!.Eligible);
        Assert.True(dry.Decl.Legal);
        Assert.False(string.IsNullOrEmpty(dry.Decl.SourceDesc));
        Assert.False(string.IsNullOrEmpty(dry.Decl.TargetDesc));
        Assert.True(dry.Decl.Carries.Count + dry.Decl.HeldAtBorder.Count + dry.Decl.Effects.Count > 0);
        Assert.Equal("BANKED", (string)VaultRow(park, vaultId)["state"]!);   // dry stayed dry
    }
}
