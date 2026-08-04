# Pal Park -- the rgOS on-device Pokemon bank

> Every Pokemon across every save on the card, in one vault; any of them loanable into any
> compatible game, legally, and back. Ships with the distro like dlplay does.
> Design lives in my private planning notes (v2 = the distro framing).

## Status

| Phase | State |
|---|---|
| P0 feasibility spike (PKHeX on RG DS) | DONE 2026-07-07 -- GO. 12 saves identified on-device, full legality scan 4.8s, RSS 121MB |
| Vault (deposit/withdraw + Scribe write safety) | DONE 2026-07-07 -- live round-trip on device (POLIWAG, Crystal), 8 tests |
| Customs (cross-game legality + passports) | DONE 2026-07-07 -- POLIWAG Crystal->Emerald->Pearl ON DEVICE, legality PASS both legs, 14/14 tests |
| Loans / homecoming / echoes (P3) | DONE 2026-07-07 -- full lease lifecycle ON DEVICE: loan -> homecoming -> withdraw, LOST -> write-off, echo -> dissolve. 23/23 tests |
| lowerdeck PAL PARK deck UI | DONE -- deck UI live, device-verified against sandbox saves |

## Licensing

Pal Park's source here is **GPL-2.0-or-later**, like the rest of RGOS. But it links
**PKHeX.Core**, which is **GPL-3.0-or-later**, so a *built* Pal Park is a combined work and can
only be redistributed under **GPL-3.0-or-later**. RGOS's "or later" clause is what permits that
combination; without it the two licenses would not be compatible at all.

Practically: read and modify the source under GPL-2.0-or-later, ship binaries under
GPL-3.0-or-later. The rest of the distro is untouched by this -- Pal Park runs as its own
program, and the distro side stays GPL-2.0-or-later so it remains compatible with ROCKNIX.

## Customs notes (measured)

- Re-expression = encounter-based minting (`EncounterMovesetGenerator` +
  `enc.ConvertToPKM(trainer, criteria)`), never force-conversion -- PID/IV method
  correlations are correct by construction. Gen2->3 nature via the official VC rule.
- `SaveIO.Load` hands PKHeX a CLONED buffer -- some SaveFile types mutate their
  construction array, which corrupts OriginalBytes (quiescence + rollback break). Keep it.
- Presence verification uses `Bank.FingerprintOf` (Gen3+: species+PID+TID+SID) --
  full-byte compares break on box-storage normalization. `RefreshChecksum()` any
  freshly-minted mon before fingerprinting.
- `transfer <src> <box> <slot> <dst> [--dry-run]` -- dry-run prints the customs
  declaration and is tested to touch zero bytes.

## Loans notes (measured)

- Lease machine: `BANKED -> ON_LOAN -> (homecoming) -> BANKED`, with `LOST -> write-off`
  as the loud exception path (the one no-dupe exception, journaled). `loan <vault_id>
  <region> [--level-cap N] [--trade-evo] [--keep-item] [--adopt-ot] [--dry-run]`.
- **Homecoming gains are deltas vs the projection-as-sent, NOT max(canon, traveler):** a
  re-expressed traveler may ENTER above canon (era's minimum encounter level -- POLIWAG L4
  enters Emerald at L5) and that entry bump is paperwork, not experience. Formula:
  `newLevel = min(canon + max(0, traveler - projection), max(canon, traveler), 100)` --
  never lowers canon, never inflates it past reality. Friendship uses the same delta rule;
  EVs merge max-per-stat with legal clamps (same stat-system era only).
- **Two identity keys, never conflate them:**
  - `FingerprintOf` (Gen3+: species+PID+TID+SID; Gen1/2: data-block sha) -- census/echo
    identity. Only matches byte-stable copies; that is exactly what an echo is.
  - `PresenceKeyOf` (Gen3+: PID+TID+SID, species EXCLUDED -- evolution is normal; Gen1/2:
    species+TID+DVs+OT) -- write-path verification + deposit guards. Immune to the
    party-stat/PP drift box storage normalizes away and to leveling.
- **Never `Heal()` a mon whose bytes will be sha-fingerprinted** (found live on device):
  healing writes party stats/PP into the Gen 1/2 data block, box storage strips them, and
  every sha comparison downstream false-negatives. Canon is healthy by construction.
- Echo detection: fingerprint resident where canon says it should not be (stale save-state
  resurrection). `echoes` sweeps the census; `dissolve <region> <box> <slot>` refuses
  anything the sweep does not flag, so it can never delete a legitimate resident.
- Multi-leg identity: deposit of a WITHDRAWN mon's presence key reuses its vault row
  (continuous journey, "returning traveler"); depositing an ACTIVE lease's traveler is
  refused toward `return` (homecoming), never forked.

## Layout

- `PalPark.Engine/` -- the library: SaveIO (load + Scribe write-back), Census, Bank
  (deposit/withdraw/rollback), Customs (+LoanTerms), Loans (lease machine/homecoming/echoes),
  Db (SQLite), BlobStore (content-addressed pk blobs + snapshots)
- `PalPark.Cli/` -- `palpark` command: census / regions / mons / vault / deposit / withdraw /
  transfer / loan / leases / return / write-off / echoes / dissolve / ledger / rollback /
  diag / diag-pkm / diag-api
- `PalPark.Probe/` -- the P0 feasibility probe (kept for re-measurement)
- `PalPark.Tests/` -- xunit; golden-file fidelity contract + end-to-end round-trips.
  Fixtures = real saves in `fixtures/` (gitignored); tests report SKIPPED when absent.

## Test fixtures

The suite runs against real save files. Mine are personal, so `fixtures/` is gitignored and a
fresh clone has none -- which means most of the suite cannot run for you until you supply your
own. Every case that needs a save it cannot find reports **SKIPPED**, never passed
(`PalPark.Tests/Fixtures.cs`); a bare clone is 9 passed / 38 skipped.

Fixtures are matched by substring on the filename, so ordinary No-Intro style names work. What
each one buys:

| Drop in a... | and this starts running |
|---|---|
| Gen 2 `.srm` named `Crystal Version` | Gen2->3 and Gen2->4 re-expression, most of the loan lifecycle |
| Gen 3 `.srm` named `Emerald Version` | the Gen 3 target side, guards, end-to-end transfer |
| Gen 4 `.dsv` named `Pearl Version` | the official Gen3->4 chain, Gen 4 write-proof + DraStic footer |
| Gen 6 3DS save named `main` | the Gen 6 deposit/withdraw/rollback path |
| any Gen 2 hack named `Crystal Clear` | hack-origin disclosure + the never-launder latch |
| any save at all | golden round-trip fidelity, integrity sentinel, time machine |

Two things run with no fixtures at all: the recovery tier (it never parses saves -- bytes are
bytes) and the Gen 5 write-proof, which synthesizes a blank SAV5. Gen 7 has no synthesized
path, because a blank 3DS save does not round-trip through PKHeX's loader.

## Fidelity contract (measured, enforced by tests)

- SAV3 `.srm`: PKHeX export is byte-identical. Strict test.
- SAV4 `.dsv`: PKHeX recomputes 2 stale checksum bytes per save block; 122-byte DraStic
  footer preserved exactly.
- SAV2 `.srm`: PKHeX canonicalizes the primary/backup dual-copy drift gambatte leaves.
  Contract: same length + normalization idempotent + mon byte-multiset unchanged.
- Gen 1/2 blobs are stored as single-entry PokeList serializations
  (`PokeList1/2.WrapSingle` / `ReadFromSingle`) because nickname/OT live outside `pk.Data`.
- Gen 1/2 boxes are packed lists (removal compacts), so all write verification is by
  occurrence-count of the mon's presence key, never by slot index.

## Scribe protocol (the only save-writing code path)

quiesce (disk sha unchanged since read) -> snapshot pre -> PKHeX export -> envelope length
check -> atomic temp+rename -> verify by reload (occurrence count) -> snapshot post -> ledger.
Any failure restores original bytes. `palpark rollback <ledger_id>` restores any pre-image.

## Dev loop

```bash
cd palpark
dotnet test PalPark.Tests -c Release          # golden + e2e against fixtures/
dotnet publish PalPark.Cli -c Release -r linux-arm64 --self-contained true \
  -p:PublishSingleFile=true -p:IncludeNativeLibrariesForSelfExtract=true
scp PalPark.Cli/bin/Release/net10.0/linux-arm64/publish/PalPark.Cli root@RGDS:/storage/palpark-cli
```

Device state: CLI at `/storage/palpark-cli`, vault data at `/storage/palpark/`,
sandbox saves at `/storage/palpark-sandbox/`. `IncludeNativeLibrariesForSelfExtract` is
REQUIRED (libe_sqlite3.so) or SqliteConnection dies on device.

## Known follow-ups

- Binary is 100MB uncompressed single-file; image packaging pass later (compression trades
  RSS for size -- measured in P0).
- FireRed/LeafGreen fixtures hold their mon in the PARTY; party ops are out of Vault scope
  (box-only by design) -- census currently indexes boxes only.
- HeartGold Generations hack `.dsv` not identified by PKHeX -- needs an explicit-class
  fallback when the save header doesn't self-identify.
- PKHeX.Core pinned to 26.4.11.
- Gen 1/2 evolution-on-loan: the homecoming matcher finds the evolved traveler (species-free
  DV/TID/OT match), but the deposit guard's presence key keeps species (collision safety) --
  an evolved Gen 1/2 traveler deposited directly would fork identity. Gen 3+ is fully covered.
- Trade evos limited to the plain four (Kadabra/Machoke/Graveler/Haunter); item-trade evos
  (Scizor, Steelix...) come with hack profiles / P6.
- Relearn pool is banked to `vault_mon.relearn_json` (union of moves gained on loan); the
  approve-and-slot UI is a P4/P5 deck feature.