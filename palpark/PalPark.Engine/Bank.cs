using Microsoft.Data.Sqlite;
using PKHeX.Core;

namespace PalPark.Engine;

/// <summary>Vault operations: deposit (save -> vault), withdraw (vault -> save), rollback.</summary>
public static class Bank
{
    public sealed record OpResult(string Summary, long LedgerId, CustomsDecl? Decl = null, object? Undo = null);

    public static OpResult Deposit(SqliteConnection db, ParkPaths paths, long regionId, int box, int slot, bool dryRun)
    {
        var region = GetRegion(db, regionId);
        Guard.RequireWritable(db, regionId);
        Guard.RequireQuiet();
        var loaded = SaveIO.Load((string)region["source_path"]!)
                     ?? throw new InvalidOperationException("region save failed to load");
        var sav = loaded.Sav;

        if (box < 0)
            throw new InvalidOperationException("party mons can't be banked yet - box the mon in-game first");
        int flat = box * sav.BoxSlotCount + slot;
        var boxData = sav.BoxData;
        if (flat < 0 || flat >= boxData.Count) throw new ArgumentException($"box {box} slot {slot} out of range");
        var pk = boxData[flat];
        if (pk.Species == 0) throw new InvalidOperationException($"box {box} slot {slot} is empty");

        var monKey = PresenceKeyOf(pk);

        // A traveler on an active lease must come home through homecoming (reconcile + canon
        // unlock), never through a fresh deposit that would fork its identity.
        var activeLease = Db.Query(db,
            "SELECT id FROM lease WHERE projection_pkey=$k AND state='ACTIVE'", ("$k", monKey)).FirstOrDefault();
        if (activeLease is not null)
            throw new InvalidOperationException(
                $"this mon is the traveler of active lease #{activeLease["id"]} - use `return {activeLease["id"]}` instead");

        // Same-mon identity across legs: a previously-withdrawn mon coming back reuses its
        // vault row (continuous journey) instead of minting a second identity.
        var returning = Db.Query(db, """
            SELECT v.id, v.format, v.blob_sha FROM fingerprint f JOIN vault_mon v ON v.id=f.vault_mon_id
            WHERE f.fp=$k AND f.kind='pkey' AND v.state='WITHDRAWN'
            """, ("$k", monKey)).FirstOrDefault();

        // Era model (design Appendix Z): the mon is an ENTITY; its active record is the era
        // it currently LIVES as, in BOTH directions -- a returning emigrant's embodiment
        // becomes the active record. Lossless: every record it has ever worn stays on the
        // records shelf (vault_record), so an era change is a story event, never a loss.
        bool eraChange = returning is not null &&
                         !string.Equals(pk.Extension, (string)returning["format"]!, StringComparison.Ordinal);

        var hackOrigin = HackStatusOf(db, regionId);
        var summary = $"deposit {pk.Nickname} (#{pk.Species} L{pk.CurrentLevel}{(pk.IsShiny ? " SHINY" : "")}, OT {pk.OriginalTrainerName}) " +
                      $"from {region["game_version"]} [{Path.GetFileName((string)region["source_path"]!)}] box {box} slot {slot}" +
                      (hackOrigin != "" ? $" [from a {(hackOrigin == "hack" ? "ROM hack" : "modified game")} - marked *]" : "") +
                      (eraChange ? $" [record updated to {GenLabel(pk.Extension)} - the {GenLabel((string)returning!["format"]!)} record is kept]" : "") +
                      (returning is not null ? $" (returning traveler, vault {returning["id"]})" : "");
        if (dryRun) return new OpResult("[dry-run] " + summary, -1);

        // The stored record is the mon as it lived (the embodiment IS the truth); the prior
        // record is preserved on the shelf below, so nothing is replaced, only succeeded.
        var record = pk;
        var blobSha = BlobStore.PutBlob(paths, BytesOf(record), record.Extension);
        var vaultId = returning is not null ? (string)returning["id"]! : Guid.NewGuid().ToString("N")[..12];

        // Zero the slot, then Scribe it to disk. Gen 1/2 boxes are packed lists (removal
        // compacts the box), so verify by occurrence count of the mon's bytes, not by slot.
        var ledgerId = BeginOp(db, paths, "deposit", vaultId, regionId, loaded);
        int before = CountPresence(sav, monKey);
        sav.SetBoxSlotAtIndex(sav.BlankPKM, flat);
        RunWrite(db, paths, ledgerId, regionId, loaded,
            () => SaveIO.WriteBack(paths, loaded, $"r{regionId}_deposit",
                reread => CountPresence(reread, monKey) == before - 1),
            () => summary, () =>
        {
            // hack_origin is a latch: once a mon has come out of a hack/modified save it wears
            // the badge forever (section 10 permanent badge) -- a later clean deposit of the
            // same traveler never launders it, and it can escalate modified -> hack but never drop.
            if (returning is not null)
                Db.Exec(db, """
                    UPDATE vault_mon SET species=$sp, nickname=$n, level=$l, is_shiny=$sh, ot=$ot,
                      format=$f, blob_sha=$b, state='BANKED', home_region_id=$r,
                      hack_origin=CASE WHEN $ho='hack' OR hack_origin='hack' THEN 'hack'
                                       WHEN $ho='modified' OR hack_origin='modified' THEN 'modified'
                                       ELSE '' END,
                      updated_utc=$now WHERE id=$id
                    """,
                    ("$id", vaultId), ("$sp", (long)record.Species), ("$n", record.Nickname), ("$l", (long)record.CurrentLevel),
                    ("$sh", record.IsShiny ? 1L : 0L), ("$ot", record.OriginalTrainerName), ("$f", record.Extension),
                    ("$b", blobSha), ("$r", regionId), ("$ho", hackOrigin), ("$now", Db.Now()));
            else
                Db.Exec(db, """
                    INSERT INTO vault_mon (id, species, nickname, level, is_shiny, ot, format, blob_sha, state, home_region_id, hack_origin, created_utc, updated_utc)
                    VALUES ($id,$sp,$n,$l,$sh,$ot,$f,$b,'BANKED',$r,$ho,$now,$now)
                    """,
                    ("$id", vaultId), ("$sp", (long)record.Species), ("$n", record.Nickname), ("$l", (long)record.CurrentLevel),
                    ("$sh", record.IsShiny ? 1L : 0L), ("$ot", record.OriginalTrainerName), ("$f", record.Extension),
                    ("$b", blobSha), ("$r", regionId), ("$ho", hackOrigin), ("$now", Db.Now()));
            // Records shelf: the new active record always shelves; on an era change the prior
            // record is (re-)shelved explicitly -- belt-and-suspenders over the open-time sweep.
            ShelveRecord(db, vaultId, record.Extension, blobSha, "deposit");
            if (returning is not null)
                ShelveRecord(db, vaultId, (string)returning["format"]!, (string)returning["blob_sha"]!, "prior record");
            RecordFingerprint(db, FingerprintOf(pk), vaultId, "canon", null);
            RecordFingerprint(db, monKey, vaultId, "pkey", null);
        });
        Census.IndexRegion(db, SaveIO.Load(loaded.Path)!);
        return new OpResult(summary + $" -> vault {vaultId}", ledgerId,
            Undo: new { op = "withdraw", vault_id = vaultId, region = regionId });
    }

    public static OpResult Withdraw(SqliteConnection db, ParkPaths paths, string vaultId, long regionId, bool dryRun)
    {
        var mon = Db.Query(db, "SELECT * FROM vault_mon WHERE id=$id", ("$id", vaultId)).FirstOrDefault()
                  ?? throw new InvalidOperationException($"vault mon {vaultId} not found");
        if ((string)mon["state"]! != "BANKED")
            throw new InvalidOperationException($"vault mon {vaultId} is {mon["state"]}, not BANKED");

        var region = GetRegion(db, regionId);
        Guard.RequireWritable(db, regionId);
        Guard.RequireQuiet();
        var loaded = SaveIO.Load((string)region["source_path"]!)
                     ?? throw new InvalidOperationException("region save failed to load");
        var sav = loaded.Sav;

        var blob = BlobStore.GetBlob(paths, (string)mon["blob_sha"]!);
        PKM pk = PkmOf(blob, (string)mon["format"]!, sav.Context);

        // Going home (same region it came from) = permissive. Any other border = full customs:
        // eligibility -> conversion/re-expression -> passport -> legality gate (Law 4).
        bool crossing = mon["home_region_id"] is not long home || home != regionId;
        string declText = "";
        CustomsDecl? decl = null;
        if (crossing || pk.GetType() != sav.PKMType)
        {
            bool hack = RegionLooksHack(db, mon["home_region_id"] as long?);
            decl = Customs.Evaluate(pk, sav, (string?)region["game_version"] ?? sav.Version.ToString(), hack,
                destIsHack: RegionLooksHack(db, regionId));
            declText = decl.Render();
            if (dryRun) return new OpResult(declText.TrimEnd(), -1, decl);
            if (!decl.Eligible) throw new InvalidOperationException("customs blocked: " + decl.BlockReason);
            if (!decl.Legal) throw new InvalidOperationException(
                "customs blocked: no legal representation constructible:\n" + string.Join('\n', decl.LegalityReport));
            pk = decl.Result!;
        }

        var boxData = sav.BoxData;
        int flat = Enumerable.Range(0, boxData.Count).FirstOrDefault(i => boxData[i].Species == 0, -1);
        if (flat < 0) throw new InvalidOperationException("no free box slot in target save");

        var summary = $"withdraw {mon["nickname"]} (#{mon["species"]} L{mon["level"]}) as {pk.GetType().Name} " +
                      $"to {region["game_version"]} [{Path.GetFileName((string)region["source_path"]!)}] " +
                      $"box {flat / sav.BoxSlotCount} slot {flat % sav.BoxSlotCount}";
        if (dryRun) return new OpResult("[dry-run] " + summary, -1);

        pk.RefreshChecksum(); // freshly-minted projections carry stale checksums
        var monKey = PresenceKeyOf(pk);
        var ledgerId = BeginOp(db, paths, "withdraw", vaultId, regionId, loaded);
        int before = CountPresence(sav, monKey);
        sav.SetBoxSlotAtIndex(pk, flat);
        RunWrite(db, paths, ledgerId, regionId, loaded,
            () => SaveIO.WriteBack(paths, loaded, $"r{regionId}_withdraw",
                reread => CountPresence(reread, monKey) == before + 1),
            () => summary, () =>
        {
            Db.Exec(db, "UPDATE vault_mon SET state='WITHDRAWN', home_region_id=$r, updated_utc=$now WHERE id=$id",
                ("$r", regionId), ("$now", Db.Now()), ("$id", vaultId));
            // The as-withdrawn embodiment is this mon's current identity: record it so a future
            // deposit recognizes the same mon across legs instead of minting a second vault row.
            RecordFingerprint(db, FingerprintOf(pk), vaultId, "canon", null);
            RecordFingerprint(db, monKey, vaultId, "pkey", null);
        });
        Census.IndexRegion(db, SaveIO.Load(loaded.Path)!);
        return new OpResult(declText.Length > 0 ? declText + summary : summary, ledgerId, decl);
    }

    public static OpResult Rollback(SqliteConnection db, ParkPaths paths, long ledgerId)
    {
        var entry = Db.Query(db, "SELECT * FROM ledger WHERE id=$id", ("$id", ledgerId)).FirstOrDefault()
                    ?? throw new InvalidOperationException($"ledger entry {ledgerId} not found");
        var preSha = (string?)entry["snapshot_pre_sha"] ?? throw new InvalidOperationException("entry has no pre-snapshot");
        var regionId = (long)entry["region_id"]!;
        var region = GetRegion(db, regionId);
        Guard.RequireQuiet();   // locks don't block recovery; a running game does
        var snap = Db.Query(db, "SELECT * FROM save_snapshot WHERE sha=$s", ("$s", preSha)).FirstOrDefault()
                   ?? throw new InvalidOperationException($"snapshot {preSha} not recorded");

        var bytes = File.ReadAllBytes((string)snap["path"]!);
        if (BlobStore.Sha(bytes) != preSha) throw new InvalidOperationException("snapshot file corrupted (sha mismatch)");
        BlobStore.WriteAtomic((string)region["source_path"]!, bytes);

        var summary = $"rollback of ledger #{ledgerId} ({entry["op"]}) onto {Path.GetFileName((string)region["source_path"]!)}";
        var id = Ledger(db, "rollback", (string?)entry["vault_mon_id"], regionId, summary, null, preSha);
        Census.IndexRegion(db, SaveIO.Load((string)region["source_path"]!)!);
        return new OpResult(summary, id);
    }

    /// <summary>Cross-game move in one op: deposit source mon to vault, customs-withdraw into target.</summary>
    public static OpResult Transfer(SqliteConnection db, ParkPaths paths, long srcRegion, int box, int slot, long dstRegion, bool dryRun)
    {
        if (dryRun)
        {
            // Preview without touching anything: evaluate customs on the source mon directly.
            var region = GetRegion(db, srcRegion);
            var dst = GetRegion(db, dstRegion);
            Guard.RequireWritable(db, srcRegion);
            Guard.RequireWritable(db, dstRegion);
            Guard.RequireQuiet();
            var loaded = SaveIO.Load((string)region["source_path"]!)
                         ?? throw new InvalidOperationException("source save failed to load");
            var pk = loaded.Sav.BoxData[box * loaded.Sav.BoxSlotCount + slot];
            if (pk.Species == 0) throw new InvalidOperationException("source slot is empty");
            var dstSav = SaveIO.Load((string)dst["source_path"]!)
                         ?? throw new InvalidOperationException("target save failed to load");
            var decl = Customs.Evaluate(pk, dstSav.Sav, (string?)dst["game_version"] ?? "?",
                RegionLooksHack(db, srcRegion), destIsHack: RegionLooksHack(db, dstRegion));
            return new OpResult(decl.Render().TrimEnd(), -1, decl);
        }
        var dep = Deposit(db, paths, srcRegion, box, slot, dryRun: false);
        var vaultId = (string)Db.Scalar(db, "SELECT id FROM vault_mon ORDER BY created_utc DESC, rowid DESC LIMIT 1")!;
        var wd = Withdraw(db, paths, vaultId, dstRegion, dryRun: false);
        return new OpResult(dep.Summary + "\n" + wd.Summary, wd.LedgerId);
    }

    /// <summary>Hack-quarantine input for customs: hash-proven rom_status when the census
    /// has one ('hack' by name, 'modified' = hash unknown to the signature DB -- treat as
    /// hack), filename heuristic as the fallback. 'verified'/'' stay vanilla.</summary>
    /// <summary>One row per era-record a mon has ever worn (design Appendix Z: the records
    /// shelf). INSERT OR IGNORE: shelving the same body twice is a no-op.</summary>
    internal static void ShelveRecord(SqliteConnection db, string vaultId, string format, string blobSha, string note) =>
        Db.Exec(db, """
            INSERT OR IGNORE INTO vault_record (vault_mon_id, format, blob_sha, acquired_utc, note)
            VALUES ($v,$f,$b,$t,$n)
            """, ("$v", vaultId), ("$f", format), ("$b", blobSha), ("$t", Db.Now()), ("$n", note));

    static readonly string[] Roman = { "?", "I", "II", "III", "IV", "V", "VI", "VII" };

    /// <summary>On-screen era name for a pkN format string -- ledger copy never says pk-codes.</summary>
    internal static string GenLabel(string format)
    {
        int n = EraRank(format);
        return n > 0 && n < Roman.Length ? "Gen " + Roman[n] : format;
    }

    /// <summary>pkN format string -> era number. Unknown -> 0.</summary>
    static int EraRank(string format) =>
        format.Length == 3 && format.StartsWith("pk", StringComparison.Ordinal) && char.IsAsciiDigit(format[2])
            ? format[2] - '0' : 0;

    internal static bool RegionLooksHack(SqliteConnection db, long? regionId) =>
        HackStatusOf(db, regionId) != "";

    /// <summary>Badge-grade version of RegionLooksHack: '' (vanilla) / 'modified' / 'hack'.
    /// Deposit stamps this onto vault_mon.hack_origin so the mon wears its origin
    /// permanently (section 10), even after home_region_id moves or nulls out.</summary>
    internal static string HackStatusOf(SqliteConnection db, long? regionId)
    {
        if (regionId is not long id) return "";
        var row = Db.Query(db, "SELECT source_path, rom_status FROM region WHERE id=$id", ("$id", id)).FirstOrDefault();
        if (row is null) return "";
        var rs = row.TryGetValue("rom_status", out var v) ? v as string : null;
        if (rs is "hack" or "modified") return rs;
        if (rs is "verified") return "";
        return ((string)row["source_path"]!).Contains("(Hack)", StringComparison.OrdinalIgnoreCase) ? "hack" : "";
    }

    /// <summary>
    /// Identity fingerprint for presence checks across a save write. Gen 3+ has durable
    /// per-mon identity (PID/TID/SID); Gen 1/2 has no PID, but box storage round-trips its
    /// data block byte-exactly, so the block sha serves. Full-byte compares are too brittle:
    /// box storage normalizes party stats and checksums on the way in.
    /// </summary>
    public static string FingerprintOf(PKM pk) =>
        pk.Format >= 3
            ? $"{pk.Species}-{pk.PID:X8}-{pk.TID16}-{pk.SID16}"
            : $"{pk.Species}-" + BlobStore.Sha(pk.Data.ToArray());

    /// <summary>
    /// Presence key for write-path verification and identity guards, built only from fields
    /// gameplay cannot change. Gen 3+: PID/TID/SID (species excluded - evolution is normal).
    /// Gen 1/2: species+TID+DVs+OT - byte-shas are useless here because box storage normalizes
    /// party stats/PP, so any healed or leveled copy would false-negative. Species is kept for
    /// Gen 1/2 to avoid cross-mon collisions; the looser homecoming matcher handles evolutions.
    /// </summary>
    public static string PresenceKeyOf(PKM pk) =>
        pk.Format >= 3
            ? $"{pk.PID:X8}-{pk.TID16}-{pk.SID16}"
            : pk is GBPKM gb
                ? $"{gb.Species}-{gb.TID16}-{gb.DV16:X4}-{gb.OriginalTrainerName}"
                : FingerprintOf(pk);

    /// <summary>How many box mons in this save match this presence key.</summary>
    public static int CountPresence(SaveFile sav, string presenceKey) =>
        sav.BoxData.Count(p => p.Species > 0 && PresenceKeyOf(p) == presenceKey);

    /// <summary>Gen 1/2 mons carry nickname/OT outside pk.Data; the durable interchange form is
    /// the single-entry PokeList serialization (what a .pk1/.pk2 file is). Gen 3+ Data is complete.</summary>
    internal static byte[] BytesOf(PKM pk) => pk switch
    {
        PK1 p1 => PokeList1.WrapSingle(p1),
        PK2 p2 => PokeList2.WrapSingle(p2),
        _ => pk.Data.ToArray(),
    };

    public static PKM PkmOf(byte[] blob, string format, EntityContext context) => format switch
    {
        "pk1" => PokeList1.ReadFromSingle(blob),
        "pk2" => PokeList2.ReadFromSingle(blob),
        // Explicit constructors: PK6/PK7 are both 232 bytes, so EntityFormat's sniff is
        // ambiguous -- the stored vault format string is authoritative. pk3-5 pinned too
        // so a size collision can never misread a canon blob.
        "pk3" => new PK3(blob),
        "pk4" => new PK4(blob),
        "pk5" => new PK5(blob),
        "pk6" => new PK6(blob),
        "pk7" => new PK7(blob),
        _ => EntityFormat.GetFromBytes(blob, context)
             ?? throw new InvalidOperationException("blob did not parse as a PKM"),
    };

    internal static void RecordFingerprint(SqliteConnection db, string fp, string vaultId, string kind, long? leaseId) =>
        Db.Exec(db, """
            INSERT OR IGNORE INTO fingerprint (fp, vault_mon_id, kind, lease_id, created_utc)
            VALUES ($fp,$v,$k,$l,$now)
            """,
            ("$fp", fp), ("$v", vaultId), ("$k", kind), ("$l", leaseId), ("$now", Db.Now()));

    internal static Dictionary<string, object?> GetRegion(SqliteConnection db, long regionId) =>
        Db.Query(db, "SELECT * FROM region WHERE id=$id", ("$id", regionId)).FirstOrDefault()
        ?? throw new InvalidOperationException($"region {regionId} not found (run census)");

    internal static void RecordSnapshots(SqliteConnection db, ParkPaths paths, long regionId, string pre, string post, LoadedSave loaded)
    {
        foreach (var (sha, tag) in new[] { (pre, "pre"), (post, "post") })
        {
            var path = Directory.EnumerateFiles(paths.SnapshotDir, sha + "__*.bin").FirstOrDefault();
            Db.Exec(db, """
                INSERT OR IGNORE INTO save_snapshot (sha, region_id, bytes_len, taken_utc, reason, path)
                VALUES ($sha,$r,$len,$now,$why,$p)
                """,
                ("$sha", sha), ("$r", regionId), ("$len", (long)loaded.OriginalBytes.Length),
                ("$now", Db.Now()), ("$why", tag), ("$p", path ?? ""));
        }
    }

    internal static long Ledger(SqliteConnection db, string op, string? vaultId, long regionId, string detail, string? pre, string? post)
    {
        Db.Exec(db, """
            INSERT INTO ledger (ts_utc, op, vault_mon_id, region_id, detail, snapshot_pre_sha, snapshot_post_sha)
            VALUES ($t,$op,$v,$r,$d,$pre,$post)
            """,
            ("$t", Db.Now()), ("$op", op), ("$v", vaultId), ("$r", regionId), ("$d", detail), ("$pre", pre), ("$post", post));
        return (long)Db.Scalar(db, "SELECT last_insert_rowid()")!;
    }

    // ---- Two-phase write ledger (design section 15 power-yank safety) -------------------
    // Every save-writing op is bracketed: BeginOp stamps a durable 'pending' intent (with a
    // pre-snapshot) BEFORE the Scribe touches the file; RunWrite performs the write and then
    // commits the op's DB mutations ATOMICALLY with flipping the row to 'committed'. Because
    // the mutations and the flip share one transaction, a 'pending' row on the next start
    // provably means the canonical DB never advanced -> Recovery restores the file to the
    // pre-snapshot. See Recovery.VerifyIncompleteOps.

    /// <summary>Stamp the durable 'pending' intent + pre-snapshot. Call immediately before the
    /// Scribe write, after all validation. Returns the ledger id the op carries through.</summary>
    internal static long BeginOp(SqliteConnection db, ParkPaths paths, string op, string? vaultId, long regionId, LoadedSave loaded)
    {
        var (preSha, _) = BlobStore.PutSnapshot(paths, loaded.OriginalBytes, $"r{regionId}_{op}__pre");
        Db.Exec(db, """
            INSERT INTO ledger (ts_utc, op, vault_mon_id, region_id, detail, snapshot_pre_sha, state)
            VALUES ($t,$op,$v,$r,'(in progress)',$pre,'pending')
            """,
            ("$t", Db.Now()), ("$op", op), ("$v", vaultId), ("$r", regionId), ("$pre", preSha));
        return (long)Db.Scalar(db, "SELECT last_insert_rowid()")!;
    }

    /// <summary>Run the Scribe write, then commit the op's DB mutations atomically with the
    /// ledger flip to 'committed'. If the write throws, the pending row is marked 'aborted'
    /// (the Scribe already leaves the file at its original bytes). If a mutation throws, the
    /// transaction rolls back AND the save file is restored to its pre bytes -- the op leaves
    /// no trace in either store.</summary>
    internal static (string pre, string post) RunWrite(
        SqliteConnection db, ParkPaths paths, long ledgerId, long regionId, LoadedSave loaded,
        Func<(string pre, string post)> write, Func<string> detail, Action mutations)
    {
        (string pre, string post) r;
        try { r = write(); }
        catch { AbortOp(db, ledgerId, "write failed"); throw; }

        Db.Exec(db, "BEGIN");
        try
        {
            mutations();
            RecordSnapshots(db, paths, regionId, r.pre, r.post, loaded);
            // detail is deferred: ops whose summary needs an id minted inside the mutation
            // (e.g. a fresh lease #) build it here, after the mutation has run.
            Db.Exec(db, """
                UPDATE ledger SET state='committed', ts_utc=$t, detail=$d,
                  snapshot_pre_sha=$pre, snapshot_post_sha=$post WHERE id=$id
                """,
                ("$t", Db.Now()), ("$d", detail()), ("$pre", r.pre), ("$post", r.post), ("$id", ledgerId));
            Db.Exec(db, "COMMIT");
        }
        catch
        {
            try { Db.Exec(db, "ROLLBACK"); } catch { /* best effort */ }
            try { BlobStore.WriteAtomic(loaded.Path, loaded.OriginalBytes); } catch { /* startup recovery is the backstop */ }
            AbortOp(db, ledgerId, "commit failed - save restored");
            throw;
        }
        return r;
    }

    static void AbortOp(SqliteConnection db, long ledgerId, string reason)
    {
        try
        {
            Db.Exec(db, "UPDATE ledger SET state='aborted', detail=$d WHERE id=$id",
                ("$d", "(aborted - " + reason + ")"), ("$id", ledgerId));
        }
        catch { /* the row stays 'pending' and startup recovery reconciles it */ }
    }
}