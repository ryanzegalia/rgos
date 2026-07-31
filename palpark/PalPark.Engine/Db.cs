using Microsoft.Data.Sqlite;

namespace PalPark.Engine;

public static class Db
{
    public static SqliteConnection Open(ParkPaths paths)
    {
        var conn = new SqliteConnection($"Data Source={paths.DbPath}");
        conn.Open();
        Exec(conn, "PRAGMA journal_mode=WAL;");
        Init(conn);
        return conn;
    }

    static void Init(SqliteConnection c)
    {
        Exec(c, """
            CREATE TABLE IF NOT EXISTS region (
              id INTEGER PRIMARY KEY,
              source_path TEXT UNIQUE NOT NULL,
              game_version TEXT, ot TEXT, tid INTEGER, sid INTEGER,
              save_type TEXT, pkm_type TEXT,
              last_sha TEXT, last_mtime_utc TEXT, last_scan_utc TEXT,
              status TEXT NOT NULL DEFAULT 'ok',
              writable INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS region_mon (
              region_id INTEGER NOT NULL,
              box INTEGER NOT NULL, slot INTEGER NOT NULL,
              species INTEGER, nickname TEXT, level INTEGER, is_shiny INTEGER,
              ot TEXT, pkm_sha TEXT,
              PRIMARY KEY (region_id, box, slot)
            );
            CREATE TABLE IF NOT EXISTS vault_mon (
              id TEXT PRIMARY KEY,
              species INTEGER, nickname TEXT, level INTEGER, is_shiny INTEGER, ot TEXT,
              format TEXT, blob_sha TEXT NOT NULL,
              state TEXT NOT NULL,
              home_region_id INTEGER,
              created_utc TEXT NOT NULL, updated_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ledger (
              id INTEGER PRIMARY KEY,
              ts_utc TEXT NOT NULL,
              op TEXT NOT NULL,
              vault_mon_id TEXT, region_id INTEGER,
              detail TEXT,
              snapshot_pre_sha TEXT, snapshot_post_sha TEXT
            );
            CREATE TABLE IF NOT EXISTS save_snapshot (
              sha TEXT PRIMARY KEY,
              region_id INTEGER, bytes_len INTEGER,
              taken_utc TEXT NOT NULL, reason TEXT, path TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS lease (
              id INTEGER PRIMARY KEY,
              vault_mon_id TEXT NOT NULL,
              region_id INTEGER NOT NULL,
              state TEXT NOT NULL,
              terms_json TEXT NOT NULL,
              projection_blob_sha TEXT NOT NULL,
              projection_format TEXT NOT NULL,
              projection_fp TEXT NOT NULL,
              projection_pkey TEXT NOT NULL,
              declaration TEXT,
              homecoming TEXT,
              created_utc TEXT NOT NULL, updated_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS fingerprint (
              fp TEXT NOT NULL,
              vault_mon_id TEXT NOT NULL,
              kind TEXT NOT NULL,
              lease_id INTEGER,
              created_utc TEXT NOT NULL,
              PRIMARY KEY (fp, vault_mon_id, kind)
            );
            CREATE TABLE IF NOT EXISTS meta (
              k TEXT PRIMARY KEY, v TEXT
            );
            CREATE TABLE IF NOT EXISTS suitcase (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              vault_mon_id TEXT NOT NULL,
              lease_id INTEGER,
              category TEXT NOT NULL,
              payload_json TEXT NOT NULL,
              src_rom_status TEXT NOT NULL DEFAULT '',
              state TEXT NOT NULL DEFAULT 'PACKED',
              ts_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS vault_record (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              vault_mon_id TEXT NOT NULL,
              format TEXT NOT NULL,
              blob_sha TEXT NOT NULL,
              acquired_utc TEXT NOT NULL,
              note TEXT NOT NULL DEFAULT '',
              UNIQUE (vault_mon_id, format, blob_sha)
            );
            """);
        // The records shelf: one row per era-record a mon has ever worn (the mon is an
        // ENTITY; its body at any moment is one record; nothing it wore is ever lost).
        // Blobs are content-addressed and immortal, so this only indexes them. Runs every
        // open as a self-healing catch-all: any canon write a code path forgot to shelve
        // gets shelved here.
        Exec(c, """
            INSERT OR IGNORE INTO vault_record (vault_mon_id, format, blob_sha, acquired_utc, note)
            SELECT id, format, blob_sha, updated_utc, 'sweep' FROM vault_mon
            WHERE blob_sha IS NOT NULL AND blob_sha != '' AND format IS NOT NULL
            """);
        // Additive migrations for DBs created before the Loans phase.
        AddColumn(c, "region_mon", "fp TEXT");
        // first-run reveal ("Your oldest: BULBA, met 2019 in LeafGreen"): met year +
        // origin game are censused per mon so the summary can find the oldest cheaply
        AddColumn(c, "region_mon", "met_year INTEGER");
        AddColumn(c, "region_mon", "origin_game TEXT");
        AddColumn(c, "vault_mon", "relearn_json TEXT");
        AddColumn(c, "lease", "projection_format TEXT");
        AddColumn(c, "lease", "projection_pkey TEXT");
        AddColumn(c, "region", "rom_status TEXT NOT NULL DEFAULT ''");
        // Two-phase op state (design section 15 power-yank safety): a write op stamps its
        // ledger row 'pending' before it touches the save, then flips it to 'committed'
        // inside the same transaction that commits its DB mutations. A crash between leaves
        // a 'pending' row that Recovery.VerifyIncompleteOps rolls back on next start. Legacy
        // rows (and all single-shot non-write ops: census/tripwire/timemachine/lost) default
        // 'committed' -- they are complete the instant they are inserted.
        AddColumn(c, "ledger", "state TEXT NOT NULL DEFAULT 'committed'");
        // Permanent hack-origin badge (design section 10): stamped at deposit from the
        // source region's rom_status and latched -- it survives home_region_id moving or
        // nulling out on an outgrown homecoming. One-time backfill from current home.
        AddColumn(c, "vault_mon", "hack_origin TEXT NOT NULL DEFAULT ''");
        if (Scalar(c, "SELECT v FROM meta WHERE k='hack_origin_backfilled'") is null)
        {
            Exec(c, """
                UPDATE vault_mon SET hack_origin = COALESCE((
                  SELECT CASE WHEN r.rom_status IN ('hack','modified') THEN r.rom_status
                              WHEN r.rom_status='verified' THEN ''
                              WHEN r.source_path LIKE '%(Hack)%' THEN 'hack'
                              ELSE '' END
                  FROM region r WHERE r.id = vault_mon.home_region_id), '')
                WHERE hack_origin=''
                """);
            Exec(c, "INSERT INTO meta (k, v) VALUES ('hack_origin_backfilled', $t)", ("$t", Now()));
        }
        // One-time safety migration (2026-07-09): pre-existing REAL saves flip to
        // write-protected; only the sandbox stays writable. Users unlock per save
        // from the deck's lock pill -- census never re-locks an unlocked save.
        if (Scalar(c, "SELECT v FROM meta WHERE k='writable_default_migrated'") is null)
        {
            Exec(c, "UPDATE region SET writable=0 WHERE source_path NOT LIKE '/storage/palpark-sandbox/%'");
            Exec(c, "INSERT INTO meta (k, v) VALUES ('writable_default_migrated', $t)", ("$t", Now()));
        }
    }

    static void AddColumn(SqliteConnection c, string table, string colDef)
    {
        try { Exec(c, $"ALTER TABLE {table} ADD COLUMN {colDef};"); }
        catch (SqliteException) { /* column already exists */ }
    }

    public static void Exec(SqliteConnection c, string sql, params (string, object?)[] args)
    {
        using var cmd = c.CreateCommand();
        cmd.CommandText = sql;
        foreach (var (k, v) in args) cmd.Parameters.AddWithValue(k, v ?? DBNull.Value);
        cmd.ExecuteNonQuery();
    }

    public static object? Scalar(SqliteConnection c, string sql, params (string, object?)[] args)
    {
        using var cmd = c.CreateCommand();
        cmd.CommandText = sql;
        foreach (var (k, v) in args) cmd.Parameters.AddWithValue(k, v ?? DBNull.Value);
        return cmd.ExecuteScalar();
    }

    public static List<Dictionary<string, object?>> Query(SqliteConnection c, string sql, params (string, object?)[] args)
    {
        using var cmd = c.CreateCommand();
        cmd.CommandText = sql;
        foreach (var (k, v) in args) cmd.Parameters.AddWithValue(k, v ?? DBNull.Value);
        using var r = cmd.ExecuteReader();
        var rows = new List<Dictionary<string, object?>>();
        while (r.Read())
        {
            var row = new Dictionary<string, object?>();
            for (int i = 0; i < r.FieldCount; i++) row[r.GetName(i)] = r.IsDBNull(i) ? null : r.GetValue(i);
            rows.Add(row);
        }
        return rows;
    }

    public static string Now() => DateTime.UtcNow.ToString("o");
}