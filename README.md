<p align="center">
  <img src="docs/logo.svg" alt="Gazik Diagnost: the KKL cable snake connects head-first to the car, USB tail to the laptop" width="690">
</p>

# Gazik Diagnost (Газик Диагност)

**An AI car diagnostician: a bridge between an AI model and a real car through an OBD diagnostic adapter.**

[Download 1.37.0 for Windows](https://github.com/slavikpisik-ctrl/gazik-diagnost/archive/refs/heads/release/1.37.0.zip) · [Русский](README_RU.md) · [Changelog (RU)](CHANGELOG_RU.md) · [Guide for AI models](AGENTS.md) · [Roadmap (RU)](ROADMAP.md)

Gazik Diagnost gives an AI (Claude, a local model in LM Studio, or any other MCP-capable model) hands and
eyes inside the car. It connects through the adapter, reads fault codes from every module and live data,
and runs guided tests. It does not stop at a list of codes: it returns **a plan**: the most likely cause
and the shortest path to the fix. That means what to check first, with what tool, what each result
means, and what to replace.

It was built by a diagnostician at a multi-brand workshop, for use next to the car. You type a short
complaint ("misfires when cold", "no power"). The AI queries the car and answers to the point.
The user interface and the AI's answers are in Russian.

## Features

**Diagnostic archive.** From the monitor, open Archive to find a visit by VIN, trouble code, or complaint. Read the saved measurements, compare two snapshots of the same vehicle, and print a client report. The same workflow is available to AI clients through `snapshot_list`, `snapshot_review`, and `report(snapshot=...)`, including when disconnected.

- **Any make, OBD-II:** VIN, fault codes, freeze frame, live data, monitor readiness, on-board test
  results (mode 06), calibration IDs (CALID) and verification numbers (CVN). The firmware tool compares each pair
  with verified values for the same module in the brand dictionary. See `brands/sim/firmware.json` for the format.
- **Make-specific modules:** module dictionaries and per-make agents for:
  - VW/Skoda/Audi/Seat (UDS and legacy TP2.0), Hyundai/Kia, BMW/MINI (F and E series);
  - Toyota/Lexus, Renault, Lada, Ford, Mazda, Nissan, Honda, PSA, Mercedes, GM, Chrysler/Jeep,
    Subaru, Mitsubishi;
  - Chinese makes (Haval, Chery, Geely, Changan, BYD...).
- **Older cars:** K-line (KWP2000, ISO 9141), module search by address, alternative connector pins.
- **Fault analysis:** codes + live data + the mechanic's symptoms -> ranked causes and a check plan
  from cheapest to most expensive. Also a before/after-repair comparison.
- **Guided tests, each with a verdict and a plan:**
  - per-cylinder misfire: which cylinder and when, plus a coil/plug/injector swap plan;
  - fuel mixture at idle and 2500 rpm: vacuum leak vs. fuel delivery;
  - O2 sensors and catalyst;
  - warm-up and thermostat;
  - battery and charging.
- **Live data logging** to CSV (opens in Excel), including background logging over a whole drive.
- **Learning from your scan tool:** the bridge listens to the bus while your scanner (Scanmatik, a
  dealer tool) shows live data or performs a service function. Afterwards it can do the same itself:
  named and scaled parameters, and one-command procedures. It recognises the kind of function (parking
  brake, DPF regeneration, throttle learning, injector codes, adaptation / service reset) and sets the
  conditions; long ones run in the background; the result is checked against the scanner's; before
  writing a parameter the old value is saved (undo).
- **Signal databases:** the open OBDb database (400+ models, 170k parameters: odometer, tyres, gearbox,
  battery, climate...), so the bridge knows what to ask each module of a given model; opendbc for bus frames.
- **Smart next step:** after each analysis and test the bridge re-scores the causes and says what to do
  next: the cheapest test that best separates the leading causes, plus a hands-on repair plan ordered
  by minutes / probability, with lift / disassembly / tool flags and a total time. Minutes are learned
  from the workshop: a case note like "found it ... in 25 min" updates the plan for next time. When a car
  comes back with the same complaint, the bridge leads with what was done last time and which checks were skipped.
- **Service function by ECU hardware** (`service_find`): on a rare car no scanner covers, the bridge reads the
  module's supplier hardware number (UDS) and finds an already-recorded routine (release EPB pads, service
  reset) for the same unit from another make. Nothing is invented - only a real scanner recording, run with
  confirmation and a return-to-normal step.
- **Experience:** the bridge remembers every car (how it connected, what modules support, conclusions)
  and gets faster with each connection; shared conclusions per make and engine.
- **Volumetric efficiency test:** a wide-open-throttle pull - VE from the MAF per RPM band against norms:
  clogged catalyst / exhaust, intake restriction, cam timing, a lying MAF.
- **Engine from VIN:** model year and engine (learned from earlier cars with the same VIN prefix) -
  no questions, with the engine's known weak spots.
- **Diesel test:** commanded vs actual under load - rail pressure, boost, VGT, EGR.
- **Parameter auto-discovery:** on an unknown car the bridge scans which data identifiers a module
  answers and, by matching them against OBD while idling and revving, finds RPM, load, temperatures
  with their scale - as a "(?)" draft, read-only.
- **Forum knowledge:** typical faults of models and engines from open sources (enthusiast forums, owner
  logbooks, mechanics' write-ups) - paraphrased, with a link, marked "unverified" until confirmed on a car.
- **Shared experience base:** users who opt in share anonymised experience, so the base grows from all
  users and comes back with updates.
- **Diagnostic report** for the customer.
- **Button window** (desktop shortcut "Газик Диагност") for working without AI.
- **Car and adapter simulator:** everything can be tried without a car.

## Adapters
- **J2534:** Scanmatik SM2 PRO (USB and Bluetooth), Tactrix Openport, Mongoose and others. 32-bit
  drivers work through a bundled helper that the bridge installs itself.
- **ELM327:** USB, Bluetooth (COM port) and Bluetooth LE without a COM port (Rokodil ScanX,
  Vgate iCar Pro BLE, vLinker BLE).
- **J1850 VPW / PWM:** older GM, Chrysler, Ford (~1996-2007) via J2534 - `connect(protocol='j1850vpw')`.
- **DoIP (Ethernet):** cars from about 2019 (BMW G-series, VW MEB/MQB-evo, Volvo, new Chinese makes) -
  an ENET/DoIP cable with the activation line (pin 8) into the laptop's network port: `connect(adapter='doip')`.

## Install (Windows)
1. Download and unzip, preferably to a short path such as `C:\gazik-diagnost` or `Documents\gazik-diagnost`.
2. Run `setup\SETUP.bat` and wait for "ГОТОВО" (done). Python is installed automatically; internet required.
3. Fully restart the Claude app (tray icon -> Exit, then open again).
4. Test without a car: ask "подключись к эмулятору и прочитай ошибки" ("connect to the simulator and read the codes").

At the car: plug the adapter into USB (or pair Bluetooth) and into the OBD port, ignition on, and ask
for "первое подключение" (first connection). The AI checks the driver, adapter, voltage and modules step by step.

## Other AI models (LM Studio, Cursor, Gemini CLI...)
The bridge is a standard MCP server and works with any MCP-capable client:
- **LM Studio** (local model on the laptop): `setup\LMSTUDIO.bat` registers the bridge automatically.
  Use a model that supports tool calling.
- **Any client, by command:** ready-made configs with this computer's paths are
  `setup\other_ai\mcp_lite.json`, `mcp_read.json` and `mcp_full.json`, written by the installer:
  ```json
  {"mcpServers": {"gazik": {
    "command": "C:\\gazik-diagnost\\.venv\\Scripts\\python.exe",
    "args": ["-m", "bridge.server", "--profile", "lite"],
    "env": {"PYTHONPATH": "C:\\gazik-diagnost", "PYTHONUTF8": "1"}}}}
  ```
- **Clients that need a URL:** `setup\GAZIK_HTTP.bat`, then `http://127.0.0.1:8766/mcp`.
  The bridge listens on this computer only.

The model reads [AGENTS.md](AGENTS.md), or calls the `guide` tool, and knows what to do next.
The human picks the profile:
- `lite`: for local models; 22 core tools, read-only, short descriptions;
- `read`: all read-only tools;
- `full`: everything; changes only after the human says yes.

## Shared experience base
The installer asks once whether to share. If yes, after each job an anonymised package goes to the shared
base: learned parameters and procedures, per-make conclusions, the make and the first 10 VIN characters
(no serial number), and which requests the modules answer. Full VINs, phone numbers and raw bus recordings
are never sent. Shared procedures never become runnable by themselves; they wait for review. Opt out any time
(the `share` tool). The receiver lives in `setup/share_receiver` (free on Cloudflare).

## Safety: allowed / not allowed
- **Free:** reading, module search, logs and bus recordings.
- **Only after the human's explicit "yes":** clearing codes, changing a module setting, sending a
  raw frame to the bus, running a procedure.
- **Blocked inside the bridge:** module flashing and memory writes. Security gateways (VAG SFD,
  FCA SGW) are not bypassed.
- Service commands (brakes, adaptations) are never invented. The bridge only replays what was
  recorded from a real scan tool.
- One adapter, one owner at a time: the AI, another AI, or the button window.

## Tested
Covered by 160+ tests on simulators. Real cars so far:
- BMW E87: Scanmatik SM2 PRO over Bluetooth, E-series over KWP2000.
- Hyundai Santa Fe 2.0 CRDi: K-line, Bosch EDC15C7.

## Not yet
- DoIP (Ethernet, cars from about 2019), CAN FD, J1850 (older US cars).
- Ready-made service procedures: they appear as you record them from your scan tool.
- Actuator tests and adaptations learned from scanner recordings: in progress (see [ROADMAP](ROADMAP.md)).

## Layout
```
bridge/      the bridge: protocols (OBD-II, UDS, KWP2000, TP2.0, K-line), adapters, tests, analysis
brands/      per-make module dictionaries; what was learned from scan tools and conclusions (learned/)
signals/     signal databases: OBDb (CC BY-SA 4.0) and opendbc (MIT), see signals/README.md
setup/       Windows installer, configs for Claude and other AI clients, the button window
tests/       simulator-based tests
AGENTS.md    guide for any AI model (generated from the bridge: python -m bridge.agents_doc)
CLAUDE.md    guide for Claude (conductor and per-make agents)
```
Run the bridge by hand: `python -m bridge.server [--profile full|read|lite] [--http --port 8766]`.
Run the tests: `python -m pytest tests`.
