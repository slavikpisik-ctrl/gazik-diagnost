// BLE: уведомления по частям, старый writeValue, неполный ответ, отмена.
const fs = require("node:fs");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const packet = JSON.parse(fs.readFileSync(0, "utf8"));
const setup = {ATZ:"ELM327 v1.5", ATE0:"OK", ATL0:"OK", ATS1:"OK", ATH1:"OK",
  ATSP0:"OK", "0100":"SEARCHING...\r7E8 06 41 00 00 00 00 01", ATDPN:"A6"};
const sent = [];
let notify, disconnect, hang = false;
const reader = {
  properties:{notify:true},
  startNotifications(){},
  addEventListener(_, handler){notify = handler;},
  removeEventListener(){notify = null;}
};
const writer = {
  properties:{writeWithoutResponse:true},
  writeValue(data){
    const cmd = new TextDecoder().decode(data).trim();
    sent.push(cmd);
    if (hang) return;
    const reply = setup[cmd] || packet.answers[cmd];
    assert.ok(reply);
    const answer = new TextEncoder().encode(cmd + "\r" + reply + "\r>");
    for (let i=0; i<answer.length; i+=7) {
      notify({target:{value:new DataView(answer.buffer, i, Math.min(7,answer.length-i))}});
    }
  }
};
const gatt = {
  connect(){this.connected = true; return this;},
  disconnect(){this.connected = false;},
  getPrimaryService(id){
    assert.ok(id.startsWith("0000fff0"));
    return {getCharacteristic:id => id.startsWith("0000fff1") ? reader : writer};
  }
};
const device = {gatt, addEventListener(_, fn){disconnect=fn;}, removeEventListener(){}};
const navigator = {bluetooth:{requestDevice(){return device;}}};
const source = fs.readFileSync(require.resolve("../bridge/phone/scanx.js"), "utf8");
const ScanX = vm.runInNewContext(source + "\nScanX", {navigator, document:{hidden:false}, TextEncoder, setTimeout, clearTimeout});
async function run(){
  let lost = false;
  const radio = new ScanX(() => {lost=true;});
  await radio.connect(()=>{});
  for (const cmd of ["04","0902","ATSH7E0","010C\r04","020C01","020200\r04"]) assert.throws(()=>radio.ask(cmd));
  const normal = Object.keys(packet.answers).filter(cmd=>!cmd.startsWith("02"));
  const first = await radio.scan(()=>{});
  assert.deepEqual(sent.splice(0), [...Object.keys(setup), ...normal]);
  assert.deepEqual(Object.keys(first.answers), normal);
  const result = await radio.scan(()=>{}, {withFrame: true});
  assert.deepEqual(sent.splice(0), Object.keys(packet.answers));
  const cached = await radio.scan(()=>{});
  assert.deepEqual(cached, result);
  assert.deepEqual(sent.splice(0), normal);
  const quick = await radio.scan(()=>{}, {codesOnly: true});
  assert.deepEqual(sent.splice(0), ["03", "07"]);
  assert.deepEqual(Object.keys(quick.answers).sort(), ["0100", "03", "07"]);
  const saved = packet.answers["03"];
  packet.answers["03"] = "NO DATA";
  assert.deepEqual(Object.keys((await radio.scan(()=>{})).answers), normal);
  packet.answers["03"] = saved;
  assert.deepEqual(Object.keys((await radio.scan(()=>{})).answers), normal);
  hang = true;
  await assert.rejects(radio.ask("03", 5), /не ответил/);
  const pending = radio.ask("07");
  assert.throws(()=>radio.ask("03"));
  disconnect();
  await assert.rejects(pending, /остановлен/);
  assert.ok(lost && !notify && !gatt.connected);
  process.stdout.write(JSON.stringify(result));
}
run().catch(err=>{console.error(err);process.exitCode=1;});
