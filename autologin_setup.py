"""Open the bridge's browser profile on the sign-in extension's settings page.

Enter your Purdue account, password and authenticator setup key there yourself; the
extension encrypts them inside the bridge's profile/ folder. Close the window when its
status says Ready. Run through setup-autologin.ps1, which builds the extension first.
"""
import asyncio
import sys

from playwright.async_api import async_playwright

import bridge


async def main():
    if not bridge.EXTENSION:
        sys.exit("No sign-in extension found; run setup-autologin.ps1 first.")
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            str(bridge.PROFILE), headless=False, viewport=None, channel="chromium",
            ignore_default_args=["--enable-automation", "--disable-extensions"],
            args=["--disable-blink-features=AutomationControlled",
                  f"--disable-extensions-except={bridge.EXTENSION}", f"--load-extension={bridge.EXTENSION}"])
        worker = ctx.service_workers[0] if ctx.service_workers else await ctx.wait_for_event("serviceworker")
        ext_id = worker.url.split("/")[2]
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(f"chrome-extension://{ext_id}/options.html")
        print("Enter your sign-in details in the window that opened, wait for the status to say Ready,")
        print("then close the window.", flush=True)
        closed = asyncio.Event()
        ctx.on("close", lambda _: closed.set())
        await closed.wait()


if __name__ == "__main__":
    asyncio.run(main())
