# Switch profiles with Feral gamemode

Users in the `aiocool` group can talk to the daemon directly. Add to `/etc/gamemode.ini`
(or `~/.config/gamemode.ini`):

```ini
[custom]
start=aiocool profile gaming
end=aiocool profile normal
```

Then start games with `gamemoderun %command%` (Steam launch options).

If the gamemode process was started before you joined the `aiocool` group, log out and back in
first, or call it through a sudoers rule instead: `sudo -n /usr/local/bin/aiocool profile gaming`.
