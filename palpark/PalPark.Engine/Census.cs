using Microsoft.Data.Sqlite;
using PKHeX.Core;

namespace PalPark.Engine;

/// <summary>Scan save roots, register regions (save files), and index their mons.</summary>
public static class Census
{
    /// <summary>Sandbox saves are disposable test copies under the sandbox prefix. Once a
    /// copy diverges from its real twin the byte-identical dedupe stops collapsing them, so
    /// the API stamps this on every region and the deck badges it -- a sandbox save must
    /// never be mistakable for the real save it was cloned from.</summary>
    public static bool IsSandbox(string path) =>
        path.Replace('\\', '/').StartsWith("/storage/palpark-sandbox/", StringComparison.Ordinal);

    /// <summary>Locked-by-default policy for newly-censused saves: only the sandbox is
    /// born writable (design "super careful with real saves"). Static hook = test seam.</summary>
    public static Func<string, bool> DefaultWritable = IsSandbox;

    /// <summary>ROM legitimacy for the save's companion rom. "(Hack)" filenames are always
    /// 'hack'; otherwise consult rom-verified.json (hash-vs-signature-DB sweep baked by
    /// tools -- 'verified' = byte-identical known dump, 'modified' = hash unknown to the
    /// signature DB), '' = no verdict (e.g. installed 3DS titles have no rom file).</summary>
    public static string RomStatusOf(string path)
    {
        if (path.Contains("(Hack)", StringComparison.OrdinalIgnoreCase)) return "hack";
        var map = _romStatus ??= LoadRomStatus();
        return map.TryGetValue(Path.GetFileNameWithoutExtension(path), out var s) ? s : "";
    }

    static Dictionary<string, string>? _romStatus;

    static string RomVerifiedPath =>
        Environment.GetEnvironmentVariable("PALPARK_ROM_VERIFIED")
        ?? "/storage/palpark/rom-verified.json";

    static Dictionary<string, string> LoadRomStatus()
    {
        try
        {
            if (!File.Exists(RomVerifiedPath)) return new();
            using var doc = System.Text.Json.JsonDocument.Parse(File.ReadAllText(RomVerifiedPath));
            var map = new Dictionary<string, string>();
            foreach (var prop in doc.RootElement.EnumerateObject())
                if (prop.Value.TryGetProperty("status", out var st) && st.GetString() is string v)
                    map[prop.Name] = v;
            return map;
        }
        catch { return new(); }
    }

    public static int Scan(SqliteConnection db, ParkPaths paths, IEnumerable<string> roots, TextWriter log)
    {
        int found = 0;
        // A save that vanished since the last scan (sandbox wiped, card reorganized) must not
        // linger in the world map: mark it missing (rows kept -- history/ledger still point at it).
        foreach (var r in Db.Query(db, "SELECT id, source_path FROM region WHERE status='ok'"))
            if (!File.Exists((string)r["source_path"]!))
                Db.Exec(db, "UPDATE region SET status='missing' WHERE id=$i", ("$i", r["id"]));
        // Integrity sentinel input (recovery tier T3): paths the census has ever trusted as
        // saves. A random non-save file failing to parse is noise; a KNOWN save failing to
        // parse is the loudest corruption signal there is.
        var known = Db.Query(db, "SELECT id, source_path, status FROM region")
            .ToDictionary(r => (string)r["source_path"]!, r => r);
        foreach (var root in roots)
        {
            if (!Directory.Exists(root)) { log.WriteLine($"!! missing root: {root}"); continue; }
            foreach (var path in Directory.EnumerateFiles(root, "*", SearchOption.AllDirectories))
            {
                if (path.Contains(".stfolder") || path.Contains(".stversions")) continue;
                bool isKnown = known.TryGetValue(path, out var kr);
                if (!SaveIO.LooksLikeSave(path)) { if (isKnown) Tripwire(db, kr!, log); continue; }
                var loaded = SaveIO.Load(path);
                if (loaded is null) { if (isKnown) Tripwire(db, kr!, log); continue; }
                IndexRegion(db, loaded);
                found++;
                log.WriteLine($"  {loaded.DisplayVersion,-8} {Path.GetFileName(path),-52} OT {loaded.Sav.OT}");
            }
        }
        Db.Exec(db, "INSERT INTO ledger (ts_utc, op, detail) VALUES ($t,'census',$d)",
            ("$t", Db.Now()), ("$d", $"roots={string.Join(";", roots)} saves={found}"));
        return found;
    }

    /// <summary>Integrity sentinel (T3): a file the census once trusted as a save no longer
    /// parses. Write-lock it and say so loudly -- NEVER auto-restore; the deck/web offer
    /// the newest good snapshot and the user decides. Self-healing status: IndexRegion's
    /// upsert flips status back to 'ok' the moment the file parses again, but the write
    /// lock stays (unlocking is always the user's move via the deck lock pill).</summary>
    static void Tripwire(SqliteConnection db, Dictionary<string, object?> region, TextWriter log)
    {
        if ((string?)region["status"] == "corrupt") return; // already flagged; one ledger entry per incident
        Db.Exec(db, "UPDATE region SET status='corrupt', writable=0 WHERE id=$i", ("$i", region["id"]));
        var msg = $"INTEGRITY: {Path.GetFileName((string)region["source_path"]!)} no longer parses as a save" +
                  " - write-locked; restore a snapshot or Time Machine copy";
        Db.Exec(db, "INSERT INTO ledger (ts_utc, op, region_id, detail) VALUES ($t,'integrity-tripwire',$r,$d)",
            ("$t", Db.Now()), ("$r", region["id"]), ("$d", msg));
        log.WriteLine("  !! " + msg);
    }

    public static long IndexRegion(SqliteConnection db, LoadedSave loaded)
    {
        var sav = loaded.Sav;
        var sha = BlobStore.Sha(loaded.OriginalBytes);
        Db.Exec(db, """
            INSERT INTO region (source_path, game_version, ot, tid, sid, save_type, pkm_type, last_sha, last_mtime_utc, last_scan_utc, writable, rom_status)
            VALUES ($p,$v,$ot,$tid,$sid,$st,$pt,$sha,$mt,$now,$w,$rs)
            ON CONFLICT(source_path) DO UPDATE SET
              game_version=$v, ot=$ot, tid=$tid, sid=$sid, save_type=$st, pkm_type=$pt,
              last_sha=$sha, last_mtime_utc=$mt, last_scan_utc=$now, status='ok', rom_status=$rs
            """,
            ("$p", loaded.Path), ("$v", loaded.DisplayVersion), ("$ot", sav.OT),
            ("$tid", (long)sav.TID16), ("$sid", (long)sav.SID16),
            ("$st", sav.GetType().Name), ("$pt", sav.PKMType.Name),
            ("$sha", sha), ("$mt", File.GetLastWriteTimeUtc(loaded.Path).ToString("o")), ("$now", Db.Now()),
            ("$w", DefaultWritable(loaded.Path) ? 1L : 0L), ("$rs", RomStatusOf(loaded.Path)));

        var regionId = (long)Db.Scalar(db, "SELECT id FROM region WHERE source_path=$p", ("$p", loaded.Path))!;

        Db.Exec(db, "DELETE FROM region_mon WHERE region_id=$r", ("$r", regionId));
        int slotsPerBox = sav.BoxSlotCount;
        var box = sav.BoxData;
        for (int i = 0; i < box.Count; i++)
        {
            var pk = box[i];
            if (pk.Species == 0) continue;
            Db.Exec(db, """
                INSERT INTO region_mon (region_id, box, slot, species, nickname, level, is_shiny, ot, pkm_sha, fp, met_year, origin_game)
                VALUES ($r,$b,$s,$sp,$n,$l,$sh,$ot,$psha,$fp,$my,$og)
                """,
                ("$r", regionId), ("$b", i / slotsPerBox), ("$s", i % slotsPerBox),
                ("$sp", (long)pk.Species), ("$n", pk.Nickname), ("$l", (long)pk.CurrentLevel),
                ("$sh", pk.IsShiny ? 1L : 0L), ("$ot", pk.OriginalTrainerName),
                ("$psha", BlobStore.Sha(pk.Data.ToArray())), ("$fp", Bank.FingerprintOf(pk)),
                ("$my", MetYearOf(pk)), ("$og", OriginGameOf(pk)));
        }
        // Party mons, censused as box -1: most real playthroughs carry their mons IN the party,
        // so a box-only census undercounts the collection the deck exists to show. Display/echo
        // inventory only -- the write path stays box-only (Bank.Deposit refuses box < 0).
        var party = sav.PartyData;
        for (int i = 0; i < party.Count; i++)
        {
            var pk = party[i];
            if (pk.Species == 0) continue;
            Db.Exec(db, """
                INSERT INTO region_mon (region_id, box, slot, species, nickname, level, is_shiny, ot, pkm_sha, fp, met_year, origin_game)
                VALUES ($r,-1,$s,$sp,$n,$l,$sh,$ot,$psha,$fp,$my,$og)
                """,
                ("$r", regionId), ("$s", (long)i),
                ("$sp", (long)pk.Species), ("$n", pk.Nickname), ("$l", (long)pk.CurrentLevel),
                ("$sh", pk.IsShiny ? 1L : 0L), ("$ot", pk.OriginalTrainerName),
                ("$psha", BlobStore.Sha(pk.Data.ToArray())), ("$fp", Bank.FingerprintOf(pk)),
                ("$my", MetYearOf(pk)), ("$og", OriginGameOf(pk)));
        }
        return regionId;
    }

    /// <summary>Met year for the reveal's oldest-mon line. Gen 1-3 store no met date -> null.</summary>
    static object? MetYearOf(PKM pk)
    {
        try { return pk.MetDate?.Year is int y ? (long)y : null; }
        catch { return null; }
    }

    /// <summary>Friendly origin-game name ("LeafGreen"), same lookup MonDetail uses.</summary>
    static string OriginGameOf(PKM pk)
    {
        try { return GameInfo.GetVersionName(pk.Version); }
        catch { return ""; }
    }
}
