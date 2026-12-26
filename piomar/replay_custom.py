#!/usr/bin/env python3
"""Replay piomar's local customizations onto an upstream HeishaMoNR flows.json.

Usage: replay_custom.py <upstream flows.json> <live flows.json> <output flows.json>

The live flow is only used to copy the dashboard theme (ui_base) and the
nodes that were added locally. Every change is anchored on upstream node IDs;
the script fails loudly if an anchor is missing, so a future upstream release
that moves things around gets noticed instead of silently half-applied.
New nodes go into a "piomar custom" group at the bottom of their tab.
"""
import json
import secrets
import sys

up_path, live_path, out_path = sys.argv[1:4]
flows = json.load(open(up_path))
live = {n["id"]: n for n in json.load(open(live_path))}
N = {n["id"]: n for n in flows}

BROKER = "92e5b2c.00a8b5"
TAB_DASH, TAB_MANAGERS, TAB_DEBUG = "8c9d42231fd19d3c", "43c4ee3ee4757f3c", "d5fea67661261002"
custom = {}  # tab id -> list of new node ids


def get(i):
    if i not in N:
        sys.exit(f"anchor node {i} missing in upstream flow")
    return N[i]


def new_id():
    while True:
        i = secrets.token_hex(8)
        if i not in N:
            return i


def add(tab, node):
    node.setdefault("id", new_id())
    node["z"] = tab
    flows.append(node)
    N[node["id"]] = node
    custom.setdefault(tab, []).append(node["id"])
    return node["id"]


def mqtt_in(tab, topic, wires, name=""):
    return add(tab, {"type": "mqtt in", "name": name, "topic": topic, "qos": "0",
                     "datatype": "auto-detect", "broker": BROKER, "nl": False, "rap": True,
                     "rh": 0, "inputs": 0, "wires": [wires]})


def ui_insert_after(group, after_label, node):
    """Insert a dashboard widget after the widget labelled after_label (or at the end)."""
    members = sorted((n for n in flows if n.get("group") == group), key=lambda n: n.get("order", 0))
    pos = len(members)
    if after_label:
        idx = [k for k, m in enumerate(members) if (m.get("label") or m.get("name")) == after_label]
        if not idx:
            sys.exit(f"widget {after_label!r} not found in ui_group {group}")
        pos = idx[0] + 1
    for k, m in enumerate(members):
        m["order"] = k + 1 if k < pos else k + 2
    node["group"] = group
    node["order"] = pos + 1
    return node


def gauge(name, maxw):
    return {"type": "ui_gauge", "name": name, "width": "3", "height": "3", "gtype": "gage",
            "title": name, "label": "W", "format": "{{value}}", "min": 0, "max": maxw,
            "colors": ["#00b500", "#e6e600", "#ca3838"], "seg1": "", "seg2": "", "diff": False,
            "className": "", "wires": []}


def ui_text(label):
    return {"type": "ui_text", "width": 6, "height": 1, "name": label, "label": label,
            "format": "{{msg.payload}} °C", "layout": "row-spread", "className": "",
            "style": False, "font": "", "fontSize": "", "color": "#000000", "wires": []}


# 1. MQTT broker: local mosquitto on the Pi (credentials stay in flows_cred.json, same node id)
get(BROKER).update(name="raspberry", broker="127.0.0.1")

# 2. Stop Node-RED from sending HEAT setpoints (SetZ1/Z2HeatRequestTemperature).
#    Locally the SP manager spammed identical commands; upstream now de-duplicates in
#    "Block?", but keep the old behaviour (nothing sent) until tested deliberately.
#    The third output (SetCurves) carries the shift in Compensation Curve mode, which is the
#    mode this heat pump runs in; 24.03 sent that shift as SetZ1HeatRequestTemperature.
for block, comment in (("1b409e1ea72f94dd", "z1"), ("64dcf16c979d2a3a", "z2"),
                       ("d62a7aa18d066598", "SetCurves")):
    b = get(block)
    target = b["wires"][0]
    pb = add(TAB_MANAGERS, {"type": "function", "name": f"Piomar Block ({comment})",
                            "func": "// disable SP manager: don't send heat setpoints\nreturn null;",
                            "outputs": 1, "timeout": 0, "noerr": 0, "initialize": "",
                            "finalize": "", "libs": [], "wires": [target]})
    b["wires"][0] = [pb]

# 2b. Safety net in front of the only command publisher ("Dynamic MQTT out"): drop heat
#     setpoint and curve commands whatever path they come from (SoftStart, RTC, retries,
#     future upstream paths).
SETPOINT_FILTER = r"/commands/(SetZ[12]HeatRequestTemperature|SetCurves)$"
funnel = [n for n in flows if n["type"] == "function" and n.get("wires")
          and any(N.get(w, {}).get("type") == "mqtt out" and N[w].get("name") == "Dynamic MQTT out"
                  for w in n["wires"][0])]
if len(funnel) != 1:
    sys.exit(f"expected one node feeding 'Dynamic MQTT out', found {len(funnel)}")
gate = add(TAB_MANAGERS, {"type": "function", "name": "Piomar setpoint filter",
                          "func": ("// piomar: Node-RED must not change heat setpoints or curves\n"
                                   "// except the zone 2 room setpoint typed in Settings (change 13) and its retries\n"
                                   "if (msg.topic.endsWith('/commands/SetZ2HeatRequestTemperature')) {\n"
                                   "    if (msg.piomarManual === true) { context.set('manualZ2', msg.payload); return msg; }\n"
                                   "    if (msg._hpRetry === true && Number(msg.payload) === context.get('manualZ2')) { return msg; }\n"
                                   "}\n"
                                   f"if (/{SETPOINT_FILTER.replace('/', chr(92) + '/')}/.test(msg.topic)) {{\n"
                                   "    const n = (context.get('dropped') || 0) + 1;\n"
                                   "    context.set('dropped', n);\n"
                                   "    node.status({fill: 'red', shape: 'dot', text: `dropped ${n}: ${msg.topic.split('/').pop()}`});\n"
                                   "    return null;\n"
                                   "}\n"
                                   "return msg;"),
                          "outputs": 1, "timeout": 0, "noerr": 0, "initialize": "",
                          "finalize": "", "libs": [], "wires": [funnel[0]["wires"][0]]})
funnel[0]["wires"][0] = [gate]

# 3. Force DHW / Force sterilization switches disabled (Home + Settings)
for i in ("c6559a95bb3c55fb", "50bbeaa9a0ad9305", "50b87b6e19d49fae", "ccb9e79ff06190fa"):
    get(i)["d"] = True

# 4. Drop GoHeishaMon's panasonic_heat_pump/commands/LWT before it reaches the command
#    log and the daily MQTT-command counter (overflow protection)
cmd_in = get("ae6175191a94d7ec")
lwt = add(TAB_DASH, {"type": "switch", "name": "drop LWT", "property": "topic",
                     "propertyType": "msg",
                     "rules": [{"t": "neq", "v": "panasonic_heat_pump/commands/LWT", "vt": "str"}],
                     "checkall": "true", "repair": False, "outputs": 1,
                     "wires": [cmd_in["wires"][0]]})
cmd_in["wires"] = [[lwt]]

# 5. Logs: heishamon Status changes and internal heater on/off
def rbe(wires):
    return add(TAB_DASH, {"type": "rbe", "name": "", "func": "rbe", "gap": "", "start": "",
                          "inout": "out", "septopics": False, "property": "payload",
                          "topi": "topic", "wires": [wires]})


def retopic(src, dst, wires):
    return add(TAB_DASH, {"type": "change", "name": "", "action": "", "property": "",
                          "from": "", "to": "", "reg": False, "wires": [wires],
                          "rules": [{"t": "change", "p": "topic", "pt": "msg", "from": src,
                                     "fromt": "str", "to": dst, "tot": "str"}]})


get("7ec2785759270a3f")  # LWT->log delay in the Logs group
t = "panasonic_heat_pump/main/Status"
mqtt_in(TAB_DASH, t, [rbe([retopic(t, "SYSTEM Status", ["7ec2785759270a3f"])])])
get("031e62b0bf3df7d7")  # link in "Input LOGS"
heater_out = add(TAB_DASH, {"type": "link out", "name": "Heater working to logs", "mode": "link",
                            "links": ["031e62b0bf3df7d7"], "wires": []})
get("031e62b0bf3df7d7")["links"].append(heater_out)
t = "panasonic_heat_pump/main/Internal_Heater_State"
mqtt_in(TAB_DASH, t, [rbe([retopic(t, "Heater working", [heater_out])])])

# 6. Home dashboard: power consumption / production gauges for HEAT and DHW
for grp, linkout, switch, cmax in (("1179fa790d2d89ca", "9de1bde370b68508", "e7d39d4073a87d3c", "4000"),
                                   ("e3cc96332cd59f07", "a3180920b08e8108", "14789bda2966231c", "4000")):
    cons = add(TAB_DASH, ui_insert_after(grp, None, gauge("Energy consumption", cmax)))
    prod = add(TAB_DASH, ui_insert_after(grp, None, gauge("Energy production", "12000")))
    li = add(TAB_DASH, {"type": "link in", "name": get(linkout)["name"] + " (gauge)",
                        "links": [linkout], "wires": [[cons]]})
    get(linkout)["links"].append(li)
    get(switch)["wires"][0].append(prod)

# 7. Home dashboard, HEAT PUMP group: zone 2 water setpoint and compressor discharge temp
pump = "bf4af523ba16d457"
z2 = add(TAB_DASH, ui_insert_after(pump, "Outlet setpoint", ui_text("Z2 setpoint")))
mqtt_in(TAB_DASH, "panasonic_heat_pump/main/Z2_Water_Target_Temp", [z2], "Z2_Water_Target_Temp")
dis = add(TAB_DASH, ui_insert_after(pump, "Inlet actual", ui_text("Discharge temp")))
mqtt_in(TAB_DASH, "panasonic_heat_pump/main/Discharge_Temp", [dis], "Discharge_Temp")

# 8. Small dashboard fixes
get("719e11414721599e")["format"] = "{{msg.payload}}"  # Heat status
get("4f19cd39ac4c4be0")["format"] = "{{msg.payload}}"  # DHW status
get("0d58a1e854263ec4")["ymin"] = "-20"                # CCC time chart (cold winters)
get("9802bf01ebf45d28")["nodata"] = "no data"          # Water HEAT chart

# 9. Upstream bug: the WAR -> CCC context migration only runs when F_CCC is undefined, but
#    the "Load on boot" nodes create F_CCC.z1.state first, so the heating curve (war_ot*/wt*)
#    is never copied. Migrate whenever old values exist and the new ones don't.
rep = get("5ce82b31e85cfe3a")
old = "if (global.get('F_CCC', \"file\") === undefined) { \n    global.set('F_CCC',{},\"file\"); // create the empty variable...."
if old not in rep["func"]:
    sys.exit("CCC migration block changed upstream, re-check fix 9")
rep["func"] = rep["func"].replace(old,
    "if (global.get('war_ot1', \"file\") !== undefined && global.get('F_CCC.z1.ot1', \"file\") === undefined) { // piomar: was F_CCC === undefined (raced with Load on boot)\n    if (global.get('F_CCC', \"file\") === undefined) { global.set('F_CCC',{},\"file\"); }")

# 11. Upstream bug: the active "T_Zone_2 Input Selector" takes TOP118 Second_Room_Thermostat_Temp as
#     the zone 2 room temperature even when it is -128 (no second room thermostat; GoHeishaMon
#     publishes TOP118 since 2026-10-14). The older, disabled selector ignored values below -100.
sel = get("f3d5c028ec98d42f")
old = "    if (isNaN(defaultTemp)) return null; // Ignore invalid input\n"
if old not in sel["func"]:
    sys.exit("zone 2 input selector changed upstream, re-check fix 11")
sel["func"] = sel["func"].replace(old, old +
    "    if (defaultTemp < -100) return null; // piomar: -128 = no second room thermostat\n")

# 12. Upstream bug: "Import from Panasonic" (CCC Zone 1/2 import/export) still writes the pre-CCC
#     names war_ot1..war_wt3, which nothing reads; the CCC function, chart and widgets use
#     F_CCC.z1.* / F_CCC.z2.*. Write those, and reload the CCC widgets like "Store Zn CCC" does.
for confirm, zone, reload in (("418e761f03c6c9cd", "z1", "123d7b6352639620"),
                              ("30ebb223f4c6626c", "z2", "285dd5263c5648c2")):
    node = get(confirm)
    if node["func"].count("global.set('war_") != 6:
        sys.exit(f"CCC {zone} import changed upstream, re-check fix 12")
    node["func"] = node["func"].replace("global.set('war_", f"global.set('F_CCC.{zone}.")
    # the curve values arrive by MQTT; right after a restart they can still be missing
    first_set = node["func"].index(f"        global.set('F_CCC.{zone}.ot1'")
    Z = zone.upper()
    node["func"] = (node["func"][:first_set] +
        f"        if ([{Z}_Heat_Curve_Outside_Low_Temp, {Z}_Heat_Curve_Outside_High_Temp, {Z}_Heat_Curve_Target_Low_Temp, "
        f"{Z}_Heat_Curve_Target_High_Temp].some(v => v === undefined)) {{ // piomar\n"
        "            msg.payload = \"No curve from the heat pump yet, try again in 5 minutes\";\n"
        "            return msg;\n"
        "        }\n" + node["func"][first_set:])
    get(reload)
    node["wires"][0].append(reload)

# 13. Zone 2 room setpoint in Settings. Upstream dropped the 24.x "Z2-HEAT Setpoint" widget: its
#     SP manager treats the zone 2 request as a water temperature. Here zone 2 is run by the
#     Panasonic remote (TOP112 = 2, internal thermostat), so TOP34 is the room target.
get("280f1a6cbf825ee2").pop("d", None)  # "Zone 2" heading, disabled upstream
mqtt_out_link = get("8b3d729fe630c248")  # link in "> MQTT OUT"
notify_link = get("d233c56ec779154b")    # link out "exit to INPUTlogs"
if get("ed363518f4ab4108")["links"]:     # link out of set.Z2_Heat_Request_Temp (TOP34)
    sys.exit("TOP34 is used by the upstream dashboard again, re-check change 13")
z2_out = add(TAB_DASH, {"type": "link out", "name": "Z2 room setpoint to MQTT", "mode": "link",
                        "links": [mqtt_out_link["id"]], "wires": []})
mqtt_out_link["links"].append(z2_out)
z2_cmd = add(TAB_DASH, {"type": "function", "name": "Z2 room setpoint",
    "func": """if (global.get('MQTT.block_active', "file") == 1) {
    return [null, {topic: "SYSTEM", payload: "MQTT-Commands are blocked!"}];
}
// 2 = internal thermostat, 3 = room sensor; otherwise the setpoint is not a room temperature
if (![2, 3].includes(Number(global.get('TOP112_Z2_Sensor_Settings', "file")))) {
    return [null, {topic: "SYSTEM", payload: "Zone 2 is not controlled by room temperature"}];
}
if (!flow.get('piomar_z2_room_loaded')) { // widget still shows its minimum, not the real setpoint
    return [null, {topic: "SYSTEM", payload: "Zone 2 room setpoint not loaded yet, try again"}];
}
const value = Number(msg.payload);
if (!Number.isInteger(value) || value < 10 || value > 30) { return null; }
if (value === global.get('TOP34_Z2_Heat_Request_Temp', "file")) { return null; }
return [{topic: "panasonic_heat_pump/commands/SetZ2HeatRequestTemperature", payload: value, piomarManual: true}, null];""",
    "outputs": 2, "timeout": 0, "noerr": 0, "initialize": "", "finalize": "", "libs": [],
    "wires": [[z2_out], [notify_link["id"]]]})
# send only the last value once the +/- clicks stop
z2_wait = add(TAB_DASH, {"type": "trigger", "name": "", "op1": "", "op2": "", "op1type": "nul",
                         "op2type": "payl", "duration": "2", "extend": True, "overrideDelay": False,
                         "units": "s", "reset": "", "bytopic": "all", "topic": "topic", "outputs": 1,
                         "wires": [[z2_cmd]]})
z2_num = add(TAB_DASH, ui_insert_after("26d9e6cf24507b4f", "Line - Zone 2", {
    "type": "ui_numeric", "name": "Z2 room setpoint", "label": "Room setpoint", "tooltip": "",
    "width": 0, "height": 0, "wrap": False, "passthru": False, "topic": "z2_room_setpoint",
    "topicType": "str", "format": "{{value}} °C", "min": "10", "max": "30", "step": 1,
    "className": "", "wires": [[z2_wait]]}))
z2_in = add(TAB_DASH, {"type": "link in", "name": "TOP34 zone 2 setpoint",
                       "links": ["ed363518f4ab4108"], "wires": []})
get("ed363518f4ab4108")["links"].append(z2_in)
# GoHeishaMon doesn't retain its values: without this the widget shows its minimum after a
# restart until TOP34 is published again. Load the stored value at start and on page open.
z2_load = add(TAB_DASH, {"type": "function", "name": "Load Z2 room setpoint",
    "func": """const value = global.get('TOP34_Z2_Heat_Request_Temp', "file");
if (!Number.isFinite(value)) { return null; }
flow.set('piomar_z2_room_loaded', true);
return {topic: "z2_room_setpoint", payload: value};""",
    "outputs": 1, "timeout": 0, "noerr": 0, "initialize": "", "finalize": "", "libs": [],
    "wires": [[z2_num]]})
N[z2_in]["wires"] = [[z2_load]]
z2_open = add(TAB_DASH, {"type": "link in", "name": "page opened (Z2 room setpoint)",
                         "links": ["49ebac0412d87642"], "wires": [[z2_load]]})
get("49ebac0412d87642")["links"].append(z2_open)  # link out "on_change_GUI"
add(TAB_DASH, {"type": "inject", "name": "", "props": [{"p": "payload"}], "repeat": "", "crontab": "",
               "once": True, "onceDelay": "1", "topic": "", "payload": "", "payloadType": "date",
               "wires": [[z2_load]]})

# 14. "OVERVIEW" card, first on Home: both zones side by side plus the main pump values, so that
#     they can be compared on a phone without scrolling. Read only.
#     Z2_Valve_PID (TOP128) is the controller's output to the valve, 0 = closed .. 35 = fully open,
#     not a measured position. Only zone 2 has a mixing valve: Z1_Valve_PID also changes, but zone 1
#     water follows the main outlet whatever it says, so it isn't shown. Zone 2 room = the remote's
#     sensor (TOP33) against its setpoint (TOP34); zone 1 has no such pair here.
home = get("bf4af523ba16d457")["tab"]
for g in flows:
    if g["type"] == "ui_group" and g.get("tab") == home:
        g["order"] += 1
overview = {**get("bf4af523ba16d457"), "id": new_id(), "name": "OVERVIEW", "order": 1}
flows.append(overview)
N[overview["id"]] = overview
card = add(TAB_DASH, {"type": "ui_template", "group": overview["id"], "name": "Overview", "order": 1,
    "width": "6", "height": "5", "storeOutMessages": True, "fwdInMessages": True,
    "resendOnRefresh": True, "templateScope": "local", "className": "", "wires": [[]],
    "format": """<style>
.pio-ov { width: 100%; font-size: 14px; line-height: 1.2; }
.pio-ov table { width: 100%; border-collapse: collapse; table-layout: fixed; }
.pio-ov td, .pio-ov th { padding: 4px 6px; text-align: right; white-space: nowrap; }
.pio-ov th { font-weight: normal; opacity: .7; }
.pio-ov th:first-child { width: 32%; }
.pio-ov td:first-child { text-align: left; }
.pio-ov td + td { font-weight: bold; }
.pio-ov td.off { font-weight: normal; opacity: .4; }
.pio-ov .tiles { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px 4px;
                 border-top: 1px solid #888; margin-top: 6px; padding-top: 8px; text-align: center; }
.pio-ov .tiles small { display: block; opacity: .7; }
</style>
<div class="pio-ov">
<table>
<tr><th></th><th>Zone 1</th><th>Zone 2</th></tr>
<tr><td>Room target</td><td class="off">–</td><td>{{msg.payload.z2.roomTarget}}</td></tr>
<tr><td>Room</td><td class="off">–</td><td>{{msg.payload.z2.room}}</td></tr>
<tr><td>Water target</td><td>{{msg.payload.z1.target}}</td><td>{{msg.payload.z2.target}}</td></tr>
<tr><td>Water</td><td>{{msg.payload.z1.water}}</td><td>{{msg.payload.z2.water}}</td></tr>
<tr><td>Pump</td><td ng-class="{off: msg.payload.z1.pump === 'Off'}">{{msg.payload.z1.pump}}</td><td ng-class="{off: msg.payload.z2.pump === 'Off'}">{{msg.payload.z2.pump}}</td></tr>
<tr><td>Mixing</td><td class="off">no valve</td><td>{{msg.payload.z2.valve}}</td></tr>
</table>
<div class="tiles">
<div><small>Inlet</small><b>{{msg.payload.inlet}}</b></div>
<div><small>Outlet</small><b>{{msg.payload.outlet}}</b></div>
<div><small>Flow</small><b>{{msg.payload.flow}}</b></div>
<div><small>Compressor</small><b ng-style="{color: msg.payload.freqColor}">{{msg.payload.freq}}</b></div>
<div><small>Outside</small><b>{{msg.payload.outside}}</b></div>
<div><small>DHW tank</small><b>{{msg.payload.dhw}}</b></div>
</div>
</div>"""})
hz = get("91fcc102b422de3b")  # Frequency gauge: same colour bands (its red is too dark for small text)
collect = add(TAB_DASH, {"type": "function", "name": "Overview values", "outputs": 1, "timeout": 0,
    "noerr": 0, "initialize": "", "finalize": "", "libs": [], "wires": [[card]],
    "func": """// keep the latest value of every topic, send the whole card each time
const raw = context.get('raw') || {};
const value = parseFloat(msg.payload);
if (!Number.isFinite(value)) { return null; }
raw[msg.topic.split('/').pop()] = value;
context.set('raw', raw);

const FULLY_OPEN = 35;
const show = (name, unit) => raw[name] === undefined ? "–" : `${raw[name]}${unit}`;
const pump = name => raw[name] === 1 ? "On" : raw[name] === 0 ? "Off" : "–";
const valve = v => {
    if (v === undefined || v < 0) { return "–"; } // -0.5 = no value in the packet
    const state = v === 0 ? "closed" : v >= FULLY_OPEN - 1 ? "open" : "";
    return `${Math.min(100, Math.round(v / FULLY_OPEN * 100))} % ${state}`.trim();
};
const hzColor = v => !v ? "#888" : v <= HZ_GREEN ? "#00b500" : v <= HZ_YELLOW ? "#e6e600" : "#f25555";
return {payload: {
    z1: {target: show("Z1_Water_Target_Temp", " °C"), water: show("Z1_Water_Temp", " °C"), pump: pump("Z1_Pump_State")},
    z2: {target: show("Z2_Water_Target_Temp", " °C"), water: show("Z2_Water_Temp", " °C"), pump: pump("Z2_Pump_State"),
         valve: valve(raw.Z2_Valve_PID), roomTarget: show("Z2_Heat_Request_Temp", " °C"), room: show("Room_Thermostat_Temp", " °C")},
    outlet: show("Main_Outlet_Temp", " °C"), inlet: show("Main_Inlet_Temp", " °C"),
    flow: show("Pump_Flow", " l/min"), freq: show("Compressor_Freq", " Hz"), freqColor: hzColor(raw.Compressor_Freq),
    outside: show("Outside_Temp", " °C"), dhw: show("DHW_Temp", " °C")
}};""".replace("HZ_GREEN", str(float(hz["seg1"]))).replace("HZ_YELLOW", str(float(hz["seg2"])))})
for t in ("Z1_Water_Target_Temp", "Z2_Water_Target_Temp", "Z1_Water_Temp", "Z2_Water_Temp", "Z1_Pump_State",
          "Z2_Pump_State", "Z2_Valve_PID", "Main_Outlet_Temp", "Main_Inlet_Temp", "Pump_Flow",
          "Compressor_Freq", "Outside_Temp", "DHW_Temp", "Z2_Heat_Request_Temp", "Room_Thermostat_Temp"):
    mqtt_in(TAB_DASH, f"panasonic_heat_pump/main/{t}", [collect], t)

# 15. "Compressor stopped for" under "Compressor runtime" in Home HEAT PUMP ("–" while it runs).
stopped_row = add(TAB_DASH, ui_insert_after(pump, "Compressor runtime",
                                            dict(ui_text("Compressor stopped for"), format="{{msg.payload}}")))
stopped = add(TAB_DASH, {"type": "function", "name": "Compressor stopped for", "outputs": 1, "timeout": 0,
    "noerr": 0, "initialize": "", "finalize": "", "libs": [], "wires": [[stopped_row]],
    "func": """// inputs: Compressor_Freq, and a tick every minute to move the time on
const KEY = 'piomar_compressor_stopped_at';
if (msg.topic !== 'tick') {
    const freq = parseFloat(msg.payload);
    if (!Number.isFinite(freq)) { return null; }
    context.set('running', freq > 0);
    if (freq > 0) { global.set(KEY, undefined, "file"); }
    else if (!global.get(KEY, "file")) { global.set(KEY, Date.now(), "file"); }
}
const running = context.get('running');
if (running === undefined) { return null; } // nothing from the heat pump since the start
if (running) { return {payload: "–"}; }
const min = Math.max(0, Math.floor((Date.now() - global.get(KEY, "file")) / 60000));
const h = Math.floor(min / 60);
return {payload: h >= 24 ? "> 1 day" : h ? `${h} h ${min % 60} min` : `${min} min`};"""})
mqtt_in(TAB_DASH, "panasonic_heat_pump/main/Compressor_Freq", [stopped], "Compressor_Freq")
add(TAB_DASH, {"type": "inject", "name": "every minute", "props": [{"p": "topic", "vt": "str"}], "repeat": "60",
               "crontab": "", "once": False, "onceDelay": 0.1, "topic": "tick", "payload": "", "payloadType": "date",
               "wires": [[stopped]]})

# 10. Dashboard theme (ui_base is not part of upstream exports)
flows.append(live["9edb394e313b9143"])

# Lay out the new nodes in a "piomar custom" group at the bottom of each tab.
for tab, ids in custom.items():
    bottom = max(n.get("y", 0) + n.get("h", 0) for n in flows if n.get("z") == tab and n["id"] not in ids)
    gid = new_id()
    top = bottom + 100
    for k, i in enumerate(ids):
        N[i].update(x=200 + 260 * (k % 4), y=top + 40 + 60 * (k // 4), g=gid)
    rows = (len(ids) + 3) // 4
    flows.append({"id": gid, "type": "group", "z": tab, "name": "piomar custom",
                  "style": {"label": True}, "nodes": ids,
                  "x": 34, "y": top, "w": 1092, "h": 40 + 60 * rows + 20})

json.dump(flows, open(out_path, "w"), indent=4, ensure_ascii=False)
print(f"wrote {out_path}: {len(flows)} nodes, added {sum(map(len, custom.values()))} custom nodes")
