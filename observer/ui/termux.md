# Viewing the observer on a phone (Termux + Tailscale + SSH tunnel)

The observer **binds only to `127.0.0.1` and has no authentication**, so do not open it to the network; use an SSH tunnel to connect the phone's
`127.0.0.1:8765` to `127.0.0.1:8765` on the machine running the observer. SSH handles authentication.

This example assumes Tailscale, the observer, and the SSH server all run in WSL. Replace the example host, port, and user with your own.

## First look up three values (in WSL)

```bash
tailscale ip -4                          # this machine's tailnet address
grep -i '^Port' /etc/ssh/sshd_config     # sshd's port, e.g. 2222 (remember it if it is not 22)
whoami                                   # SSH user name, e.g. user
curl -fsS http://127.0.0.1:8765/api/tree >/dev/null && echo "observer is running"
```

If the observer is not running, start it first:

```bash
serve.py    # installed by init.py; leave this terminal open
```

## On the phone (Termux)

**1. Install openssh and generate a key pair** (Termux cannot use the key inside JuiceSSH, so make its own pair)

```sh
pkg install -y openssh
ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519           # skip if you already have one
cat ~/.ssh/id_ed25519.pub                            # copy this line
```

**2. Add that public key line to WSL's `~/.ssh/authorized_keys`** (run in WSL)

```bash
mkdir -p -m 700 ~/.ssh
echo 'ssh-ed25519 AAAA… (the line just copied)' >> ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
```

**3. Create `~/.ssh/config`** (in Termux: `nano ~/.ssh/config`)

```sshconfig
Host obs
    HostName your-host           # your tailscale ip (a MagicDNS name works too)
    Port 2222                    # sshd's port
    User user                    # your user name
    IdentityFile ~/.ssh/id_ed25519
    IdentitiesOnly yes
    LocalForward 127.0.0.1:8765 127.0.0.1:8765   # the phone's 8765 → WSL's 8765 (the observer)
    ExitOnForwardFailure yes           # exit right away if the forward fails (so the script reconnects)
    ServerAliveInterval 30
    ServerAliveCountMax 3
```

Try connecting once: `ssh obs` (opens a shell, with the forward in place). Ctrl+D disconnects.

**4. A one-tap script** `~/obs.sh` (forward only, no shell, reconnects automatically)

```sh
cat > ~/obs.sh <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
# View the observer on the phone: tunnel local 8765 to the observer in WSL. Requires Host obs in ~/.ssh/config.
termux-wake-lock 2>/dev/null || true          # keep the system from killing it in the background (skipped without termux-api)
echo "Open in the phone browser: http://127.0.0.1:8765/     (Ctrl+C disconnects)"
while :; do
  ssh -N obs && break                          # -N: forward only, no remote command
  echo "Tunnel dropped, reconnecting in 3 seconds…"; sleep 3
done
EOF
chmod +x ~/obs.sh
```

**5. Use it**

```sh
~/obs.sh            # leave it running; open http://127.0.0.1:8765/ in the phone browser
```

`termux-wake-lock` only works with `termux-api` installed: `pkg install -y termux-api`;
for extra safety, lock the session from Termux's pull-down notification (Acquire wakelock).

## Troubleshooting

| Symptom | Most likely |
|---|---|
| `Permission denied (publickey)` | The public key from step 2 was not added, or `IdentityFile` points at the wrong file |
| `connect to host … port 2222: Connection refused` | WSL is not running / sshd is not running (`systemctl status ssh`) |
| `bind: Address already in use` | Another app on the phone holds 8765 (change the first port in LocalForward and the phone browser URL) |
| Tunnel up, browser cannot open it | The observer is not running (`curl localhost:8765/api/tree`) or uses the wrong home |
| Drops after a while | Termux was put to sleep by the system: install `termux-api` + wakelock, or allow Termux in the background in battery settings |
| The phone is not on the tailnet | Tailscale on the phone is not logged in / offline (check it in `tailscale status`) |
