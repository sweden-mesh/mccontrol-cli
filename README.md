# mccontrol-cli

For the people who run MeshCore repeaters running lou firmware: sign a command with a key kept on your
machine, send it to one repeater, to the ones you tagged, or to each of your repeaters in an
area (one command each), see what came back, and keep a history per device. One backend, three interfaces on it, and a
command line. Python, in a terminal.

What it is not: not a broker, not firmware, and not the browser app. It never changes a
repeater's identity or radio; the command key changes only by `rekey`, signed by the key in use.
It sends nothing unless you ask it to.

mccontrol is four repositories:

- **mccontrol-cli** (this one): the terminal tool, and the reference implementation of the
  protocol. It writes the spec's tables and test vectors from its own code.
- [mccontrol-web](https://github.com/sweden-mesh/mccontrol-web): the same tool in the browser,
  the key kept in the browser; at [mccontrol.meshcoresverige.se](https://mccontrol.meshcoresverige.se).
- [mccontrol-spec](https://github.com/sweden-mesh/mccontrol-spec): the wire format, the command
  table, the deny list and the shared test vectors, as documents and JSON. Both apps pin a tag
  of it; this one keeps its copy in `spec/`.
- [mccontrol](https://github.com/sweden-mesh/mccontrol): a landing page pointing at the three.

The firmware they talk to is lou: [MeshCore-lou-observer](https://github.com/sweden-mesh/MeshCore-lou-observer), [MeshCore-lou-core](https://github.com/sweden-mesh/MeshCore-lou-core) (no Wi-Fi) and [MeshCore-lou-gdpr](https://github.com/sweden-mesh/MeshCore-lou-gdpr), with the shared code and its docs in [lou-lib](https://github.com/sweden-mesh/lou-lib/tree/main/docs). Releases up to the move are in [MeshCore-lou](https://github.com/sweden-mesh/MeshCore-lou/releases).

## What changed with lou-20

From firmware lou-20 the control plane is per node and knows no region (the scheme is called
mcc3; mccontrol-spec's wire format has the bytes):

- **Per node, sealed.** A command goes to one node only, on `mcc/cmd/<KEY>` (its whole public
  key), encrypted to that node and signed inside; the answer comes back encrypted to you on a
  reply topic named only inside the command. The broker sees neither the command nor who sent
  it: mccontrol signs in with a throwaway key, a new one each time the tool starts. There is no IATA, no
  region and no broadcast topic, and every node uses the shared broker.
- **Discovery from alive.** Each Observer node on lou-20 or later keeps a sealed "alive" message on the broker
  (`mcc/alive/<KEY>`, soon after it connects and then about every 15 minutes; `set alive.interval
  <5-1440>` changes that) that only its owner's key opens.
  `mccontrol discover` (no region) reads them all and lists the nodes that are yours, wherever
  they are: online, offline (the broker cleared its alive), or no longer yours (rekeyed).
  Nothing is sent. `--add` keeps them; a node found this way needs no region. A node without
  Wi-Fi sends no alive message. On lou-20 it is never discovered: add it by its key (below).
- **A node without Wi-Fi announces itself (lou-21).** It floods a signed announce in its region at
  start and every 12 or 23 hours, with its name, version and battery sealed to your key. Any
  lou-21 Observer that hears it hands it to the broker's shared node store (`mcc/node/<KEY>`,
  retained), and `mccontrol discover` reads that on the same connection: each entry's owner tag
  is tested with your key (one SHA-256), then the node's signature, then the seal, and each
  (boot, sequence) is tried once. The node is listed as `heard`, with who heard it, and `--add`
  keeps it as a mesh-only device; one you remove is not added again. The Batt and Seen columns
  and the device views show its battery with its age and source (`3.71 V, 9 h ago, heard by
  <node>`), or Beacon's reading when that is newer; it is silent after about two days without a
  newer announce. The Observers that caught it can relay to it, someone else's too:
  `--via relay:auto` or `--via relay:<Observer>` (see `mccontrol help relay`).
- **An area is one command per node.** `send <IATA> ... --all` and `send <county> ... --county`
  (a node's own `region home`, from its alive) send each of your devices there its own
  command, in random order, spaced 10-90 s apart (5-30 min for a restart), so the fleet does
  not restart at one instant. A command that transmits, and the mesh road, go to one node only.
- **The old scheme stays for lou-19 and older.** A node whose alive opened, or whose version
  is lou-20 or later, gets mcc3; any other gets the per-node IATA scheme it has always spoken,
  on its stored region (the device view says which). `mccontrol discover <IATA>` is the old
  discovery, a signed read to that region, which only lou-19 and older still answer. A lou-19
  node takes `ota update` over the old scheme, comes back on lou-20 or later, and moves to mcc3 by itself
  at its first alive. lou-21 removed the old scheme; mccontrol keeps it only for lou-20 and older nodes.
- **The settings have new names.** From lou-20 the plane's settings are `cmd` (`set cmd on`,
  `set cmd.pubkey`, `get cmd`, `cmd ping`), and the old `mqtt.cmd` names are gone: the node
  answers them as unknown. The stored settings carry over, the key and its counter included. One
  exception: a lou-18 node set with `set mqtt.cmd on <host>` lost that slot at its reboot and
  needs `set cmd on <host>` (or the bare `set cmd on`) once more. On lou-19 and older, type the
  old names. `mccontrol help lou20` has the table.
- **Boards without Wi-Fi, and the relay.** The `rc` and `arrc` images for stock MeshCore boards
  take commands over the mesh alone, from your companion radio or through a relay: one of your
  Observer nodes on MQTT that sends the command by radio
  ([below](#a-node-without-wi-fi-mesh-only), `mccontrol help meshonly`, `mccontrol help relay`).
- **New commands and limits.** `get sensors`; `set alive.interval`; `set autoreply.national
  auto|off|<region>` (the national test channel); `rekey` ([below](#replacing-your-key-without-visiting-the-nodes-lou-20-and-later));
  `time now` over the mesh for a clock that fell behind; `set cmd.debug on|off` on the node's
  console. A node takes 50 commands an hour (10 before). A setting the command list does not
  hold is typed as a `set` or `get` with its name. `mccontrol help commands` has them all.

## The backend and the API

Everything the tool does -- the key, the devices, signing, the broker, Beacon, history --
sits behind a JSON API on `127.0.0.1` (`mccontrol/api/`, standard library only). Each
interface and every subcommand starts it in-process on a free port under a secret path and
talks to it through `mccontrol/apiclient.py`; nothing else of the backend is imported by them,
and `tests/test_isolation.py` fails if it is. The contract is `docs/api/openapi.json`, served
at `<base>/openapi.json`, with a Swagger page over it at `<base>/docs`. `--api <url>` sends a
subcommand to a server already running instead of starting one of its own.

## The interfaces

**[Monolith](mccontrol/ui/Monolith/README.md) is the default**: plain `mccontrol` starts it. A
board of live tiles in phosphor on black -- the directory, STATS (what is known about the cursor
device, each fact with its age), results with a command line under them, a HISTORY of what was
sent and what came back, the broker and key -- with a command palette and the mouse.

The other two do the same work in their own idiom, with the same facts, command line and
history; start one with `mccontrol --ui <name>`:

- [MeshcoreCommander](mccontrol/ui/MeshcoreCommander/README.md): Norton Commander's panels in
  Turbo Pascal colours, every verb on a function key, a DOS-style command line.
- [IBMi](mccontrol/ui/IBMi/README.md): the 5250 green screen -- numbered menus, Opt columns,
  `===>` lines, Command Entry.

Each page has the interface's screens, every key, its menus or palette, and what each pane shows.

| Monolith | MeshcoreCommander | IBMi |
|---|---|---|
| [![Monolith](docs/screenshots/monolith-summary.png)](mccontrol/ui/Monolith/README.md) | [![MeshcoreCommander](docs/screenshots/meshcorecommander-summary.png)](mccontrol/ui/MeshcoreCommander/README.md) | [![IBMi](docs/screenshots/ibmi-summary.png)](mccontrol/ui/IBMi/README.md) |

### The three styles, full size

**Monolith**, the default: the directory, STATS with sparklines, the results of a statistics read,
the clock, status and HISTORY.

[![Monolith at 120x40](docs/screenshots/monolith-board.png)](mccontrol/ui/Monolith/README.md)

**MeshcoreCommander**: the directory, a command sent from the command line, Stats.

[![MeshcoreCommander at 120x40](docs/screenshots/meshcorecommander-board.png)](mccontrol/ui/MeshcoreCommander/README.md)

**IBMi**: Work with Devices, with an Opt column and a `===>` line.

[![IBMi at 120x40](docs/screenshots/ibmi-devices.png)](mccontrol/ui/IBMi/README.md)

Each interface's page has more screens: the command list, a send in progress, history.

The pictures are an invented fleet; `python scripts/screenshots.py` makes them again from the
code as it is (a scratch home, the fake broker and Beacon, each interface in a pseudo-terminal,
headless Chromium for the PNG).

A name given with `--ui` (`ibmi` and `IBMi` are the same) is kept in the configuration, so plain
`mccontrol` starts the last one asked for; with none asked for yet it starts Monolith (and keeps
nothing), and a kept name that is gone since starts Monolith, says so and is forgotten. A name
given that is not there lists them and exits 2. `--api <url>` runs it on a server already
running instead of starting one of its own, and that server's configuration keeps the name:

```
interfaces (mccontrol --ui <name>):
  IBMi               IBMi: the 5250 green screen -- numbered menus, Opt columns, ===> and F3/F5/F12
  MeshcoreCommander  Norton Commander panels in Turbo Pascal colours: the directory, history and every verb on a function key
  Monolith           Monolith: a retro-futuristic board of live tiles, a command palette, phosphor on black
```

Each is a package under `mccontrol/ui/<name>/` with `run(client)`, a one-line `DESCRIPTION` and
its page; a fourth one is a directory more. Without a terminal each says so and exits 2.
`tests/test_parity.py` fails when Monolith gains a verb the other two have no counterpart for.

## Install

```
pip install git+https://github.com/sweden-mesh/mccontrol-cli   # or `pip install .` in a clone
mccontrol keygen                                  # once; prints the two serial commands
mccontrol register                                # once per broker; the broker then checks your commands
mccontrol test                                    # connect, sign in, subscribe, publish, receive
mccontrol discover --add                          # your nodes on lou-20 or later, from their alive messages
mccontrol discover JKG --add                      # lou-19 and older: the nodes in JKG that accept your key
mccontrol                                         # the screens: Monolith, or the last --ui asked for
```

Python 3.10 or newer; `pycryptodome` (Ed25519) and `paho-mqtt`; `curses` from the standard
library; `meshcore` for the mesh road only (`pip install 'mccontrol[mesh]'`). 80x24 is the minimum; wider terminals get wider panels, and on a narrow one each
interface's directory-columns setting (or `mccontrol config --columns ver,result`) picks which
columns the directory shows.

## What it does

- **Keys.** An Ed25519 seed under `~/.config/mccontrol/key.seed`, mode 600, never shown and
  never leaving the machine except inside a signature or a passphrase-encrypted backup
  (`mccontrol key export FILE`, `mccontrol key import FILE`; the web app reads the same file). Each interface's key screen shows
  the two serial commands that provision a repeater, on one line, and refuses to replace a key by accident.
- **Devices.** Name, node id (the first eight hex characters of the public key; the whole key
  is kept too), for lou-19 and older the region (the IATA code its observers use), notes, last
  sent, last result. A node on lou-20 or later needs no region.
- **Discovery.** On lou-20 and later, from the nodes' sealed alive messages: nothing is sent,
  and only your key opens them. On lou-19 and older, one harmless read signed with your key to a
  region's broadcast topic; only a node that verified the signature answers, so every answer is
  a node of yours. A second read fills in names on firmware that admits `get name`.
- **Sending.** One signed command per device to its own topic, never a broadcast: to the
  tagged devices one after another, to an area (an IATA region, or a county with `--county`)
  each of your devices there in random order and spaced; results per device as each interface
  shows them, kept in history; what each device answered is parsed into its facts
  (`GET /devices/{ref}/facts`).
- **Groups.** A named group of devices kept here (`groups.json`), such as `canary` or a site,
  so one action sends the same command to all of them. Each member still gets its own signed
  per-node command on its own topic, through its own region's broker, one after another as a
  send to the tagged does: never a broadcast, no firmware change. Every member's history keeps
  the command and its answer; a member that refuses, stays silent or cannot take the command
  is reported and the rest still go. `mccontrol group create canary mast meadow`,
  `group add|remove|show|delete`, `mccontrol groups`, and `mccontrol group send canary ver`,
  which prints a line per device and `canary: 2 of 2 sent; 1 ok, 1 refused, 0 no answer`.
  The API has `/groups` and a `group` target on `/jobs/send` and `/jobs/run-set`.
- **Command sets.** A named list of steps (`region put`, `region allowf`, `region save`, `region`
  is the shipped example) sent in order to the targets, stopping at the first refusal or silence;
  every interface runs and defines them, as does `mccontrol run` and `mccontrol sets`.
- **Statistics.** The node's own counters first, by one signed `get stats` (firmware of
  2026-10-08 or later; older firmware answers not-allowed and the view says so), then what a
  Beacon server holds (read-only HTTP, no credentials): the status block with the sample's age
  and the telemetry history.
- **Help.** Topics with cross-links, a command reference, and the same text on the command line:
  `mccontrol help commands`; for lou-20 and later, `mccontrol help lou20`, `meshonly`, `relay` and `mesh`.

## The command line

```
mccontrol send mast region put se-jkp '*'
mccontrol send JKG region allowf se-jkp --all # each of your devices in JKG, one command each
mccontrol send se-jkp ver --county       # each of your nodes whose region home is se-jkp
mccontrol send mast region --dry-run
mccontrol regions mast
mccontrol alt 2 mast                     # shortcut 2 (ver); mccontrol shortcuts lists and --set changes them
mccontrol run add-scope mast se-jkp      # a command set, step by step, stopping at the first refusal; mccontrol sets lists them
mccontrol stats mast --range 48h         # from Beacon (beacon.meshcore-jkp.se by default; mccontrol config --beacon-url for another)
mccontrol fleet                          # the directory with Batt and Seen refreshed from Beacon
mccontrol refresh [device...]            # get name and ver over the control plane; names the unnamed
mccontrol reads mast                     # what it last answered to each read, with the age
mccontrol commands [device]              # the command table; with a device, what its firmware lacks is marked
mccontrol history mast                   # a forged reply says BAD SIGNATURE, an unsigned one (unsigned)
mccontrol group send canary ver          # each device of a group in turn; mccontrol groups lists them
mccontrol send mast ver --via mesh       # over LoRa through your companion; --via auto picks the road
mccontrol send cabin ver --via relay:mast      # mast, on MQTT, sends it over LoRa and returns the answer
mccontrol devices | add | remove | discover | key | keygen | config | test | help
```

## Setting up a repeater

Two lines over its serial console, on lou-20 or later; on lou-19 and older type
`set mqtt.cmd.pubkey` and `set mqtt.cmd on`:

```
set cmd.pubkey <your 64-hex public key>     # mccontrol key prints it
set cmd on                                  # takes a free slot, points it at mqtt-meshcore.louie.se; reboot
```

The node answers `OK - slot 3, mccontrol (mqtts://mqtt-meshcore.louie.se:8883), packets on; reboot to
apply`. A board without PSRAM runs two MQTT slots at once; with both analyzer uplinks up it
says so and asks you to turn one off (`set mqtt2.preset none`) rather than doing it for you.
Then `mccontrol register` once per key, so the broker checks your commands before they fan out.
For a region with its own broker, see [Your own region](#your-own-region).

**The first key without a cable (lou-20 and later).** A remote admin, logged in to the node over the mesh
with its admin password, may type `set cmd.pubkey <key>` too. Only the first key: replacing or
clearing one stays on the USB console. The node refuses while its admin password is the default,
shorter than 8 characters or the same as the guest password. `mccontrol firstkey <node>` does it
through your companion: an admin login, `set cmd.pubkey`, `set cmd on`, and on an Observer image a
reboot if you said yes before it started. Only over USB, Bluetooth or `tcp:127.0.0.1` (an `ssh -L`
tunnel), never a plain network link; the password is sent once and kept nowhere, and at most 3
logins per node in 10 minutes. The web app does the same in Setup › Connections.

### A node without Wi-Fi (mesh only)

From lou-20 the `rc` and `arrc` images for stock MeshCore boards (nRF52, RP2040, STM32, an ESP32
built as a plain repeater) take the same signed commands over the mesh alone.

```
set cmd.pubkey <your 64-hex public key>     # on its console
set cmd on                                  # get cmd then says: mesh only
```

```
mccontrol add cabin <the node's 64-hex public key>     # no region; it is never discovered
mccontrol send cabin ver --via relay:mast              # through an Observer node of yours, or
mccontrol send cabin ver --via mesh                    # through your companion radio
```

The first answer carries the version, and from it mccontrol knows the node is mesh only: `--via
auto` then takes the mesh, and a send over MQTT is refused before signing. Such a node has no
clock source (`time now`, below), no `cmd.mesh` setting (its road is always open), and is updated
by USB or Bluetooth as before. `mccontrol help meshonly` is the same text.

## Repair a node over the mesh

When a node's Wi-Fi or MQTT fails it drops off the control plane, but its radio is still on the
mesh. From lou-19 a node with the plane (`rc`) also takes your signed commands as a MeshCore
anonymous request (sub-type `0xC1`), sent through your own companion radio with
[meshcore_py](https://pypi.org/project/meshcore/) (`pip install 'mccontrol[mesh]'`). The same key,
signature and counter as on MQTT, so a command delivered both ways runs once; the answer comes
back over the air, encrypted to you by the node. `mccontrol help mesh` is the same text.

**Switch on while it works.** The node's `cmd.mesh` is `auto` by default: the road opens
once MQTT has been down 15 minutes (`on` keeps it open, `off` shuts it; set on the console or
from an admin login, never over the plane).
Check it now with `mccontrol group send <group> get cmd.mesh`. Each device needs its whole
public key (discovery stores it; `PATCH /devices/{ref}` with `key` otherwise). Set your companion
once: `mccontrol config --companion tcp:HOST:PORT` (a Wi-Fi companion, see below; or
`serial:/dev/ttyACM0`, `ble:ADDRESS`).

**The recipe.**

```
mccontrol send mast set wifi.ssid HomeNet --via mesh         # or set wifi.pwd, or:
mccontrol send mast set cmd on mqtt-meshcore.louie.se --via mesh
mccontrol send mast reboot --via mesh                        # answers nothing: it restarts first
mccontrol send mast ver                                      # a few minutes later: back on MQTT?
```

A node on lou-20 or later takes the sealed request (sub-type `0xC2`, a command of at most 57 bytes); one on
lou-19 the `0xC1` above (59 bytes); mccontrol picks per node as it does on MQTT.

Over the mesh the plane admits what it admits over MQTT and, only there, the repair
(operator ruling 2026-11-16): `set wifi.ssid <v>`, `set wifi.pwd <v>`, `set cmd on [<host>]`.
Everything else denied stays denied; clearing the command key stays serial-only. A command is at most
57 bytes (59 to lou-19), checked before signing; one node at a time, never a region; its answers
share an airtime budget (5 % of 15 minutes, then 1 %); a command over it is not answered and
`get cmd` counts it as refused; 50 commands an hour on every road. `mesh-closed` means its MQTT works: send it there. Silence
is not a refusal. A node not yet a contact on the companion is made one, and its first request
floods once; the answer teaches the companion a path, and the next goes direct.

**No answer** is one of two things. The packet was lost, on the way out or on the way back (then
the command may have run: read the setting back before sending a change again). Or the node chose
not to answer: its answer airtime is used up (wait a few minutes), the request was not signed by
its key, or it was a replay. `get cmd` tells them apart: its line ends `mesh <mode> ok <n> refused
<n>`, and a request over the budget is counted under `refused`; a lost packet is counted nowhere.
A node answers a flooded request 15 to 30 s after it arrives, and that answer teaches the way
back, so later requests and answers go direct. A path that stopped working shows as no answer to
a direct command; one flooded command renews it.

**A clock that fell behind.** A node without Wi-Fi has no time source, and one whose clock has
fallen behind refuses every command as `expiry-too-far`. `mccontrol send cabin time now --via mesh`
(or `--via relay:<device>`) sends this computer's time as `time <epoch>`: over the mesh only,
never over MQTT, lou-20 or later, forward only.

`--via auto` takes the mesh for a mesh-only node, a command only the mesh admits, a node whose
status Beacon (else its last MQTT answer) has not seen for `mesh_after_mins` (15), or a broker
that cannot be reached; otherwise MQTT, and MQTT again after a `mesh-closed`. History records
the road of every command (`mqtt`, `mesh` or `relay`).

### Through a relay (lou-20 and later)

A node of yours on MQTT can send the mesh request for you, so no companion is needed:
`mccontrol send cabin ver --via relay:mast`. The relay is an Observer `rc` or `arrc` image that
holds the same command key as the target and is in radio reach of it; it serves that key only,
runs nothing itself and cannot read what it carries. The relay sends it direct with no hops, which is
right when the node hears the relay itself. Further away, give the hops (`--path A1B2`, or
`2:A1B2C3D4` for two-byte hashes) or flood once: `--route flood` stays in the relay's region home,
`--route flood-wide` uses its default scope. An answer teaches the path; the next direct send
through that relay uses it (`--path none` for no hops again). Where a path is stored already, one
a flood's answer taught waits beside it until it has answered a direct send (`--path` as the
result line gives it), and a stored path that got no answer to two direct sends in a row is
forgotten.

One node at a time, never an area or a group, and only what the mesh road admits (57 bytes to
lou-20, 59 to lou-19). You name the relay: `--via auto` never picks one. The relay must run lou-20 or later
or later and be on MQTT. It sends one command at a time within an airtime budget (5 % of 15
minutes, about 26 commands, then 1 % of the next 15, about 5; floods one a minute, then one in
five minutes, 100 a day) and waits two minutes for the answer;
a second one sent while the first waits for its answer is answered `busy`, or dropped unanswered if the two arrive together; the first goes through. `no answer` is not a refusal: the node may have run the command. Nor is
`replay`: MQTT can deliver a command twice, and the first may have been sent. Any
other word from the relay (`rate-limited`, `busy`, `off`, ...) means nothing was sent. Relaying is
on by default: `set relay off|own`, and `get relay` shows what is left of the budget.
History keeps the relay, the route and how well the relay heard the answer.

A **mesh-only** node (an `rc` image built without Wi-Fi: no `-observer` in its version, or a
device's `mesh_only` flag) takes commands over the mesh alone, sealed to it from lou-20 (lou-19: signed for the
region named mesh), and refuses the repair, `ota check`, `ota update`, `cmd ping` and
the broker slots' settings (`set mqttN.*`). On an Observer node the mesh road already reaches
those slot settings, so a broken Observer feed can be repaired over the mesh.
The bytes are in mccontrol-spec's [wire format](https://github.com/sweden-mesh/mccontrol-spec/blob/main/docs/wire-format.md)
and pinned, with the firmware's own worked vectors, in `spec/vectors/vectors.json` (`mesh`).

![two sends to a node without Wi-Fi through a relay: direct, then a flood](docs/screenshots/cli-relay-send.png)

### A companion over the network (`tcp:HOST:PORT`)

A companion running the **Wi-Fi companion firmware** (`companion_radio_wifi`) listens on TCP port
5000: `mccontrol config --companion tcp:192.168.1.30:5000`. It serves **one client**: each mesh
command connects and drops whatever held the port (the phone app, Home Assistant). To share it,
put a mux in front (e.g. meshcore-tcp-mux) and give the CLI the mux's shared port instead
(`tcp:HOST:5001`). The web app reaches the same companion through
[mccontrol-bridge](https://github.com/sweden-mesh/mccontrol-bridge).

## Your own region

This section is for nodes on lou-19 and older. From lou-20 every node uses the shared broker,
with no region and no IATA in its topics; a region's own broker serves only the old scheme.

Every region can use the shared broker, `mqtt-meshcore.louie.se`. It serves every IATA, keeps
each region's counts and broadcast caps apart, and is the default: a region needs nothing
configured to use it. A region may also run its own broker (mcbroker's `DEPLOY.md` is the
guide), and can move between the two at any time without losing a device: a device belongs to
a region, and a region points at a broker.

**Who does what.** The *region operator* runs the region's broker (or decides to use the shared
one), keeps its host, certificate, reader accounts and the revoked and approved key files, and
tells the region the broker's host name. A *repeater owner* makes a key, registers it with that
broker, provisions their own repeaters and adds them here. An owner commands only the repeaters
that hold their public key; the broker stops forgeries and floods, it does not hand out access.

1. **A key**, once: `mccontrol keygen` (`mccontrol key` prints the public half).
2. **The region's broker**, only if it is not the shared one:

   ```
   mccontrol config --region-broker VGR=mqtt.meshcore-vgr.se   # VGR= moves it back to the shared broker
   ```

   A region with no entry uses `broker`, the shared broker. Port, TLS and a password login are
   the same for every broker; the login token is signed for each broker's own name.
3. **Register** once per broker: `mccontrol register` registers with every broker in use
   (`--region VGR` for that one only); `mccontrol key` says where the key is registered, and
   `mccontrol test --region VGR` connects, signs in, publishes and receives there.
4. **Provision each repeater** over serial: `set cmd.pubkey <your 64-hex public key>`, then
   the command slot. For the shared broker that is `set cmd on`. For a region's own broker,
   `set cmd on mqtt.meshcore-vgr.se`. Those are the names from lou-20: on lou-19 and older type
   `set mqtt.cmd.pubkey`, `set mqtt.cmd on` and (lou-18 and later) `set mqtt.cmd on <host>`. On
   lou-17 and older a custom slot (any free one from 2 to 6):

   ```
   set mqtt3.preset custom
   set mqtt3.server mqtts://mqtt.meshcore-vgr.se:8883
   set mqtt3.audience mqtt.meshcore-vgr.se
   set mqtt3.filter all
   set mqtt.cmd.slot 3
   set mqtt.cmd on
   reboot
   ```

   `set mqtt.iata VGR` sets the region the node's topics carry; it must be the device's region
   here. The regional website's wizards print these lines from one setting.
5. **Add the devices**: `mccontrol discover VGR --add`, or `mccontrol add <name> <node> VGR`.

Each device shows the broker it is reached through: `mccontrol devices`, the API's `broker`
field, and each interface's device view. Discovery and broadcasts go to the region's broker and
listen only to that region's topics, so several regions can share one broker. `mccontrol help
ownregion` has the same steps.

## Signing in

With no username configured, the tool signs in to the broker the way a node does: the
username is `v1_` plus its public key, the password a token signed by its key
(`mccontrol/token.py`, the firmware's own JWT shape byte for byte), renewed each session.
Nothing is handed out or typed; the key is the identity, and that is how the default broker
`mqtt-meshcore.louie.se` knows who publishes. A login from the broker's password file sets its username
and password, and those are used instead.

The mcc3 plane (from lou-20) signs in differently: with a throwaway key drawn at random, so
the broker never learns which key owns which commands; your key only signs and seals. The
throwaway is drawn each time the tool starts and kept in memory only; a new one is drawn at once
when the broker refuses it, and the commands of one run (an area, a group, a set) share one
connection. The broker admits 60 new login keys an hour and 30 new connections a minute from one
address, so 60 single commands started one by one within an hour meet that limit: a login refused
as `not authorized` most likely means one of those was passed. Wait, up to an hour, or work in one
of the interactive screens, which is one run.

## The configuration is the control brokers

The only thing configured is the control brokers: `broker`, the shared broker (default
`mqtt-meshcore.louie.se`, the broker a node's `cmd.slot` points at), `brokers`, each region's
own broker by IATA (empty by default), and the port, username, password and how long to wait
for answers, the same for every broker.
The full feature set needs the broker to run the mcbroker Mosquitto plugin. A region belongs to
a device, not to the configuration. A configuration that still names a former name of the default
broker (`mqtt.meshcore-jkp.se`, `mqtt.louie.se`) is moved to the current one when it is read, so
the next login signs its token for the name the broker accepts.

```
~/.config/mccontrol/
    key.seed            your private seed, mode 600
    config.json         the control brokers, where the key is registered, how long to wait,
                        your companion for the mesh road
    devices.json        your devices (a region only for lou-19 and older)
    ecdh/               the shared secret per node for mcc3, cached (0600)
    groups.json         your device groups: name -> the devices in it
    history/<node>.jsonl
```

`MCCONTROL_HOME` keeps them elsewhere.

## The protocol

For lou-20 and later, mcc3: a command is sealed to one node (X25519 from the node's key and yours,
ChaCha20-Poly1305, signed inside by your key over the node's key, a counter, the expiry and
the reply id), published on `mcc/cmd/<KEY>`; the result is sealed to you on `mcc/r/<RID>`, a reply
id drawn per session; the alive message is `mcc/alive/<KEY>`, retained. A forward through a relay
is sealed to the relay on its `mcc/cmd/<KEY>` and carries the mesh request, signed and sealed for
the target; the relay's result comes back on the same reply id. The bytes and their
vectors are in mccontrol-spec (`spec/vectors/mcc3-vectors.json`). What follows is the old
scheme, for lou-19 and older.

The envelope is the one the Observer auto-reply firmware verifies (`src/helpers/MqttControlLogic.h`
there): the node's topic is named by its whole 64-hex key from firmware ar-11 and by the first
8 hex before that -- the tool keeps the key per device and addresses each by the form its
firmware uses, showing the 8-hex id as the name; `v1|counter|expiry|command|signature`, signed over the topic and the body together, so a
command captured from one node cannot be replayed at another. The node checks the signature,
that the counter is higher than the last it accepted, the expiry, its rate limit, and a deny
list of commands (since 2026-10-08 everything the console answers travels except identity, the
control plane's own settings, credentials, the destructive group, position and role, the radio,
transmissions and the clock step; `mccontrol help commands` has it, and `mccontrol/denylist.py`
mirrors it so a refusal is explained before signing); a result is published only when the
signature verified. A region tree
line (`region def a|* b|*`) cannot travel: `|` is the field separator; `region put` one name at
a time does the same job. `mccontrol help protocol` has the rest.

What that buys, and what it does not: no one on the broker can alter a field, move a command
to another node or region, turn it into a broadcast, or replay it at a node that has seen it;
a captured envelope can run once at most, and only within its life. The broker can still
drop or delay a command and read everything. A result from firmware ar-11 or later is signed by
the node and shown `[signed]`; a forged one shows as BAD SIGNATURE and is ignored; an unsigned
`r1` from older firmware is shown as is -- confirm those with a read rather than with the `ok`. Each property is a test
in `tests/test_envelope.py`; `mccontrol help assurance` is the argument in full.

## Tests

`pytest` runs the unit tests, the API against its OpenAPI document, the isolation test, and
pseudo-terminal walks of each interface against a scripted transport (`MCCONTROL_FAKE_RESULTS`):
every function key, option and verb pressed once, on an 80x24 and a wider terminal.
`tests/test_parity.py` holds MeshcoreCommander and IBMi to Monolith's verbs, and
`tests/test_pages.py` the pages' links and keys to the code.

`python scripts/screenshots.py` remakes `docs/screenshots/` from an invented lou-20 fleet: most
nodes found by their alive message, one without Wi-Fi behind a relay, one still on lou-18 (it needs
headless Chromium; `--only <name>` for one picture, `--keep-html` to keep the pages it renders).

## The spec

The behaviour the web app shares with this package -- commands, deny list, cautions, result
codes, facts, help, firmware checks, brokers, areas, the protocol's constants -- and the shared
test vectors live in [mccontrol-spec](https://github.com/sweden-mesh/mccontrol-spec).
`spec/` is a copy of one of its tags, made by `python scripts/spec_sync.py <tag>` (or
`--from ../mccontrol-spec`), and checked offline by `tests/test_spec.py`;
`python scripts/spec_sync.py --check` compares it with GitHub.

`python -m mccontrol.webexport --out ../mccontrol-spec` writes those files from this package's
code, and `tests/test_webexport.py` fails when that differs from `spec/`. A change that alters
them is released as a new spec tag, then synced here and in mccontrol-web.

## Replacing your key without visiting the nodes (lou-20 and later)

```
python -m mccontrol.rekey start                              # makes the next key; nothing is sent
python -m mccontrol.rekey send <node> --via relay:<relay>    # nodes behind a relay first
python -m mccontrol.rekey send --all                         # then every node on MQTT, the relays among them
python -m mccontrol.rekey status
python -m mccontrol.rekey finish                             # the next key becomes yours; the replaced one is kept
```

![python -m mccontrol.rekey status, part way through a rotation](docs/screenshots/cli-rekey-status.png)

Per node it sends `rekey <new public key>` signed with the key in use, then `ver` signed with the
next key. The node takes the next key only when that second command arrives, so a lost or mistyped
key changes nothing: the node holds the next key for 60 minutes, or until it restarts, and then
forgets it. A node that did not answer may be on either key; run `send` for it again. A node on lou-19 or older takes a new key on its USB console only. `abort` forgets the next key, and refuses while a node has taken it or may have; with `--leave-behind` the key is kept beside the store's, as `key.aborted-….seed`.
