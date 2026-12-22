// Один запрос до приглашения ">" адаптера. Никаких команд из HTTP или полей ввода.
const ScanX = (() => {
  const services = [
    [0xfff0, 0xfff1, 0xfff2],
    [0xffe0, 0xffe1, 0xffe1],
    [0x18f0, 0x2af0, 0x2af1],
  ];
  const setup = ["ATZ", "ATE0", "ATL0", "ATS1", "ATH1", "ATSP0", "0100", "ATDPN"];
  const reads = ["03", "07", "010C", "0105", "0142", "0106", "0107", "0103",
                 "010B", "0110", "011F", "010D"];
  const frameReads = ["020200", "020C00", "020400", "020500", "020600", "020700", "020D00"];
  const allowed = new Set([...setup, ...reads, ...frameReads]);
  const uuid = n => "0000" + n.toString(16) + "-0000-1000-8000-00805f9b34fb";

  return class ScanX {
    constructor(lost) {
      this.lost = lost;
      this.disconnected = () => {
        this.close();
        lost("ScanX отключился. Проверь питание адаптера.");
      };
      this.receive = event => {
        const current = this.pending;
        if (!current) return;
        const view = event.target.value;
        for (let i = 0; i < view.byteLength; i++) {
          const byte = view.getUint8(i);
          if (byte === 62) {
            current.finish(null, current.buffer.trim());
            return;
          }
          current.buffer += String.fromCharCode(byte);
          if (current.buffer.length > 8192) {
            current.finish(new Error("Ответ ScanX слишком длинный."));
            return;
          }
        }
      };
    }

    close() {
      this.closed = true;
      this.frame = null;
      if (this.pending) this.pending.finish(new Error("Опрос остановлен."));
      if (this.reader) this.reader.removeEventListener("characteristicvaluechanged", this.receive);
      if (this.device) {
        this.device.removeEventListener("gattserverdisconnected", this.disconnected);
        if (this.device.gatt.connected) this.device.gatt.disconnect();
      }
    }

    async connect(progress) {
      const device = await navigator.bluetooth.requestDevice({
        acceptAllDevices: true, optionalServices: services.map(pair => uuid(pair[0]))
      });
      if (this.closed) return;
      if (document.hidden) throw new Error("Для опроса держи страницу открытой.");
      this.device = device;
      device.addEventListener("gattserverdisconnected", this.disconnected);
      progress("Соединяюсь со ScanX…");
      const gatt = await device.gatt.connect();
      if (this.closed) return this.close();
      for (const [service, read, write] of services) {
        if (this.closed) return;
        try {
          const channel = await gatt.getPrimaryService(uuid(service));
          const reader = await channel.getCharacteristic(uuid(read));
          const writer = read === write ? reader : await channel.getCharacteristic(uuid(write));
          if (!(reader.properties.notify || reader.properties.indicate) ||
              !(writer.properties.write || writer.properties.writeWithoutResponse)) continue;
          this.reader = reader;
          this.writer = writer;
          break;
        } catch { /* Другая ревизия BLE. */ }
      }
      if (this.closed) return;
      if (!this.reader) throw new Error("Нет знакомого сервиса BLE. Проверь, что выбран именно ScanX.");
      this.reader.addEventListener("characteristicvaluechanged", this.receive);
      await this.reader.startNotifications();
      for (const cmd of setup) {
        progress(cmd === "0100" ? "Ищу протокол автомобиля…" : "Настраиваю ScanX…");
        const reply = await this.ask(cmd, cmd === "0100" ? 20000 : 5000);
        const clean = reply.toUpperCase().replace(/\s/g, "").replace(new RegExp("^" + cmd), "");
        if (cmd === "ATZ") {
          if (!/ELM|SCANX|ROKODIL|STN/.test(clean)) throw new Error("Устройство не опознано как ELM327.");
        } else if (cmd === "0100") {
          if (!clean.includes("4100")) throw new Error("ЭБУ не ответил. Включи зажигание и проверь разъём.");
          this.supportReply = reply;
        } else if (cmd === "ATDPN") {
          if (!/^A?[6789]$/.test(clean)) throw new Error("Нужен автомобиль с OBD-II по CAN.");
          this.protocol = clean.slice(-1);
        } else if (clean !== "OK") {
          throw new Error("ScanX не принял настройку " + cmd + ".");
        }
      }
    }

    ask(cmd, timeout = 4500) {
      if (this.closed || !this.writer || this.pending || !allowed.has(cmd)) {
        throw new Error("Недопустимый запрос к адаптеру.");
      }
      return new Promise((resolve, reject) => {
        const current = {buffer: "", finish: (err, result) => {
          if (this.pending !== current) return;
          clearTimeout(timer);
          this.pending = null;
          if (err) reject(err);
          else resolve(result);
        }};
        this.pending = current;
        const timer = setTimeout(() => current.finish(new Error("ScanX не ответил на " + cmd + ".")), timeout);
        const bytes = new TextEncoder().encode(cmd + "\r");
        const w = this.writer;
        const method = w.properties.write ? w.writeValueWithResponse : w.writeValueWithoutResponse;
        Promise.resolve().then(() => {
          if (!this.closed) return (method || w.writeValue).call(w, bytes);
        }).catch(() => current.finish(new Error("Пропала связь со ScanX.")));
      });
    }

    async scan(progress, {codesOnly = false, withFrame = false} = {}) {
      const answers = codesOnly ? {"0100": this.supportReply} : {};
      const commands = codesOnly ? ["03", "07"] : reads;
      for (const cmd of withFrame && !codesOnly ? commands.concat(frameReads) : commands) {
        progress(cmd);
        answers[cmd] = await this.ask(cmd);
        if (/STOPPED|CAN ERROR|BUS ERROR|UNABLE TO CONNECT|LV RESET|BUFFER FULL/i.test(answers[cmd])) {
          throw new Error("Ошибка обмена с ЭБУ. Проверь зажигание и повтори.");
        }
      }
      // Сохраняем только в этом соединении, пока ответ 03 всех ЭБУ совпадает целиком.
      if (codesOnly) return {protocol: this.protocol, answers};
      if (withFrame) {
        this.frame = {stored: answers["03"], data: {}};
        for (const cmd of frameReads) this.frame.data[cmd] = answers[cmd];
      } else if (this.frame && this.frame.stored === answers["03"]) {
        Object.assign(answers, this.frame.data);
      } else {
        this.frame = null;
      }
      return {protocol: this.protocol, answers};
    }
  };
})();
