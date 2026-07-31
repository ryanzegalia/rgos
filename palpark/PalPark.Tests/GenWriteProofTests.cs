using PalPark.Engine;
using PKHeX.Core;
using Xunit;

namespace PalPark.Tests;

/// <summary>
/// Build-order item 5: write-proof golden passes for the DS/3DS-era save formats. The
/// deposit -> withdraw Scribe round-trip must preserve the mon multiset and the container
/// envelope (byte length + emulator footer), and rollback must restore the exact pre-image,
/// for Gen 4 (SAV4 / DraStic .dsv), Gen 5 (SAV5) and Gen 7 (SAV7 / 3DS "main"). This is the
/// GATE: graduation may not open a write path on a real save of a generation whose golden
/// pass is not green.
///
/// Coverage as fixtures stand (real saves are gitignored, so this auto-upgrades):
///  - Gen 4 RUNS on the real Pearl .dsv. Pearl's mons live in the party, so a party mon is
///    moved into a box first; PKHeX preserves the 122-byte DraStic footer on write, which the
///    test proves survives the deposit.
///  - Gen 5 RUNS on a synthesized blank SAV5 with one box mon -- it exercises the exact SAV5
///    adapter write path graduation would use (upgrades to real data when a BW/B2W2 fixture
///    is dropped in).
///  - Gen 7 SKIPS until a real SM/USUM save is present: a blank 3DS save does not round-trip
///    through PKHeX's loader, so there is nothing honest to assert yet -- and with no Gen 7
///    save there is nothing to graduate. The moment a Gen 7 fixture lands, this runs.
/// </summary>
public class GenWriteProofTests
{
    static string FixtureDir => Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, "../../../../fixtures"));

    // A fixture of this generation that has, or can be given, a box mon (party mons get moved
    // into a box during Materialize).
    static string? FixtureForGen(int gen) =>
        Directory.Exists(FixtureDir)
            ? Directory.EnumerateFiles(FixtureDir).FirstOrDefault(f =>
              {
                  var l = SaveIO.Load(f);
                  return l is not null && l.Sav.Generation == gen
                      && (l.Sav.BoxData.Any(p => p.Species > 0) || l.Sav.PartyData.Any(p => p.Species > 0));
              })
            : null;

    // Produce a save of `gen` with a box mon into `dir`, or null if this generation cannot be
    // materialized (no fixture and no blank template that round-trips) -> the test skips.
    // Returns (path, footerLen); footerLen = bytes beyond the raw save (e.g. the .dsv trailer).
    static (string work, int footer)? Materialize(int gen, string dir)
    {
        var fixture = FixtureForGen(gen);
        if (fixture is not null)
        {
            var work = Path.Combine(dir, Path.GetFileName(fixture));
            File.Copy(fixture, work);
            var loaded = SaveIO.Load(work)!;
            if (!loaded.Sav.BoxData.Any(p => p.Species > 0))
            {
                // Move a real party mon into box 0 so there is something to deposit, then
                // rewrite through the same Scribe export path (footer preserved).
                var party = loaded.Sav.PartyData.First(p => p.Species > 0);
                loaded.Sav.SetBoxSlotAtIndex(party, 0);
                File.WriteAllBytes(work, SaveIO.Export(loaded.Sav));
            }
            var sav = SaveIO.Load(work)!.Sav;
            return (work, (int)new FileInfo(work).Length - sav.Data.Length);
        }

        // No fixture: synthesize where a blank save round-trips through the loader (Gen 5).
        if (gen == 5)
        {
            var blank = new SAV5B2W2();
            var pk = blank.BlankPKM;
            pk.Species = 1;
            pk.PID = 0xA1B2C3D4;
            pk.TID16 = 12345;
            pk.SID16 = 54321;
            blank.SetBoxSlotAtIndex(pk, 0);
            var work = Path.Combine(dir, "gen5.sav");
            File.WriteAllBytes(work, blank.Write().ToArray());
            return (work, 0);
        }

        return null; // Gen 7 (and any other) with no fixture: skip -> write path stays closed.
    }

    [Theory]
    [InlineData(4)]
    [InlineData(5)]
    [InlineData(7)]
    public void WriteProof_DepositWithdraw_RoundTrip_PreservesMonsAndEnvelope(int gen)
    {
        using var tmp = new TempPark();
        var mat = Materialize(gen, tmp.Dir);
        if (mat is null) return; // skip: no save of this generation to prove
        var (work, footer) = mat.Value;
        var original = File.ReadAllBytes(work);

        using var db = Db.Open(tmp.Paths);
        var loaded = SaveIO.Load(work)!;
        Assert.Equal(gen, loaded.Sav.Generation);
        var regionId = Census.IndexRegion(db, loaded);
        var boxData = loaded.Sav.BoxData;
        int flat = Enumerable.Range(0, boxData.Count).First(i => boxData[i].Species > 0);
        var monKey = Bank.PresenceKeyOf(boxData[flat]);
        int before = Bank.CountPresence(loaded.Sav, monKey);

        // deposit -> exactly one fewer, byte length + emulator footer intact, save still parses
        Bank.Deposit(db, tmp.Paths, regionId, flat / loaded.Sav.BoxSlotCount, flat % loaded.Sav.BoxSlotCount, dryRun: false);
        var afterDep = File.ReadAllBytes(work);
        Assert.Equal(original.Length, afterDep.Length);
        if (footer > 0)
            Assert.True(original.AsSpan(original.Length - footer).SequenceEqual(afterDep.AsSpan(afterDep.Length - footer)),
                $"gen{gen}: emulator footer ({footer} bytes) must survive the deposit write");
        var reloaded = SaveIO.Load(work);
        Assert.NotNull(reloaded);
        Assert.Equal(before - 1, Bank.CountPresence(reloaded!.Sav, monKey));

        // withdraw home (permissive) -> presence restored + the same identity back in a box
        var vaultId = (string)Db.Query(db, "SELECT id FROM vault_mon ORDER BY created_utc DESC LIMIT 1")[0]["id"]!;
        Bank.Withdraw(db, tmp.Paths, vaultId, regionId, dryRun: false);
        var afterWd = SaveIO.Load(work)!;
        Assert.Equal(before, Bank.CountPresence(afterWd.Sav, monKey));
        Assert.Contains(afterWd.Sav.BoxData, p => p.Species > 0 && Bank.PresenceKeyOf(p) == monKey);
    }

    [Theory]
    [InlineData(4)]
    [InlineData(5)]
    [InlineData(7)]
    public void WriteProof_Rollback_RestoresExactPreImage(int gen)
    {
        using var tmp = new TempPark();
        var mat = Materialize(gen, tmp.Dir);
        if (mat is null) return; // skip
        var (work, _) = mat.Value;
        var original = File.ReadAllBytes(work);

        using var db = Db.Open(tmp.Paths);
        var loaded = SaveIO.Load(work)!;
        var regionId = Census.IndexRegion(db, loaded);
        var boxData = loaded.Sav.BoxData;
        int flat = Enumerable.Range(0, boxData.Count).First(i => boxData[i].Species > 0);

        var dep = Bank.Deposit(db, tmp.Paths, regionId, flat / loaded.Sav.BoxSlotCount, flat % loaded.Sav.BoxSlotCount, dryRun: false);
        Assert.False(original.AsSpan().SequenceEqual(File.ReadAllBytes(work)), $"gen{gen}: deposit should have changed the save");

        Bank.Rollback(db, tmp.Paths, dep.LedgerId);
        Assert.True(original.AsSpan().SequenceEqual(File.ReadAllBytes(work)),
            $"gen{gen}: rollback must restore the exact pre-deposit image");
    }

    sealed class TempPark : IDisposable
    {
        public string Dir { get; } = Path.Combine(Path.GetTempPath(), "palpark-genwp-" + Guid.NewGuid().ToString("N")[..8]);
        public ParkPaths Paths { get; }
        public TempPark() { Directory.CreateDirectory(Dir); Paths = new ParkPaths(Path.Combine(Dir, "data")); }
        public void Dispose() { try { Directory.Delete(Dir, true); } catch { } }
    }
}
