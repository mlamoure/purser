---
title: Choose a Purser app
description: Use Purser in your browser or install the Linux early preview and connect it to your server.
---

Start in your browser to [set up Purser](../../tutorials/quickstart/).
After setup, choose the app you want to use each day. The web and Linux apps work with
the same accounts on your server. A change you make in one is visible in
the other, so you can switch without copying or importing your records.

| App | Where to start |
| --- | --- |
| **Web** | Open your Purser address in a browser. The web app comes with the server and gives you access to every feature. |
| **Linux** | [Get the early preview](https://github.com/mlamoure/purser-desktop-linux/releases) for a keyboard-friendly desktop app. Keep the web app handy for features the preview doesn't cover. |
| **Mac** | **Coming soon.** Use the web app for now. You can already [run the server on a Mac](../macos-uvx/). |
| **Windows** | **Coming soon.** Use the web app for now. |

## Install Purser for Linux

On the approval screen, verify the account and device. A newly approved
device can use your [account permissions](../../explanation/security/#device-permissions),
including administrative actions if you are an administrator. Sign out and
pair again to grant these permissions to a device connected before this change.

**Before you download**, open your server's HTTPS address in a browser on
your Linux desktop. Sign-in requires a certificate that both your desktop
and browser trust. The app can verify Purser's built-in certificate by
fingerprint, but that verification doesn't carry over to the browser.
If you use the built-in certificate, [set up an HTTPS reverse proxy](../reverse-proxy/)
with a trusted certificate and set `PURSER_PUBLIC_URL` to the proxy's HTTPS
address. Never bypass a certificate warning. You can keep using the web app
while you set this up.

You'll need a Linux desktop with Wayland or X11, a Vulkan driver and
Flatpak with Flathub available for the runtime. A Secret Service keyring
such as GNOME Keyring lets you stay signed in between sessions.

1. Open [Purser for Linux releases](https://github.com/mlamoure/purser-desktop-linux/releases).
   Choose the preview with the same version as your server. Read its
   release notes for known limitations.
2. Run `uname -m` on the desktop. Under **Assets**, download the
   `.flatpak` file for that architecture (`x86_64` or `aarch64`).
3. In the download folder, replace `purser.flatpak` with the downloaded file's
   name, including `.flatpak`. Install and start the app.

   ```bash
   flatpak install --user ./purser.flatpak
   flatpak run io.github.mlamoure.Purser
   ```

## Connect to your server

1. In the web app, go to **Settings → Agents & API → Signed-in devices**.
   Under **Connect a device**, choose **Copy link**.
2. In Purser for Linux, paste the link into **Connection link or server
   address**. Check that the server address is yours.
3. If the app shows a certificate fingerprint, compare it with the one
   printed on the server by `purser admin connect-link`. With Docker
   Compose, run this from the folder containing your Compose file.

   ```bash
   docker compose exec purser purser admin connect-link
   ```

   **Stop if the fingerprints differ.** Verify the server and obtain a
   fresh link. Never add Purser's certificate to your system or browser
   trust store.
4. Confirm the connection, choose a device name you'll recognize and select
   **Sign in with your browser**. Finish signing in there and return to the
   app. You don't need an agent token.

Try **Ctrl+K** to find a command or **?** to see the keyboard shortcuts.
To sign out a lost or unused device, find its name under
[Signed-in devices](../../explanation/security/#signed-in-devices) in the
web app and choose **Revoke**.

## If the app won't connect

- **The link points to localhost on another computer.** Configure the
  server for [access from your home network](../docker-compose/#another-machine-on-your-home-network),
  then copy a new link.
- **The web app works but the desktop app can't reach Purser.** The desktop
  app requires [HTTPS](../docker-compose/#https-for-the-purser-apps).
  Check that the desktop can reach your HTTPS reverse proxy and that
  the link uses the same trusted address you opened in your browser.
- **The versions don't match.** Update the server first, then the app.
  The server accepts its own version and the previous release's app. A
  newer app can't connect to an older server.
