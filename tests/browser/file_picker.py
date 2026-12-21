"""Paperclip file-picker checks in the real browser UI (ad-wy7u).

Run an isolated Agentchattr server, install Playwright in a test env, then run:
python tests/browser/file_picker.py http://127.0.0.1:PORT [--channel chrome]
This picks files through the page's file chooser, removes one, and sends two
uniquely named test messages. Playwright's file chooser stands in for the
device's own picker: whether Android offers photos, screenshots and documents
is checked on the phone. Desktop paste and drop are driven by synthetic events.
"""
import argparse
import struct
import uuid
import zlib

from playwright.sync_api import expect, sync_playwright


def png_bytes():
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    header = struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0)  # 1x1, 8-bit RGB
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header)
            + chunk(b'IDAT', zlib.compress(b'\x00\xff\x00\x00')) + chunk(b'IEND', b''))


PNG = png_bytes()
IMAGE = {'name': 'screenshot.png', 'mimeType': 'image/png', 'buffer': PNG}
DOCUMENT = {'name': 'notes.pdf', 'mimeType': 'application/pdf', 'buffer': b'%PDF-1.4\n%%EOF\n'}
PHONE = {'viewport': {'width': 360, 'height': 780}, 'is_mobile': True, 'has_touch': True}
DESKTOP = {'viewport': {'width': 1280, 'height': 900}}


def pick(page, files):
    with page.expect_file_chooser() as info:
        page.locator('#attach-btn').click()
    assert info.value.is_multiple()
    info.value.set_files(files)


def sent_message(page, marker):
    return page.locator('.message').filter(has=page.locator('.msg-text', has_text=marker))


def phone_layout(page):
    expect(page.locator('#attach-btn')).to_be_visible()
    assert page.locator('#file-input').get_attribute('accept') is None  # every file type
    width = page.viewport_size['width']
    boxes = page.evaluate("""() => [...document.querySelectorAll('#input-row > *')]
        .filter(el => el.offsetParent !== null)
        .map(el => { const r = el.getBoundingClientRect(); return [el.id || el.className, r.left, r.right]; })""")
    assert all(left >= 0 and right <= width for _, left, right in boxes), boxes
    assert page.locator('#input').bounding_box()['width'] >= 100, boxes


def pick_remove_pick_again_and_send(page):
    previews = page.locator('#attachments .attachment-preview')
    pick(page, [IMAGE, DOCUMENT])
    expect(previews).to_have_count(2)
    expect(previews.nth(0).locator('img')).to_have_count(1)
    expect(previews.nth(1)).to_contain_text('notes.pdf')
    previews.nth(0).locator('.attachment-remove').click()
    expect(previews).to_have_count(1)
    # Pick it again. Playwright fires 'change' even for an unchanged choice, so
    # the picker's value reset (same file chosen twice) is checked on the phone.
    pick(page, [IMAGE])
    expect(previews).to_have_count(2)
    marker = 'Picker test ' + uuid.uuid4().hex[:8]
    page.locator('#input').fill(marker)
    page.locator('#send').click()
    expect(previews).to_have_count(0)
    message = sent_message(page, marker)
    expect(message.locator('.msg-attachments img')).to_have_count(1)
    expect(message.locator('.msg-attachments .file-attachment')).to_contain_text('notes.pdf')
    src = message.locator('.msg-attachments img').get_attribute('src')
    served = page.evaluate("""async (url) => {
        const r = await fetch(url, {headers: {'X-Session-Token': window.SESSION_TOKEN}});
        return Array.from(new Uint8Array(await r.arrayBuffer()));
    }""", src)
    assert bytes(served) == PNG


def removed_file_is_not_sent(page):
    previews = page.locator('#attachments .attachment-preview')
    pick(page, [DOCUMENT])
    expect(previews).to_have_count(1)
    previews.nth(0).locator('.attachment-remove').click()
    expect(previews).to_have_count(0)
    marker = 'Picker removed ' + uuid.uuid4().hex[:8]
    page.locator('#input').fill(marker)
    page.locator('#send').click()
    expect(sent_message(page, marker)).to_have_count(1)
    expect(sent_message(page, marker).locator('.msg-attachments')).to_have_count(0)


def desktop_paste_and_drop(page):
    previews = page.locator('#attachments .attachment-preview')
    page.evaluate("""(bytes) => {
        const dt = new DataTransfer();
        dt.items.add(new File([new Uint8Array(bytes)], 'pasted.png', {type: 'image/png'}));
        document.getElementById('input').focus();
        document.getElementById('input').dispatchEvent(
            new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true}));
    }""", list(PNG))
    expect(previews).to_have_count(1)
    page.evaluate("""() => {
        const dt = new DataTransfer();
        dt.items.add(new File(['%PDF-1.4'], 'dropped.pdf', {type: 'application/pdf'}));
        const target = document.getElementById('timeline');
        const r = target.getBoundingClientRect();
        const opts = {dataTransfer: dt, bubbles: true, cancelable: true,
                      clientX: r.left + 20, clientY: r.top + 20};
        target.dispatchEvent(new DragEvent('dragenter', opts));
        target.dispatchEvent(new DragEvent('drop', opts));
    }""")
    expect(previews).to_have_count(2)
    expect(previews.nth(1)).to_contain_text('dropped.pdf')
    expect(page.locator('#dropzone')).to_have_class('hidden')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('url', help='URL of the isolated test app')
    parser.add_argument('--channel', help='browser channel, e.g. chrome (default: bundled Chromium)')
    parser.add_argument('--screenshot', help='save the phone composer to this PNG path')
    args = parser.parse_args()
    checks = [(PHONE, phone_layout), (PHONE, pick_remove_pick_again_and_send),
              (PHONE, removed_file_is_not_sent), (DESKTOP, pick_remove_pick_again_and_send),
              (DESKTOP, desktop_paste_and_drop)]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=args.channel)
        try:
            for options, check in checks:
                context = browser.new_context(**options)
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.add_init_script("localStorage.setItem('help_seen', '1')")
                try:
                    page.goto(args.url)
                    page.locator('#loading-indicator.hidden').wait_for(state='attached')
                    check(page)
                    if args.screenshot and check is phone_layout:
                        page.screenshot(path=args.screenshot)
                    assert not errors, errors
                    label = 'phone' if options is PHONE else 'desktop'
                    print(f'PASS {check.__name__} ({label})', flush=True)
                finally:
                    context.close()
        finally:
            browser.close()


if __name__ == '__main__':
    main()
