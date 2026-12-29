# MDtronix Link for Home Assistant

One integration for everything MDtronix in Home Assistant:

- **Remote access** to your Home Assistant through the MDtronix relay, with no port forwarding.
- **Google Home and Alexa** for the devices you choose.
- **MDtronix devices** on your Wi-Fi, found automatically. The first is the **FloX water tank controller**.

MDtronix Link replaces **MDtronix Cloud** and **MDtronix Smart Nivas**.

## Install

1. In HACS, add this repository as a custom repository (category: Integration).
2. Install **MDtronix Link**, then restart Home Assistant.
3. **Settings → Devices & services → Add integration → MDtronix Link**, and choose:
   - **MDtronix account** to sign in for remote access and voice. Create the account at
     [relay.mdtronix.online/register](https://relay.mdtronix.online/register) first and wait for MDtronix to approve it.
   - **MDtronix device** to add a device by its IP address. Devices on your network normally show up on
     their own under **Discovered**; select **Add**.

## Upgrading from MDtronix Cloud or MDtronix Smart Nivas

Install MDtronix Link and restart Home Assistant. On its first start it takes over your existing entries:

- The MDtronix Cloud sign-in moves over with the same token, so your public address stays the same and you
  don't sign in again. The voice PIN and the devices chosen for Google Home and Alexa carry over.
- Each Smart Nivas FloX moves over with its key and tank size.
- Entity ids, names, areas and dashboards stay as they were. The old entries are removed.

Then delete the old integrations: in HACS, remove **MDtronix Cloud** and **MDtronix Smart Nivas** (or delete
`custom_components/mdtronix_cloud` and `custom_components/mdtronix_nivas`), and restart once more. Until then
the old entries stay disabled, so the old integration can't start a second tunnel.

Remote access drops for a few seconds while Home Assistant restarts and the tunnel reconnects.

## FloX water tank controller

Needs FloX firmware 1.1.12 or newer, set up in the MDtronix app as **MDtronix Smart Nivas**, on the same
network as Home Assistant. In that mode the FloX doesn't connect to the MDtronix cloud.

**Pairing:** in the first 10 minutes after the FloX joins your Wi-Fi from a setup, Home Assistant collects
its key by itself. After that, Home Assistant asks for the key: open the unit in the MDtronix app to see its
**Smart Nivas key**.

| Type | Entities |
|---|---|
| Sensors | Level; current run; pump time today, yesterday and in total; tank used today and yesterday; last pump change and its time; while the pump runs, when it's expected to stop, why, and the fill rate; status |
| Diagnostic sensors | Sensor distance; starter type (Direct or DOL, set on the unit); tank height; last restart and its reason; filtered sensor distance and free memory (off by default) |
| Sensors with a tank size set | Water in tank; water used today and yesterday; water used in total (works with the Energy dashboard's water consumption) |
| Binary sensors | Pump running; level sensor fault; level sensor blocked; dry run; Auto paused; quiet hours; waiting for quiet hours to end |
| Switches | Pump; Auto; dry-run protection; quiet hours mode |
| Numbers | Start level; stop level; maximum run time; dry-run check interval; full and empty tank distance (calibration) |
| Buttons | Clear dry run; restart; clear pump history and set up Wi-Fi again (both off by default) |
| Update | Firmware: the newest signed FloX build from the MDtronix firmware catalog, with release notes. **Install** sends it to the FloX over your Wi-Fi; it restarts on it in about a minute (the pump stops meanwhile) and keeps its settings |

Enter the tank's size in litres under the FloX's **Configure** to get the litre sensors. Home Assistant gives
the FloX the time each time it connects, so quiet hours and daily figures work even without internet.

## Alerts to the Smart Nivas app

Phones with the Smart Nivas app can ask for alerts that also arrive while the app is closed: smoke, gas and
carbon monoxide, water leaks, an alarm that goes off, faults of a FloX, and the doorbell. MDtronix Link watches
all sensors of those kinds by itself, so no automation is needed. Each phone chooses its kinds in the app.

The text of an alert goes through the MDtronix relay and Google (Firebase Cloud Messaging) to the phone. The
relay doesn't keep it. Automations can use the phone's own `notify.mobile_app_...` action as well.

## How it's built

```
custom_components/mdtronix_link/
  __init__.py        one domain, two kinds of entry: the account, and one entry per device
  account.py         the account: tunnel, voice, repair checks
  remote/            the tunnel client, Google Home and Alexa, the MDtronix Voice page
  device.py          a device entry: opens its live link through its driver
  devices/link.py    the MDtronix local protocol (no Home Assistant imports)
  devices/__init__.py  DeviceDriver and the driver registry
  devices/wtlc.py    the FloX driver: its sensors, switches, numbers and buttons
  descriptions.py    what a driver declares for each entity
  sensor.py ...      generic platforms that build entities from a driver's descriptions
  alerts.py          alerts to the Smart Nivas app on phones
  migrate.py         takes over MDtronix Cloud and Smart Nivas entries
```

### Adding a new MDtronix device

1. Make the firmware speak the MDtronix local protocol (see the top of `devices/link.py`): announce
   `_mdtronix._tcp` over mDNS with TXT `sn` and `type=<your type>`, serve `GET /api/device` and
   `POST /api/nivas/pair` on port 80, and the WebSocket (key auth, JSON snapshots with `fw`, text commands)
   on port 81.
2. Add `devices/<your type>.py` with a `DeviceDriver` listing its entities, like `devices/wtlc.py`, and
   import it at the bottom of `devices/__init__.py`.
3. Add the entities' names to `strings.json` and `translations/en.json`, and icons to `icons.json`.

Discovery, pairing, reconnects, the device page, options and the entity platforms come from the shared code.

## Development

Home Assistant's test harness runs on Linux (WSL works):

```
pip install pytest-homeassistant-custom-component PyTurboJPEG==1.8.3
pytest                                              # tests/ha: flows, entities, migration, voice page
python -m unittest discover -s tests -p "test_tunnel_*.py"   # the tunnel client on its own
```

`tests/ha/fake_unit.py` stands in for a FloX over real sockets.
