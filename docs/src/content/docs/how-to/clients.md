---
title: Choose a Purser app
description: Use Purser in your browser, or install Purser for Linux or Purser for Mac and connect it to your server.
---

Start in your browser to [set up Purser](../../tutorials/quickstart/).
After setup, choose the app you want to use each day. Every Purser app works with
the same accounts on your server. A change you make in one is visible in
the others, so you can switch without copying or importing your records.

| App | Where to start |
| --- | --- |
| **Web** | Open your Purser address in a browser. The web app comes with the server and gives you access to every feature. |
| **Linux** | [Install Purser for Linux](https://github.com/mlamoure/purser-desktop-linux/releases) for a keyboard-friendly desktop app. It covers every page of the web app. |
| **Mac** | [Install Purser for Mac](#install-purser-for-mac), or use the web app in any browser. You can also [run the server on a Mac](../macos-uvx/). |
| **Windows** | **Coming soon.** Use the web app for now. |
| **iPhone and iPad** | **Coming soon.** Use the web app in the browser on your phone or tablet for now. |

## Install Purser for Linux

**Before you download**, open your server's HTTPS address in a browser on
your Linux desktop. Sign-in requires a certificate that both your desktop
and browser trust. The app can verify Purser's built-in certificate by
fingerprint, but that verification doesn't carry over to the browser.
If you use the built-in certificate, give Purser a trusted `https://` address
in one of two ways, and set `PURSER_PUBLIC_URL` to it:

- [your own HTTPS reverse proxy](../reverse-proxy/), with a trusted certificate;
- [Tailscale](../tailscale/#connect-the-purser-apps), a private network of your
  own devices, which gives Purser the address and the certificate.

Never bypass a certificate warning. You can keep using the web app
while you set this up.

You'll need a Linux desktop with Wayland or X11, a Vulkan driver and
Flatpak with Flathub available for the runtime. A Secret Service keyring
such as GNOME Keyring lets you stay signed in between sessions.

1. Open [Purser for Linux releases](https://github.com/mlamoure/purser-desktop-linux/releases).
   Choose the release with the same version as your server.
2. Run `uname -m` on the desktop. Under **Assets**, download the
   `.flatpak` file for that architecture (`x86_64` or `aarch64`).
3. In the download folder, replace `purser.flatpak` with the downloaded file's
   name, including `.flatpak`. Install and start the app.

   ```bash
   flatpak install --user ./purser.flatpak
   flatpak run io.github.mlamoure.Purser
   ```

## Install Purser for Mac

Download the signed app from
[Purser for Mac releases](https://github.com/mlamoure/purser-desktop-mac/releases):
choose the release with the same version as your server. Report problems in its
[GitHub issues](https://github.com/mlamoure/purser-desktop-mac/issues).

You'll need a Mac with Apple silicon and macOS 26 or later, and a server the
Mac can reach over [HTTPS](../docker-compose/#https-for-the-purser-apps).
If you use a [reverse proxy](../reverse-proxy/), it must support TLS 1.3.

Open the disk image and drag Purser to Applications. If you have the first
beta (2027.1.0), it can't check for updates. Quit it and replace it with
this download once. From then on, you can update Purser from within the app.

Connect with the same **Copy link** as Purser for Linux, below, and sign in
with your browser. You don't need an agent token.

## Update a desktop app

This is the last step of [Upgrade Purser](../upgrade/), the standard procedure
for every release.

Update your server first. Choose **Check for Updates** to look for a release.
You can also let the app check automatically. Until you agree, the app checks
only when you ask. The check retrieves a signed list of releases from GitHub
Pages. The app compares versions on your device. It doesn't send your server
address, sign-in details or financial records to GitHub.

- **Mac** offers to install a compatible update and restart. If your copy has a
  dimmed **Check for Updates** command, download the matching disk image and
  replace the app in Applications once to get the updater.
- **Linux** shows a notice inside the app. For a standalone Flatpak, download
  the matching bundle for your architecture and install it over your existing
  copy using the steps above. Keep your app data. If a package manager installed
  Purser, use that package manager to update it.

If an update requires a newer server, ask the person who manages your server
to update it before you install the app.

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

On the approval screen, verify the account and device. A newly approved
device can use your [account permissions](../../explanation/security/#device-permissions),
including administrative actions if you are an administrator. A device
connected while the server was older than 2026.12.7 doesn't have these
permissions: sign out and connect it again to grant them.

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
  Check that the desktop can reach your HTTPS reverse proxy, or is connected
  to your Tailscale network, and that the link uses the same trusted address you opened in your browser.
- **The versions don't match.** Update the server first, then the app.
  The server accepts its own version and the previous release's app. A
  newer app can't connect to an older server.
