# Changelog

All notable changes to this app are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the app uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.6.2] - 2026-12-22

### Fixed

- A damaged list of the known sensors (`/data/sensors.json`) no longer keeps the bridge from starting: it is moved to `sensors.json.broken` with a warning in the log, and the bridge writes a new one. Only a sensor removed from Protect while the app was not running then keeps its entities; delete its device in Home Assistant

## [2.6.1] - 2026-12-21

### Changed

- Base image `base-python` 3.15-alpine3.24-2026.11.1 (bashio 0.20.0); idna 3.22 and multidict 7.3.0
- The MQTT port option says its defaults; the documentation explains the app's rights, the matching with UniFi Protect devices, new sensors, the retry after a refused login and two more MQTT error messages

## [2.6.0] - 2026-12-02

### Changed

- Requires Home Assistant 2026.12 or later

## [2.5.4] - 2026-11-29

### Fixed

- A console restarting, e.g. for an update, no longer logs an error with a traceback: while it starts, Protect may answer with a page instead of data, which now counts as not reachable yet, like an HTTP 502

### Changed

- After the console was out of reach, the bridge tries again every minute instead of every 5 minutes, so the readings are back within a minute of the console's restart. A refused login still waits 5 minutes before the next one

## [2.5.3] - 2026-11-14

### Changed

- Home Assistant pulls the app's image from the GitHub Container Registry (`ghcr.io/n-schilling/{arch}-upaq-mqtt`) instead of building it on your machine: installing and updating are faster, and a backup of the app no longer contains the image (about 61 MB), only its data. The release workflow builds the image for both architectures and pushes it before it tags the version. Restoring a backup pulls the image of the backed-up version, so it needs the registry

## [2.5.2] - 2026-11-11

### Changed

- Python 3.15 base image (home-assistant/base-python 3.15-alpine3.24)
- paho-mqtt 2.2.0

## [2.5.1] - 2026-11-11

### Security

- The bridge no longer runs as root, but as a user of its own, to which the app hands its data folder on start
- A narrower AppArmor profile: only the capabilities, networks, programs and paths the app uses, tested on a real installation

### Changed

- A CA file for `mqtt_ca` must be readable for everyone (`644`, as certificates usually are)

## [2.5.0] - 2026-11-10

### Added

- Options `mqtt_tls` and `mqtt_ca` for a broker set with `mqtt_host`: the connection is encrypted, and the broker's certificate must chain to the CA file named in `mqtt_ca` (in Home Assistant's `ssl` folder, which the app now reads) or to a public CA, and name the broker's host. The port then defaults to 8883
- With a broker that the Supervisor reports with TLS, the bridge connects with TLS and checks the broker's certificate and name
- Requires Home Assistant 2026.11 or later

### Changed

- Commands from Home Assistant wait in a queue and go to Protect one at a time, at most one per second; a newer value for the same control replaces one still waiting, and at most 64 commands wait. Reading MQTT no longer waits for Protect
- Retained commands on the `/set` topics are ignored, so a command left on the broker is not applied at every start
- After sensors are added to or removed from Protect, the bridge reads the sensor list again with its session after 5 seconds instead of logging in again at once; sensors of other types no longer cause this
- Logins and requests to Protect follow no redirects, so the password goes to the console only
- The certificate pinned on first use is logged as a warning that asks you to compare it with the one your browser shows
- The devices in Home Assistant link to the app under **Settings → Apps**
- Every Python package in the image, including the indirect ones, is pinned with its hashes, and the base image with its digest (`base-python` 3.14-alpine3.24-2026.11.0)
- Documentation for Home Assistant 2026.11, with diagrams

### Fixed

- A console that accepts the connection but does not answer within 30 seconds (e.g. during a UniFi OS update) stopped the app for good; it is now an unreachable console, retried with the usual delays. Any other unexpected error while following Protect is logged and retried as well
- A full or read-only disk while saving the pinned certificate stopped the app; the pin is now kept in memory and the log says so
- A reading held back by `min_interval` came back as a retained value after its sensor was removed from Protect
- A reading held back while the bridge waited for another one could go out up to `min_interval` late
- Entities removed from a sensor (controls switched off, a safe zone deleted) left their last states retained on the broker
- With a discovery prefix containing `/`, entities announced one by one before 2.1.0 were not handed over or removed

## [2.4.7] - 2026-10-27

### Changed

- aiohttp 3.14.5 (was 3.14.4)

## [2.4.6] - 2026-10-19

### Fixed

- Logging in to Protect again no longer fails with `login refused (403)` while user and password are right. The bridge sent the cookie of its earlier session along, which UniFi OS refuses; this happened whenever the bridge had to log in again without restarting, for example after the MQTT broker restarted, and lasted until the app was restarted
- When the bridge cannot log in to Protect after reconnecting to the MQTT broker, the sensors now become unavailable. Before, they kept showing their last readings as if they were current

## [2.4.5] - 2026-10-11

### Changed

- The base image is set in the Dockerfile only (multi-arch `base-python:3.14-alpine3.24`, unchanged contents); the deprecated `build.yaml` is gone, so the Supervisor no longer warns about it when building the app

## [2.4.4] - 2026-10-09

### Changed

- Base image `base-python` 3.14 on Alpine 3.24 (was Alpine 3.23)

## [2.4.3] - 2026-10-09

### Changed

- The log no longer starts with s6-overlay's warning that user bundles in `s6-rc.d` are deprecated; the service is now registered in `user-bundles.d`
- s6-overlay logs only warnings and errors, so the start and stop of the app no longer fill the log with `s6-rc: info` lines

## [2.4.2] - 2026-10-09

### Fixed

- The app no longer crashes and restarts every hour or two. A held reading that changed again while the bridge was sending another one made it stop with a `KeyError`; the *Protect connection* and all sensors went unavailable for about four seconds each time

## [2.4.1] - 2026-10-08

### Changed

- *Protect connection* turns off only while Protect cannot be reached. Before, every start of the app turned it off for a few seconds until the login, and a refused login or a certificate mismatch turned it off too

## 2.4.0 - 2026-10-08

### Added

- Option `certificate_check` with `pin` (default), `accept_any` and `public_ca`. `pin` trusts the console's certificate seen at the first connection and from then on only that one, so the Protect password is protected without copying a fingerprint from the log
- On a certificate mismatch the app logs `configured fingerprint: … found fingerprint: …` and stops; an admin copies the found one into `certificate_fingerprint`
- Bridge device *UP-AirQuality MQTT Bridge* with *Protect connection* (connectivity), for automations that warn when Protect is out of reach
- Documentation: the three checks side by side, why there is no plain HTTP

### Changed

- `protect_host` takes what people type: a name, an IP address, a URL with scheme and path, a port, IPv6; before, `https://…` made the bridge build a broken address
- Without a fingerprint set, existing installations now pin the console's certificate at the first start of 2.4.0 instead of accepting any; choose `accept_any` to keep the old behaviour
- `certificate_fingerprint` is optional and pins its fingerprint whatever `certificate_check` says
- `verify_ssl` is replaced by `certificate_check`; `true` still means `public_ca`

### Fixed

- `public_ca` with an IP address and a certificate no public CA vouches for end in a message that says what to change instead of a TLS error

## 2.3.1 - 2026-10-07

### Fixed

- A reading switched off under *Events to Capture* turns unknown at once; before, it kept its last value. Its *Outside Safe Zone* turns unknown as well
- *Vape Detected* turns unknown, not on, while vape is switched off in Protect

## 2.3.0 - 2026-10-07

### Added

- *Vape Detected*: on when Protect rates the vape index anything but `safe`
- *Reading* Outside Safe Zone: for every reading with a safe zone set in Protect, on while the reading is outside of it; sent at once, regardless of `min_interval`. Zones added or removed in Protect add or remove the sensor
- With `enable_controls`: the *Events to Capture* switch per reading and the vape sensitivity

## 2.2.0 - 2026-10-07

### Added

- NOx index thresholds, and any further threshold a sensor offers

### Changed

- The threshold controls follow what each sensor reports in Protect instead of a fixed list; their ranges are the measurement ranges of Ubiquiti's data sheet

### Removed

- Duplicate definitions and an unused function in the Protect client

## 2.1.0 - 2026-10-07

### Changed

- Device based MQTT discovery: one retained message per sensor announces it with all its entities. The entities announced one by one before are handed over with their entity IDs and history, and their old topics are removed
- Switched-off controls are removed through the device message
- `log_level` offers `info`, `warning` or `error`, like the other apps

### Removed

- `log_level: debug`; set `info` if you used it

## 2.0.1 - 2026-10-07

### Fixed

- The log shows the console's certificate fingerprint to pin; 2.0.0 could not read it

## 2.0.0 - 2026-10-07

A bridge of its own replaces the UPAQ-MQTT bridge. Entity IDs, unique IDs and history carry over.

**Breaking: option names changed.** Re-enter the Protect host, user and password after the update: `PROTECT_HOST` → `protect_host`, `PROTECT_USER` → `protect_username`, `PROTECT_PASS` → `protect_password`, `ENABLE_CONTROLS` → `enable_controls`, `MIN_PUBLISH_INTERVAL` → `min_interval`, `DISCOVERY_PREFIX` → `discovery_prefix`, `DEBUG_LOG` → `log_level`. The MQTT broker now comes from the Supervisor; `mqtt_*` options are only needed for another broker.

### Added

- Option `certificate_fingerprint` pins the console's certificate; the log shows the fingerprint to use
- A sensor's entities turn unavailable when it disconnects from Protect or Protect is out of reach
- Sensors added in Protect show up without a restart; removed sensors and switched-off controls are removed from Home Assistant
- Renaming a sensor in Protect renames its device
- Icon, logo, German translation of the options
- Documentation: user setup, certificate pinning, example automation, troubleshooting, known limitations, removing the app

### Changed

- Each reading has its own retained state topic and is only sent when it changed; before, every update sent all readings of a sensor, about once a second
- `min_interval` applies per reading and always sends the latest value
- Threshold controls are disabled by default
- The bridge is built from this repository; nothing is downloaded at build time
- Home Assistant base image with s6

### Security

- AppArmor profile

## 1.1.0 - 2026-10-06

### Added

- amd64 support
- Documentation

### Changed

- bridge.py downloaded at build time, pinned to commit dc605c2 and checked against its hash, instead of being part of the repository
- No defaults for hosts and credentials; MQTT_HOST defaults to the Mosquitto broker app
- ENABLE_CONTROLS off by default
- English texts throughout

## 1.0.3 - 2026-10-06

### Added

- First version in this repository

[2.4.2]: https://github.com/n-schilling/ha-app-upaq-mqtt/releases/tag/v2.4.2
[2.4.1]: https://github.com/n-schilling/ha-app-upaq-mqtt/releases/tag/v2.4.1
