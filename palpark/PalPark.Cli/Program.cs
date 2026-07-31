// palpark -- Pal Park CLI (Vault phase): census / regions / mons / vault / deposit / withdraw / ledger / rollback
using Microsoft.Data.Sqlite;
using PalPark.Engine;

var paths = new ParkPaths();
using var db = Db.Open(paths);

// Design section 15: reconcile any op interrupted mid-write (power yank) before doing
// anything else. Cheap no-op when the ledger is clean; runs for every verb, incl. serve.
Recovery.VerifyIncompleteOps(db, paths, Console.Error);

try { return Run(args, db, paths); }
catch (Exception ex) { Console.Error.WriteLine("ERROR: " + ex.Message); return 1; }

static int Run(string[] args, SqliteConnection db, ParkPaths paths)
{
    var verb = args.Length > 0 ? args[0] : "help";
    bool dry = args.Contains("--dry-run");
    var rest = args.Skip(1).Where(a => a != "--dry-run").ToArray();

    switch (verb)
    {
        case "census":
        {
            var roots = rest.Length > 0 ? rest
                : new[] { "/storage/roms/savestates", "/storage/roms/nds" };
            Console.WriteLine($"census over: {string.Join(", ", roots)}");
            var n = Census.Scan(db, paths, roots, Console.Out);
            Console.WriteLine($"{n} pokemon save(s) indexed");
            return 0;
        }
        case "regions":
        {
            foreach (var r in Db.Query(db,
                "SELECT r.id, r.game_version, r.ot, r.source_path, (SELECT COUNT(*) FROM region_mon m WHERE m.region_id=r.id) mons FROM region r ORDER BY r.id"))
                Console.WriteLine($"  [{r["id"],3}] {r["game_version"],-8} OT {r["ot"],-8} mons {r["mons"],4}  {r["source_path"]}");
            return 0;
        }
        case "mons":
        {
            if (rest.Length < 1) return Usage();
            foreach (var m in Db.Query(db,
                "SELECT * FROM region_mon WHERE region_id=$r ORDER BY box, slot", ("$r", long.Parse(rest[0]))))
                Console.WriteLine($"  box {m["box"],2} slot {m["slot"],2} | #{m["species"],4} {m["nickname"],-12} L{m["level"],3}{((long)m["is_shiny"]! == 1 ? " SHINY" : "")} OT {m["ot"]}");
            return 0;
        }
        case "vault":
        {
            foreach (var v in Db.Query(db, "SELECT * FROM vault_mon ORDER BY created_utc"))
            {
                var ho = v["hack_origin"] as string ?? "";
                Console.WriteLine($"  {v["id"]} | #{v["species"],4} {v["nickname"],-12} L{v["level"],3} {v["format"],-4} | {v["state"],-9} | from region {v["home_region_id"]}" +
                                  (ho != "" ? $" | {ho.ToUpperInvariant()}-ORIGIN" : ""));
            }
            return 0;
        }
        case "timemachine":
        {
            Console.WriteLine(TimeMachine.Run(db, paths, Console.Out));
            return 0;
        }
        case "deposit":
        {
            if (rest.Length < 3) return Usage();
            var res = Bank.Deposit(db, paths, long.Parse(rest[0]), int.Parse(rest[1]), int.Parse(rest[2]), dry);
            Console.WriteLine(res.Summary);
            return 0;
        }
        case "withdraw":
        {
            if (rest.Length < 2) return Usage();
            var res = Bank.Withdraw(db, paths, rest[0], long.Parse(rest[1]), dry);
            Console.WriteLine(res.Summary);
            return 0;
        }
        case "transfer":
        {
            if (rest.Length < 4) return Usage();
            var res = Bank.Transfer(db, paths, long.Parse(rest[0]), int.Parse(rest[1]), int.Parse(rest[2]), long.Parse(rest[3]), dry);
            Console.WriteLine(res.Summary);
            return 0;
        }
        case "loan":
        {
            if (rest.Length < 2) return Usage();
            int? cap = null;
            var capIdx = Array.IndexOf(rest, "--level-cap");
            if (capIdx >= 0 && capIdx + 1 < rest.Length) cap = int.Parse(rest[capIdx + 1]);
            var terms = new LoanTerms
            {
                LevelCap = cap,
                TradeEvo = rest.Contains("--trade-evo"),
                KeepItem = rest.Contains("--keep-item"),
                AdoptOt = rest.Contains("--adopt-ot"),
            };
            var res = Loans.Loan(db, paths, rest[0], long.Parse(rest[1]), terms, dry);
            Console.WriteLine(res.Summary);
            return 0;
        }
        case "leases":
        {
            foreach (var l in Db.Query(db, """
                SELECT l.id, l.state, l.terms_json, l.created_utc, v.nickname, v.id vid, r.game_version
                FROM lease l JOIN vault_mon v ON v.id=l.vault_mon_id JOIN region r ON r.id=l.region_id
                ORDER BY l.id
                """))
                Console.WriteLine($"  #{l["id"],3} {l["state"],-11} {l["nickname"],-12} (vault {l["vid"]}) -> {l["game_version"],-8} " +
                                  $"terms {LoanTerms.FromJson((string)l["terms_json"]!)} since {l["created_utc"]}");
            return 0;
        }
        case "return":
        {
            if (rest.Length < 1) return Usage();
            var res = Loans.Return(db, paths, long.Parse(rest[0]), dry);
            Console.WriteLine(res.Summary);
            return 0;
        }
        case "write-off":
        {
            if (rest.Length < 1) return Usage();
            if (!rest.Contains("--confirm"))
            {
                Console.WriteLine("write-off is the one no-dupe exception and cannot be undone by the lease machine.");
                Console.WriteLine($"rerun: palpark write-off {rest[0]} --confirm");
                return 2;
            }
            var res = Loans.WriteOff(db, long.Parse(rest[0]));
            Console.WriteLine(res.Summary);
            return 0;
        }
        case "echoes":
        {
            var echoes = Loans.EchoSweep(db);
            if (echoes.Count == 0) { Console.WriteLine("no echoes - every mon is where canon says it is"); return 0; }
            foreach (var e in echoes)
                Console.WriteLine($"  ECHO {e.Nickname,-12} (vault {e.VaultId}, {e.VaultState}) in {e.GameVersion} " +
                                  $"region {e.RegionId} box {e.Box} slot {e.Slot}: {e.Why}");
            Console.WriteLine($"{echoes.Count} echo(es). dissolve: palpark dissolve <region> <box> <slot>");
            return 0;
        }
        case "dissolve":
        {
            if (rest.Length < 3) return Usage();
            var res = Loans.Dissolve(db, paths, long.Parse(rest[0]), int.Parse(rest[1]), int.Parse(rest[2]));
            Console.WriteLine(res.Summary);
            return 0;
        }
        case "serve":
            return PalPark.Cli.Serve.Run(rest, db, paths);
        case "ledger":
        {
            foreach (var l in Db.Query(db, "SELECT * FROM ledger ORDER BY id DESC LIMIT $n",
                ("$n", rest.Length > 0 ? long.Parse(rest[0]) : 20L)))
                Console.WriteLine($"  #{l["id"],4} {l["ts_utc"]} {l["op"],-9} {l["detail"]}");
            return 0;
        }
        case "rollback":
        {
            if (rest.Length < 1) return Usage();
            var res = Bank.Rollback(db, paths, long.Parse(rest[0]));
            Console.WriteLine(res.Summary);
            return 0;
        }
        case "diag":
        {
            if (rest.Length < 1) return Usage();
            var original = File.ReadAllBytes(rest[0]);
            var loaded = SaveIO.Load(rest[0]);
            if (loaded is null) { Console.WriteLine("not a pokemon save"); return 1; }
            var exported = SaveIO.Export(loaded.Sav);
            Console.WriteLine($"{Path.GetFileName(rest[0])}: {loaded.DisplayVersion} ({loaded.Sav.GetType().Name}) " +
                              $"orig {original.Length} exported {exported.Length}");
            if (original.Length != exported.Length) { Console.WriteLine("LENGTH DIFFERS"); return 1; }
            int diffs = 0, rangeStart = -1;
            var ranges = new List<(int, int)>();
            for (int i = 0; i <= original.Length; i++)
            {
                bool same = i == original.Length || original[i] == exported[i];
                if (!same) { diffs++; if (rangeStart < 0) rangeStart = i; }
                else if (rangeStart >= 0) { ranges.Add((rangeStart, i - 1)); rangeStart = -1; }
            }
            Console.WriteLine($"diff bytes: {diffs} in {ranges.Count} range(s)");
            foreach (var (s, e) in ranges.Take(12))
                Console.WriteLine($"  0x{s:X6}-0x{e:X6} ({e - s + 1} bytes)");
            if (ranges.Count > 12) Console.WriteLine($"  ... +{ranges.Count - 12} more");
            return 0;
        }
        case "diag-pkm":
        {
            if (rest.Length < 1) return Usage();
            var loaded = SaveIO.Load(rest[0]);
            if (loaded is null) { Console.WriteLine("not a pokemon save"); return 1; }
            var pk = loaded.Sav.BoxData.FirstOrDefault(p => p.Species > 0);
            if (pk is null) { Console.WriteLine("no box mons"); return 1; }
            var data = pk.Data.ToArray();
            Console.WriteLine($"type {pk.GetType().Name} | ext {pk.Extension} | context {pk.Context} | data.Length {data.Length}");
            Console.WriteLine($"nickname '{pk.Nickname}' ot '{pk.OriginalTrainerName}' species {pk.Species}");
            foreach (var ctx in new[] { PKHeX.Core.EntityContext.None, pk.Context })
            {
                var back = PKHeX.Core.EntityFormat.GetFromBytes(data, ctx);
                Console.WriteLine($"GetFromBytes(prefer={ctx}): {(back is null ? "NULL" : back.GetType().Name + " species " + back.Species + " nick '" + back.Nickname + "' ot '" + back.OriginalTrainerName + "'")}");
            }
            return 0;
        }
        case "diag-find":
        {
            if (rest.Length < 1) return Usage();
            foreach (var t in typeof(PKHeX.Core.PKM).Assembly.GetTypes()
                         .Where(t => t.IsPublic && t.Name.Contains(rest[0], StringComparison.OrdinalIgnoreCase))
                         .OrderBy(t => t.Name))
                Console.WriteLine("  " + t.FullName);
            return 0;
        }
        case "diag-api":
        {
            foreach (var tn in rest.Length > 0
                ? rest.Select(n => n.Contains('.') ? n : "PKHeX.Core." + n).ToArray()
                : new[] { "PKHeX.Core.PokeList1", "PKHeX.Core.PokeList2" })
            {
                var t = typeof(PKHeX.Core.PKM).Assembly.GetType(tn);
                Console.WriteLine($"== {tn}: {(t is null ? "MISSING" : t.IsAbstract && t.IsSealed ? "static" : "instance")}");
                if (t is null) continue;
                foreach (var m in t.GetMethods(System.Reflection.BindingFlags.Public | System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.DeclaredOnly))
                    Console.WriteLine("   " + m);
            }
            return 0;
        }
        default: return Usage();
    }
}

static int Usage()
{
    Console.WriteLine("""
        palpark (Vault phase)
          census [roots...]              scan for pokemon saves (default: device save dirs)
          regions                        list indexed saves
          mons <region_id>               list mons in a save
          vault                          list banked mons
          timemachine                    ring-archive every real save (skips unchanged; timer-driven)
          deposit <region> <box> <slot>  [--dry-run]  move mon save -> vault
          withdraw <vault_id> <region>   [--dry-run]  move mon vault -> save (same format)
          transfer <src> <box> <slot> <dst> [--dry-run]  cross-game move via the vault
          loan <vault_id> <region> [--level-cap N] [--trade-evo] [--keep-item] [--adopt-ot] [--dry-run]
                                         project a banked mon into a save; canon stays locked
          leases                         list leases and their states
          return <lease_id> [--dry-run]  homecoming: reconcile gains into canon, unlock it
          write-off <lease_id> --confirm abandon a LOST traveler (loud, journaled)
          echoes                         sweep the census for resurrected/stale copies
          dissolve <region> <box> <slot> remove a quarantined echo (refuses non-echoes)
          ledger [n]                     recent operations
          rollback <ledger_id>           restore a save from its pre-op snapshot
          serve [--port 8490] [--bind 127.0.0.1] [--idle 15] [--roots a,b] [--static dir]
                                         REST API for the lowerdeck deck (idle-stops like dlplay)
        """);
    return 2;
}
