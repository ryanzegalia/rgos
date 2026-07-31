using PKHeX.Core;

namespace PalPark.Engine;

/// <summary>Rich per-mon detail for the deck's summary screen (INFO / STATS / MOVES / RIBBONS).
/// A read-only projection of a PKM via PKHeX, per-generation aware: Gen 1/2 report DVs (0-15) +
/// Stat Experience and a DERIVED HP DV; Gen 3+ report IVs (0-31) + EVs (0-252). All name lookups
/// go through the English GameStrings tables so the deck ships no name data of its own.</summary>
public static class MonDetail
{
    static readonly GameStrings S = GameInfo.GetStrings("en");

    // National type order -> pokesprite type-icon slug (the deck loads icons/types/<slug>.png).
    static readonly string[] TypeSlug =
    {
        "normal", "fighting", "flying", "poison", "ground", "rock", "bug", "ghost", "steel",
        "fire", "water", "grass", "electric", "psychic", "ice", "dragon", "dark", "fairy",
    };

    // PKHeX Ball enum value -> pokesprite ball-icon slug (art/balls/<slug>.png).
    // Index IS the enum value: 1=Master, 2=Ultra, 3=Great, 4=Poke, ... 26=Beast.
    static readonly string[] BallSlug =
    {
        "", "master", "ultra", "great", "poke", "safari", "net", "dive", "nest", "repeat",
        "timer", "luxury", "premier", "dusk", "heal", "quick", "cherish", "fast", "level",
        "lure", "heavy", "love", "friend", "moon", "sport", "dream", "beast",
    };

    static string Name(IReadOnlyList<string> t, int i) => i >= 0 && i < t.Count ? t[i] : "";

    public static object Build(PKM pk)
    {
        int gen = pk.Format;
        bool g12 = gen <= 2;
        var ctx = pk.Context;

        // ---- moves (type-slug + current/base PP so the deck can draw type chips + PP) ----
        var moves = new List<object>();
        ushort[] mv = { pk.Move1, pk.Move2, pk.Move3, pk.Move4 };
        int[] pp = { pk.Move1_PP, pk.Move2_PP, pk.Move3_PP, pk.Move4_PP };
        for (int i = 0; i < 4; i++)
        {
            if (mv[i] == 0) continue;
            int type = MoveInfo.GetType(mv[i], ctx);
            moves.Add(new
            {
                name = Name(S.Move, mv[i]),
                type,
                type_slug = type >= 0 && type < TypeSlug.Length ? TypeSlug[type] : "",
                pp = pp[i],
                pp_max = (int)MoveInfo.GetPP(ctx, mv[i]),
            });
        }

        // ---- stats (order HP/Atk/Def/SpA/SpD/Spe) ----
        int[] iv = { pk.IV_HP, pk.IV_ATK, pk.IV_DEF, pk.IV_SPA, pk.IV_SPD, pk.IV_SPE };
        int[] ev = { pk.EV_HP, pk.EV_ATK, pk.EV_DEF, pk.EV_SPA, pk.EV_SPD, pk.EV_SPE };
        int[] fin = { pk.Stat_HPMax, pk.Stat_ATK, pk.Stat_DEF, pk.Stat_SPA, pk.Stat_SPD, pk.Stat_SPE };
        // Gen 1/2 PKHeX exposes DVs scaled into the IV field (DV*2); halve back to the 0-15 DV.
        int[] ivShown = g12 ? Array.ConvertAll(iv, v => v / 2) : iv;

        // Nature +/- : PKHeX nature index -> (raised, lowered) over stat order Atk/Def/Spe/SpA/SpD.
        int nat = (int)pk.Nature;
        int up = -1, dn = -1;
        if (nat is >= 0 and < 25 && nat / 5 != nat % 5)
        {
            int[] natToOurs = { 1, 2, 5, 3, 4 };   // Atk,Def,Spe,SpA,SpD -> HP0/Atk1/Def2/SpA3/SpD4/Spe5
            up = natToOurs[nat / 5];
            dn = natToOurs[nat % 5];
        }

        var stats = new
        {
            system = g12 ? "dv" : "iv",
            iv_max = g12 ? 15 : 31,
            ev_system = g12 ? "statexp" : "ev",
            ev_max = g12 ? 65535 : 252,
            hp_derived = g12,          // Gen 1/2 HP DV is computed from the other DVs, not stored
            has_final = pk.Stat_HPMax > 0,
            nature_up = up,
            nature_down = dn,
            iv = ivShown,
            ev,
            final = fin,
        };

        // ---- ribbons (data-driven; names only, the deck maps them to icons) ----
        var ribbons = Ribbons(pk);

        // ---- the mon's own type pair (slugs for the deck's type chips) ----
        var types = new List<string>();
        try
        {
            var pi = pk.PersonalInfo;
            int t1 = pi.Type1, t2 = pi.Type2;
            if (t1 >= 0 && t1 < TypeSlug.Length) types.Add(TypeSlug[t1]);
            if (t2 != t1 && t2 >= 0 && t2 < TypeSlug.Length) types.Add(TypeSlug[t2]);
        }
        catch { }

        string loc = "";
        try { loc = GameInfo.GetLocationName(false, pk.MetLocation, pk.Format, pk.Format, pk.Version) ?? ""; }
        catch { }

        return new
        {
            dex = (int)pk.Species,
            species = SpeciesName.GetSpeciesName(pk.Species, 2),
            nickname = pk.Nickname,
            form = (int)pk.Form,
            level = (int)pk.CurrentLevel,
            gender = (int)pk.Gender,          // 0 M, 1 F, 2 genderless
            shiny = pk.IsShiny,
            nature = Name(S.Natures, nat),
            ability = Name(S.Ability, pk.Ability),
            held_item = pk.HeldItem > 0 ? Name(S.Item, pk.HeldItem) : "",
            ball = (int)pk.Ball,
            ball_slug = pk.Ball >= 1 && pk.Ball < BallSlug.Length ? BallSlug[pk.Ball]
                      : pk.Ball > 0 ? "poke" : "",
            types,
            friendship = (int)pk.CurrentFriendship,
            language = (int)pk.Language,
            gen,
            ot = pk.OriginalTrainerName,
            ot_gender = (int)pk.OriginalTrainerGender,
            tid = (int)pk.TID16,
            sid = (int)pk.SID16,
            met_level = (int)pk.MetLevel,
            met_location = loc,
            met_date = pk.MetDate?.ToString("yyyy-MM-dd") ?? "",
            origin_game = GameInfo.GetVersionName(pk.Version),
            is_egg = pk.IsEgg,
            pid = pk.PID.ToString("X8"),
            ec = gen >= 6 ? pk.EncryptionConstant.ToString("X8") : "",
            stats,
            moves,
            ribbons,
            travel = Travel(pk),
        };
    }

    /// <summary>The travel verdict -- the question people actually ask of a mon: can it
    /// leave? passes_inspection = a vanilla LegalityAnalysis accepts the record as-is
    /// (customs can additionally repair movesets at the border, so this is conservative in
    /// the safe direction); false = vanilla rules reject it (hack-only species/form/data)
    /// and it can only live where it was born -- HOMEBOUND in deck copy. Verdicts move with
    /// PKHeX updates, so this is computed fresh at read time, never stored.</summary>
    static object Travel(PKM pk)
    {
        try
        {
            var la = new LegalityAnalysis(pk);
            var reasons = la.Valid
                ? new List<string>()
                : la.Report().Split('\n', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
                    .Take(3).ToList();
            return new { passes_inspection = la.Valid, reasons };
        }
        catch (Exception e)
        {
            return new { passes_inspection = false, reasons = new List<string> { "record could not be inspected: " + e.Message } };
        }
    }

    static List<string> Ribbons(PKM pk)
    {
        var got = new List<string>();
        try
        {
            foreach (var r in RibbonInfo.GetRibbonInfo(pk))
                if (r.HasRibbon) got.Add(r.Name);
        }
        catch { }
        return got;
    }
}
