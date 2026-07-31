// palpark-probe -- P0 feasibility spike for Pal Park (rgOS on-device Pokemon bank).
// Walks save dirs, identifies Pokemon saves via PKHeX, counts mons, runs legality
// analysis, and reports timing + memory so we can judge PKHeX-on-handheld viability.
//
// Usage: palpark-probe <dir> [<dir> ...]

using System.Diagnostics;
using PKHeX.Core;

var swTotal = Stopwatch.StartNew();
var roots = args.Length > 0 ? args : new[] { "/storage/roms/savestates", "/storage/roms/nds" };
string[] exts = { ".srm", ".sav", ".dsv", ".gci", ".bnk" };

int filesSeen = 0, savesFound = 0, monsTotal = 0, legalChecked = 0, legalValid = 0;
long legalityMs = 0;

Console.WriteLine($"palpark-probe | PKHeX.Core | roots: {string.Join(", ", roots)}");
Console.WriteLine(new string('-', 100));

foreach (var root in roots)
{
    if (!Directory.Exists(root)) { Console.WriteLine($"!! missing root: {root}"); continue; }
    IEnumerable<string> files;
    try { files = Directory.EnumerateFiles(root, "*", SearchOption.AllDirectories); }
    catch (Exception ex) { Console.WriteLine($"!! walk failed {root}: {ex.Message}"); continue; }

    foreach (var path in files)
    {
        var name = Path.GetFileName(path);
        if (name.Contains(".sync-conflict-", StringComparison.OrdinalIgnoreCase)) continue;
        if (!exts.Contains(Path.GetExtension(path).ToLowerInvariant()) && name != "main") continue;

        FileInfo fi = new(path);
        if (fi.Length is < 8 * 1024 or > 6 * 1024 * 1024) continue;
        filesSeen++;

        byte[] data;
        try { data = File.ReadAllBytes(path); }
        catch (Exception ex) { Console.WriteLine($"!! read failed {name}: {ex.Message}"); continue; }

        var swFile = Stopwatch.StartNew();
        SaveFile? sav = null;
        try { sav = SaveUtil.GetSaveFile(data, path); }
        catch (Exception ex) { Console.WriteLine($"!! parse threw {name}: {ex.Message}"); }
        if (sav is null) continue;

        savesFound++;
        int mons = 0;
        var monList = new List<PKM>();
        try
        {
            foreach (var pk in sav.BoxData) if (pk.Species > 0) { mons++; monList.Add(pk); }
            if (sav.HasParty)
                foreach (var pk in sav.PartyData) if (pk.Species > 0) { mons++; monList.Add(pk); }
        }
        catch (Exception ex) { Console.WriteLine($"!! box read failed {name}: {ex.Message}"); }
        monsTotal += mons;

        // Legality pass over every mon in this save (the expensive part we're here to time).
        var swLegal = Stopwatch.StartNew();
        int valid = 0, checkedHere = 0;
        foreach (var pk in monList)
        {
            try
            {
                var la = new LegalityAnalysis(pk);
                checkedHere++;
                if (la.Valid) valid++;
            }
            catch { /* legality crash on odd data = finding, not fatal */ }
        }
        swLegal.Stop();
        legalityMs += swLegal.ElapsedMilliseconds;
        legalChecked += checkedHere;
        legalValid += valid;

        Console.WriteLine(
            $"{sav.Version,-10} | {Trunc(name, 44),-44} | OT {sav.OT,-8} | mons {mons,4} | " +
            $"legal {valid}/{checkedHere} | parse+scan {swFile.ElapsedMilliseconds,4}ms (legality {swLegal.ElapsedMilliseconds}ms)");
    }
}

swTotal.Stop();
Console.WriteLine(new string('-', 100));
Console.WriteLine($"files gated: {filesSeen} | pokemon saves: {savesFound} | mons: {monsTotal} | " +
                  $"legality valid: {legalValid}/{legalChecked}");
Console.WriteLine($"total wall: {swTotal.ElapsedMilliseconds}ms (legality total: {legalityMs}ms)");
Console.WriteLine($"gc heap: {GC.GetTotalMemory(false) / (1024 * 1024)}MB | rss: {ReadRssMb()}");

static string Trunc(string s, int n) => s.Length <= n ? s : s[..(n - 1)] + "~";

static string ReadRssMb()
{
    try
    {
        foreach (var line in File.ReadLines("/proc/self/status"))
            if (line.StartsWith("VmRSS:"))
                return $"{long.Parse(line.Split(':')[1].Trim().Split(' ')[0]) / 1024}MB";
    }
    catch { }
    return "n/a (not linux)";
}
