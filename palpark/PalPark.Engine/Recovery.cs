using Microsoft.Data.Sqlite;

namespace PalPark.Engine;

/// <summary>Startup self-heal for interrupted writes (design section 15, the power-yank row).
///
/// Every save-writing op is two-phased (Bank.BeginOp / Bank.RunWrite): it stamps a durable
/// 'pending' ledger row + a pre-snapshot BEFORE the Scribe touches the file, then flips the
/// row to 'committed' inside the SAME transaction that commits its DB mutations. So if the
/// engine is killed mid-op (power yank), the only survivors are 'pending' rows -- and a
/// 'pending' row provably means the canonical DB never advanced. The safe reconciliation is
/// therefore to put the save file back to its pre bytes, so file and DB agree again as if the
/// op had never begun. Rolling forward is impossible (the op's intent isn't reconstructable);
/// rolling back always is (the pre-snapshot is content-addressed on disk).</summary>
public static class Recovery
{
    /// <summary>Reconcile every non-terminal ledger op. Idempotent and a cheap no-op when
    /// nothing is pending. Returns the number of ops recovered.</summary>
    public static int VerifyIncompleteOps(SqliteConnection db, ParkPaths paths, TextWriter? log = null)
    {
        var pending = Db.Query(db,
            "SELECT id, op, region_id, snapshot_pre_sha FROM ledger WHERE state='pending' ORDER BY id");
        if (pending.Count == 0) return 0;

        int recovered = 0;
        foreach (var row in pending)
        {
            long ledgerId = (long)row["id"]!;
            string op = row["op"] as string ?? "?";
            var regionId = row["region_id"] as long?;
            var preSha = row["snapshot_pre_sha"] as string;

            string note;
            if (regionId is long rid && !string.IsNullOrEmpty(preSha))
            {
                var region = Db.Query(db, "SELECT source_path FROM region WHERE id=$i", ("$i", rid)).FirstOrDefault();
                var path = region?["source_path"] as string;
                var snap = Directory.EnumerateFiles(paths.SnapshotDir, preSha + "__*.bin").FirstOrDefault();

                if (path is null || !File.Exists(path))
                    note = "region save is gone - nothing to restore";
                else if (snap is null)
                    // No pre-snapshot on disk means BeginOp did not finish writing it, which
                    // means the Scribe never ran either -- the file is still the original.
                    note = "no pre-snapshot on disk (write never landed)";
                else if (BlobStore.Sha(File.ReadAllBytes(path)) == preSha)
                    note = "save unchanged on disk (write never landed)";
                else
                {
                    BlobStore.WriteAtomic(path, File.ReadAllBytes(snap));
                    note = "save rolled back to pre-snapshot";
                }
            }
            else note = "no region/pre-snapshot recorded - nothing to restore";

            Db.Exec(db, "UPDATE ledger SET state='aborted', detail=$d WHERE id=$id",
                ("$d", $"interrupted {op} recovered on startup - {note}"), ("$id", ledgerId));
            log?.WriteLine($"[recovery] ledger #{ledgerId} {op}: {note}");
            recovered++;
        }
        log?.WriteLine($"[recovery] {recovered} interrupted op(s) reconciled");
        return recovered;
    }
}
