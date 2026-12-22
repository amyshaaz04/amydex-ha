## 1.5.9

- Reports Classic controller information securely to AmyDex Controller Management.
- Applies explicitly authorized settings, diagnostics, backups and maintenance operations through the existing enrollment.

## 1.5.8

- Moves Home Information into Home Assistant’s editable settings and monitors home name changes.
- Keeps the enrolled controller identity when updating its AmyDex address.

## 1.5.7

- Allows regular Classic users to edit and delete existing native Classic automations when they have permission for the rule and its devices.
- Preserves other controller automations and validates changes before applying them.

## 1.5.6

- Follow-up release for verifying automatic updates from AmyDex 1.5.5.

## 1.5.5

- Checks for new AmyDex releases every five minutes while the controller is ready and Home Assistant’s Auto update switch is on.
- Asks Supervisor to back up and update AmyDex, with checks for breaking releases and active AmyDex backups or migrations.

## 1.5.4

- Lets regular Homzia Lite Classic users save and run their own device automations.
- Checks device permissions when a rule is saved and again before it runs.
- Shares widget names across phones and lets regular Classic users rename linked floors and areas.

## 1.5.3

- Reports an AI policy check as pending until the site policy is available.
- Applies controller administrator edits from Classic to Home Assistant floors and areas.
- Removes deleted floors and areas from both layouts, including their widget placements.
- Replaces the shared Classic setup with the verified home selected in sidebar migration.
- Keeps the previous shared setup on the controller when migration replaces it.

## 1.5.2

- Adds authenticated Firebase-to-controller migration in the AmyDex sidebar for Homzia Lite Classic.
- Verifies the original layout and photos before activating it for all signed-in controller accounts.

## 1.5.1

- Loads Classic storage on Home Assistant versions that predate the newer login verification API.

## 1.5.0

- Installs shared Classic storage for enrolled Classic controllers even with AI and push disabled or unavailable.
- Shares Classic floors, areas, widget placements, room photos, scenes, and buttons across signed-in accounts, including homes created without a legacy migration.
- Protects shared layouts from stale edits and keeps existing controller-created rooms when importing a legacy backup.

# Changelog

## 1.4.9

- Sends Classic automation notifications through AmyDex.

## 1.4.8

- Enables Classic push registration by default once a push provider is configured in AmyDex.

## 1.4.7

- Builds with bundled, checksum-verified dependencies so Docker does not need to reach GitHub or npm during installation.

## 1.4.6

- Uses the AmyDex name in connector logs and status messages.

## 1.4.5

- Automatically configures the loopback reverse proxy on Home Assistant versions with either UI-managed HTTP settings or legacy YAML. Keeps existing trusted proxies.
- Confirms the new HTTP configuration after it becomes active, using the login response supported by each Home Assistant version.
- Improves update troubleshooting and startup messages when Supervisor is temporarily unavailable.
- Allows Classic AI more time to retrieve the AmyDex provider. The app can check site availability without waiting for the provider request.

## 1.4.4

- Opens the AmyDex sidebar before controller setup finishes.
- Retries setup when Home Assistant is starting or rejects a configuration change.
- Enables Classic AI and daily backups by default on Classic site enrollments.
