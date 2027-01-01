### Removed — `selfstart-snapshot.sh`, the count of bots that started by themselves after a boot (#4309)

The script took every boot for the start of a new transcript. A bot now continues its retained session after a boot and keeps writing the same file, so the script counted no bot as started by itself. The script, its tests and their fixture are removed. `claudlobby event list --type bot_session_started` shows what started each session, with `cause` `boot` for the first start after a reboot.

`boot-capture.sh` ran the script and passed its answer on. Three fields leave its events for that: `class` and `class_why` leave `boot_capture`, and `snapshot_rc` leaves both `boot_capture` and `boot_capture_summary`. The facts that the recorder reads itself stay as they are. A boot that closed under an older version and wasn't sent yet is still sent, without the three fields.

`boot_start_class` in `lib-common.sh` had no other caller and is removed too.
