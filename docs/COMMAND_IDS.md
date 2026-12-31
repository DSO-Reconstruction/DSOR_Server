# Recovering the client's command id table

## Server default: `release261_243`

The server uses [`command_ids_rel261_243.json`](command_ids_rel261_243.json)
by default, matching the R261_243 client. Set `DSO_COMMAND_IDS` to
[`command_ids_rel261_222.json`](command_ids_rel261_222.json),
[`command_ids_rel261_221.json`](command_ids_rel261_221.json),
`docs/command_ids_rel261_220.json`, `docs/command_ids_rel261_219.json`,
`docs/command_ids_rel261_1024.json`, `docs/command_ids_rel261_203.json`, or
`docs/command_ids_rel261_192.json` to select an older client table.
`DSO_COMMAND_IDS=builtin` selects the original patch5 literals.

This analysis recovers registered command names, IDs, and actor scoping flags.
The existing `DSO_SKILL_HIT_MARKER_BITS=3` setting is retained as verified from
the HitCommand decoder. For `dro_client64-patch5` or the DSOR client, set
`DSO_COMMAND_IDS=builtin` and `DSO_SKILL_HIT_MARKER_BITS=0`.

## R261_243 update analysis

The analyzed executable was
`%LOCALAPPDATA%\Temp\DSOClient\dlcache\dro_client64.exe` (revision marker
`release261_243`, built `Dec 23 2026 12:48:08`), SHA-256:
`a5a7f18c1a76f19d33f6845eabdabb9faa7e0d8cc67b24f3ebcbcd04fd14b0eb`.
The recovered table is [`command_ids_rel261_243.json`](command_ids_rel261_243.json).

Compared with the checked-in R261_222 table, all 371 command classes and IDs
are identical, with 0 additions, 0 removals, 0 ID changes, 0 duplicate IDs, and
0 actor-scoping changes (299 actor-scoped and 72 unscoped; `MoveCommand`
overrides slots 13/14). The registration function moved to `0x140cf4cbc`,
allocator thunk to `0x140cf4cf4`, and default unscoped actor stub pair to
`(0x140a8e6b4, 0x140a8e6f0)`, so `tools/dump_command_ids.py` now includes this
entry.

Key wire layouts were checked directly against the R261_243 vtable slots and
match the R261_221/R261_222 codecs:
- `HitCommand::Write` (`0x14098c088`) — `+0x20` u32, `+0x28` hit-tag array,
  `+0x48/+0x49/+0x4a` bools, `+0x50/+0x58` u64 health values,
  `+0x60..+0x78` u32 fields, `+0x7c` float, `+0x80/+0x81` bools, `+0x88` string
- `NewPlayerCommand::Read` (`0x1409868f0`) — `+0xe8`, `+0xf0`, `+0xf8`,
  `+0xfc`, `+0x100`, `+0x104` unchanged
- `InventoryInfoCommand::Read` (`0x140985a5c`) — `+0x1d8/+0x1dc/+0x1e0`
  floats, `+0x1e4` final bool
- `ActorStatsUpdateCommand::Read` (`0x1409838e4`) — `+0x20` u64, `+0x28/+0x2c`
  floats
- `CharacterSelectionCommand::Write` (`0x140a44588`) — header fields,
  locale string `+0x78`, character count `+0x28`
- `GetBlackFridayTransactionsInfoResultCommand::Read` (`0x140984a8c`) —
  dynamic string array at `+0x20`
- `BulletSkillCommand::Read` (`0x140a67abc`), `TargetBulletSkillCommand::Read`
  (`0x140aa4ec0`), and `TargetPointBulletSkillCommand::Read` (`0x140aa51dc`) —
  unchanged (`SkillBulletId` string at `+0x130` before the optional target/pos
  tail)

## R261_222 update analysis

The analyzed executable was
`%LOCALAPPDATA%\Temp\DSOClient\dlcache\dro_client64.exe` (the supplied
release261_222 client), SHA-256:
`4fd1e40582c85b4635e121b0d29c3f648a91b1c25a9a72f6c036a031e7348a2b`.
REA/Ghidra 12.2 located `DrasaClientHandler::DecodeCommand` at
`0x140ab7e90`; it rejects IDs greater than `0x17d` (381), for a factory
capacity of 382. The command factory registration scan recovered 371 classes.

Compared with the checked-in R261_221 table, all 371 class names and command
IDs are identical, with no additions, removals, ID changes, or duplicate IDs.
The recovered IDs span 1–381. The current executable has 299 actor-scoped and
72 unscoped classes. Its default actor stubs are at `0x140a8b3fc` and
`0x140a8b438`; these moved from the earlier build addresses, so the dumper now
selects the correct stub pair for R261_222.

The packaged `static.db4` is byte-identical to the server copy. This analysis
establishes command-table compatibility with R261_221. It did not compare all
serialized command field layouts against a prior R261_221 executable, so the
R261_221 codec findings below remain the available wire-layout reference.

## R261_221 update analysis

The executable analyzed was
`%LOCALAPPDATA%\Temp\DSOClient\dlcache\dro_client64.exe`. Its embedded
revision marker is `261_221` (`release261_221_64b`, Nov 19 2026 19:44:43);
SHA-256:
`306a2cfb71e790a8a49ddb1f59dcb068b4b8345102b1dd4dbb79885f8f27b818`.
The recovered table is [`command_ids_rel261_221.json`](command_ids_rel261_221.json).

The scan recovered all 371 command classes with 371 distinct IDs spanning 1–381,
with zero duplicate IDs. Compared with R261_220:
- Command classes: 371 (100% identical, 0 additions, 0 deletions)
- Command IDs: Exactly identical across all 371 classes
- Vtables and creators: The same 371 classes register at byte-identical
  vtable and creator addresses, so command registration code did not move.
- Wire layouts: Verified in the R261_221 binary against the codecs this server
  emits/consumes:
  - `HitCommand` writer — u32 tick, hit-tag array, flags +0x48/+0x49/+0x4a,
    u64 current/maximum health, four u32s, float impact, flags
    +0x80/+0x81, combat-text string +0x88 (unchanged; marker bits remain 3)
  - `NewPlayerCommand` reader — string +0xe8, u64 +0xf0, u32 +0xf8,
    u32 +0xfc, u8 +0x100 armament state, actor placement +0x104
  - `InventoryInfoCommand` reader — floats +0x1d8/+0x1dc/+0x1e0,
    final bool +0x1e4
  - `ActorStatsUpdateCommand` reader — u64 stat id +0x20, two floats
    +0x28/+0x2c
  - `CharacterSelectionCommand` writer — u8/u8, three u32s, bool, two u32s
    (extra header u32 present), locale string, character count
  - `GetBlackFridayTransactionsInfoResultCommand` reader — dynamic string
    array
  - `BulletSkillCommand` reader/writer (`0x0048`) — base cast header with the
    inheritance bit, 4-float direction, u8 variant, then the cast skill's
    `_Template_Skill.SkillBulletId` as a u16-length string (`+0x130`); only
    when the base flag `+0xcc` is set, a u32 target (`+0x2c`) and a u8-count
    array of 3-float positions follow. `TargetPointBulletSkillCommand`
    (`0x0049`) and `TargetBulletSkillCommand` (`0x004b`) delegate to this
    reader before their own position/target arrays, so all three carry the
    string.

R261_221 is a same-day follow-up to R261_220 (both built Nov 19 2026); the
command table is unchanged, but the bullet-skill family does require the
codec correction above. The server previously wrote `BulletSkillCommand`
bodies without the `SkillBulletId` string, so a live R261_221 client rejected
every server-sent projectile cast with
`Could not decode command (ID: '72', 'BulletSkillCommand')!` (observed
2026-11-20 with `pw001_boss_UndeadMageShot`). The string equals
`_Template_Skill.SkillBulletId`; a captured client cast of `iceball`
(skill index 1889) carried `mage_icemissile_bullet_new`, matching that row.

## Server default: `release261_220`

The executable analyzed was
`%LOCALAPPDATA%\Temp\DSOClient\dlcache\dro_client64.exe`. Its embedded
revision marker is `261_220` (Nov 19 2026 10:55:48); SHA-256:
`913ac46f93bfb56c1dbb3f7dab07d41c4f6cfde4d8b1f4da4a6d98ffc0f1aeed`.
The recovered table is [`command_ids_rel261_220.json`](command_ids_rel261_220.json).

The scan recovered all 371 command classes with 371 distinct IDs spanning 1–381,
with zero duplicate IDs. Compared with R261_219:
- Command classes: 371 (100% identical, 0 additions, 0 deletions)
- Command IDs: Exactly identical across all 371 classes
- Actor scoping: 299 classes actor-scoped, 72 unscoped (0 difference)
- Wire layouts: Verified identical for `HitCommand`, `NewPlayerCommand`, `GetBlackFridayTransactionsInfoResultCommand`.

## Server default: `release261_219`

The server supports [`command_ids_rel261_219.json`](command_ids_rel261_219.json).

This analysis recovers registered command names, IDs, and actor scoping flags.
The existing `DSO_SKILL_HIT_MARKER_BITS=3` setting is retained as verified from
the HitCommand decoder. For `dro_client64-patch5` or the DSOR client, set
`DSO_COMMAND_IDS=builtin` and `DSO_SKILL_HIT_MARKER_BITS=0`.

## R261_219 update analysis

The executable analyzed was
`%LOCALAPPDATA%\Temp\DSOClient\dlcache\dro_client64.exe`. Its embedded
revision marker is `261_219`; SHA-256:
`91f4343480a889a3c5740e7f179388a965a72f299588271facd9dd5a465197ee`.
The recovered table is [`command_ids_rel261_219.json`](command_ids_rel261_219.json).

The scan recovered all 371 command classes with 371 distinct IDs spanning 1–381,
with zero duplicate IDs. Compared with R261_1024, the two duplicate ID collisions
in R261_1024 were reverted to their distinct rel261_203 assignments:

| command class | R261_1024 | R261_219 | note |
| --- | ---: | ---: | --- |
| `Commands::PaymentForceLogoutCommand` | `0x10` (16) | `0x10A` (266) | Resolves collision with `PlayerDeletedCommand` (0x10) |
| `Commands::ResumeMasterServerCommand` | `0x13F` (319) | `0x0A` (10) | Resolves collision with `RevenueRecognitionCommand` (0x13F) |

Actor scoping matches rel261_203 exactly: 299 classes are actor-scoped, 72 are
unscoped.

## Server default: `release261_1024`

The server uses [`command_ids_rel261_1024.json`](command_ids_rel261_1024.json)
by default, matching the R261_1024 client. Set `DSO_COMMAND_IDS` to
`docs/command_ids_rel261_203.json` or `docs/command_ids_rel261_192.json` to
select an older client table. `DSO_COMMAND_IDS=builtin` selects the original
patch5 literals.

This analysis recovers registered command names and IDs. It does not compare
serializer field layouts against the previous executable, so the existing
`DSO_SKILL_HIT_MARKER_BITS` setting is retained. For `dro_client64-patch5` or
the DSOR client, set `DSO_COMMAND_IDS=builtin` and
`DSO_SKILL_HIT_MARKER_BITS=0`.

## R261_1024 update analysis

The executable analyzed was
`%LOCALAPPDATA%\Temp\DSOClient\dlcache\dro_client64.exe`. Its embedded
revision marker is `261_1024`; SHA-256:
`5ccb022ed3637cd977900d20cfbe1c802caf9250ec52877064442508438d3db6`.
The recovered table is [`command_ids_rel261_1024.json`](command_ids_rel261_1024.json).

The scan found the same 371 command class names as release261_203: no new
or removed class names. Two existing IDs changed:

| command class | release261_203 | R261_1024 |
| --- | ---: | ---: |
| `Commands::PaymentForceLogoutCommand` | `0x10A` | `0x10` |
| `Commands::ResumeMasterServerCommand` | `0x0A` | `0x13F` |

R261_1024 assigns IDs `0x10` and `0x13F` to two class names apiece in the
recovered table: `PlayerDeletedCommand` shares `0x10`, and
`RevenueRecognitionCommand` shares `0x13F`. The server sends
`PlayerDeletedCommand` after a character deletion; its ID remains `0x10`.
`PaymentForceLogoutCommand`, `ResumeMasterServerCommand`, and
`RevenueRecognitionCommand` are not emitted by this server. Because the table
is keyed by class name, it preserves each recovered ID without collapsing
entries that share an ID. The duplicate-ID routing contexts still need live
client confirmation.

The scan found 371 classes, 369 distinct IDs spanning 1–381, and seven
non-command base classes without a creator. The command table was recovered
from the 64-bit executable. R261_203 remains available for explicit selection.

## rel261_203 update analysis

The previous October 2026 client update was analyzed from

`%LOCALAPPDATA%\Temp\DSOClient\dlcache\dro_client64.exe` (revision marker

`261_203`; SHA-256

`e0fe05f0f3746bc8ae55927958d1dd93641eb1948ccdd9d4f474da93dac49f81`). The

prior table remains in

[`command_ids_rel261_203.json`](command_ids_rel261_203.json). Compared with

rel261_192, only `DebugSpecialOfferCommand` changed (0x84 to 0x107);

`SpecialOfferCommand` remained 0x84.

The detailed command recovery notes below document the patch5 table in

[`command_ids.json`](command_ids.json).

The complete network command id → class map for

`dro_client64-patch5.exe`: **341 classes, ids 1–368, no duplicates.**

> **Namespaces.** The first version of this scan matched only
>
> `Commands::…Command` and recovered 273 classes, leaving a conspicuous hole at
>
> ids 0xC0–0xDA. Command classes live in six namespaces, and the hole was the
>
> whole `PVP::` block. Widening `COMMAND_NAME` to `<NS>::…Command` recovers all
>
> of them:
>
> | namespace       | classes | notable range                                   |
> | --------------- | ------: | ----------------------------------------------- |
> | `Commands`      |     273 | everywhere                                      |
> | `PVP`           |      28 | **0xC0–0xDA**, plus `ResetMatchQueues` at 0x13C |
> | `Ranking`       |      21 | 0xEB–0xFF                                       |
> | `StatusEffects` |       9 | includes `StatusEffectCommand` = 0x4F           |
> | `Talents`       |       8 |                                                 |
> | `Achievements`  |       2 |                                                 |
>
> This also resolved two of the six ids that previously had "no class at this
>
> id": `0x4F` is `StatusEffects::StatusEffectCommand` and `0x3E` is
>
> `StatusEffects::LocationEffectInfoCommand`, both of which the repo had
>
> already labelled correctly from the wire. See
>
> [PVP\_MATCHMAKING.md](PVP_MATCHMAKING.md) for what the `PVP::` block turned
>
> out to contain.

Produced by [dump\_command\_ids.py](../../dump_command_ids.py); the full table is

in [command\_ids.json](command_ids.json), beside this file.

Run from the repository root:

```
python dump_command_ids.py --json dso_server/docs/command_ids.json --check
python dump_command_ids.py --grep Stickerbook
```

---

## 1. Why the obvious approach fails

The client dispatches commands through

```
Network::CommandFactory<unsigned short, 369>::RegisterCommand(
    class Network::Command *(__cdecl *)(void), unsigned short)
```

so the plan was to dump every `RegisterCommand` call site and read its two

literal arguments. That does not work on this build, for two reasons found the

hard way:

- **`RegisterCommand` is inlined.** Its `__FUNCSIG__` string is present in

  `.rdata` but has **zero references** of any kind — no `lea`, no 64-bit

  immediate, no stored pointer. The assert that used it was compiled out and the

  string is orphaned. The same is true of

  `DrasaClientHandler::DecodeCommand(): Received command with invalid command
  id (ID: '%hu')!`, so the decode path cannot be anchored on either.
- **The factory is not a static array.** Scanning for the inlined store form

  (`lea rax,[rip+fn]; mov [rip+slot],rax`) finds 11 pairs image-wide, none

  clustered. The table is heap-allocated and filled at runtime.

Two further dead ends, recorded so nobody repeats them:

- Pattern-scanning for `lea rcx,[rip+fn]; mov edx,imm; call` yields 81 sites,

  none with a plausible id distribution. Widening it to an order-agnostic

  look-back window produces thousands of false positives — small integer

  constants near calls are extremely common, and the top hit (`0x140c9d318`,

  1254 sites) is just the logging helper.
- **MSVC RTTI is stripped** (`/GR-`): only 140 `.?AV…@@` type descriptors exist

  in the whole image and none is a command class, so vtables cannot be named

  that way. The client uses Nebula3's own RTTI instead.

## 2. The chain that works

Every command class carries its id in a virtual accessor, and Nebula3's

`__ImplementClass` registration provides a path to it:

```
Rtti init fn        lea rdx -> "Commands::XCommand"     class name string
                    lea r9  -> creator fn               4th ctor argument
                    lea rcx -> Rtti object              this
      │
creator fn          last call -> class constructor
      │
constructor         lea -> vtable, stored via mov [rbx], rax
      │
vtable slot 3       mov eax, <id> ; ret                 GetCommandId()
```

Worked example — `Commands::ActorRequestCommand`:

```
init fn   0x1400a7208   lea r9,  0x140946a00      creator
                        lea rdx, 0x1411230c0      "Commands::ActorRequestCommand"
                        lea rcx, 0x141394840      Rtti object
creator   0x140946a00 → thunk → 0x140937934, last call → 0x14092ccac
ctor      0x14092ccac   lea rax, 0x141125050 ; mov [rbx], rax      vtable
vtable    0x141125050   slot 3 → 0x140946ff8: b8 1c 000000 c3      mov eax,28; ret
```

`28` = `0x1C`, which is exactly the `ACTOR_REQUEST_COMMAND` the server already

had. Slot 3 is `GetCommandId()` in every command vtable.

Function boundaries come from the PE's `.pdata` exception directory (75 193

`RUNTIME_FUNCTION` entries), which makes attribution exact rather than

heuristic. No disassembler is needed — only `lea r64,[rip+disp32]`,

`call rel32`, `jmp rel32` and `mov eax,imm32; ret` have to be decoded.

### Second pass: classes without a creator

Six classes register with no creator argument, so they are not

factory-instantiable and the chain above stops at step 1:

`GuildInvite`, `InventoryInfo`, `RedeemVoucherResponse`, `RevenueRecognition`,

`Travel`, `UnlockMap`.

For these, the fallback searches for any code referencing the class's Rtti

object and follows its calls looking for a vtable whose slot 3 is a constant

stub. All six resolve — and two of them, `TravelCommand` = `0x61` and

`UnlockMapCommand` = `0x60`, match ids the server already had, which is a useful

independent check on the fallback specifically.

## 3. Validation

Cross-checked against every command id hard-coded in `gameplay_protocol.py`

(`--check`):

**35 exact name matches, 5 same-id-different-label, 0 contradictions.**

The label-only differences are the repo's naming, not disagreements:

| repo constant                       | client class                            |
| ----------------------------------- | --------------------------------------- |
| `GUILD_MOTD_REQUEST_COMMAND`        | `GuildMessageOfTheDayRequestCommand`    |
| `CLIENT_AVERAGE_FRAME_INFO_COMMAND` | `ClientAverageFrameInfoTrackingCommand` |
| `SET_STICKER_BOOK_FAVORITE_COMMAND` | `UpdateStickerbookFavoriteCommand`      |
| `INVENTORY_ITEM_ACTION_COMMAND`     | `InventoryCommand`                      |

Six repo constants have no class at that id — including

`MOVE_COMMAND 0x5F` and `STATUS_EFFECT_COMMAND 0x4F`. Note there is \*\*no

`Commands::MoveCommand` string in the binary at all\*\*, so those names are the

repo's own labels for ids observed on the wire; the real classes are either

named differently or are server→client-only types that the client never

registers. This is a naming gap, not a contradiction.

Structural checks that also hold:

- ids span **1..368**, fitting `CommandFactory<unsigned short, 369>` exactly

  (slots 0–368);
- **no duplicate ids** across 341 classes;
- the nine quest commands occupy a contiguous `0x8A–0x91` block plus one

  outlier, matching the subsystem clustering visible elsewhere

  (`0x26/0x28/0x29` NPC, `0x2A/0x2B/0x2C` monster, `0x36/0x38` props).

**369 is the table capacity, not the command count.** 341 classes are

registered; the remaining 28 slots are unused or belong to server-only

commands the client never constructs.

## 4. What this unblocks

- **Quests** — the nine opcodes were the last open item in

  [QUEST\_FEASIBILITY.md](QUEST_FEASIBILITY.md).
- **Every other unmapped command.** The server currently hard-codes ~46 ids;

  this yields 341 with names, including whole subsystems not yet touched

  (season pass, gauntlet, daily challenges, stickerbook, wanted missions).
- **PvP matchmaking**, which the `PVP::` namespace made addressable and which

  is now implemented — see [PVP\_MATCHMAKING.md](PVP_MATCHMAKING.md).
- **Naming.** `gameplay_protocol.py` constants can be reconciled against the

  client's own class names, and the four label mismatches above corrected or

  annotated.

## 5. Recovering a command's field layout from its vtable

The id table gives each class's vtable, and that is enough to read the

generated serializers rather than guess a layout from captures. In the same

vtable:


|   slot | meaning                                   |
| -----: | ----------------------------------------- |
|      3 | `GetCommandId()` — `mov eax, imm32 ; ret` |
|      4 | `Encode`                                  |
|      5 | `Decode`                                  |
| 13, 14 | outer server-command actor accessors      |

`Decode` is a flat sequence of `call <reader>` with `lea rdx, [this + offset]`,
  
so the field order and each field's width read straight off the disassembly.
  
The readers are shared and identifiable by size: 45 bytes is a `uint32`, 188 a
  
string, 53 a *validated* enum, and 230 the `uint32 count` + element array used
  
by `PlayerQueryResultCommand`, `GroupStatusCommand`, and
  
`GroupMemberQueryResultCommand` alike — which is how those three were confirmed
  
to share one `PlayerSummary` record.


A validated enum reader ends in `add cl, 1 ; cmp cl, N ; ja fail`, giving the
accepted range as `-1 .. N-2`. Anything outside it aborts the *whole* command,
so a server that sends an out-of-range value sees the client silently drop the
packet. `GroupingFailedCommand`'s reason is `-1..3`;
`GroupMemberQueryResultCommand`'s status is `-1..1`.

**Slots 13 and 14 are the actor-context discriminator.** Commands that carry a
trailing `uint32` actor after their body override them with real functions;
commands that do not leave the inherited stubs (`0x140a3ff34` / `0x140a3ff70`
in this build). This is checkable in seconds and settles a question that
otherwise needs trial and error against a live client:

| command | slots 13/14 | trailing actor |
| --- | --- | --- |
| `GroupInvitationResponseCommand`, `GuildInvitationResponseCommand` | overridden | yes |
| `GroupStatusCommand`, `PlayerQueryResultCommand`, `GroupFoundationResponseCommand` | stubs | no |
| `GroupingFailedCommand`, `GroupMemberQueryResultCommand` | stubs | no |

`command_ids.json` now carries this as an `actor_scoped` flag on every class,
so a codec no longer has to re-derive it: **270 of 341 classes carry the actor,
71 do not.** The two overriding functions read and write a `uint32` at object
offset **+0x18**, which gives a second, independent tell — a wrapped class
declares its own first member at +0x20 because +0x18 belongs to the wrapper,
while an unwrapped one starts at +0x18.

Getting this wrong is not a silent truncation, and it is worth knowing what it
looks like from the outside. Omitting the actor on a wrapped command makes the
client log

```
RakNetStream::ReadBits(): error while reading stream!
DrasaClientHandler::DecodeCommand(): Could not decode command's additional
    server data (ID: '207', 'PVP::JoinMatchQueueResponseCommand')!
DrasaClientHandler::HandleServerCommand(): DecodeCommand() returned invalid
    ptr for cmd id 207!
```

and drop the command — leaving its bit reader mid-stream, so every command
batched behind it decodes as garbage. The visible symptom is therefore usually
*not* at the offending command but somewhere later in the same batch.

Client→server operation enums are recoverable the same way, from the property
that builds the command rather than from the command itself.
`NetworkCommandCreatorProperty::HandleMoveItem` and `HandleSplitStack` each
select an operation by which destination-slot field the UI message carries, in
`Game::Inventory` container order — which is how the inventory move (`6..0xa`)
and stack-split (`0x1e..0x21`) operations were recovered. Their funcsig strings
are in `.rdata` and each function references its own, so a `lea` xref scan
finds them.

## 6. Limits

- Ids are read from `GetCommandId()`, i.e. what each class *reports*. That is
  the value the factory is keyed on, but it is one inference step away from
  observing the id on the wire. The 35 wire-confirmed agreements make a
  systematic error unlikely.
- Slot 3 being `GetCommandId()` is derived from this build's vtable layout. If
  the base class changes, `VTABLE_ID_SLOT` in the tool needs revisiting — a
  mismatch would show up immediately as `--check` failures.
- The tool is specific to this client build. Re-run it after any client patch
  rather than trusting a stale [command_ids.json](command_ids.json).


## Extended group popup and friends-list refresh

`GroupMemberQueryCommand` (`0x00b8`) carries a uint32 request context followed
by the **selected group ID**. The native query builder at `0x14027245c` writes
the selection to command offset `+0x24`. ClientSocialManager's `+0x228` field
is the group selected in the finder popup, not the player's own party;
`0x1402628fc` replaces it by copying a `GroupInfo` record.

`GroupMemberQueryResultCommand` (`0x00b9`) contains an 8-bit status, uint32
request context, uint32 selected group ID, then an array of `PlayerSummary`.
There is no trailing actor context. The native handler at `0x14026ac10`
accepts status 0 with a nonempty roster matching the selected group. Status 1
with an empty roster invokes `0x14052931c` to clear/close the popup, so a group
that disappears between listing and inspection must receive a failure reply.
Earlier comments incorrectly treated the selected-group field as membership.

The server resolves the requested group independently of the viewer's own
membership. Other players can inspect groups exposed by the local finder;
members can also inspect their own unlisted group from another map. Inspection
does not send GroupStatus or change membership. Member information uses live
character metadata when online, current saved profiles when offline, and the
persisted social member as a fallback. Activity flags require an initialized,
connected gameplay session. Actor IDs are nonzero only in the viewer's map
instance (or for the local player).

The social window also sends `BuddyListCommand` (`0x00b0`): operation byte,
uint32 context, string, and boolean. The recorded empty refresh is 81 meaningful
bits, padded to 11 bytes. Operation 0 receives `BuddyStatusCommand` (`0x00b1`)
with status 0, uint32 context, and a PlayerSummary array. The current store has
no buddy relationships, so that array is empty. Friend additions/removals are
outside this refresh implementation and are not acknowledged as successful.

Native evidence is in `data/diagnostics/group-popup-native.txt` and
`data/diagnostics/group-popup-query.txt`. Regression coverage exercises both
gameplay routes, non-member and alternate-party inspection, full five-member
rosters, offline and changing presence, and unavailable-group failure replies.
