using Microsoft.Data.Sqlite;
using PKHeX.Core;

namespace PalPark.Engine;

/// <summary>
/// The suitcase (design Appendix Y): everything a traveler brings home that homecoming's
/// reconcile does NOT auto-merge gets itemized here BEFORE the traveler is removed, so
/// nothing a mon earns on a trip is ever silently thrown away. Capture-only for now; the
/// unpack UI (apply/decline per row, legality-gated, undoable) comes later. v1 categories:
/// acquired held item, moves (with provenance -- fixes the relearn pool's hack-ID blind
/// spot), ribbons, contest stats. v2 (still forensically safe in the pre-snapshot until
/// then): Pokerus, PP Ups, markings, memories.
/// </summary>
public static class Suitcase
{
    /// <summary>Diff traveler-as-returned vs projection-as-sent and pack the non-merged
    /// gains. Returns homecoming-report lines describing what was packed (ledger copy).</summary>
    public static List<string> Pack(SqliteConnection db, string vaultId, long leaseId,
        PKM projection, PKM traveler, string srcRomStatus)
    {
        var lines = new List<string>();
        void Put(string category, object payload)
        {
            Db.Exec(db, """
                INSERT INTO suitcase (vault_mon_id, lease_id, category, payload_json, src_rom_status, state, ts_utc)
                VALUES ($v,$l,$c,$p,$rs,'PACKED',$t)
                """,
                ("$v", vaultId), ("$l", leaseId), ("$c", category),
                ("$p", System.Text.Json.JsonSerializer.Serialize(payload)),
                ("$rs", srcRomStatus), ("$t", Db.Now()));
        }
        string hackTag = srcRomStatus != "" ? $" ({srcRomStatus}-world souvenir)" : "";

        // Acquired held item -- the one gain homecoming used to drop on the floor.
        if (traveler.HeldItem > 0 && traveler.HeldItem != projection.HeldItem)
        {
            var name = ItemName(traveler);
            Put("item", new { item = traveler.HeldItem, name });
            lines.Add($"suitcase: packed held item {name}{hackTag}");
        }

        // Moves gained on loan -- same calc as the relearn pool, WITH provenance, so a
        // hack-custom move ID can never masquerade as the mainline move at the same ID.
        var gained = MovesOf(traveler).Except(MovesOf(projection)).ToArray();
        if (gained.Length > 0)
        {
            var names = GameInfo.Strings.movelist;
            var named = gained.Select(g => g < names.Length ? names[g] : $"move#{g}").ToArray();
            Put("moves", new { moves = gained.Select(g => (int)g).ToArray(), names = named });
            lines.Add("suitcase: packed move(s) " + string.Join(", ", named) + hackTag);
        }

        // Ribbons earned on loan.
        try
        {
            var got = RibbonNames(traveler).Except(RibbonNames(projection)).ToArray();
            if (got.Length > 0)
            {
                Put("ribbons", new { ribbons = got });
                lines.Add($"suitcase: packed {got.Length} ribbon(s){hackTag}");
            }
        }
        catch { /* ribbon sets are format-dependent; a miss here still lives in the pre-snapshot */ }

        // Contest stats (Gen 3/4 line): itemized, not auto-merged -- applying is a canon
        // write and canon writes are the user's call.
        if (traveler is IContestStatsReadOnly tc && projection is IContestStatsReadOnly pc)
        {
            int[] t = { tc.ContestCool, tc.ContestBeauty, tc.ContestCute, tc.ContestSmart, tc.ContestTough, tc.ContestSheen };
            int[] p = { pc.ContestCool, pc.ContestBeauty, pc.ContestCute, pc.ContestSmart, pc.ContestTough, pc.ContestSheen };
            if (Enumerable.Range(0, 6).Any(i => t[i] > p[i]))
            {
                Put("contest", new { cool = t[0], beauty = t[1], cute = t[2], smart = t[3], tough = t[4], sheen = t[5] });
                lines.Add("suitcase: packed contest-stat gains" + hackTag);
            }
        }

        return lines;
    }

    static string[] RibbonNames(PKM pk) =>
        RibbonInfo.GetRibbonInfo(pk).Where(r => r.HasRibbon).Select(r => r.Name).ToArray();

    static string ItemName(PKM pk)
    {
        try
        {
            var items = GameInfo.Strings.GetItemStrings(pk.Context, pk.Version);
            return pk.HeldItem < items.Length ? items[pk.HeldItem] : $"item#{pk.HeldItem}";
        }
        catch { return $"item#{pk.HeldItem}"; }
    }

    static ushort[] MovesOf(PKM pk)
    {
        Span<ushort> m = stackalloc ushort[4];
        pk.GetMoves(m);
        return m.ToArray().Where(x => x > 0).ToArray();
    }
}
