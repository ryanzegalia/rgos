using PalPark.Engine;
using PKHeX.Core;
using Xunit;

namespace PalPark.Tests;

/// <summary>
/// Per-generation-pair crossing coverage (design Appendix I). Each test pins one crossing
/// class to a real fixture: official upward chains into Gen 6, re-expression into eras the
/// engine had never minted for (SAV4 target), and the Gen 6 write path (deposit/withdraw/
/// rollback on the real Alpha Sapphire `main`). Fixtures are gitignored real saves; tests
/// skip when absent.
/// </summary>
public class CrossingTests
{
    static string FixtureDir => Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, "../../../../fixtures"));
    static string? Fixture(string contains) =>
        Directory.Exists(FixtureDir)
            ? Directory.EnumerateFiles(FixtureDir).FirstOrDefault(f => Path.GetFileName(f).Contains(contains, StringComparison.OrdinalIgnoreCase))
            : null;

    static PKM? FirstBoxMon(string path)
    {
        var l = SaveIO.Load(path);
        return l?.Sav.BoxData.FirstOrDefault(p => p.Species > 0);
    }

    [Fact]
    public void Gen2ToGen4_ReExpression_IsLegal()
    {
        // First ReExpress against a SAV4 target ever ran on device 2026-07-07 and threw
        // ArgumentOutOfRange(Parameter 'Version') -- SAV4.Version is a composite lump.
        var crystal = Fixture("Crystal Version"); var pearl = Fixture("Pearl Version");
        if (crystal is null || pearl is null) return;

        var source = FirstBoxMon(crystal);
        Assert.NotNull(source);
        Assert.IsType<PK2>(source);
        var target = SaveIO.Load(pearl)!;

        var decl = Customs.Evaluate(source!, target.Sav, "DP", sourceIsHack: false);

        Assert.True(decl.Eligible, decl.BlockReason);
        Assert.True(decl.Legal, string.Join("\n", decl.LegalityReport));
        Assert.IsType<PK4>(decl.Result);
        Assert.Equal(source!.Species, decl.Result!.Species);
        Assert.True(new LegalityAnalysis(decl.Result!).Valid);
        Assert.Contains(decl.Effects, e => e.Contains("passport", StringComparison.OrdinalIgnoreCase));
    }

    [Fact]
    public void Gen4ToGen6_OfficialChain_IsLegal()
    {
        // Upward rental into Alpha Sapphire: PK4 -> PK5 -> PK6 (Poke Transfer + Transporter).
        var crystal = Fixture("Crystal Version"); var pearl = Fixture("Pearl Version");
        if (crystal is null || pearl is null) return;
        var asMain = Fixture("main");
        if (asMain is null) return;

        var pearlSav = SaveIO.Load(pearl)!.Sav;
        var pk4 = Customs.Evaluate(FirstBoxMon(crystal)!, pearlSav, "DP", false).Result;
        Assert.NotNull(pk4);

        var asSav = SaveIO.Load(asMain)!.Sav;
        Assert.IsType<SAV6AO>(asSav);
        var decl = Customs.Evaluate(pk4!, asSav, "AS", false);

        Assert.True(decl.Eligible, decl.BlockReason);
        Assert.True(decl.Legal, string.Join("\n", decl.LegalityReport));
        Assert.IsType<PK6>(decl.Result);
        Assert.Contains(decl.Effects, e => e.Contains("official transfer path", StringComparison.OrdinalIgnoreCase));
        Assert.True(new LegalityAnalysis(decl.Result!).Valid);
    }

    [Fact]
    public void Gen6ToGen3_ReExpression_IsLegal()
    {
        // Downward rental: an AS-born mon re-expressed into the Emerald era.
        var asMain = Fixture("main"); var emerald = Fixture("Emerald Version");
        if (asMain is null || emerald is null) return;

        var asSav = SaveIO.Load(asMain)!.Sav;
        var emeraldSav = SaveIO.Load(emerald)!.Sav;
        // Pick a box mon that exists in the Gen 3 dex so eligibility isn't the variable under test.
        var source = asSav.BoxData.FirstOrDefault(p => p.Species > 0 && p.Species <= emeraldSav.MaxSpeciesID
                                                       && emeraldSav.Personal.IsSpeciesInGame(p.Species));
        Assert.NotNull(source);

        var decl = Customs.Evaluate(source!, emeraldSav, "E", sourceIsHack: false);

        Assert.True(decl.Eligible, decl.BlockReason);
        Assert.True(decl.Legal, string.Join("\n", decl.LegalityReport));
        Assert.IsType<PK3>(decl.Result);
        Assert.Equal(source!.Species, decl.Result!.Species);
        Assert.True(new LegalityAnalysis(decl.Result!).Valid);
    }

    [Fact]
    public void Sav6_DepositWithdraw_RoundTrip_PresenceRestored()
    {
        var asMain = Fixture("main");
        if (asMain is null) return;

        using var tmp = new TempPark();
        var work = Path.Combine(tmp.Dir, "main");
        File.Copy(asMain, work);

        using var db = Db.Open(tmp.Paths);
        var loaded = SaveIO.Load(work)!;
        Assert.IsType<SAV6AO>(loaded.Sav);
        var regionId = Census.IndexRegion(db, loaded);

        var boxData = loaded.Sav.BoxData;
        int flat = Enumerable.Range(0, boxData.Count).First(i => boxData[i].Species > 0);
        int box = flat / loaded.Sav.BoxSlotCount, slot = flat % loaded.Sav.BoxSlotCount;
        var monKey = Bank.PresenceKeyOf(boxData[flat]);
        int countBefore = Bank.CountPresence(loaded.Sav, monKey);

        Bank.Deposit(db, tmp.Paths, regionId, box, slot, dryRun: false);
        var afterDeposit = SaveIO.Load(work)!;
        Assert.Equal(countBefore - 1, Bank.CountPresence(afterDeposit.Sav, monKey));

        var vaultId = (string)Db.Query(db, "SELECT id FROM vault_mon ORDER BY created_utc DESC LIMIT 1")[0]["id"]!;
        Bank.Withdraw(db, tmp.Paths, vaultId, regionId, dryRun: false);
        var afterWithdraw = SaveIO.Load(work)!;
        Assert.Equal(countBefore, Bank.CountPresence(afterWithdraw.Sav, monKey));
    }

    [Fact]
    public void Sav6_Rollback_RestoresExactPreImage()
    {
        var asMain = Fixture("main");
        if (asMain is null) return;

        using var tmp = new TempPark();
        var work = Path.Combine(tmp.Dir, "main");
        File.Copy(asMain, work);
        var original = File.ReadAllBytes(work);

        using var db = Db.Open(tmp.Paths);
        var regionId = Census.IndexRegion(db, SaveIO.Load(work)!);
        var loaded = SaveIO.Load(work)!;
        var boxData = loaded.Sav.BoxData;
        int flat = Enumerable.Range(0, boxData.Count).First(i => boxData[i].Species > 0);
        Bank.Deposit(db, tmp.Paths, regionId, flat / loaded.Sav.BoxSlotCount, flat % loaded.Sav.BoxSlotCount, dryRun: false);
        Assert.False(original.AsSpan().SequenceEqual(File.ReadAllBytes(work)));

        var ledgerId = Convert.ToInt64(Db.Query(db,
            "SELECT id FROM ledger WHERE op='deposit' ORDER BY id DESC LIMIT 1")[0]["id"]);
        Bank.Rollback(db, tmp.Paths, ledgerId);

        Assert.True(original.AsSpan().SequenceEqual(File.ReadAllBytes(work)),
            "rollback must restore the exact pre-deposit image of the Gen 6 save");
    }

    sealed class TempPark : IDisposable
    {
        public string Dir { get; } = Path.Combine(Path.GetTempPath(), "palpark-crossing-" + Guid.NewGuid().ToString("N")[..8]);
        public ParkPaths Paths { get; }
        public TempPark() { Directory.CreateDirectory(Dir); Paths = new ParkPaths(Path.Combine(Dir, "data")); }
        public void Dispose() { try { Directory.Delete(Dir, true); } catch { } }
    }
}
