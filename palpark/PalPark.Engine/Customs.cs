using PKHeX.Core;

namespace PalPark.Engine;

/// <summary>The customs declaration: everything the user must see before a crossing executes.</summary>
public sealed record CustomsDecl
{
    public required bool Eligible { get; init; }
    public string? BlockReason { get; init; }
    public required string SourceDesc { get; init; }
    public required string TargetDesc { get; init; }
    public List<string> Carries { get; } = new();
    public List<string> HeldAtBorder { get; } = new();
    public List<string> Effects { get; } = new();
    /// <summary>Loose-mode cautions: the crossing is allowed, but the user should know
    /// (e.g. the destination is a hack/modified dump the bank cannot vouch for).</summary>
    public List<string> Warnings { get; } = new();
    public bool Legal { get; init; }
    public List<string> LegalityReport { get; } = new();
    public PKM? Result { get; init; }

    public string Render()
    {
        var w = new StringWriter();
        w.WriteLine("==== CUSTOMS DECLARATION ====");
        w.WriteLine($"  {SourceDesc}");
        w.WriteLine($"  -> {TargetDesc}");
        if (!Eligible) { w.WriteLine($"  BLOCKED: {BlockReason}"); return w.ToString(); }
        foreach (var c in Carries) w.WriteLine($"  carries: {c}");
        foreach (var h in HeldAtBorder) w.WriteLine($"  held at border: {h}");
        foreach (var x in Warnings) w.WriteLine($"  warning: {x}");
        foreach (var e in Effects) w.WriteLine($"  effect: {e}");
        w.WriteLine($"  legality: {(Legal ? "PASS" : "FAIL")}");
        foreach (var r in LegalityReport) w.WriteLine($"    ! {r}");
        return w.ToString();
    }
}

/// <summary>Loan knobs (design section 8): applied at the border, discarded at homecoming.</summary>
public sealed record LoanTerms
{
    /// <summary>Traveler enters at min(canon level, cap); homecoming max-watermark means a capped trip can never lower canon.</summary>
    public int? LevelCap { get; init; }
    /// <summary>Every crossing is a trade: fire plain trade evolutions at the border (Everstone honored).</summary>
    public bool TradeEvo { get; init; }
    /// <summary>Default false: held items stay home so a loan can never lose them.</summary>
    public bool KeepItem { get; init; }
    /// <summary>Adopt: traveler wears the target trainer's identity. Default: visit (foreign OT).</summary>
    public bool AdoptOt { get; init; }

    public string ToJson() => System.Text.Json.JsonSerializer.Serialize(this);
    public static LoanTerms FromJson(string json) =>
        System.Text.Json.JsonSerializer.Deserialize<LoanTerms>(json) ?? new LoanTerms();
    public override string ToString() =>
        $"cap={(LevelCap?.ToString() ?? "none")} tradeEvo={TradeEvo} keepItem={KeepItem} ot={(AdoptOt ? "adopt" : "visit")}";
}

/// <summary>
/// The rules engine: eligibility -> conversion -> passport -> legalization.
/// Law 4: if this can't produce a LegalityAnalysis-clean mon, the crossing is blocked.
///
/// Conversion strategy:
///  1. Same format: pass through (legality-gated when crossing regions).
///  2. Official transfer chain (PK1<->PK2, PK3->PK4->PK5->..): EntityConverter.
///  3. No path (e.g. Gen 2 -> Gen 3, any downward trip): RE-EXPRESSION -- find a real
///     encounter for the species in the target era and mint the mon from that template
///     (correct PID/IV correlations by construction), then overlay canonical traits.
/// </summary>
public static class Customs
{
    public static CustomsDecl Evaluate(PKM source, SaveFile targetSav, string targetDisplay, bool sourceIsHack,
        LoanTerms? terms = null, bool destIsHack = false)
    {
        var speciesName = SpeciesName.GetSpeciesName(source.Species, 2);
        var srcDesc = $"{source.Nickname} (#{source.Species} {speciesName} L{source.CurrentLevel}, {source.GetType().Name}, OT {source.OriginalTrainerName})";
        var tgtDesc = $"{targetDisplay} ({targetSav.PKMType.Name}, OT {targetSav.OT})";
        CustomsDecl Blocked(string why) => new()
        { Eligible = false, SourceDesc = srcDesc, TargetDesc = tgtDesc, BlockReason = why };

        // ---- Eligibility: species must exist in the target game's world.
        if (source.Species > targetSav.MaxSpeciesID || !targetSav.Personal.IsSpeciesInGame(source.Species))
            return Blocked($"{speciesName} does not exist in {targetDisplay} (dex limit {targetSav.MaxSpeciesID})");

        // Travel level cap never raises, only lowers (design 8: homecoming takes max(canon, returned)).
        int wantLevel = terms?.LevelCap is int cap ? Math.Min(source.CurrentLevel, Math.Clamp(cap, 2, 100)) : source.CurrentLevel;

        var notes = new List<string>();
        PKM? pk;
        bool minted = false;
        if (source.GetType() == targetSav.PKMType)
        {
            pk = source.Clone();
        }
        else
        {
            pk = EntityConverter.ConvertToType(source, targetSav.PKMType, out _);
            if (pk is not null)
                notes.Add($"official transfer path {source.GetType().Name} -> {pk.GetType().Name}");
            else
            {
                pk = ReExpress(source, targetSav, notes, wantLevel, terms?.AdoptOt == true);
                if (pk is null)
                    return Blocked($"no legal way for {speciesName} to exist in the {targetDisplay} era " +
                                   "(no official transfer path and no encounter basis found)");
                minted = true;
            }
        }

        // Minted travelers already honored the cap (bounded below by the era's minimum encounter).
        if (!minted && pk.CurrentLevel > wantLevel)
        {
            pk.CurrentLevel = (byte)wantLevel;
            notes.Add($"travel level cap: enters at L{wantLevel} (canon stays L{source.CurrentLevel})");
        }
        if (!minted && terms?.AdoptOt == true)
        {
            pk.OriginalTrainerName = targetSav.OT;
            pk.TID16 = targetSav.TID16;
            pk.SID16 = targetSav.SID16;
            pk.OriginalTrainerGender = targetSav.Gender;
            notes.Add($"adopted by {targetSav.OT} (OT rewritten for the visit)");
        }

        return BuildDeclaration(source, pk, targetSav, srcDesc, tgtDesc, notes, sourceIsHack, terms, destIsHack);
    }

    /// <summary>
    /// Mint the mon anew from a real encounter in the target era (design 8.2/8.3: the passport).
    /// Keeps the source's trainer identity (visit semantics), nature (VC rule for natureless
    /// sources), gender, shininess, level (bumped to era minimum when needed), nickname.
    /// </summary>
    static PKM? ReExpress(PKM source, SaveFile targetSav, List<string> notes, int wantLevel, bool adoptOt)
    {
        var blank = EntityBlank.GetBlank(targetSav);
        blank.Species = source.Species;
        blank.Form = source.Form;

        var tr = adoptOt
            ? new SimpleTrainerInfo(targetSav.Version)
            {
                OT = targetSav.OT,
                TID16 = targetSav.TID16,
                SID16 = targetSav.SID16,
                Gender = targetSav.Gender,
                Language = source.Language > 0 ? source.Language : (int)LanguageID.English,
            }
            : new SimpleTrainerInfo(targetSav.Version)
            {
                OT = source.OriginalTrainerName,
                TID16 = source.TID16,
                SID16 = source.SID16,
                Gender = source.OriginalTrainerGender,
                Language = source.Language > 0 ? source.Language : (int)LanguageID.English,
            };
        if (adoptOt) notes.Add($"adopted by {targetSav.OT} (minted under the target trainer's identity)");

        var nature = source.Format >= 3 ? source.Nature : Experience.GetNatureVC(source.EXP);
        if (source.Format < 3 && targetSav.Generation >= 3)
            notes.Add($"nature {nature} derived from experience (the official transfer rule)");
        var criteria = new EncounterCriteria
        {
            Nature = nature,
            Gender = (Gender)source.Gender,
            Shiny = source.IsShiny ? Shiny.Always : Shiny.Never,
        };

        Span<ushort> srcMoves = stackalloc ushort[4];
        source.GetMoves(srcMoves);
        var wanted = srcMoves.ToArray().Where(m => m > 0).ToArray();
        var versions = VersionCandidates(targetSav).ToArray();

        foreach (var moveFilter in new[] { wanted, Array.Empty<ushort>() })
        {
            foreach (var enc in EncounterMovesetGenerator.GenerateEncounters(blank, moveFilter, versions))
            {
                PKM pk;
                try { pk = enc.ConvertToPKM(tr, criteria); }
                catch { continue; }

                if (pk.CurrentLevel < wantLevel)
                    pk.CurrentLevel = (byte)wantLevel;
                else if (pk.CurrentLevel > wantLevel)
                    notes.Add($"enters at L{pk.CurrentLevel} (era's minimum legal encounter; canon stays L{source.CurrentLevel})");
                if (wantLevel < source.CurrentLevel && pk.CurrentLevel <= wantLevel)
                    notes.Add($"travel level cap: enters at L{pk.CurrentLevel} (canon stays L{source.CurrentLevel})");

                if (source.IsNicknamed) CommonEdits.SetNickname(pk, source.Nickname);
                if (source.Format >= 2 && pk.Format >= 2)
                    pk.CurrentFriendship = Math.Max(pk.CurrentFriendship, source.CurrentFriendship);

                notes.Add($"passport: {enc.GetType().Name} in {pk.Version} ({CommonEdits.GetLocationString(pk, false)})");
                return pk;
            }
            if (wanted.Length == 0) break;
        }
        return null;
    }

    static CustomsDecl BuildDeclaration(PKM source, PKM pk, SaveFile targetSav, string srcDesc, string tgtDesc,
        List<string> notes, bool sourceIsHack, LoanTerms? terms = null, bool destIsHack = false)
    {
        // ---- Loan item policy: default is items stay home so a loan can never lose them.
        bool itemStayedHome = false;
        if (terms is { KeepItem: false } && pk.HeldItem > 0)
        {
            pk.HeldItem = 0;
            itemStayedHome = true;
        }

        // ---- Every crossing is a trade: fire plain trade evolutions when asked (Everstone honored).
        if (terms is { TradeEvo: true })
            TryTradeEvolve(pk, targetSav, notes);

        // ---- Legalization gate with a bounded, report-driven fix loop.
        var la = new LegalityAnalysis(pk);
        for (int pass = 0; pass < 3 && !la.Valid; pass++)
        {
            if (!TryFixOnce(pk, la, notes)) break;
            la = new LegalityAnalysis(pk);
        }

        var decl = new CustomsDecl
        {
            Eligible = true, SourceDesc = srcDesc, TargetDesc = tgtDesc,
            Legal = la.Valid, Result = la.Valid ? pk : null,
        };
        if (!la.Valid)
            foreach (var line in la.Report().Split('\n', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
                decl.LegalityReport.Add(line);

        decl.Carries.Add($"level {pk.CurrentLevel}" + (pk.CurrentLevel != source.CurrentLevel ? $" (was {source.CurrentLevel})" : ""));
        var kept = MoveNames(pk); var had = MoveNames(source);
        decl.Carries.Add($"moves: {string.Join('/', kept)}");
        foreach (var dropped in had.Except(kept))
            decl.HeldAtBorder.Add($"move {dropped} (not expressible here; restored on homecoming)");
        if (itemStayedHome)
            decl.HeldAtBorder.Add("held item stays home (loan item policy; --keep-item to send it)");
        else if (source.HeldItem > 0 && pk.HeldItem == 0)
            decl.HeldAtBorder.Add("held item (not expressible here)");
        if (source.IsShiny && pk.IsShiny) decl.Carries.Add("SHINY");
        if (source.IsShiny && !pk.IsShiny) decl.HeldAtBorder.Add("shiny sparkle (could not be expressed legally here)");
        foreach (var n in notes) decl.Effects.Add(n);
        if (!string.Equals(pk.OriginalTrainerName, targetSav.OT, StringComparison.Ordinal) || pk.TID16 != targetSav.TID16)
            decl.Effects.Add($"foreign OT ({pk.OriginalTrainerName}): boosted EXP + obedience caps apply in-game");
        if (sourceIsHack)
            decl.Effects.Add("born in a ROM hack: crossing allowed only because it passes vanilla inspection");
        // Loose mode (section 10): hacks may HOLD legal mons, so writes INTO them warn, never block.
        if (destIsHack)
            decl.Warnings.Add("destination is a hack/modified game - the mon arrives vanilla-legal, " +
                              "but what the hack does with it is beyond the bank's word");
        return decl;
    }

    /// <summary>One repair attempt driven by the legality report. Returns false when out of ideas.</summary>
    static bool TryFixOnce(PKM pk, LegalityAnalysis la, List<string> notes)
    {
        bool acted = false;
        if (la.Info.Moves.Any(m => !m.Valid))
        {
            Span<ushort> moves = stackalloc ushort[4];
            la.GetSuggestedCurrentMoves(moves);
            pk.SetMoves(moves);
            pk.HealPP();
            notes.Add("moveset re-drawn from era learnset (originals restored on homecoming)");
            acted = true;
        }
        if (la.Report().Contains("Nickname", StringComparison.OrdinalIgnoreCase))
        {
            CommonEdits.SetDefaultNickname(pk);
            notes.Add("nickname reset to species default (charset rules)");
            acted = true;
        }
        return acted;
    }

    static List<string> MoveNames(PKM pk)
    {
        var strings = GameInfo.Strings.movelist;
        var list = new List<string>();
        Span<ushort> moves = stackalloc ushort[4];
        pk.GetMoves(moves);
        foreach (var m in moves) if (m > 0 && m < strings.Length) list.Add(strings[m]);
        return list;
    }

    /// <summary>Plain (no-item) trade evolutions, stable across every gen we bank: Kadabra,
    /// Machoke, Graveler, Haunter. Item-trade evos (Scizor, Steelix...) come with hack profiles/P6.</summary>
    static readonly Dictionary<ushort, ushort> PlainTradeEvos = new()
    { [64] = 65, [67] = 68, [75] = 76, [93] = 94 };

    static void TryTradeEvolve(PKM pk, SaveFile targetSav, List<string> notes)
    {
        if (!PlainTradeEvos.TryGetValue(pk.Species, out var evo))
        {
            notes.Add("trade evolution requested, but this species has no plain trade evolution");
            return;
        }
        if (HoldsEverstone(pk))
        {
            notes.Add("Everstone honored - trade evolution suppressed");
            return;
        }
        if (evo > targetSav.MaxSpeciesID || !targetSav.Personal.IsSpeciesInGame(evo))
        {
            notes.Add("trade evolution suppressed: evolved form not in the target dex");
            return;
        }
        var before = SpeciesName.GetSpeciesName(pk.Species, 2);
        bool nicknamed = pk.IsNicknamed;
        pk.Species = evo;
        if (!nicknamed) CommonEdits.SetDefaultNickname(pk);
        notes.Add($"trade evolution fired at the border: {before} -> {SpeciesName.GetSpeciesName(evo, 2)} (every crossing is a trade)");
    }

    static bool HoldsEverstone(PKM pk)
    {
        if (pk.HeldItem <= 0) return false;
        try
        {
            var items = GameInfo.Strings.GetItemStrings(pk.Context, pk.Version);
            return pk.HeldItem < items.Length &&
                   string.Equals(items[pk.HeldItem], "Everstone", StringComparison.OrdinalIgnoreCase);
        }
        catch { return false; } // unknown mapping -> don't block the requested evolution
    }

    static IEnumerable<GameVersion> VersionCandidates(SaveFile sav)
    {
        // Only concrete cartridge versions may reach EncounterMovesetGenerator: some save
        // types report a composite lump (SAV4 Pearl -> GameVersion.DP) that the per-gen
        // encounter generators reject with ArgumentOutOfRange('Version').
        var era = sav.Generation switch
        {
            1 => new[] { GameVersion.YW, GameVersion.RD, GameVersion.BU },
            2 => new[] { GameVersion.C, GameVersion.GD, GameVersion.SI },
            3 => new[] { GameVersion.E, GameVersion.FR, GameVersion.LG, GameVersion.R, GameVersion.S },
            4 => new[] { GameVersion.Pt, GameVersion.D, GameVersion.P, GameVersion.HG, GameVersion.SS },
            5 => new[] { GameVersion.B2, GameVersion.W2, GameVersion.B, GameVersion.W },
            6 => new[] { GameVersion.AS, GameVersion.OR, GameVersion.X, GameVersion.Y },
            7 => new[] { GameVersion.US, GameVersion.UM, GameVersion.SN, GameVersion.MN },
            _ => Array.Empty<GameVersion>(),
        };
        if (era.Contains(sav.Version)) yield return sav.Version;   // the actual target game first
        foreach (var v in era) if (v != sav.Version) yield return v;
    }
}
