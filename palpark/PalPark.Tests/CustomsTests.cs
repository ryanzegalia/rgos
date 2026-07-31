using PalPark.Engine;
using PKHeX.Core;
using Xunit;

namespace PalPark.Tests;

/// <summary>
/// Customs engine coverage: eligibility gates, cross-generation crossings (both the
/// re-expression path and the official transfer chain), legality guarantees, and
/// end-to-end transfer integrity. Uses the same gitignored real-save fixtures.
/// </summary>
public class CustomsTests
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
    public void Gen2ToGen3_ReExpression_IsLegal()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version");
        if (crystal is null || emerald is null) return; // skip without fixtures

        var source = FirstBoxMon(crystal);
        Assert.NotNull(source);
        Assert.IsType<PK2>(source);
        var target = SaveIO.Load(emerald)!;

        var decl = Customs.Evaluate(source!, target.Sav, "E", sourceIsHack: false);

        Assert.True(decl.Eligible, decl.BlockReason);
        Assert.True(decl.Legal, string.Join("\n", decl.LegalityReport));
        Assert.NotNull(decl.Result);
        Assert.IsType<PK3>(decl.Result);
        Assert.Equal(source!.Species, decl.Result!.Species);
        // Law 4 double-check: the result independently passes a fresh legality analysis.
        Assert.True(new LegalityAnalysis(decl.Result!).Valid);
        // The declaration narrates the era translation.
        Assert.Contains(decl.Effects, e => e.Contains("nature", StringComparison.OrdinalIgnoreCase));
        Assert.Contains(decl.Effects, e => e.Contains("passport", StringComparison.OrdinalIgnoreCase));
    }

    [Fact]
    public void Gen3ToGen4_OfficialChain_IsLegal()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version"); var pearl = Fixture("Pearl Version");
        if (crystal is null || emerald is null || pearl is null) return;

        // Build the PK3 the same way a real crossing would, then send it up the official chain.
        var source = FirstBoxMon(crystal)!;
        var emeraldSav = SaveIO.Load(emerald)!.Sav;
        var pk3 = Customs.Evaluate(source, emeraldSav, "E", false).Result;
        Assert.NotNull(pk3);

        var pearlSav = SaveIO.Load(pearl)!.Sav;
        var decl = Customs.Evaluate(pk3!, pearlSav, "DP", false);

        Assert.True(decl.Eligible, decl.BlockReason);
        Assert.True(decl.Legal, string.Join("\n", decl.LegalityReport));
        Assert.IsType<PK4>(decl.Result);
        Assert.Contains(decl.Effects, e => e.Contains("official transfer path", StringComparison.OrdinalIgnoreCase));
        Assert.True(new LegalityAnalysis(decl.Result!).Valid);
    }

    [Fact]
    public void SpeciesBeyondEra_IsBlocked()
    {
        var emerald = Fixture("Emerald Version");
        if (emerald is null) return;
        var target = SaveIO.Load(emerald)!.Sav;

        var lucario = new PK4 { Species = 448, CurrentLevel = 30 }; // Gen 4 species, Gen 3 target
        var decl = Customs.Evaluate(lucario, target, "E", false);

        Assert.False(decl.Eligible);
        Assert.Contains("does not exist", decl.BlockReason);
    }

    [Fact]
    public void HackOrigin_CrossingCarriesDisclosure_AndIsLegalityGated()
    {
        var hack = Fixture("Crystal Clear"); var vanilla = Fixture("Crystal Version");
        if (hack is null || vanilla is null) return;

        var source = FirstBoxMon(hack);
        Assert.NotNull(source);
        var target = SaveIO.Load(vanilla)!.Sav;

        var decl = Customs.Evaluate(source!, target, "C", sourceIsHack: true);

        Assert.True(decl.Eligible, decl.BlockReason);
        if (decl.Legal)
        {
            Assert.Contains(decl.Effects, e => e.Contains("ROM hack", StringComparison.OrdinalIgnoreCase));
            Assert.True(new LegalityAnalysis(decl.Result!).Valid);
        }
        else
        {
            // Blocked-at-border is the acceptable other outcome; it must say why.
            Assert.NotEmpty(decl.LegalityReport);
        }
    }

    [Fact]
    public void HackDestination_WarnsButNeverBlocks()
    {
        var vanilla = Fixture("Crystal Version"); var hackTarget = Fixture("Crystal Clear");
        if (vanilla is null || hackTarget is null) return;

        var source = FirstBoxMon(vanilla);
        Assert.NotNull(source);
        var target = SaveIO.Load(hackTarget)!.Sav;

        var decl = Customs.Evaluate(source!, target, "C", sourceIsHack: false, destIsHack: true);

        Assert.True(decl.Eligible, decl.BlockReason);   // loose mode: warn, never block
        Assert.Contains(decl.Warnings, w => w.Contains("hack", StringComparison.OrdinalIgnoreCase));

        // and without the flag the warning is absent (vanilla destinations stay quiet)
        var quiet = Customs.Evaluate(source!, target, "C", sourceIsHack: false);
        Assert.Empty(quiet.Warnings);
    }

    [Fact]
    public void Transfer_EndToEnd_MovesAcrossGenerations_WithIntactCanon()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version");
        if (crystal is null || emerald is null) return;

        using var tmp = new TempPark();
        var srcPath = Path.Combine(tmp.Dir, "crystal.srm");
        var dstPath = Path.Combine(tmp.Dir, "emerald.srm");
        File.Copy(crystal, srcPath); File.Copy(emerald, dstPath);

        using var db = Db.Open(tmp.Paths);
        var srcId = Census.IndexRegion(db, SaveIO.Load(srcPath)!);
        var dstId = Census.IndexRegion(db, SaveIO.Load(dstPath)!);
        var sourceMon = FirstBoxMon(srcPath)!;
        var species = sourceMon.Species;

        var res = Bank.Transfer(db, tmp.Paths, srcId, 0, 0, dstId, dryRun: false);

        // Source lost exactly its mon; target gained a legal PK3 of the same species.
        Assert.DoesNotContain(SaveIO.Load(srcPath)!.Sav.BoxData, p => p.Species == species);
        var arrived = SaveIO.Load(dstPath)!.Sav.BoxData.FirstOrDefault(p => p.Species == species);
        Assert.NotNull(arrived);
        Assert.IsType<PK3>(arrived);
        Assert.True(new LegalityAnalysis(arrived!).Valid);

        // Canon never degrades: the vault still holds the original pk2 bytes.
        var vaultRow = Db.Query(db, "SELECT * FROM vault_mon ORDER BY created_utc DESC LIMIT 1")[0];
        Assert.Equal("pk2", (string)vaultRow["format"]!);
        var blob = BlobStore.GetBlob(tmp.Paths, (string)vaultRow["blob_sha"]!);
        var canonical = PokeList2.ReadFromSingle(blob);
        Assert.Equal(species, canonical.Species);
        Assert.Equal(sourceMon.CurrentLevel, canonical.CurrentLevel);

        // Ledger has the full audit trail.
        var ops = Db.Query(db, "SELECT op FROM ledger ORDER BY id").Select(r => (string)r["op"]!).ToList();
        Assert.Contains("deposit", ops);
        Assert.Contains("withdraw", ops);
    }

    [Fact]
    public void Transfer_DryRun_TouchesNothing()
    {
        var crystal = Fixture("Crystal Version"); var emerald = Fixture("Emerald Version");
        if (crystal is null || emerald is null) return;

        using var tmp = new TempPark();
        var srcPath = Path.Combine(tmp.Dir, "crystal.srm");
        var dstPath = Path.Combine(tmp.Dir, "emerald.srm");
        File.Copy(crystal, srcPath); File.Copy(emerald, dstPath);
        var srcBytes = File.ReadAllBytes(srcPath); var dstBytes = File.ReadAllBytes(dstPath);

        using var db = Db.Open(tmp.Paths);
        var srcId = Census.IndexRegion(db, SaveIO.Load(srcPath)!);
        var dstId = Census.IndexRegion(db, SaveIO.Load(dstPath)!);

        var res = Bank.Transfer(db, tmp.Paths, srcId, 0, 0, dstId, dryRun: true);

        Assert.Contains("CUSTOMS DECLARATION", res.Summary);
        Assert.True(srcBytes.AsSpan().SequenceEqual(File.ReadAllBytes(srcPath)));
        Assert.True(dstBytes.AsSpan().SequenceEqual(File.ReadAllBytes(dstPath)));
        Assert.Empty(Db.Query(db, "SELECT * FROM vault_mon"));
    }

    sealed class TempPark : IDisposable
    {
        public string Dir { get; } = Path.Combine(Path.GetTempPath(), "palpark-customs-" + Guid.NewGuid().ToString("N")[..8]);
        public ParkPaths Paths { get; }
        public TempPark() { Directory.CreateDirectory(Dir); Paths = new ParkPaths(Path.Combine(Dir, "data")); }
        public void Dispose() { try { Directory.Delete(Dir, true); } catch { } }
    }
}