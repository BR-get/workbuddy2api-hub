"""Check engine selection with a local launcher and temporary data."""
import json

from playwright.sync_api import expect, sync_playwright

from test_upgrade_launcher import Upgrade, auto
import wb_wizard


def check(browser, locked):
    test = Upgrade()
    test.setUp()
    try:
        with auto.MockUpstreamServer(host=test.host, seed=260) as upstream:
            _, _, env = auto.build_synthetic_env(str(test.base), upstream.base_url, api_key=auto.KEY, gateway_engine="go")
            test.env["WB_DOCKER_UPGRADE"] = "1"
            if locked:
                test.env["WB_GATEWAY_ENGINE"] = "go"
            else:
                state = wb_wizard._offer(test.a, test.u, json.loads(test.cfg.read_text(encoding="utf8")))
                state.update(state="done", phase="done", percent=100, storage="sqlite")
                wb_wizard._write(test.a, state)
            base = f"http://{test.host}:{test.port}"
            page = browser.new_page(viewport={"width": 375, "height": 760}, service_workers="block")
            page.set_default_timeout(15000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort())
            page.add_init_script("localStorage.setItem('wb-go-maintenance-notice','always')")
            choice = page.locator("#goCoreNoticeDialog")
            go = page.locator("#gcnGo")
            python = page.locator("#gcnSwitchPython")

            def login(engine):
                test.login(engine)
                page.goto(base, wait_until="domcontentloaded")
                page.wait_for_function("PANEL_READY || document.querySelector('#panelPwdInput').offsetWidth")
                if page.locator("#panelPwdInput").is_visible():
                    page.fill("#panelPwdInput", "admin")
                    page.locator('button[onclick="submitPanelLogin()"]').click()
                page.wait_for_function("PANEL_READY")

            with test.server(env):
                login("go")
                if not locked:
                    report = page.locator("#gatewayWizard")
                    expect(report).to_be_visible()
                    expect(choice).to_be_hidden()
                    report.locator('[data-wiz="dismiss"]').click()
                expect(choice).to_be_visible()
                assert choice.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
                page.keyboard.press("Escape")
                expect(choice).to_be_visible()
                if locked:
                    expect(python).to_be_disabled()
                    go.click()
                    expect(choice).to_be_hidden()
                else:
                    page.once("dialog", lambda dialog: dialog.dismiss())
                    python.click()
                    expect(choice).to_be_visible()
                    page.once("dialog", lambda dialog: dialog.accept())
                    with page.expect_event("domcontentloaded", timeout=20000):
                        with page.expect_response("**/settings/gateway/next-engine") as switched:
                            python.click()
                        assert switched.value.json().get("switching"), switched.value.status
                    expect(page.locator("#panelPwdInput")).to_be_visible()
                    login("python")
                    expect(choice).to_be_hidden()
                    page.evaluate("localStorage.removeItem('wb-engine-choice:maintenance-v3')")
                    page.reload(wait_until="domcontentloaded")
                    expect(choice).to_be_visible()
                    expect(python).to_have_text("继续使用 Python")
                    page.once("dialog", lambda dialog: dialog.accept())
                    go.click()
                    expect(page.locator("#gcnAck")).to_be_visible()
                    page.click("#gcnAck")
            with test.server(env):
                login("go")
                page.evaluate("loadSettings(false)")
                expect(choice).to_be_hidden()
                assert not errors, errors
            page.close()
    finally:
        test.doCleanups()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(channel="chrome", headless=True)
        for forced in (False, True):
            check(chrome, forced)
            print("PASS engine choice", "locked" if forced else "round trip", flush=True)
        chrome.close()
