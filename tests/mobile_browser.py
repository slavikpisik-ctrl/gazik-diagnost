"""Необязательная проверка экрана через Chromium. Установить Playwright, затем python -m tests.mobile_browser."""
import json
import shutil
import threading

from bridge.mobile import Receiver
from bridge.mobile_obd import demo_packet

# Имитируем именно Web Bluetooth, от страницы до приёмника работает штатный HTTP.
BLE = r"""
let packet = PACKET;
window.count = 0;
const original = JSON.stringify(packet);
window.loseEngine = () => {
    for (const id in packet.answers) {
        packet.answers[id] = packet.answers[id].split("\r").filter(s => s.startsWith("7E9")).join("\r") || "NO DATA";
    }
};
window.restore = () => {packet = JSON.parse(original);};
window.frameReads = 0;
Object.defineProperty(navigator, "clipboard", {value:{writeText: async text => {window.copied = text;}}});
const hand = new EventTarget();
hand.properties = {notify:true, write:true};
hand.startNotifications = async () => {};
hand.writeValueWithResponse = async bytes => {
    const cmd = new TextDecoder().decode(bytes).trim();
    const out = packet.answers[cmd] || ({ATZ:"ELM327 v1.5","0100":"7E8 06 41 00 00 00 00 01",ATDPN:"A6"})[cmd] || "OK";
    if (cmd === "03") window.count += 1;
    if (cmd === "020200") window.frameReads += 1;
    const data = new TextEncoder().encode(out + "\r>");
    for (let pos = 0; pos < data.length; pos += 10) {
        hand.value = new DataView(data.buffer, pos, Math.min(10, data.length - pos));
        hand.dispatchEvent(new Event("characteristicvaluechanged"));
    }
};
window.device = new EventTarget();
device.gatt = {
    connected:false,
    connect(){this.connected = true; return this;},
    disconnect(){this.connected = false;},
    getPrimaryService(){return {getCharacteristic:() => hand};}
};
Object.defineProperty(navigator, "bluetooth", {value:{requestDevice:async () => device}});
"""


def exercise(page, server):
    failures = []
    page.on("pageerror", lambda e: failures.append(str(e)))
    page.set_default_timeout(8000)
    page.add_init_script(BLE.replace("PACKET", json.dumps(demo_packet())))
    page.goto(f"http://127.0.0.1:{server.server_port}")
    page.fill("#key", "1" * 16 if server.key != "1" * 16 else "2" * 16)
    page.click("#pair button")
    page.wait_for_selector("#error:visible")
    page.fill("#key", server.key)
    page.click("#pair button")
    with page.expect_request(lambda req: req.url.endswith("/scan")) as sent:
        page.click("#quick")
    page.wait_for_selector("#result:visible")
    assert set(sent.value.post_data_json["answers"]) == {"0100", "03", "07"}
    assert "P0171" in page.inner_text("#detail") and not page.is_visible("#meters")
    assert not page.is_visible("#tabs") and not page.evaluate("device.gatt.connected")
    page.select_option("#ecu", "7E9")
    assert "Нет кодов" in page.inner_text("#detail") and "P0171" not in page.inner_text("#detail")
    page.click("#demo")
    page.wait_for_selector("#result:visible")
    assert "Подсос" in page.inner_text("#detail")
    for width in (320, 375, 390, 430, 760):
        page.set_viewport_size({"width": width, "height": 844})
        for tab in ("sensors", "codes", "plan"):
            page.click(f"[data-tab={tab}]")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
    page.set_viewport_size({"width": 390, "height": 844})
    page.click("[data-tab=codes]")
    assert "780 об/мин" in page.inner_text(".freeze") and "800" in page.inner_text("#meters")
    assert page.is_hidden("#frame")
    page.select_option("#ecu", "7E9")
    assert page.is_hidden(".freeze")
    assert "Нет кодов" in page.inner_text("#detail") and "P0171" not in page.inner_text("#detail")
    page.click("#scan")
    page.wait_for_selector("#result:visible")
    assert "Подсос" in page.inner_text("#detail")
    page.wait_for_event("response", predicate=lambda r: r.url.endswith("/scan"))
    assert page.evaluate("window.count") >= 2
    page.click("[data-tab=codes]")
    assert page.is_hidden(".freeze") and page.evaluate("window.frameReads") == 0
    page.click("#frame")
    page.wait_for_selector(".freeze")
    assert "780 об/мин" in page.inner_text(".freeze")
    page.click("#copy")
    report = page.evaluate("window.copied")
    assert report.index("800 об/мин") < report.index("Стоп-кадр P0171") < report.index("780 об/мин")
    page.wait_for_event("response", predicate=lambda r: r.url.endswith("/scan"))
    assert page.evaluate("window.frameReads") == 1
    page.select_option("#ecu", "7E9")
    assert page.is_hidden("#frame") and page.is_hidden(".freeze")
    page.select_option("#ecu", "7E8")
    assert "780 об/мин" in page.inner_text(".freeze")
    page.evaluate("device.dispatchEvent(new Event('gattserverdisconnected'))")
    assert "отключился" in page.inner_text("#status") and "Последний снимок" in page.inner_text("#mode")
    assert page.is_hidden("#frame")
    assert not page.evaluate("device.gatt.connected")
    assert page.is_hidden("#retry")

    # Теряем сеть после чтения. Повторная отправка не должна снова открывать BLE.
    attempts = []

    def offline(route):
        attempts.append(route.request.post_data)
        route.abort()

    page.route("**/scan", offline)
    page.click("#scan")
    page.wait_for_selector("#retry:visible")
    assert "ноутбука" in page.inner_text("#status") and not page.evaluate("device.gatt.connected")
    sample_time = page.inner_text("#retry").split()[-1]
    reads = page.evaluate("window.count")
    page.click("#retry")
    page.wait_for_selector("#retry:visible")
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    page.unroute("**/scan")
    page.evaluate("window.loseEngine()")
    with page.expect_request("**/scan") as request:
        page.click("#retry")
    page.wait_for_selector("#result:visible")
    assert request.value.post_data == attempts[0]
    assert page.inner_text("#stamp") == sample_time and page.input_value("#ecu") == "7E8"
    assert "Последний снимок" in page.inner_text("#mode") and page.is_hidden("#retry")
    assert page.is_hidden("#stop") and not page.evaluate("device.gatt.connected")
    assert page.evaluate("window.count") == reads
    page.evaluate("window.restore()")

    # Сервер отверг снимок. Повтор и предыдущий отчёт здесь недоступны.
    page.route("**/scan", lambda r: r.fulfill(status=422, json={"error": "Нет полных ответов ЭБУ."}))
    page.click("#scan")
    page.wait_for_selector("#scan:visible")
    assert "Нет полных ответов" in page.inner_text("#status")
    assert page.is_hidden("#retry") and page.is_hidden("#result")
    page.unroute("**/scan")
    page.click("#scan")
    page.wait_for_selector("#result:visible")
    page.evaluate("window.loseEngine()")
    page.wait_for_selector("#scan:visible")
    assert "7E8" in page.inner_text("#status") and "Последний снимок" in page.inner_text("#mode")
    assert page.input_value("#ecu") == "7E8" and page.is_hidden("#retry")
    page.evaluate("window.restore()")
    page.click("#scan")
    page.wait_for_selector("#result:visible")
    page.click("#stop")
    assert not page.evaluate("device.gatt.connected")
    page.route("**/scan", offline)
    page.click("#scan")
    page.wait_for_selector("#retry:visible")
    page.click("#demo")
    page.wait_for_selector("#result:visible")
    assert page.is_hidden("#retry") and "Демо" in page.inner_text("#mode")
    page.click("#exit")
    page.wait_for_selector("#login:visible")
    assert not page.input_value("#key")
    assert not failures, failures


if __name__ == "__main__":
    from playwright.sync_api import sync_playwright

    with Receiver() as receiver, sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=shutil.which("chromium"))
        worker = threading.Thread(target=receiver.serve_forever, daemon=True)
        worker.start()
        try:
            exercise(browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True), receiver)
            print("OK · демо, вкладки, 5 размеров, повторный опрос, потеря BLE, сети и ЭБУ, повторная отправка, остановка, выход")
        finally:
            browser.close()
            receiver.shutdown()
            worker.join()
