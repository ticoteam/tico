# Tico desktop app

Download **Tico** from the [latest GitHub release](https://github.com/ticoteam/tico/releases/latest).
The same app connects to any Tico server and holds several companies, each with its own sign-in.
Your Tico server's download links offer it too ([below](#downloads-from-your-tico-server)).

## Install

| Computer | File | How |
| --- | --- | --- |
| Mac with an Apple chip (M1 or later), macOS 14 or later | `Tico-<version>-arm64.dmg` | Open it and drag Tico to Applications. |
| Windows, x64 or Arm | `Tico-<version>-setup.exe` | Run it. It installs for your Windows account and opens Tico. |
| Linux, x86-64 | `Tico-<version>-x86_64.AppImage` or `Tico-<version>-amd64.deb` | Make the AppImage executable (`chmod +x`) and open it, or install the package (`sudo apt install ./Tico-<version>-amd64.deb`). |

There is no build for Intel Macs.

The Mac app is signed and notarized with Apple, so it opens directly without a Gatekeeper warning.

The Windows installer is not signed, so Microsoft Defender SmartScreen may show **Windows protected your PC**. Click
**More info**, then **Run anyway**.

## First launch

If this computer has the [older desktop app](#the-older-desktop-app), the new app starts with its list of companies.
Open each one and sign in once: sign-ins do not carry over.

Otherwise the first launch shows **Add company**. Enter your company's server address, for example
`acme.tico.team` or `https://tico.example.com`, and click **Add**; Tico opens it, and you sign in as you would in a
browser. For a server on your own computer enter `localhost:8765`: it uses plain HTTP there, and HTTPS everywhere else. On
Tico Cloud, click **Sign in to Tico** instead: sign in in the window that opens, then tick the companies you want and
add them.

To add another company later, choose **Company > Add company…** in the app's menu.

## Updates

The app checks the latest GitHub release for a new version when it starts, every six hours, and from
**Check for updates…** in the app's menu (the **Tico** menu on a Mac, **File** on Windows and Linux). It downloads a
new version in the background and installs it when you quit, or at once with **Restart to update** in Settings >
General > Tico (not during a call). The pages themselves come from your server and change when it
updates.

## The older desktop app

Before the current app, Tico's desktop app was a different program (`app/` in the repository, files named
`Tico_<version>_...` on releases made before it was retired, such as `Tico_<version>_universal.dmg`). New releases no
longer build it; a computer that still has it moves over by hand. Inside it, the menu shows **A new Tico desktop
app is ready.** with a **Download** link for your computer. Install the new app as above:

- On a Mac, both apps are called Tico, so dragging the new one to Applications replaces the older one (Finder asks
  first).
- On Windows and Linux the two install separately. Remove the older one when you no longer use it.

The new app keeps no sign-in from the older one: sign in to each company again.

## Downloads from your Tico server

Your Tico page's download links (`GET /download/{mac|windows|linux}`, which redirects with no sign-in, and
`GET /api/download/{mac|windows|linux}`, which describes the file) offer three of the installers above from the GitHub release
of the version your server runs: `Tico-<version>-arm64.dmg` (or `-universal.dmg` on an older release),
`Tico-<version>-setup.exe` and `Tico-<version>-x86_64.AppImage`, never the `.deb`. `<version>` is the app's, which
can be older than the release's when the release carried the app forward ([releasing](releasing.md)). The answer's `app_kind` is always `generic`, and
`signed` and `notarized` are always false, since the release records neither. The server caches what GitHub returned
for ten minutes; when the release has no installers yet (they arrive a few minutes after it is published), it asks
again after a minute. A server running from a source checkout reports `dev` and offers no download: get the app from
the [latest GitHub release](https://github.com/ticoteam/tico/releases/latest).

Owners can set the public team logo in **Settings → General → Choose icon**, or with
`tico team icon logo.png`, using their owner credential
(`HUB_API_URL` and `HUB_TOKEN`). The API is `POST /api/v2/team/icon`, with an opaque binary PNG,
JPEG or WebP body up to 1 MB and an `Idempotency-Key`. Images up to 16 megapixels are normalized
to a square PNG, at most 1024 pixels per side and 1 MB, with transparent padding and metadata removed.
The answer is `{url: "/api/v2/team/icon", content_type: "image/png"}`. Only the owner may
write; `GET /api/v2/team/icon` is public, with a five-minute cache and ETag/304 support. It
returns 404 until a logo is set. This stable path is suitable for CI; expose it outside your
sign-in proxy, or use another public HTTPS PNG URL.
When blob storage uses S3, its server credential also needs DeleteObject for retired icon blobs;
a cleanup failure preserves the current icon and blocks another replacement until cleanup succeeds.


## Developing the desktop app

The desktop app is an Electron app (`desktop/`) for macOS (Apple Silicon), Windows and Linux. CI builds it (`.github/workflows/desktop.yml`) on a release whose `desktop/` changed and attaches installers and update feeds to the GitHub release; installed apps update themselves from there (`desktop/src/main/updater.ts`).

```bash
cd desktop && npm ci
npm run dev        # build and open the app from this checkout
npm test           # unit tests (vitest)
npm run pack:mac   # an unpacked Mac build under desktop/release/
```
