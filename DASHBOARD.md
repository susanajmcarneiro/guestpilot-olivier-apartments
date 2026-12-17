# Updating the GuestPilot dashboard from a Mac

## One-time setup

Install the backend release containing signed dashboard support first. It adds
a public key option, request metadata and the combined failure list. The existing
GuestPilot URL, login token and separate OutSystems credentials stay unchanged.

1. In Terminal on the Mac, run the following from the GuestPilot checkout.

   ```sh
   cd ~/Documents/OlivierApartments/guestpilot
   .venv/bin/python tools/dashboard.py init
   ```

   The command prints only the public key. It creates a private signing key in
   `~/.guestpilot/dashboard.ed25519` with owner-only permissions on first use.
   Keep the private key on the Mac and back it up securely. Running `init` again
   prints the same public key. The tool uses the project's Python environment
   with `cryptography` installed.

2. In Home Assistant, open **Settings → Apps → GuestPilot → Configuration**
   (called **Add-ons** on older versions). Paste the printed line into
   `dashboard_public_key`. Save and restart GuestPilot once. An empty option
   disables overrides. The public key is independent of every access token.

3. On a trusted LAN, use the [Home Assistant Samba share app](https://github.com/home-assistant/addons/blob/master/samba/DOCS.md).
   Enable the `app_configs` share for trusted administrators only. In Finder press
   **⌘K**, connect to `smb://homeassistant.local/app_configs` and authenticate
   with the Samba account. Older systems use `addon_configs`. Substitute your
   Home Assistant host if needed. Do not expose Samba to the internet.
   This share can contain sensitive configuration from multiple apps.

4. Find the existing folder ending in `_guestpilot` that matches the installed
   GuestPilot app. Do not create a new folder. It maps to the add-on's
   [persistent /config directory](https://contributors.home-assistant.io/apps/reference/configuration/).
   Only the file `guestpilot-dashboard.gp` is used for dashboard updates.

## Each frontend update

Edit `guestpilot/app/operations.html` on the Mac. It contains the layout, CSS and
browser JavaScript. Keep the nonce placeholders, login flow and existing API
contract. Review the changes before signing. Signed JavaScript runs in the
operator's browser and can access the active dashboard session.

From Terminal, run the following in the same project directory.

```sh
cd ~/Documents/OlivierApartments/guestpilot
PYTHONPATH=app .venv/bin/python -m unittest discover -s tests
.venv/bin/python tools/dashboard.py publish
```

**Before pressing Return on the last line**, add a space and drag the mounted
GuestPilot folder from Finder into Terminal. The command should end with a path
like `/Volumes/app_configs/12345678_guestpilot`. The real prefix depends on the
installation. The tool signs the HTML, replaces the single file and checks the
written bytes. The private key never goes to Home Assistant.

Reload `/ops` and sign in. No app restart or image rebuild is needed. Inspect
the document response header `X-GuestPilot-Dashboard` in the browser's Network
panel. A verified override reports `signed`. The built-in UI reports `bundled`.

## Recovery and scope

Open `/ops?bundled=true` to bypass a faulty frontend immediately. Rename
`guestpilot-dashboard.gp` in Finder and reload `/ops` for a persistent rollback.
Missing, malformed, oversized (over 512 KiB HTML), symlinked or incorrectly
signed files fall back to the packaged dashboard. A valid signature authenticates
the file and cannot guarantee its JavaScript works. Anyone with share write
access could restore an older signed copy. Clear the public key and restart to
disable overrides, or replace the key to revoke older signatures.

Layout, labels, styles, navigation and client-side displays of existing fields
can ship this way. Backend routes, new data extraction, server-side filters,
counts, storage and authentication still require a backend release. There is
no upload endpoint, server-side template execution or static configuration share
served over HTTP. The existing protected read-only endpoints supply the data.
