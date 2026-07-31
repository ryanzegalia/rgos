using Microsoft.Data.Sqlite;
using PKHeX.Core;

namespace PalPark.Engine;

/// <summary>
/// The lease machine (design sections 6/8/9): BANKED -> ON_LOAN -> homecoming -> BANKED,
/// with LOST/write-off as the loud exception path. Canon stays locked in the vault for the
/// whole trip; the traveler is a customs projection whose gains merge home at return.
/// </summary>
public static class Loans
{
    // ---------------------------------------------------------------- loan

    public static Bank.OpResult Loan(SqliteConnection db, ParkPaths paths, string vaultId, long regionId,
        LoanTerms terms, bool dryRun)
    {
        var mon = Db.Query(db, "SELECT * FROM vault_mon WHERE id=$id", ("$id", vaultId)).FirstOrDefault()
                  ?? throw new InvalidOperationException($"vault mon {vaultId} not found");
        if ((string)mon["state"]! != "BANKED")
            throw new InvalidOperationException($"vault mon {vaultId} is {mon["state"]}, not BANKED (one existence, Law 2)");

        var region = Bank.GetRegion(db, regionId);
        Guard.RequireWritable(db, regionId);
        Guard.RequireQuiet();
        var loaded = SaveIO.Load((string)region["source_path"]!)
                     ?? throw new InvalidOperationException("target save failed to load");
        var sav = loaded.Sav;

        var canon = Bank.PkmOf(BlobStore.GetBlob(paths, (string)mon["blob_sha"]!), (string)mon["format"]!, sav.Context);
        var decl = Customs.Evaluate(canon, sav, (string?)region["game_version"] ?? sav.Version.ToString(),
            Bank.RegionLooksHack(db, mon["home_region_id"] as long?), terms,
            destIsHack: Bank.RegionLooksHack(db, regionId));

        var header = $"LOAN {mon["nickname"]} (vault {vaultId}) -> {region["game_version"]} " +
                     $"[{Path.GetFileName((string)region["source_path"]!)}] under terms [{terms}]";
        if (dryRun) return new Bank.OpResult("[dry-run] " + header + "\n" + decl.Render().TrimEnd(), -1, decl);
        if (!decl.Eligible) throw new InvalidOperationException("customs blocked: " + decl.BlockReason);
        if (!decl.Legal) throw new InvalidOperationException(
            "customs blocked: no legal projection constructible:\n" + string.Join('\n', decl.LegalityReport));

        var traveler = decl.Result!;
        traveler.RefreshChecksum();
        var travelerFp = Bank.FingerprintOf(traveler);
        var travelerKey = Bank.PresenceKeyOf(traveler);
        var projSha = BlobStore.PutBlob(paths, Bank.BytesOf(traveler), traveler.Extension);

        var boxData = sav.BoxData;
        int flat = Enumerable.Range(0, boxData.Count).FirstOrDefault(i => boxData[i].Species == 0, -1);
        if (flat < 0) throw new InvalidOperationException("no free box slot in target save");

        var ledgerId = Bank.BeginOp(db, paths, "loan", vaultId, regionId, loaded);
        long leaseId = 0;
        int before = Bank.CountPresence(sav, travelerKey);
        sav.SetBoxSlotAtIndex(traveler, flat);
        Bank.RunWrite(db, paths, ledgerId, regionId, loaded,
            () => SaveIO.WriteBack(paths, loaded, $"r{regionId}_loan",
                reread => Bank.CountPresence(reread, travelerKey) == before + 1),
            () => header + $" -> lease #{leaseId}", () =>
        {
            Db.Exec(db, """
                INSERT INTO lease (vault_mon_id, region_id, state, terms_json, projection_blob_sha, projection_format,
                                   projection_fp, projection_pkey, declaration, created_utc, updated_utc)
                VALUES ($v,$r,'ACTIVE',$t,$sha,$fmt,$fp,$k,$decl,$now,$now)
                """,
                ("$v", vaultId), ("$r", regionId), ("$t", terms.ToJson()), ("$sha", projSha),
                ("$fmt", traveler.Extension), ("$fp", travelerFp), ("$k", travelerKey), ("$decl", decl.Render()), ("$now", Db.Now()));
            leaseId = (long)Db.Scalar(db, "SELECT last_insert_rowid()")!;

            Db.Exec(db, "UPDATE vault_mon SET state='ON_LOAN', updated_utc=$now WHERE id=$id",
                ("$now", Db.Now()), ("$id", vaultId));
            Bank.RecordFingerprint(db, Bank.FingerprintOf(canon), vaultId, "canon", null);
            Bank.RecordFingerprint(db, travelerFp, vaultId, "projection", leaseId);
        });
        Census.IndexRegion(db, SaveIO.Load(loaded.Path)!);
        return new Bank.OpResult(header + $"\n{decl.Render().TrimEnd()}\n-> lease #{leaseId} ACTIVE, canon locked", ledgerId, decl,
            Undo: new { op = "return", lease = leaseId });
    }

    // ---------------------------------------------------------------- homecoming

    public static Bank.OpResult Return(SqliteConnection db, ParkPaths paths, long leaseId, bool dryRun)
    {
        var lease = GetLease(db, leaseId);
        if ((string)lease["state"]! is not ("ACTIVE" or "LOST"))
            throw new InvalidOperationException($"lease #{leaseId} is {lease["state"]}, nothing to return");
        var vaultId = (string)lease["vault_mon_id"]!;
        var mon = Db.Query(db, "SELECT * FROM vault_mon WHERE id=$id", ("$id", vaultId)).First();
        var regionId = (long)lease["region_id"]!;
        var region = Bank.GetRegion(db, regionId);
        Guard.RequireWritable(db, regionId);
        Guard.RequireQuiet();
        var loaded = SaveIO.Load((string)region["source_path"]!)
                     ?? throw new InvalidOperationException("loan-region save failed to load");
        var sav = loaded.Sav;

        var projection = Bank.PkmOf(BlobStore.GetBlob(paths, (string)lease["projection_blob_sha"]!),
            (string)lease["projection_format"]!, sav.Context);

        // Find the traveler. Species may have CHANGED on loan (evolution is a normal gain), so
        // match on what gameplay can never touch: Gen 3+ PID/TID/SID; Gen 1/2 TID+OT+DVs
        // (their data blocks churn on level-up, so the deposit-style block sha is useless here).
        var projKey = (string)lease["projection_pkey"]!;
        var boxData = sav.BoxData;
        var matches = new List<int>();
        for (int i = 0; i < boxData.Count; i++)
        {
            var p = boxData[i];
            if (p.Species == 0) continue;
            bool hit = projection.Format >= 3
                ? p.Format >= 3 && Bank.PresenceKeyOf(p) == projKey
                : LooseGbMatch(p, projection);
            if (hit) matches.Add(i);
        }
        if (matches.Count > 1)
            throw new InvalidOperationException(
                $"ambiguous: {matches.Count} box mons match the traveler (Gen 1/2 identity is weak) - resolve manually");
        if (matches.Count == 0)
        {
            var msg = $"traveler of lease #{leaseId} ({mon["nickname"]}) is NOT in {region["game_version"]} " +
                      $"[{Path.GetFileName((string)region["source_path"]!)}]";
            if (dryRun) return new Bank.OpResult("[dry-run] " + msg + " -> would mark lease LOST", -1);
            Db.Exec(db, "UPDATE lease SET state='LOST', updated_utc=$now WHERE id=$id", ("$now", Db.Now()), ("$id", leaseId));
            var lid = Bank.Ledger(db, "lost", vaultId, regionId, msg, null, null);
            return new Bank.OpResult(msg + $"\n-> lease #{leaseId} LOST: recover the save from a snapshot, or `write-off {leaseId}`", lid);
        }

        int foundFlat = matches[0];
        var traveler = boxData[foundFlat];
        var canon = Bank.PkmOf(BlobStore.GetBlob(paths, (string)mon["blob_sha"]!), (string)mon["format"]!, sav.Context);

        var (merged, report, outgrown) = Reconcile(canon, projection, traveler);

        // Relearn pool: moves gained on loan (and not currently known by canon) are banked.
        var pool = MergeRelearnPool((string?)mon["relearn_json"], projection, traveler, merged, report);

        var head = $"HOMECOMING lease #{leaseId}: {mon["nickname"]} returns from {region["game_version"]}";
        if (dryRun)
            return new Bank.OpResult("[dry-run] " + head + "\n" + string.Join('\n', report.Select(r => "  " + r)), -1);

        // Itemize what reconcile does NOT auto-merge (design Appendix Y) BEFORE the traveler
        // is removed -- nothing earned on a trip is silently dropped. Capture-only; the
        // packed rows wait in the suitcase table for the unpack UI.
        report.AddRange(Suitcase.Pack(db, vaultId, leaseId, projection, traveler,
            Bank.HackStatusOf(db, regionId)));

        // Remove the traveler from the loan save (Scribe-verified by presence count).
        var foundKey = Bank.PresenceKeyOf(traveler);
        int before = Bank.CountPresence(sav, foundKey);
        sav.SetBoxSlotAtIndex(sav.BlankPKM, foundFlat);

        var reportText = string.Join('\n', report);
        var ledgerId = Bank.BeginOp(db, paths, "homecoming", vaultId, regionId, loaded);
        Bank.RunWrite(db, paths, ledgerId, regionId, loaded,
            () => SaveIO.WriteBack(paths, loaded, $"r{regionId}_homecoming",
                reread => Bank.CountPresence(reread, foundKey) == before - 1),
            () => head + " | " + reportText.Replace('\n', ';'), () =>
        {
            merged.RefreshChecksum();
            var newSha = BlobStore.PutBlob(paths, Bank.BytesOf(merged), merged.Extension);
            Db.Exec(db, """
                UPDATE vault_mon SET species=$sp, nickname=$n, level=$l, is_shiny=$sh, format=$f, blob_sha=$b,
                  state='BANKED', home_region_id=$home, relearn_json=$pool, updated_utc=$now WHERE id=$id
                """,
                ("$sp", (long)merged.Species), ("$n", merged.Nickname), ("$l", (long)merged.CurrentLevel),
                ("$sh", merged.IsShiny ? 1L : 0L), ("$f", merged.Extension), ("$b", newSha),
                ("$home", outgrown ? null : mon["home_region_id"]), ("$pool", pool), ("$now", Db.Now()), ("$id", vaultId));
            Bank.ShelveRecord(db, vaultId, merged.Extension, newSha, "homecoming");
            Bank.RecordFingerprint(db, Bank.FingerprintOf(merged), vaultId, "canon", null);
            Bank.RecordFingerprint(db, Bank.PresenceKeyOf(merged), vaultId, "pkey", null);
            Db.Exec(db, "UPDATE lease SET state='RETURNED', homecoming=$h, updated_utc=$now WHERE id=$id",
                ("$h", reportText), ("$now", Db.Now()), ("$id", leaseId));
        });
        Census.IndexRegion(db, SaveIO.Load(loaded.Path)!);
        return new Bank.OpResult(head + "\n" + string.Join('\n', report.Select(r => "  " + r)) +
                                 $"\n-> lease #{leaseId} RETURNED, canon BANKED", ledgerId);
    }

    /// <summary>Merge traveler gains into canon (design section 9). Canon never degrades (Law 3):
    /// every field is watermarked or kept; a legality-failing merge falls back progressively.</summary>
    static (PKM merged, List<string> report, bool outgrown) Reconcile(PKM canon, PKM projection, PKM traveler)
    {
        var report = new List<string>();
        var merged = canon.Clone();
        bool outgrown = false;

        if (traveler.Species != projection.Species)
        {
            if (traveler.Species <= canon.MaxSpeciesID)
            {
                merged.Species = traveler.Species;
                if (!merged.IsNicknamed) CommonEdits.SetDefaultNickname(merged);
                report.Add($"evolution: canon advances to {SpeciesName.GetSpeciesName(traveler.Species, 2)}");
            }
            else
            {
                // Outgrown home: the species can't exist in canon's era anymore. The traveler's
                // richer format becomes the canonical record; the vault is home now.
                outgrown = true;
                merged = traveler.Clone();
                report.Add($"outgrown home: {SpeciesName.GetSpeciesName(traveler.Species, 2)} cannot exist in the " +
                           $"{canon.GetType().Name} era - the {traveler.GetType().Name} record is canon now, the vault is home");
            }
        }

        if (!outgrown)
        {
            // Gains are measured against the projection-as-sent, not against canon: a
            // re-expressed traveler may ENTER above canon (era's minimum encounter level) and
            // that entry bump is paperwork, not experience (Law 1: never create). Bounded by
            // max(canon, traveler) so a level-capped trip can never inflate past reality,
            // and never lowered (a trip can never lower canon).
            int gain = traveler.CurrentLevel - projection.CurrentLevel;
            int newLevel = Math.Min(Math.Min(merged.CurrentLevel + Math.Max(0, gain),
                Math.Max((int)merged.CurrentLevel, traveler.CurrentLevel)), 100);
            if (newLevel > merged.CurrentLevel)
            {
                report.Add($"level: +{newLevel - merged.CurrentLevel} gained on loan (L{merged.CurrentLevel} -> L{newLevel})");
                merged.CurrentLevel = (byte)newLevel;
            }
            else
                report.Add($"level: canon keeps L{merged.CurrentLevel} (traveler came home at L{traveler.CurrentLevel})");

            if (merged.Format >= 2 && traveler.Format >= 2 && projection.Format >= 2)
            {
                int fGain = traveler.CurrentFriendship - projection.CurrentFriendship;
                int newFriendship = Math.Min(255, merged.CurrentFriendship + Math.Max(0, fGain));
                if (newFriendship > merged.CurrentFriendship)
                {
                    report.Add($"friendship: +{newFriendship - merged.CurrentFriendship} gained on loan ({merged.CurrentFriendship} -> {newFriendship})");
                    merged.CurrentFriendship = (byte)newFriendship;
                }
            }

            if (traveler.IsNicknamed && !string.Equals(traveler.Nickname, projection.Nickname, StringComparison.Ordinal))
            {
                CommonEdits.SetNickname(merged, traveler.Nickname);
                report.Add($"nickname: adopted '{traveler.Nickname}' (renamed on loan)");
            }

            MergeEvs(merged, traveler, report);

            // Law 3/4 gate: a merge may never leave canon illegal. Fall back progressively.
            merged.RefreshChecksum();
            if (!new LegalityAnalysis(merged).Valid)
            {
                var lvlOnly = canon.Clone();
                lvlOnly.CurrentLevel = merged.CurrentLevel; // the delta-reconciled level computed above
                lvlOnly.RefreshChecksum();
                if (new LegalityAnalysis(lvlOnly).Valid)
                {
                    merged = lvlOnly;
                    report.Add("some merges rejected by the legality gate; kept the level watermark only");
                }
                else
                {
                    merged = canon.Clone();
                    report.Add("merge rejected by the legality gate; canon unchanged");
                }
            }
        }
        report.Add("passport discarded - true origin restored (canon never wore it)");
        return (merged, report, outgrown);
    }

    /// <summary>EV / Stat-Exp merge: max-per-stat with legal clamps (open decision #2 default).
    /// Cross-era stat systems don't translate yet; canon keeps its own.</summary>
    static void MergeEvs(PKM merged, PKM traveler, List<string> report)
    {
        if (merged.Format >= 3 != traveler.Format >= 3)
        {
            report.Add("EVs: cross-era stat systems differ; canon keeps its own (open decision #2)");
            return;
        }
        int[] m = { merged.EV_HP, merged.EV_ATK, merged.EV_DEF, merged.EV_SPE, merged.EV_SPA, merged.EV_SPD };
        int[] t = { traveler.EV_HP, traveler.EV_ATK, traveler.EV_DEF, traveler.EV_SPE, traveler.EV_SPA, traveler.EV_SPD };
        var mergedVals = m.Zip(t, Math.Max).ToArray();
        if (merged.Format >= 3)
        {
            for (int i = 0; i < 6; i++) mergedVals[i] = Math.Min(mergedVals[i], 252);
            while (mergedVals.Sum() > 510)
            {
                int big = Array.IndexOf(mergedVals, mergedVals.Max());
                mergedVals[big] = Math.Max(0, mergedVals[big] - (mergedVals.Sum() - 510));
            }
        }
        if (mergedVals.SequenceEqual(m)) return;
        (merged.EV_HP, merged.EV_ATK, merged.EV_DEF, merged.EV_SPE, merged.EV_SPA, merged.EV_SPD) =
            (mergedVals[0], mergedVals[1], mergedVals[2], mergedVals[3], mergedVals[4], mergedVals[5]);
        report.Add(merged.Format >= 3
            ? "EVs: merged max-per-stat (clamped 252/510)"
            : "Stat Exp: merged max-per-stat");
    }

    static string? MergeRelearnPool(string? existingJson, PKM projection, PKM traveler, PKM merged, List<string> report)
    {
        var pool = existingJson is null
            ? new List<int>()
            : System.Text.Json.JsonSerializer.Deserialize<List<int>>(existingJson) ?? new List<int>();
        var gained = MovesOf(traveler).Except(MovesOf(projection))
            .Where(mv => !MovesOf(merged).Contains(mv) && !pool.Contains(mv)).ToArray();
        if (gained.Length > 0)
        {
            pool.AddRange(gained.Select(g => (int)g));
            var names = GameInfo.Strings.movelist;
            report.Add("relearn pool: banked " + string.Join(", ",
                gained.Select(g => g < names.Length ? names[g] : $"move#{g}")) + " (learned on loan)");
        }
        return pool.Count == 0 ? existingJson : System.Text.Json.JsonSerializer.Serialize(pool);
    }

    static ushort[] MovesOf(PKM pk)
    {
        Span<ushort> m = stackalloc ushort[4];
        pk.GetMoves(m);
        return m.ToArray().Where(x => x > 0).ToArray();
    }

    /// <summary>Species intentionally NOT compared - the traveler may have evolved on loan.
    /// DVs+TID+OT are gameplay-immutable; the ambiguity guard upstream catches collisions.</summary>
    static bool LooseGbMatch(PKM candidate, PKM projection) =>
        candidate is GBPKM c && projection is GBPKM p &&
        c.TID16 == p.TID16 && c.DV16 == p.DV16 &&
        string.Equals(c.OriginalTrainerName, p.OriginalTrainerName, StringComparison.Ordinal);

    // ---------------------------------------------------------------- write-off

    /// <summary>The one no-dupe exception (design section 6), journaled loudly: accept that the
    /// traveler is gone and unlock canon. If the traveler ever resurfaces, the echo sweep flags it.</summary>
    public static Bank.OpResult WriteOff(SqliteConnection db, long leaseId)
    {
        var lease = GetLease(db, leaseId);
        if ((string)lease["state"]! is not ("ACTIVE" or "LOST"))
            throw new InvalidOperationException($"lease #{leaseId} is {lease["state"]}, not ACTIVE/LOST");
        var vaultId = (string)lease["vault_mon_id"]!;
        Db.Exec(db, "UPDATE lease SET state='WRITTEN_OFF', updated_utc=$now WHERE id=$id", ("$now", Db.Now()), ("$id", leaseId));
        Db.Exec(db, "UPDATE vault_mon SET state='BANKED', updated_utc=$now WHERE id=$id", ("$now", Db.Now()), ("$id", vaultId));
        var msg = $"WRITE-OFF lease #{leaseId}: traveler abandoned in the field; canon unlocked. " +
                  "This is the one no-dupe exception - if the traveler resurfaces, the echo sweep will flag it.";
        var lid = Bank.Ledger(db, "write-off", vaultId, (long)lease["region_id"]!, msg, null, null);
        return new Bank.OpResult(msg, lid);
    }

    // ---------------------------------------------------------------- echoes

    public sealed record EchoHit(string VaultId, string? Nickname, string VaultState,
        long RegionId, string GameVersion, string SourcePath, long Box, long Slot, string Fp, string Why);

    /// <summary>
    /// Echo detection (design section 7): a fingerprint resident somewhere canon says it should
    /// not be - typically an old save-state resurrecting a mon that already left. Uses the last
    /// census, so rescan first. Gen 1/2 echoes are caught only when byte-identical (stale copies are).
    /// </summary>
    public static List<EchoHit> EchoSweep(SqliteConnection db)
    {
        var grants = Db.Query(db, """
            SELECT f.fp, f.kind, v.id vid, v.nickname, v.state vstate, v.home_region_id home,
                   l.state lstate, l.region_id lregion
            FROM fingerprint f
            JOIN vault_mon v ON v.id = f.vault_mon_id
            LEFT JOIN lease l ON l.id = f.lease_id
            """).GroupBy(g => (string)g["fp"]!).ToDictionary(g => g.Key, g => g.ToList());

        var echoes = new List<EchoHit>();
        foreach (var (fp, rows) in grants)
        {
            var hits = Db.Query(db, """
                SELECT rm.region_id, rm.box, rm.slot, r.game_version, r.source_path
                FROM region_mon rm JOIN region r ON r.id = rm.region_id WHERE rm.fp = $fp
                """, ("$fp", fp));
            if (hits.Count == 0) continue;

            // Where may this fingerprint legitimately live, according to canon state?
            var allowed = new HashSet<long>();
            foreach (var g in rows)
            {
                var vstate = (string)g["vstate"]!;
                var kind = (string)g["kind"]!;
                if (vstate == "ON_LOAN" && kind == "projection" && (string?)g["lstate"] == "ACTIVE" && g["lregion"] is long lr)
                    allowed.Add(lr);
                if (vstate == "WITHDRAWN" && kind == "canon" && g["home"] is long hr)
                    allowed.Add(hr);
            }

            var v0 = rows[0];
            var claimed = new HashSet<long>();
            foreach (var h in hits)
            {
                var hr = (long)h["region_id"]!;
                string? why = null;
                if (!allowed.Contains(hr))
                    why = (string)v0["vstate"]! switch
                    {
                        "BANKED" => "resident while canon is BANKED (stale save-state resurrection?)",
                        "ON_LOAN" => "resident outside the loan region",
                        "WITHDRAWN" => "resident away from its withdrawal home",
                        _ => "resident while canon says it should not exist anywhere",
                    };
                else if (!claimed.Add(hr))
                    why = "duplicate occurrence in its own region";
                if (why is not null)
                    echoes.Add(new EchoHit((string)v0["vid"]!, (string?)v0["nickname"], (string)v0["vstate"]!,
                        hr, (string?)h["game_version"] ?? "?", (string)h["source_path"]!,
                        (long)h["box"]!, (long)h["slot"]!, fp, why));
            }
        }
        return echoes;
    }

    /// <summary>One-tap echo resolution: zero the quarantined slot. Refuses anything the sweep
    /// does not currently flag - this can never delete a legitimate resident.</summary>
    public static Bank.OpResult Dissolve(SqliteConnection db, ParkPaths paths, long regionId, int box, int slot)
    {
        var region = Bank.GetRegion(db, regionId);
        Guard.RequireWritable(db, regionId);
        Guard.RequireQuiet();
        var loaded = SaveIO.Load((string)region["source_path"]!)
                     ?? throw new InvalidOperationException("region save failed to load");
        Census.IndexRegion(db, loaded); // decide on fresh facts, not a stale census

        var echo = EchoSweep(db).FirstOrDefault(e => e.RegionId == regionId && e.Box == box && e.Slot == slot)
                   ?? throw new InvalidOperationException(
                       $"region {regionId} box {box} slot {slot} is not a quarantined echo - refusing to touch it");

        var sav = loaded.Sav;
        int flat = box * sav.BoxSlotCount + slot;
        var pk = sav.BoxData[flat];
        if (pk.Species == 0 || Bank.FingerprintOf(pk) != echo.Fp)
            throw new InvalidOperationException("slot changed since the sweep - rerun `echoes`");

        var slotKey = Bank.PresenceKeyOf(pk);
        var msg = $"echo dissolved: {echo.Nickname} ({echo.Why}) removed from {echo.GameVersion} box {box} slot {slot}";
        var lid = Bank.BeginOp(db, paths, "echo-dissolve", echo.VaultId, regionId, loaded);
        int before = Bank.CountPresence(sav, slotKey);
        sav.SetBoxSlotAtIndex(sav.BlankPKM, flat);
        Bank.RunWrite(db, paths, lid, regionId, loaded,
            () => SaveIO.WriteBack(paths, loaded, $"r{regionId}_dissolve",
                reread => Bank.CountPresence(reread, slotKey) == before - 1),
            () => msg, () => { });
        Census.IndexRegion(db, SaveIO.Load(loaded.Path)!);
        return new Bank.OpResult(msg, lid);
    }

    static Dictionary<string, object?> GetLease(SqliteConnection db, long leaseId) =>
        Db.Query(db, "SELECT * FROM lease WHERE id=$id", ("$id", leaseId)).FirstOrDefault()
        ?? throw new InvalidOperationException($"lease #{leaseId} not found");
}
