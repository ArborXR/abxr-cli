# ArborXR CLI

This CLI tool provides commands for managing apps and files via the ArborXR API. The tool is organized into command groups: apps and files. Each group has several subcommands to perform specific operations through the command line.

## Prerequisites

Before using the CLI tool, you must perform the following:
* Python 3 installed on your system.
* [Generate an Access Token](https://developers.arborxr.com/docs/how-to-generate-an-access-token)
* Setting the API token
    * The environment variable ABXR_API_TOKEN (or the alternative ARBORXR_ACCESS_TOKEN), or
    * The command line option --token.

## Setup

ArborXR CLI is available through PyPI. If you have `pip` installed, you can get the latest version by installing via:
```
pip install abxrcli
```

## Global Options

### The CLI tool accepts the following global options:
`-u, --url`
* Description: API Base URL
* Default: https://api.xrdm.app (or the value of ABXR_API_URL environment variable). The CLI targets MDM API v3.

`-t, --token`
* Description: API Token for authentication
* Default: Value of ABXR_API_TOKEN (or ARBORXR_ACCESS_TOKEN)

`-f, --format`
* Description: Data output format
* Choices: json or yaml
* Default: yaml

`-v, --version`
* Description: Show the CLI tool version and exit

`-s, --silent`
* Description: Disable any terminal printing of progress bars for longer operations, like file uploads.

## Retries

Every request the CLI makes (API calls and the file part uploads to storage) is retried automatically on transient failures: HTTP 429, 502, 503 and 504 responses, connection errors, and connections dropped before a response arrives. A request is attempted up to 6 times in total (the original plus 5 retries) with exponential backoff between attempts (0, 2, 4, 8 and 16 seconds, or the server's `Retry-After` value when present), so a request is abandoned after roughly 30 seconds of failures. Other errors, including 500, are reported immediately without retrying. No configuration is needed.

## Command Groups

The CLI tool is divided into multiple groups including apps, app_bundles, files, and devices. Each group has its own set of subcommands.

### Apps Commands

These commands manage app-related operations.

#### Subcommands

##### list
* Usage:
`abxr-cli apps list`
* Description: List all available apps.


##### details
* Usage:
`abxr-cli apps details app_id`
* Positional Argument:
    * `app_id`: The unique identifier of the app.
* Description: Retrieve detailed information about a specific app.


##### versions
* Usage:
`abxr-cli apps versions app_id`
* Positional Argument:
    * `app_id`: The unique identifier of the app.
* Description: List all versions available for a specific app.


##### release_channels
* Usage:
`abxr-cli apps release_channels app_id`
* Positional Argument:
    * `app_id`: The unique identifier of the app.
* Description: List all release channels associated with a specific app.


##### release_channel_details
* Usage:
`abxr-cli apps release_channel_details app_id [--release_channel_id RELEASE_CHANNEL_ID]`
* Positional Argument:
    * `app_id`: The unique identifier of the app.
* Optional Argument:
    * --release_channel_id: The identifier for a specific release channel.
* Description: Get details for a release channel of an app.

##### release_channel_set_version
* Usage:
`abxr-cli apps release_channel_set_version app_id --release_channel_id RELEASE_CHANNEL_ID (--version_id VERSION_ID | --bundle_id BUNDLE_ID)`
* Positional Argument:
    * `app_id`: The unique identifier of the app.
* Arguments:
    * --release_channel_id: The identifier for the release channel (required).
    * --version_id: The version identifier to set for the channel.
    * --bundle_id: The app bundle identifier to set for the channel. Give either --version_id or --bundle_id, not both.
* Description: Assign a specific version or app bundle to a release channel. A newly uploaded version can only be assigned once the server has finished processing it; until then this command fails with a 422 validation error. When scripting an upload followed by this command, pass `--wait` to `apps upload` so it returns only once the version is available, or assign the channel during the upload with `--release-channel-id`.

##### upload
* Usage:
`abxr-cli apps upload app_id filename [--version_number VERSION] [--notes NOTES] [--wait] [--wait_time SECONDS] [--release-channel-id ID | --new-release-channel-title TITLE]`
* Positional Arguments:
    * `app_id`: The unique identifier of the app.
	* `filename`: Local path of the APK/ZIP (apk+obb) file to upload.
* Optional Arguments:
	* --version_number: Version number (note that the Uploaded APK itself can override this value).
	* -n, --notes: Release notes for the new version.
	* -w, --wait: After the upload, wait until the server has finished processing the version and it is available. If it is still processing when --wait_time runs out, the command exits with an error (the upload itself is kept). Applies to APK uploads; it has no effect when a ZIP is uploaded as an app bundle.
	* --wait_time: Maximum number of seconds `--wait` waits (default 60). Use 0 to wait with no limit.
	* --release-channel-id: ID of existing release channel to associate with this version.
	* --new-release-channel-title: Title for a new release channel to create and associate with this version.
* Description: Upload a new version of an app (APK/ZIP only). To upload an app bundle with associated files, use the `app_bundles upload` command. You can optionally associate the upload with a release channel using either --release-channel-id or --new-release-channel-title (mutually exclusive).

##### share
* Usage:
`abxr-cli apps share app_id --release_channel_id RELEASE_CHANNEL_ID --organization_slug ORGANIZATION_SLUG`
* Positional Argument:
	* `app_id`: The unique identifier of the app.
* Required Options:
	* --release_channel_id: The release channel to be shared.
	* --organization_slug: The organization slug with which the app is to be shared.
* Description: Share an app with a specific organization and release channel.

##### revoke
* Usage:
`abxr-cli apps revoke app_id --release_channel_id RELEASE_CHANNEL_ID --organization_slug ORGANIZATION_SLUG`
* Positional Argument:
	* `app_id`: The unique identifier of the app.
* Required Options:
	* --release_channel_id: The release channel from which to revoke sharing.
	* --organization_slug: The organization slug from which the app sharing should be revoked.
* Description: Revoke sharing of an app from a specific organization and release channel.


### App Bundles Commands

App bundles combine an app version with associated files that should be deployed together. These commands manage the creation, upload, and management of app bundles.

**Folder Structure and Device Paths:**
The APK file and bundle folder are provided separately. Files in your bundle folder are automatically mapped to device paths under `/sdcard/`. The folder structure is preserved:
- Files in the root folder → `/sdcard/`
- Files in subfolders → `/sdcard/{subfolder_path}/`

You can optionally specify a custom base path using `--device-path` to map files under a subdirectory of `/sdcard/`.

Example (default mapping):
```
bundle-folder/
  config.json                → /sdcard/config.json
  data/
    user.json                → /sdcard/data/user.json
    cache/
      temp.dat               → /sdcard/data/cache/temp.dat
```

Example (with `--device-path myapp/config`):
```
bundle-folder/
  config.json                → /sdcard/myapp/config/config.json
  data/
    user.json                → /sdcard/myapp/config/data/user.json
```

**Hash-Based Deduplication:**
The CLI automatically detects and reuses existing builds and files based on their content hash (SHA-256 for builds, SHA-512 for files). This means:
- Uploading the same APK multiple times only stores it once
- Files that haven't changed are reused across bundles
- Only new or modified files are uploaded, saving time and bandwidth

#### Subcommands

##### upload
* Usage:
`abxr-cli app_bundles upload <app_id> <apk_path> <bundle_folder> [--version-number VERSION] [-n NOTES] [--device-path PATH] [--release-channel-id ID | --new-release-channel-title TITLE]`
* Positional Arguments:
    * <app_id>: The unique identifier of the app.
    * <apk_path>: Path to APK file.
    * <bundle_folder>: Path to folder containing bundle files.
* Optional Arguments:
    * --version-number: Version number (APK can override this value, only used for new builds).
    * -n, --notes: Release notes for the bundle.
    * --device-path: Optional device path relative to /sdcard for bundle files (e.g., "myapp/config").
    * --release-channel-id: ID of existing release channel to associate with this bundle.
    * --new-release-channel-title: Title for a new release channel to create and associate with this bundle.
* Description: Upload an APK and all bundle files from a folder, then finalize the bundle. Bundle labels are auto-generated by the system. Automatically reuses existing builds and files based on hash matching for faster uploads. You can optionally associate the bundle with a release channel using either --release-channel-id or --new-release-channel-title (mutually exclusive).

##### list
* Usage:
`abxr-cli app_bundles list <app_id> [--status STATUS]`
* Positional Argument:
    * <app_id>: The unique identifier of the app.
* Optional Arguments:
    * --status: Filter by status (pending, processing, failed, available).
* Description: List all app bundles for a specific app.

##### details
* Usage:
`abxr-cli app_bundles details <app_bundle_id>`
* Positional Argument:
    * <app_bundle_id>: The unique identifier of the app bundle.
* Description: Get detailed information about a specific app bundle.

##### resume
* Usage:
`abxr-cli app_bundles resume <bundle_id> <apk_path> <folder_path> [--device-path PATH]`
* Positional Arguments:
    * <bundle_id>: The unique identifier of the bundle to resume.
    * <apk_path>: Path to APK file (must match original).
    * <folder_path>: Path to folder containing the original bundle files.
* Optional Arguments:
    * --device-path: Device path relative to /sdcard (must match original upload if used).
* Description: Resume a failed or interrupted bundle upload. Validates that the APK, folder structure, and device path match the original bundle, then uploads any missing files and finalizes the bundle.

##### create_from_build
* Usage:
`abxr-cli app_bundles create_from_build <build_id> <bundle_folder> <app_id> [--device-path PATH] [--release-channel-id ID | --new-release-channel-title TITLE] [-s]`
* Positional Arguments:
    * <build_id>: The unique identifier of an existing app build/version.
    * <bundle_folder>: Path to folder containing bundle files.
    * <app_id>: The unique identifier of the app (needed for file deduplication).
* Optional Arguments:
    * --device-path: Optional device path relative to /sdcard for bundle files.
    * --release-channel-id: ID of existing release channel to associate with this bundle.
    * --new-release-channel-title: Title for a new release channel to create and associate with this bundle.
    * -s, --silent: Suppress progress bars and other output.
* Description: Create an app bundle using an existing build without re-uploading the APK. This is useful when you want to create multiple bundles with different file sets from the same build, or when you already have a build and just need to add files to it. Automatically reuses existing files based on hash matching. You can optionally associate the bundle with a release channel using either --release-channel-id or --new-release-channel-title (mutually exclusive).

##### update_label
* Usage:
`abxr-cli app_bundles update_label <app_bundle_id> {--label LABEL | --clear}`
* Positional Argument:
    * <app_bundle_id>: The unique identifier of the app bundle.
* Required Options (mutually exclusive):
    * --label: New label for the bundle (max 60 characters).
    * --clear: Remove the label from the bundle.
* Description: Update or remove an app bundle's label. Labels help identify different bundles for the same app. Use --label to set a new label or --clear to remove the existing label.


### Files Commands

These commands are used for file-related operations.

#### Subcommands

##### list
* Usage:
`abxr-cli files list`
* Description: List all files available.


##### details
* Usage:
`abxr-cli files details file_id`
* Positional Argument:
	* `file_id`: The unique identifier of the file.
* Description: Get detailed information for a specific file.

### Devices Commands

These commands are used for device-related operations

#### Subcommands

##### list
* Usage:
`abxr-cli devices list`
* Description: List all devices


##### details
* Usage:
`abxr-cli devices details device_id`
* Positional Argument:
    * `device_id`: The unique identifier for the device.
* Description: Get detailed information about a device.


##### launch
* Usage:
`abxr-cli devices launch device_id --app_id=app_id`
* Positional Argument:
    * `device_id`: The unique identifier for the device.
* Required Options:
    * --app_id: The unique identifier of the application you want to launch
* Description: Launch an application immediately on a device.


##### reboot
* Usage:
`abxr-cli devices reboot device_id`
* Positional Argument:
    * `device_id`: The unique identifier for the device.
* Description: Reboot a device immediately.


### Organization Commands

These commands retrieve organization-level information.

#### Subcommands

##### info
* Usage:
`abxr-cli org info`
* Description: Get organization info connected to the current API token.

### Automations Commands

An automation is a "when this happens, do that" rule for your devices, such as launching a companion app whenever a training app comes to the foreground, or rebooting a group of headsets every night.

Automations run inside the CLI using the public API, so an automation only does anything while `automations run` is running: either as a long-running process, or one run at a time from a scheduler such as cron or a CI system. The limitations that come with that are listed below.

#### Subcommands

##### run
* Usage:
`abxr-cli automations run config [--interval SECONDS] [--once] [--dry-run]`
* Positional Arguments:
    * `config`: Path to the automations YAML file (see below).
* Optional Arguments:
    * --interval: Seconds between checks, overriding the file's `interval` (at least 5).
    * --once: Check once and exit, for running from a scheduler.
    * --dry-run: Log what each automation would do, without doing anything.
* Description: Runs the automations in the file, logging one line for each task done, refused or skipped. Without `--once` it checks every interval until stopped with Ctrl+C. The file is checked first: typos, unknown keys, group IDs that aren't in the organization and a `move_to_group` group that isn't configured stop the command, with every problem listed. The API token needs permission to view devices and groups, and to do the tasks the file uses (remote launch, reboot, editing devices to move them).

##### validate
* Usage:
`abxr-cli automations validate config [--check-groups]`
* Positional Arguments:
    * `config`: Path to the automations YAML file.
* Optional Arguments:
    * --check-groups: Also check that the file's group IDs exist in your organization, and that any `move_to_group` group is configured. Needs an API token.
* Description: Checks the file without running it and without an API token (unless `--check-groups`). It lists every problem it finds and exits with code 1, or summarizes what each automation will do. Useful in CI before deploying a file.

##### reference
* Usage:
`abxr-cli automations reference`
* Description: Prints everything an automations file can contain: the file's settings, and every trigger and task with a one-line description and an example. Needs no API token.

#### Configuration file

```yaml
interval: 15                       # seconds between checks (default 15, at least 5)
device_limit:                      # optional: act on any one device at most this often (default 5 in 10 minutes)
  actions: 5
  minutes: 10
automations:
  - name: Companion for Trainer    # unique; shown in the log
    enabled: true                  # optional, default true
    when:                          # optional: one or more triggers (see below), which must all hold
      foreground_app: com.acme.trainer
    then:                          # one task (see below), or a list of them done in order
      launch_app: com.acme.companion
      quit_current_app: false
    retry_after: 60                # optional: do the tasks again if the trigger still holds this many seconds later
    targets:                       # organization: true, or groups and/or devices
      groups: [<group id>]         # a group includes its subgroups
      devices: [<device id>]
      # organization: true         # every device in the organization
```

Triggers (`when:`):

| Trigger | Holds while | Example |
| --- | --- | --- |
| `foreground_app` | the app, by package name, is in the foreground | `foreground_app: com.acme.trainer` |
| `not_in_app` | the foreground app is known and isn't this one; pair with `launch_app` for the same package to keep devices in an app | `not_in_app: com.acme.trainer` |
| `comes_online` | the device is online; it fires each time the device connects | `comes_online: true` |
| `headset_worn` | the display is on (`true`; on a Quest, someone is wearing it) or off (`false`) | `headset_worn: true` |
| `battery_below` | the battery is below a percentage (1 to 100) | `battery_below: 20` |
| `charging` | the device is charging (`true`) or not (`false`) | `charging: true` |
| `storage_below_gb` | free storage is below a number of gigabytes (1,000,000,000 bytes each) | `storage_below_gb: 5` |
| `has_tag` | the device has the tag (matched exactly); pair with `remove_tags` to act once each time someone tags a device | `has_tag: Needs reboot` |
| `enrolled_within_minutes` | the device enrolled (or re-enrolled) within the last number of minutes; a long-running run fires once per enrollment, for offline devices too when no task needs the headset. `--once`, restarts and `retry_after` repeat it (see New devices below) | `enrolled_within_minutes: 60` |
| *(no `when:`)* | always: the tasks are done on every targeted device | |

Several triggers under one `when:` must all hold. The automation fires when they all start to hold, and again each time one of them stops and starts again while the others still hold:

```yaml
    when:
      foreground_app: com.oculus.vrshell
      battery_below: 20
```

Tasks (`then:`):

| Task | Does | Example |
| --- | --- | --- |
| `launch_app` | launches an app by package name; add `quit_current_app: true` to close the current app first | `launch_app: com.acme.companion` |
| `clear_app_data` | clears an app's data, by package name; needs your organization's Wipe App Data feature | `clear_app_data: com.acme.trainer` |
| `reboot` | reboots the device | `reboot: true` |
| `shutdown` | shuts the device down | `shutdown: true` |
| `add_tags` / `remove_tags` | adds or removes tags, by name: one, or a list | `remove_tags: Needs reboot` |
| `add_release_channel` / `remove_release_channel` | adds or removes a release channel, by ID | `add_release_channel: <release channel id>` |
| `move_to_group` | moves the device to a group, by ID; it keeps its name and tags and gets the group's configuration. A device already in the group is left alone, and the log says so. The group must be configured | `move_to_group: <group id>` |
| `webhook` | POSTs JSON about the device and what happened to a URL, such as a Slack incoming webhook (see below) | `webhook: https://hooks.slack.com/services/...` |

`then:` can be a list, done in order. The first task that's refused or fails stops the rest, which are logged as not done:

```yaml
    when: {has_tag: Needs reboot}
    then:
      - reboot: true
      - remove_tags: Needs reboot
```

The `webhook` task POSTs JSON like this. `text` is a one-line summary, the field Slack incoming webhooks show:

```json
{
  "text": "[Battery low] Room 4 Quest (2G0YC1ABCDEFGH) battery at 9%",
  "automation": "Battery low",
  "event": "battery at 9%",
  "device": {"id": "<device id>", "name": "Room 4 Quest", "serialNumber": "2G0YC1ABCDEFGH",
             "group": {"id": "<group id>", "name": "Room 4"}},
  "occurredAt": "2026-12-08T15:01:12Z"
}
```

The request carries no ArborXR token. Webhook URLs usually contain a secret, so the log only shows the webhook's host name; keep files with webhook URLs as private as the token.

#### New devices

`enrolled_within_minutes` acts on devices as they enroll, for example to move each new headset out of the group it enrolled into:

```yaml
automations:
  - name: New headsets to Training
    when: {enrolled_within_minutes: 60}
    then:
      - move_to_group: <Training group id>
      - webhook: https://hooks.slack.com/services/...   # optional: tell a channel
    targets: {groups: [<group new headsets enroll into>]}
```

It reads the device's enrollment date (`enrollmentDate`, the last enrollment), which the server records, so it also counts devices that went offline after enrolling, as long as every task works without the headset: `move_to_group`, the tag and release channel tasks, and `webhook`. With a task the headset has to carry out, such as `reboot` or `launch_app`, the automation waits until the device is online, since the portal's commands expire within minutes (a reboot after 2); a device that stays offline past the window is missed. In a long-running run, each enrollment fires once, and re-enrolling a device (after a factory reset, say) fires again. When a long-running run starts, devices that enrolled within the window count as new, so a restarted run catches up on the enrollments it missed: choose the window for how long a run might be down. Run a new file with `--dry-run` first to see which devices it would move.

The trigger holds for the whole window, so anything that sees the device again within it does the tasks again: each `--once` run, a restarted long-running run, and `retry_after`, which repeats every task in the list. Moving a device that's already in the group does nothing, and targeting the group devices enroll into means a moved device drops out of the automation, so a move is safe to repeat. Other tasks aren't: a `reboot`, `launch_app` or `webhook` runs again each time. So:

* With `--once`, set the window to the schedule's interval plus the longest a run might start late. A shorter window misses devices that enroll just after one run when the next starts late; with this one, devices that enroll shortly before a run are seen by the next run too, so a task other than a move can run twice.
* Leave out `retry_after`, unless a task such as `launch_app` needs it, and then expect any `webhook` in the same list to post again on each retry.

The window counts from enrollment. A device enrolled with an expired configuration package waits for an admin to approve it, and doesn't appear in the device list until then; approving it doesn't change its enrollment date, so if approval takes longer than the window, the device is never acted on.

The audit log also records enrollments, but without the device's ID, so the CLI uses the device list instead.

#### Long-running or scheduled

* **Long-running** (`automations run file`): a trigger is an event. Every interval the CLI lists the organization's devices, and an automation fires for each device that has just started to meet its trigger: that just opened the app, or whose battery just dropped below the level. It doesn't fire again until the device has stopped meeting the trigger and starts again. Devices that already meet it when the command starts count as just starting.
* **Scheduled** (`automations run file --once`, from cron or a CI schedule): a trigger is a condition. Each run checks once and fires for every targeted device that meets the trigger at that moment. An automation without `when:` fires for every targeted device, which is how scheduled tasks work:

```yaml
# nightly.yml, run with: abxr-cli automations run nightly.yml --once
automations:
  - name: Nightly reboot
    then: {reboot: true}
    targets: {groups: [<group id>]}
```

Automations without `when:` are refused in the long-running mode, where they would act on each device only once, the first time it was seen online. Schedulers can start runs late, so this suits "around 2am" rather than "exactly 2:00".

`retry_after` (at least 15 seconds, long-running only, needs a `when:`) covers a task the API accepted that never took effect, such as a launch sent to a headset that was still starting up: if the device still meets the trigger that long after the last attempt, the tasks are done again, and the log shows the attempt number. It also retries after a connection error or server error, but not after the API refused a task (such as a launch in ArborXR Kiosk Mode), which would only be refused again. Retries count toward the per-device limit below.

#### In both modes

* Only online devices count. An offline device keeps its last state, so it doesn't fire again just for coming back online. The exceptions are `comes_online` and `headset_worn`, which are about the device's current session: going offline ends their occurrence, so they fire again when it reconnects. `enrolled_within_minutes` counts offline devices too, since it reads only what the server records, unless a task needs the headset (`launch_app`, `clear_app_data`, `reboot`, `shutdown`) or another trigger reads the device, such as `foreground_app`.
* If the API refuses a task, for example a launch on a device in ArborXR Kiosk Mode, the refusal is logged and the task isn't retried until the trigger fires again. `--dry-run` can't know about these refusals ahead of time.
* Automations act on any one device at most 5 times in 10 minutes, so two automations that set off each other's trigger can't loop. A firing counts once however many tasks it does. `device_limit:` changes the numbers.

#### Limitations

* Checks see snapshots: a device that leaves the trigger app and comes back between two checks isn't noticed, and a long-running automation can take up to one interval, plus the time the device takes to report, to fire.
* What a run has seen is kept in memory, so restarting a long-running run fires again for devices that already meet a trigger.
* Each check lists every active device in the organization (100 per request), so larger organizations make more requests per check.

#### Adding triggers and tasks

Triggers live in `abxr/automation_triggers.py` and tasks in `abxr/automation_tasks.py`. Each is a small class registered under its key in the file, with a `summary` and an `example` that `automations reference` shows (the tests load every example), and each module's docstring shows a complete example. A new trigger only has to say, for one device from the device list, whether the trigger holds right now; a new task only has to do one thing for one device, or say why there was nothing to do. The engine takes care of targeting, combining triggers, running task lists, firing once per occurrence, retries, offline devices, the per-device limit and logging.


## CLI Usage Examples

These examples assume you have set the `ABXR_API_TOKEN` in your environment. 

### Listing all apps

`abxr-cli apps list`

### Getting details of a specific app

`abxr-cli apps details 123e4567-e89b-12d3-a456-426614174000`

### Listing versions of an app

`abxr-cli apps versions 123e4567-e89b-12d3-a456-426614174000`

### Uploading a new version of an app

Basic upload:

`abxr-cli apps upload 123e4567-e89b-12d3-a456-426614174000 /path/to/app.apk --version_number 1.2.3 --notes "Bug fixes and performance improvements"`

Upload and wait up to 10 minutes for the version to finish processing (useful in CI before running `release_channel_set_version`):

`abxr-cli apps upload 123e4567-e89b-12d3-a456-426614174000 /path/to/app.apk --wait --wait_time 600`

Upload to an existing release channel:

`abxr-cli apps upload 123e4567-e89b-12d3-a456-426614174000 /path/to/app.apk --release-channel-id 9451f229-1833-4327-a708-e8a2a5c8d377`

Upload and create a new release channel:

`abxr-cli apps upload 123e4567-e89b-12d3-a456-426614174000 /path/to/app.apk --new-release-channel-title "Beta Channel"`

### Sharing an app with an organization

`abxr-cli apps share 123e4567-e89b-12d3-a456-426614174000 --release_channel_id 6789 --organization_slug myorg`

### Listing all files

`abxr-cli files list`

### Uploading an app bundle with files

Upload an APK and associated files from a folder:

`abxr-cli app_bundles upload 123e4567-e89b-12d3-a456-426614174000 /path/to/app.apk /path/to/bundle-folder`

With version number and release notes:

`abxr-cli app_bundles upload 123e4567-e89b-12d3-a456-426614174000 /path/to/app.apk /path/to/bundle-folder --version-number "1.0.0" --notes "Initial production release"`

With a custom device path (files will be placed under /sdcard/myapp/config/):

`abxr-cli app_bundles upload 123e4567-e89b-12d3-a456-426614174000 /path/to/app.apk /path/to/bundle-folder --device-path myapp/config`

Upload to an existing release channel:

`abxr-cli app_bundles upload 123e4567-e89b-12d3-a456-426614174000 /path/to/app.apk /path/to/bundle-folder --release-channel-id 9451f229-1833-4327-a708-e8a2a5c8d377`

Upload and create a new release channel:

`abxr-cli app_bundles upload 123e4567-e89b-12d3-a456-426614174000 /path/to/app.apk /path/to/bundle-folder --new-release-channel-title "Production Channel"`

### Listing app bundles

List all bundles for an app:

`abxr-cli app_bundles list 123e4567-e89b-12d3-a456-426614174000`

List only pending bundles:

`abxr-cli app_bundles list 123e4567-e89b-12d3-a456-426614174000 --status pending`

### Getting app bundle details

`abxr-cli app_bundles details 789e1234-e89b-12d3-a456-426614174000`

### Resuming a failed bundle upload

If an upload fails or is interrupted, you can resume it:

`abxr-cli app_bundles resume 789e1234-e89b-12d3-a456-426614174000 /path/to/app.apk /path/to/bundle-folder`

If the original upload used a custom device path, you must provide it when resuming:

`abxr-cli app_bundles resume 789e1234-e89b-12d3-a456-426614174000 /path/to/app.apk /path/to/bundle-folder --device-path myapp/config`

### Creating a bundle from an existing build

If you already have an uploaded build and want to create a bundle with files without re-uploading the APK:

`abxr-cli app_bundles create_from_build abc12345-e89b-12d3-a456-426614174000 /path/to/bundle-folder 123e4567-e89b-12d3-a456-426614174000`

With a custom device path:

`abxr-cli app_bundles create_from_build abc12345-e89b-12d3-a456-426614174000 /path/to/bundle-folder 123e4567-e89b-12d3-a456-426614174000 --device-path myapp/data`

With a release channel:

`abxr-cli app_bundles create_from_build abc12345-e89b-12d3-a456-426614174000 /path/to/bundle-folder 123e4567-e89b-12d3-a456-426614174000 --release-channel-id 9451f229-1833-4327-a708-e8a2a5c8d377`

Create multiple bundles from the same build with different file sets:

```bash
# First bundle with config files
abxr-cli app_bundles create_from_build abc12345-e89b-12d3-a456-426614174000 /path/to/config-files 123e4567-e89b-12d3-a456-426614174000

# Second bundle with media files
abxr-cli app_bundles create_from_build abc12345-e89b-12d3-a456-426614174000 /path/to/media-files 123e4567-e89b-12d3-a456-426614174000
```

### Updating an app bundle's label

Set a custom label for a bundle:

`abxr-cli app_bundles update_label 789e1234-e89b-12d3-a456-426614174000 --label "Production Release v2.0"`

Remove a label from a bundle:

`abxr-cli app_bundles update_label 789e1234-e89b-12d3-a456-426614174000 --clear`

### Running automations

See every trigger and task a file can use:

`abxr-cli automations reference`

Check a file for mistakes, without an API token:

`abxr-cli automations validate automations.yml`

Check the file and see what each automation would do right now, without doing anything:

`abxr-cli automations run automations.yml --once --dry-run`

Run the automations until stopped with Ctrl+C:

`abxr-cli automations run automations.yml`

Run scheduled automations from cron, for example every night at 2am:

`0 2 * * * abxr-cli automations run /path/to/nightly.yml --once`

The scheduler's environment needs `ABXR_API_TOKEN` set; in a CI system, store it as a secret.


## Error Handling

* If the API token is missing (not provided via --token or environment variables), the tool will print:

`API Token is required. Please set the ABXR_API_TOKEN environment variable or use the --token command line param`

## Development

Install the CLI in editable mode with the test dependencies, then run the tests:

```
pip install -e ".[test]"
pytest
pytest --cov=abxr --cov-report=term-missing   # with coverage, as CI runs it
```

* `tests/test_cli_commands.py` runs every CLI command end to end against a fake API (`tests/fake_api.py`) and states which API operations each must call. A new command needs a row there, and a test fails until it has one.
* Every request the CLI makes to `/api/v3` is checked against `tests/fixtures/v3_api_contract.json`, built from the public OpenAPI spec: the method and path must be a v3 operation, query parameters and body fields must be ones it accepts, and the fake API answers with the operation's documented status (so a `204` can't be parsed as JSON by mistake). `system_apps` uses the internal API, which the spec doesn't cover. Rebuild the contract after API changes with `python scripts/update_api_contract.py`.

CI (`.github/workflows/test.yml`) runs the tests on Python 3.9 to 3.12 and fails below 90% coverage. It also builds the package exactly as publishing does, checks every module is in the wheel, and tries the installed command. Publishing a version tag runs all of that first. `.github/workflows/api-contract.yml` rebuilds the contract from the live spec every Monday and checks the CLI against it.
