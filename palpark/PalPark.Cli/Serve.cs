// palpark serve -- the P4 REST slice (design section 12).
// HttpListener on localhost (no framework deps; single-file publish stays ~101MB).
// dlplay lifecycle: on-demand start, idle-stop when no deck is connected.
// The engine stays the ONLY writer; every mutating call is serialized through one gate.
using System.Collections.Concurrent;
using System.Net;
using System.Text;
using System.Text.Json;
using Microsoft.Data.Sqlite;
using PalPark.Engine;
using PKHeX.Core;

namespace PalPark.Cli;

public static class Serve
{
    static readonly JsonSerializerOptions Json = new() { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };
    static readonly SemaphoreSlim Gate = new(1, 1);                 // one SqliteConnection, one writer
    static readonly TimeSpan GateBusyTimeout = TimeSpan.FromSeconds(30);  // bound so a wedged op can't hang the deck
    static readonly ConcurrentDictionary<string, Plan> Plans = new();
    static readonly ConcurrentDictionary<Guid, StreamWriter> SseClients = new();
    static DateTime _lastActivity = DateTime.UtcNow;

    sealed record Plan(string Id, string Op, JsonElement Args, Dictionary<long, string> RegionShas,
                       string Declaration, DateTime CreatedUtc);

    public static int Run(string[] args, SqliteConnection db, ParkPaths paths)
    {
        int port = ArgInt(args, "--port") ?? 8490;
        string bind = ArgStr(args, "--bind") ?? "127.0.0.1";
        int idleMin = ArgInt(args, "--idle") ?? 15;
        var roots = (ArgStr(args, "--roots") ?? "/storage/roms/savestates,/storage/roms/nds")
            .Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
        string? staticDir = ArgStr(args, "--static")
            ?? (Directory.Exists(Path.Combine(AppContext.BaseDirectory, "static"))
                ? Path.Combine(AppContext.BaseDirectory, "static") : null);

        var listener = new HttpListener();
        listener.Prefixes.Add($"http://{bind}:{port}/");
        listener.Start();
        Console.WriteLine($"palpark serve on http://{bind}:{port}/  data={paths.DataDir}  " +
                          $"idle-stop={(idleMin > 0 ? idleMin + "m" : "off")}  static={(staticDir ?? "none")}");

        if (idleMin > 0)
            _ = new Timer(_ =>
            {
                if (SseClients.IsEmpty && DateTime.UtcNow - _lastActivity > TimeSpan.FromMinutes(idleMin))
                {
                    Console.WriteLine("idle-stop: no deck connected, going back to sleep");
                    Environment.Exit(0);
                }
            }, null, TimeSpan.FromMinutes(1), TimeSpan.FromMinutes(1));

        while (true)
        {
            var ctx = listener.GetContext();
            _ = Task.Run(() => Handle(ctx, db, paths, roots, staticDir));
        }
    }

    static void Handle(HttpListenerContext ctx, SqliteConnection db, ParkPaths paths, string[] roots, string? staticDir)
    {
        var req = ctx.Request;
        var res = ctx.Response;
        res.Headers["Access-Control-Allow-Origin"] = "*";
        res.Headers["Access-Control-Allow-Headers"] = "Content-Type";
        try
        {
            if (req.HttpMethod == "OPTIONS") { res.StatusCode = 204; res.Close(); return; }
            var path = req.Url!.AbsolutePath.TrimEnd('/');
            if (path.Length == 0) path = "/";
            if (path != "/api/events") _lastActivity = DateTime.UtcNow;

            if (path == "/api/events") { Sse(ctx); return; }   // held open; never closes here

            object? body;
            int status = 200;
            // Bounded single-writer gate: if a request can't get it in time, a bank op is
            // wedged -- return 503 'busy' so the poller/UI stays responsive instead of blocking
            // forever behind a stuck write. The write itself stays crash-safe via the ledger.
            if (!Gate.Wait(GateBusyTimeout))
                (status, body) = (503, new { error = "busy - a bank operation is still running; try again in a moment" });
            else
                try { (status, body) = Route(req, path, db, paths, roots); }
                finally { Gate.Release(); }

            if (status == 404 && req.HttpMethod == "GET" && staticDir is not null)
            { Static(res, staticDir, path); return; }

            var bytes = Encoding.UTF8.GetBytes(JsonSerializer.Serialize(body, Json));
            res.StatusCode = status;
            res.ContentType = "application/json";
            res.ContentLength64 = bytes.Length;
            res.OutputStream.Write(bytes);
            res.Close();
        }
        catch (Exception ex)
        {
            try
            {
                var bytes = Encoding.UTF8.GetBytes(JsonSerializer.Serialize(new { error = ex.Message }, Json));
                res.StatusCode = 500;
                res.ContentType = "application/json";
                res.OutputStream.Write(bytes);
                res.Close();
            }
            catch { /* client gone */ }
        }
    }

    /// <summary>Regions the deck shows: file still on disk, byte-identical duplicates collapsed
    /// (DraStic saves appear at two paths; same sha = same save = one town on the map).
    /// Corrupt regions stay VISIBLE -- the T3 tripwire write-locks them and the deck renders
    /// the NEEDS RESCUE row; hiding a sick save would read as losing it.</summary>
    const string LiveRegionIds = "SELECT MIN(id) FROM region WHERE status IN ('ok','corrupt') GROUP BY last_sha";

    /// <summary>Every region row the deck sees carries sandbox 0/1. A diverged sandbox copy
    /// escapes the same-sha collapse above and would render identically to its real twin
    /// (the two-Alpha-Sapphires confusion) -- the badge is what tells them apart.</summary>
    static void StampSandbox(List<Dictionary<string, object?>> rows)
    {
        foreach (var r in rows)
            r["sandbox"] = r.TryGetValue("source_path", out var p) && p is string s
                && Census.IsSandbox(s) ? 1L : 0L;
    }

    static (int, object?) Route(HttpListenerRequest req, string path, SqliteConnection db, ParkPaths paths, string[] roots)
    {
        var seg = path.Split('/', StringSplitOptions.RemoveEmptyEntries);
        bool get = req.HttpMethod == "GET", post = req.HttpMethod == "POST";

        switch (seg)
        {
            case ["api", "summary"] when get:
            {
                // live regions only, byte-identical duplicates collapsed (DraStic saves appear
                // at two paths on the card; same sha = same save = one town on the map)
                var perRegion = Db.Query(db, $"""
                    SELECT r.id, r.game_version, r.ot, r.writable, r.source_path,
                           (SELECT COUNT(*) FROM region_mon m WHERE m.region_id=r.id) mons
                    FROM region r WHERE r.id IN ({LiveRegionIds}) ORDER BY r.id
                    """);
                StampSandbox(perRegion);
                // first-run reveal data: generation spread + the collection's oldest mon
                var gens = perRegion.Count == 0 ? 0 : Db.Query(db,
                        $"SELECT DISTINCT pkm_type FROM region WHERE id IN ({LiveRegionIds})")
                    .Select(r => new string(((string?)r["pkm_type"] ?? "").Where(char.IsDigit).ToArray()))
                    .Where(d => d.Length > 0).Select(int.Parse).Distinct().Count();
                var oldest = Db.Query(db, $"""
                    SELECT m.nickname, m.species, m.met_year, m.origin_game
                    FROM region_mon m WHERE m.met_year IS NOT NULL AND m.region_id IN ({LiveRegionIds})
                    ORDER BY m.met_year LIMIT 1
                    """).FirstOrDefault();
                return (200, new
                {
                    regions = perRegion.Count,
                    generations = gens,
                    oldest,
                    mons = Db.Scalar(db, $"SELECT COUNT(*) FROM region_mon WHERE region_id IN ({LiveRegionIds})"),
                    shinies = Db.Scalar(db, $"SELECT COUNT(*) FROM region_mon WHERE is_shiny=1 AND region_id IN ({LiveRegionIds})"),
                    vault = Db.Scalar(db, "SELECT COUNT(*) FROM vault_mon WHERE state IN ('BANKED','ON_LOAN')"),
                    on_loan = Db.Scalar(db, "SELECT COUNT(*) FROM lease WHERE state='ACTIVE'"),
                    per_region = perRegion,
                    game_running = Guard.RunningEmulator(),
                    last_backup_utc = Db.Scalar(db, "SELECT v FROM meta WHERE k='last_backup_utc'"),
                    last_write_utc = Db.Scalar(db, "SELECT MAX(ts_utc) FROM ledger WHERE op != 'census'"),
                });
            }
            case ["api", "regions"] when get:
            {
                var regionRows = Db.Query(db, $"""
                    SELECT r.*, (SELECT COUNT(*) FROM region_mon m WHERE m.region_id=r.id) mons
                    FROM region r WHERE r.id IN ({LiveRegionIds}) ORDER BY r.id
                    """);
                StampSandbox(regionRows);
                return (200, regionRows);
            }
            case ["api", "regions", var rid, "mons"] when get:
                return (200, Db.Query(db, "SELECT * FROM region_mon WHERE region_id=$r ORDER BY box, slot",
                    ("$r", long.Parse(rid))));
            case ["api", "regions", var rid, "mons", var box, var slot, "detail"] when get:
                return MonDetailForRegion(db, long.Parse(rid), int.Parse(box), int.Parse(slot));
            case ["api", "vault", var vid, "detail"] when get:
                return MonDetailForVault(db, paths, vid);
            case ["api", "vault"] when get:
                return (200, Db.Query(db, """
                    SELECT v.*,
                      (SELECT l.id FROM lease l WHERE l.vault_mon_id=v.id AND l.state='ACTIVE') active_lease,
                      (SELECT r.game_version FROM lease l JOIN region r ON r.id=l.region_id
                       WHERE l.vault_mon_id=v.id AND l.state='ACTIVE') on_loan_to
                    FROM vault_mon v WHERE v.state IN ('BANKED','ON_LOAN') ORDER BY v.created_utc
                    """));
            case ["api", "vault", var vid] when get:
            {
                var mon = Db.Query(db, "SELECT * FROM vault_mon WHERE id=$i", ("$i", vid)).FirstOrDefault();
                if (mon is null) return (404, new { error = $"no vault mon {vid}" });
                return (200, new
                {
                    mon,
                    leases = Db.Query(db, """
                        SELECT l.*, r.game_version FROM lease l JOIN region r ON r.id=l.region_id
                        WHERE l.vault_mon_id=$i ORDER BY l.id
                        """, ("$i", vid)),
                records = Db.Query(db, """
                    SELECT format, blob_sha, acquired_utc, note FROM vault_record
                    WHERE vault_mon_id=$i ORDER BY id
                    """, ("$i", vid)),
                    // region joined in so the deck's passport page can stamp WHERE each
                    // crossing went ("VISIT Emerald") without a second lookup
                    journey = Db.Query(db, """
                        SELECT l.*, r.game_version FROM ledger l LEFT JOIN region r ON r.id=l.region_id
                        WHERE l.vault_mon_id=$i ORDER BY l.id
                        """, ("$i", vid)),
                });
            }
            case ["api", "leases"] when get:
                return (200, Db.Query(db, """
                    SELECT l.*, v.nickname, v.species, r.game_version
                    FROM lease l JOIN vault_mon v ON v.id=l.vault_mon_id JOIN region r ON r.id=l.region_id
                    ORDER BY l.id
                    """));
            case ["api", "echoes"] when get:
                return (200, Loans.EchoSweep(db));
            case ["api", "ledger"] when get:
                return (200, Db.Query(db, "SELECT * FROM ledger ORDER BY id DESC LIMIT $n",
                    ("$n", long.TryParse(req.QueryString["n"], out var n) ? n : 50L)));

            case ["api", "regions", var rid, "writable"] when post:
            {
                var on = Body(req).TryGetProperty("on", out var oj) && oj.GetBoolean();
                Db.Exec(db, "UPDATE region SET writable=$w WHERE id=$r", ("$w", on ? 1L : 0L), ("$r", long.Parse(rid)));
                var row = Db.Query(db, "SELECT * FROM region WHERE id=$r", ("$r", long.Parse(rid))).FirstOrDefault();
                return row is null ? (404, new { error = $"no region {rid}" }) : (200, row);
            }
            case ["api", "backup"] when post:
            {
                var (zipPath, bytes) = Backup.Run(db, paths);
                Broadcast("backup", new { path = zipPath, bytes });
                return (200, new { path = zipPath, bytes });
            }
            case ["api", "census"] when post:
            {
                var b = Body(req);
                var scanRoots = b.TryGetProperty("roots", out var rj) && rj.ValueKind == JsonValueKind.Array
                    ? rj.EnumerateArray().Select(e => e.GetString()!).ToArray() : roots;
                var found = Census.Scan(db, paths, scanRoots, TextWriter.Null);
                Broadcast("census", new { saves = found });
                return (200, new { saves = found });
            }
            case ["api", "plan"] when post:
            {
                var b = Body(req);
                var op = b.GetProperty("op").GetString()!;
                var result = RunOp(db, paths, op, b, dry: true);          // dry-run IS the declaration
                var shas = AffectedRegionShas(db, op, b);
                var plan = new Plan(Guid.NewGuid().ToString("N")[..12], op, b, shas, result.Summary, DateTime.UtcNow);
                Plans[plan.Id] = plan;
                return (200, new { plan_id = plan.Id, op, declaration = result.Summary, decl = DeclWire(result.Decl) });
            }
            case ["api", "execute"] when post:
            {
                var b = Body(req);
                var id = b.GetProperty("plan_id").GetString()!;
                if (!Plans.TryRemove(id, out var plan))
                    return (404, new { error = "unknown or already-executed plan" });
                if (DateTime.UtcNow - plan.CreatedUtc > TimeSpan.FromMinutes(10))
                    return (409, new { error = "plan expired - preview again" });
                foreach (var (regionId, sha) in plan.RegionShas)
                {
                    var p = (string?)Db.Scalar(db, "SELECT source_path FROM region WHERE id=$r", ("$r", regionId));
                    if (p is null || !File.Exists(p) || BlobStore.Sha(File.ReadAllBytes(p)) != sha)
                        return (409, new { error = $"save for region {regionId} changed since preview - plan again" });
                }
                var result = RunOp(db, paths, plan.Op, plan.Args, dry: false);
                Broadcast("op", new { op = plan.Op, summary = result.Summary, ledger_id = result.LedgerId });
                return (200, new { summary = result.Summary, ledger_id = result.LedgerId,
                                   decl = DeclWire(result.Decl), undo = result.Undo });
            }
            case ["api", "leases", var lid, "write-off"] when post:
            {
                if (!Body(req).TryGetProperty("confirm", out var c) || !c.GetBoolean())
                    return (400, new { error = "write-off is the one no-dupe exception; POST {\"confirm\":true}" });
                var r = Loans.WriteOff(db, long.Parse(lid));
                Broadcast("op", new { op = "write-off", summary = r.Summary, ledger_id = r.LedgerId });
                return (200, new { summary = r.Summary, ledger_id = r.LedgerId });
            }
            case ["api", "dissolve"] when post:
            {
                var b = Body(req);
                var r = Loans.Dissolve(db, paths, b.GetProperty("region").GetInt64(),
                    b.GetProperty("box").GetInt32(), b.GetProperty("slot").GetInt32());
                Broadcast("op", new { op = "dissolve", summary = r.Summary, ledger_id = r.LedgerId });
                return (200, new { summary = r.Summary, ledger_id = r.LedgerId });
            }
            case ["api", "rollback"] when post:
            {
                var b = Body(req);
                if (!b.TryGetProperty("confirm", out var c) || !c.GetBoolean())
                    return (400, new { error = "rollback restores a save's pre-image; POST {\"confirm\":true}" });
                var r = Bank.Rollback(db, paths, b.GetProperty("ledger_id").GetInt64());
                Broadcast("op", new { op = "rollback", summary = r.Summary, ledger_id = r.LedgerId });
                return (200, new { summary = r.Summary, ledger_id = r.LedgerId });
            }
        }
        return (404, new { error = $"no route {req.HttpMethod} {path}" });
    }

    static Bank.OpResult RunOp(SqliteConnection db, ParkPaths paths, string op, JsonElement a, bool dry) => op switch
    {
        "deposit" => Bank.Deposit(db, paths, a.GetProperty("region").GetInt64(),
            a.GetProperty("box").GetInt32(), a.GetProperty("slot").GetInt32(), dry),
        "withdraw" => Bank.Withdraw(db, paths, a.GetProperty("vault_id").GetString()!,
            a.GetProperty("region").GetInt64(), dry),
        "transfer" => Bank.Transfer(db, paths, a.GetProperty("src_region").GetInt64(),
            a.GetProperty("box").GetInt32(), a.GetProperty("slot").GetInt32(),
            a.GetProperty("dst_region").GetInt64(), dry),
        "loan" => Loans.Loan(db, paths, a.GetProperty("vault_id").GetString()!,
            a.GetProperty("region").GetInt64(), TermsFrom(a), dry),
        "return" => Loans.Return(db, paths, a.GetProperty("lease").GetInt64(), dry),
        _ => throw new InvalidOperationException($"unknown op '{op}' (plan/execute ops: deposit withdraw transfer loan return)"),
    };

    static LoanTerms TermsFrom(JsonElement a) => new()
    {
        LevelCap = a.TryGetProperty("level_cap", out var c) && c.ValueKind == JsonValueKind.Number ? c.GetInt32() : null,
        TradeEvo = a.TryGetProperty("trade_evo", out var t) && t.GetBoolean(),
        KeepItem = a.TryGetProperty("keep_item", out var k) && k.GetBoolean(),
        AdoptOt = a.TryGetProperty("adopt_ot", out var o) && o.GetBoolean(),
    };

    /// <summary>Save files this op will touch, hashed at plan time: execute refuses if any changed since preview.</summary>
    static Dictionary<long, string> AffectedRegionShas(SqliteConnection db, string op, JsonElement a)
    {
        var ids = new List<long>();
        switch (op)
        {
            case "deposit" or "withdraw" or "loan": ids.Add(a.GetProperty("region").GetInt64()); break;
            case "transfer":
                ids.Add(a.GetProperty("src_region").GetInt64());
                ids.Add(a.GetProperty("dst_region").GetInt64());
                break;
            case "return":
                var rid = Db.Scalar(db, "SELECT region_id FROM lease WHERE id=$l", ("$l", a.GetProperty("lease").GetInt64()));
                if (rid is long l) ids.Add(l);
                break;
        }
        var shas = new Dictionary<long, string>();
        foreach (var id in ids.Distinct())
        {
            var p = (string?)Db.Scalar(db, "SELECT source_path FROM region WHERE id=$r", ("$r", id));
            if (p is not null && File.Exists(p)) shas[id] = BlobStore.Sha(File.ReadAllBytes(p));
        }
        return shas;
    }

    /// <summary>Rich summary for one census mon (box>=0 = a box slot, box=-1 = a party slot).
    /// Loads the save and re-reads the exact PKM so every stat/move/ribbon is available.</summary>
    /// <summary>CustomsDecl -> wire shape for the deck's declaration screen (design K.3 / D2).
    /// PKM Result deliberately excluded -- presentation gets sections + verdict, never the entity.</summary>
    static object? DeclWire(CustomsDecl? d) => d is null ? null : new
    {
        eligible = d.Eligible,
        block = d.BlockReason,
        source = d.SourceDesc,
        target = d.TargetDesc,
        carries = d.Carries,
        held_at_border = d.HeldAtBorder,
        warnings = d.Warnings,
        effects = d.Effects,
        legal = d.Legal,
        report = d.LegalityReport,
    };

    static (int, object?) MonDetailForRegion(SqliteConnection db, long rid, int box, int slot)
    {
        var path = (string?)Db.Scalar(db, "SELECT source_path FROM region WHERE id=$r", ("$r", rid));
        if (path is null || !File.Exists(path)) return (404, new { error = "region save missing" });
        var loaded = SaveIO.Load(path);
        if (loaded is null) return (404, new { error = "not a pokemon save" });
        var sav = loaded.Sav;
        PKM? pk = null;
        if (box < 0)
        {
            var party = sav.PartyData;
            if (slot >= 0 && slot < party.Count) pk = party[slot];
        }
        else
        {
            int idx = box * sav.BoxSlotCount + slot;
            var b = sav.BoxData;
            if (idx >= 0 && idx < b.Count) pk = b[idx];
        }
        if (pk is null || pk.Species == 0) return (404, new { error = "no mon at that slot" });
        return (200, MonDetail.Build(pk));
    }

    static (int, object?) MonDetailForVault(SqliteConnection db, ParkPaths paths, string vid)
    {
        var mon = Db.Query(db, "SELECT * FROM vault_mon WHERE id=$i", ("$i", vid)).FirstOrDefault();
        if (mon is null) return (404, new { error = $"no vault mon {vid}" });
        var blob = BlobStore.GetBlob(paths, (string)mon["blob_sha"]!);
        var pk = Bank.PkmOf(blob, (string)mon["format"]!, EntityContext.None);
        return (200, MonDetail.Build(pk));
    }

    static JsonElement Body(HttpListenerRequest req)
    {
        using var r = new StreamReader(req.InputStream, req.ContentEncoding);
        var text = r.ReadToEnd();
        return string.IsNullOrWhiteSpace(text)
            ? JsonDocument.Parse("{}").RootElement
            : JsonDocument.Parse(text).RootElement;
    }

    static void Sse(HttpListenerContext ctx)
    {
        var res = ctx.Response;
        res.ContentType = "text/event-stream";
        res.Headers["Cache-Control"] = "no-cache";
        res.SendChunked = true;
        var w = new StreamWriter(res.OutputStream) { AutoFlush = true };
        var id = Guid.NewGuid();
        SseClients[id] = w;
        try { w.Write(": palpark connected\n\n"); }
        catch { SseClients.TryRemove(id, out _); }
        // The connection stays registered; dead clients are dropped on the next Broadcast.
    }

    static void Broadcast(string evt, object data)
    {
        var payload = $"event: {evt}\ndata: {JsonSerializer.Serialize(data, Json)}\n\n";
        foreach (var (id, w) in SseClients)
        {
            try { w.Write(payload); }
            catch { SseClients.TryRemove(id, out _); try { w.Dispose(); } catch { } }
        }
        _lastActivity = DateTime.UtcNow;
    }

    static void Static(HttpListenerResponse res, string dir, string path)
    {
        var rel = path == "/" ? "index.html" : path.TrimStart('/');
        var full = Path.GetFullPath(Path.Combine(dir, rel));
        if (!full.StartsWith(Path.GetFullPath(dir)) || !File.Exists(full))
        { res.StatusCode = 404; res.Close(); return; }
        res.ContentType = Path.GetExtension(full).ToLowerInvariant() switch
        {
            ".html" => "text/html", ".css" => "text/css", ".js" => "text/javascript",
            ".png" => "image/png", ".svg" => "image/svg+xml", ".json" => "application/json",
            _ => "application/octet-stream",
        };
        var bytes = File.ReadAllBytes(full);
        res.ContentLength64 = bytes.Length;
        res.OutputStream.Write(bytes);
        res.Close();
    }

    static string? ArgStr(string[] args, string name)
    {
        var i = Array.IndexOf(args, name);
        return i >= 0 && i + 1 < args.Length ? args[i + 1] : null;
    }

    static int? ArgInt(string[] args, string name)
        => int.TryParse(ArgStr(args, name), out var v) ? v : null;
}
