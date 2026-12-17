# Set up AmyDex

## AmyDex

1. Enable Remote Access for the **Homzia Lite Classic** product and choose its managed domain under **Domain Link**.
2. Open **Sites → [site] → Homzia Lite Classic → Remote Access → Set up Home Assistant**.
3. Create and copy a setup code for each controller. The code links to the first controller that redeems it.

## Home Assistant OS

1. Install **AmyDex** from the AmyDex app repository.
2. Open **Configuration**, paste the site setup code and save.
3. If Home Assistant prompts to start or restart AmyDex after installation, let it do so. Keep **Start on boot** enabled. Once AmyDex is running, it sets up the controller and retries automatically.
4. Open **AmyDex** in the sidebar for setup and backup status. Find the new address in **Logs**. For example, Oak House becomes `https://oak-house-homzialiteclassic.example.com` when the product uses `example.com`. Test that address from mobile data and sign in with your usual Home Assistant account.

AmyDex creates the tunnel and DNS record, keeping the same address when the add-on restarts. The add-on reads your home name from **Settings → System → General** and uses it as the tunnel name and in the DNS address. The add-on writes `/config/amydex-remote-access.json` in Home Assistant’s configuration folder, sets the external URL and automatically enables forwarded headers for the loopback proxy `127.0.0.1/32`. On newer versions AmyDex uses Home Assistant's HTTP configuration API. Where the API command is unavailable on older versions, AmyDex configures the `http:` section in `configuration.yaml`, validates the change, and restarts Home Assistant if needed. It preserves the internal URL and existing trusted proxies. Connector credentials are kept in private add-on storage.

If you already have a remote connection, keep it running while you test the new address. Home Assistant’s local listener must use HTTP. The AmyDex public address uses HTTPS. If a setting the add-on needs to edit is managed by a YAML include or custom tag, the add-on preserves those files and shows the conflict in the AmyDex sidebar. If the configuration check fails, AmyDex skips the change or rolls back its own edit and retries without restarting Home Assistant.

## Updating AmyDex

Starting with AmyDex 1.5.5, keep **Auto update** on in the AmyDex app’s **Info** page. Once setup is ready, AmyDex checks the official repository every five minutes. When Supervisor confirms a compatible release, AmyDex creates a local backup of the installed add-on and requests the update. AmyDex waits for its active backups and migrations to finish and respects releases marked as breaking.

Controllers running an earlier version can receive 1.5.5 through Home Assistant’s normal automatic update schedule or install it manually for an earlier rollout. The tunnel briefly reconnects during an update. Your existing setup code stays in place.

Update from Home Assistant's local address or use your usual independent remote connection. When the update runs over AmyDex itself, replacing the app briefly interrupts the tunnel. If Home Assistant shows **The update could not be started: [object Object]**, reopen the AmyDex Info page after it reconnects and check **Current version** before retrying.

If **Supervisor is not ready** appears, wait for Home Assistant to finish starting, updating, backing up, or restoring, then try again. If the message persists, check **Settings → System → Logs → Supervisor** for the reason the update is blocked.

## Stop or revoke access

Clear the setup code and restart the add-on, or stop the add-on to disconnect it. To remove the tunnel and DNS record, use **Revoke remote access** on that installation in AmyDex. Keep the setup code private.

## Classic shared storage and AI

AmyDex 1.5.0 installs the bundled Classic integration when a Home Assistant OS controller is enrolled for Homzia Lite Classic. Updating uses the saved enrollment. The installer validates Home Assistant's configuration and restarts Home Assistant when it replaces or first installs the integration.

Classic stores its floors, areas, widget placements, photos, custom scenes, and buttons in Home Assistant. All active accounts signed into the same controller see its layout. To import a previous Classic setup, open the controller over HTTPS and open **AmyDex → Migrate Data** as a Home Assistant administrator. Sign in with the old Firebase email and password, select the old home, and start migration. The sidebar reports when Home Assistant verifies and activates the shared layout. A previously migrated home stays in place if another import is attempted. Existing controller-created pages with distinct IDs are preserved.

AI and push are optional. Configure provider access in AmyDex when you want to enable chat or notifications. Classic layout storage works independently of these settings.

## Existing AmyDex tunnels

An imported `connector.json` or older AmyDex pairing code continues to work with the existing connector setup. The **Site setup code** field is for creating a new Homzia Lite Classic route.

## Homzia Lite Classic push notifications

Push registration is enabled by default for Classic enrollments. In AmyDex, configure the iOS APNs or Android UnifiedPush provider in **Products → Homzia Lite Classic → Push notifications**. Then open the updated Classic app and allow notifications. The app uses the existing Home Assistant sign-in. Android requires a supported UnifiedPush distributor.

Send a message from the product to reach eligible registrations across sites, or use **Sites → [site] → Homzia Lite Classic → Push notifications** to target that site. The site panel can also pause delivery. New releases published in AmyDex can announce the update automatically. A published update also has a manual announcement action.

The add-on configuration option `classic_push_notifications` can disable registration at the controller.

## Homzia Lite Classic backups

1. In AmyDex, use the Home Assistant setup code for the customer's **Homzia Lite Classic** site.
2. Daily backups are enabled by default for Classic. In Home Assistant, open **AmyDex** from the sidebar or select **Open Web UI** from the app page to view the schedule or pause it. Leave **Start on boot** enabled.
3. **Back Up Now** creates and uploads a native full Home Assistant backup. The automatic backup uses the same process once a day. The panel shows the current stage, uploaded bytes, and last successful backup.

AmyDex stores one encrypted cloud copy per enrolled controller in the **Homzia Lite Classic** backup bucket. An upload commits to `<home name>/latest.tar` only after all parts complete. A failed upload leaves the previous copy available. Homes that share a name get separate folders. The native archive can include Home Assistant credentials, databases, apps, and media. The maximum archive size is 16 GiB.

Use **Download Latest Backup** to download the original Home Assistant `latest.tar`. The site owner can also download it from the controller's record in AmyDex under **Remote Access**, including while the controller is offline. Upload the archive in Home Assistant's backup restore screen or during setup on replacement hardware.

## Changing the AmyDex server address

An enrolled AmyDex app checks the [signed Cloudflare Pages directory](https://amydex-discovery.pages.dev/amydex.txt) for the current AmyDex HTTPS address. It saves the latest verified record locally. The tunnel uses its existing connector token to fetch the current FRP gateway, routes, and TLS certificate authority. When the gateway changes, AmyDex reconnects the tunnel in place. Classic AI uses the discovered address for subsequent requests.

After version 1.4.3 is installed, a server move does not require customers to restart AmyDex or re-enter their site setup code. Before retiring the old VPS, restore AmyDex's enrollment and connector records and keys on the replacement, set the replacement public IP in AmyDex, keep the customer controller hostnames pointed at the working tunnel, and verify the new address is published in the Cloudflare directory. Connections in flight may briefly reconnect during cutover.

### Classic automation notifications

Choose **Send notification** as an action in Classic. Enter a title and message. AmyDex sends the notification to registered Classic devices for this site when the controller runs the automation. This action requires AmyDex 1.4.9 or later and the site’s Push Notifications setting.
