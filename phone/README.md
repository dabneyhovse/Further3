# Virtual phone for earthquake alerts

An Android emulator ("the phone") receives Google's real earthquake alerts. `quake_watch.py` reads the phone's
notifications over `adb` and Further3 announces each new alert with the text-to-speech voice. Like every
sound, announcements never play during quiet hours.

**Not verified:** whether Google delivers Earthquake Alerts to an emulator at all. Nothing here makes an alert
happen, so the first real test is waiting for one. Do not rely on this for safety.

## Set up (on the machine that runs Further3)

1. `./setup.sh` — installs Java and the Android tools, asks you to accept the Android SDK licences, downloads the
   Google Play system image (about 2 GB) and creates the phone `quake`.
2. `./run.sh` — boots it in a window and sets its location to Caltech (`QUAKE_LATITUDE` / `QUAKE_LONGITUDE`
   override that).
3. On the phone: sign in to a throwaway Google account, open the Play Store and let Google Play services and Google
   Play Store update, then turn on Settings > Location (on) and Settings > Safety & emergency > Earthquake alerts.
   The emulator's own settings will say where Earthquake alerts are.
4. Stop it and run `./run.sh --headless` from now on (no window, no sound).

## Turn the watcher on

In `store/admin_settings.json` (stop the service first, the file is rewritten while it runs), set:

- `"quake_watch_enabled": true`
- `"quake_adb_path"`: the absolute path of adb, e.g. `/home/comptroller/Android/Sdk/platform-tools/adb`
  (`~` is not expanded)
- `"quake_packages"`: the apps whose notifications count as alerts. Default is `com.google.android.gms`. To also use
  MyShake, install it on the phone and add its package name (`adb shell pm list packages | grep -i shake`).

If other phones or emulators are connected to the same machine, `quake_adb_serial` (default `emulator-5554`) picks
the right one.

The emulator can crash occasionally (one segfault in four test boots), so run it as a service that restarts:

```ini
# ~/.config/systemd/user/quake-phone.service
[Service]
ExecStart=/home/comptroller/Further3/phone/run.sh --headless
Restart=on-failure
RestartSec=10
[Install]
WantedBy=default.target
```

## Testing the pipe without waiting for an earthquake

With the phone running and `quake_packages` set to include `com.android.shell`:

```
adb -s emulator-5554 shell "cmd notification post -t 'Earthquake alert' test 'Strong shaking expected'"
```

The bot should say it, unless it is quiet hours. Remove `com.android.shell` again afterwards.
