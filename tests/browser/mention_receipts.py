"""Headless receipt rendering with synthetic operator snapshots. Run from repository root."""
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright


def check(browser, theme, width, output):
    page = browser.new_page(viewport={"width": width, "height": 620})
    page.clock.install()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_content(f"""<html data-theme="{theme}" data-palette="indigo">
        <body style="padding:12px;display:block;overflow:auto">
        <div class="message self"><div class="chat-bubble" style="--bubble-color:#9480ff">
        <strong>Derek → @all</strong><p>Report readiness for rollout.</p></div></div>
        <div class="message self"><div class="chat-bubble" style="--bubble-color:#9480ff">
        <strong>Derek → agy</strong><p>Review the narrow layout.</p></div></div></body></html>""")
    for name in ["style", "timeline", "mention-receipts"]:
        page.add_style_tag(path=f"static/{name}.css")
    page.add_script_tag(path="static/mention-receipts.js")
    page.evaluate("""async () => {
        window.__SESSION_TOKEN__ = 'fixture';
        const rows = ['queued', 'seen', 'delivered', 'on_leave', 'quota_paused', 'sent'].map((state, i) => ({
            key: String(i), name: ['codex','claude','agy','pat','qwen','agy'][i],
            message: i === 5 ? 2 : 1, channel: 'general', state,
            warning: i === 2 ? 'not_read' : i === 5 ? 'not_delivered' : null,
            remaining: i === 5 ? .05 : -1, reason: i === 5 ? 'offline' : ''
        }));
        window.fetch = async (_, options) => options.method === 'POST'
            ? new Response('{}', {status: 409}) : new Response(JSON.stringify(rows));
        document.querySelectorAll('.chat-bubble').forEach((el, i) =>
            MentionReceipts.attach(el, {id: i+1, text: i ? '@agy' : '@all'}));
        await MentionReceipts.refresh();
    }""")
    page.get_by_text("Not delivered", exact=False).wait_for(timeout=2000)
    details = page.get_by_role("button", name="Details", exact=False)
    details.click()
    assert details.get_attribute("aria-expanded") == "true"
    assert page.get_by_text("Quota paused", exact=False).count() == 1
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.evaluate("Array.from(document.querySelectorAll('.mention-receipts')).every(e=>e.scrollWidth<=e.clientWidth+1)")
    if output:
        page.screenshot(path=str(output / f"receipts-{theme}-{width}.png"), full_page=True)
    page.get_by_role("button", name="Resend @agy").last.click()
    retry = page.get_by_role("button", name="Retry @agy")
    retry.wait_for(timeout=2000)
    page.evaluate("""() => {
        const fetchReceipts = window.fetch;
        window.fetch = async (url, options) => options.method === 'POST'
            ? new Response('{"ok":true,"pending":true}') : fetchReceipts(url, options);
    }""")
    retry.click()
    queued = page.get_by_role("button", name="Already queued @agy")
    queued.wait_for(timeout=2000)
    assert queued.is_disabled()
    page.clock.fast_forward(30001)
    assert page.get_by_role("button", name="Resend @agy").last.is_enabled()
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True, executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE"),
        )
        for mode in ["dark", "light"]:
            for size in [340, 700]:
                check(browser, mode, size, Path(sys.argv[1]) if len(sys.argv) > 1 else None)
        browser.close()
