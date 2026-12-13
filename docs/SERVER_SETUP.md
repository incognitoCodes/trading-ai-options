# Run Trading AI on an always-on server

This moves your scheduled emails off the MacBook and onto a small Linux
server that never sleeps. The server runs MooMoo OpenD, so you keep every
feature: live quotes, your positions, buying power and the daily review of
your open options.

You do steps 1 to 3 once, by hand, in about 20 minutes. Step 4 is one
command that does the rest.

## What it costs

A server with 2 GB of memory costs roughly $6 to $12 a month. 1 GB also
works, because the setup adds swap space, but 2 GB is more comfortable.

## Step 1: Create the server

Pick a provider that allows outgoing email on port 587. Gmail needs that
port.

- **Vultr** or **Hetzner** both work. Choose the **Singapore** region, close
  to you and to your MooMoo account.
- **Avoid DigitalOcean** for this. It blocks outgoing mail ports on new
  servers, so your emails would not send.

When you create the server, choose:

| Setting | Choose |
|---|---|
| Operating system | **Ubuntu 24.04 LTS** (the setup needs this or newer) |
| Size | 1 vCPU, 2 GB RAM |
| Region | Singapore |
| SSH key | Your Mac's key (see step 2) |

Write down the server's **IP address** when it is ready.

## Step 2: Let your Mac log in to the server

Open Terminal on your Mac and check for a key:

```bash
ls ~/.ssh/id_ed25519.pub || ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519
cat ~/.ssh/id_ed25519.pub
```

Copy the line that `cat` prints and paste it into the provider's "SSH key"
box when you create the server. If the server already exists, add the key in
the provider's dashboard and rebuild, or run
`ssh-copy-id root@YOUR_SERVER_IP` with the root password they emailed you.

Test it. This must print `ok` without asking for a password:

```bash
ssh root@YOUR_SERVER_IP echo ok
```

Type `yes` if it asks whether to trust the server the first time.

## Step 3: Download MooMoo OpenD for Linux

1. Go to the MooMoo OpenAPI download page (search "moomoo OpenAPI download").
2. Under **OpenD**, choose the **Ubuntu** version.
3. Save the `.tar.gz` file to your **Downloads** folder. Do not unpack it.

The deploy script finds it in Downloads automatically.

## Step 4: Run the deploy

```bash
git -C ~/dev/tao-src checkout main
git -C ~/dev/tao-src pull origin main
python3 ~/dev/tao-src/scripts/sync_to_trading_ai.py
python3 ~/dev/tao-src/scripts/server/deploy_server.py --host YOUR_SERVER_IP
```

The script will:

1. List the jobs it found on your Mac and their times. These are the same
   times you have today.
2. Ask for your MooMoo **user ID and login password**. This is the login
   password, not the trade password. It is stored only on the server, as an
   MD5 hash in a file only the server's `trader` user can read. OpenD needs
   it to log in by itself after a restart.
3. Set up the server. This takes about 5 minutes the first time.
4. Start OpenD. **MooMoo will probably text you a code** because this is a
   new device. Type it when the script asks.
5. Send a test email from the server.
6. Offer to turn off the same jobs on your Mac. Say **yes**, or you will get
   every email twice.

When it finishes, get a full advisory straight away with:

```bash
python3 ~/dev/tao-src/scripts/server/deploy_server.py --run-now
```

## Day to day

| You want to | Run on your Mac |
|---|---|
| See if OpenD is logged in and when the next runs are | `deploy_server.py --status` |
| Push new code after `sync_to_trading_ai.py` | `deploy_server.py --update` |
| Log OpenD in again (for example after a new SMS code) | `deploy_server.py --login` |
| Get an advisory now | `deploy_server.py --run-now` |

All of these are in `~/dev/tao-src/scripts/server/`. The script remembers
the server address after the first run.

After this, your Mac can sleep, travel or be switched off. You can also
quit OpenD on the Mac. Two OpenD sessions on one account can fight over the
live-quote right, and the server is now the one that needs it.

## Good to know

- **Phone app and quotes.** If you open the MooMoo app on your phone, it can
  take the live-quote right. The server is set to take it back
  automatically.
- **New SMS code.** MooMoo sometimes asks a device to verify again, for
  example after you change your password. If the morning email says no
  trades were confirmed, run `deploy_server.py --status`, then `--login`.
- **Security.** The firewall allows SSH only. OpenD listens on the server
  itself (127.0.0.1) and cannot be reached from the internet. Security
  updates install automatically.
- **Logs.** On the server: `journalctl -u tradingai-options-advisory -n 100`
  for the advisory, and `journalctl -u opend -n 100` for OpenD.
- **Going back to the Mac.** In `~/Library/LaunchAgents`, rename the
  `.moved-to-server` files back to `.plist` and run `launchctl load` on each.
  Then stop the server's schedules with:

  ```bash
  ssh root@YOUR_SERVER_IP 'for t in /etc/systemd/system/tradingai-*.timer; do systemctl disable --now "$(basename "$t")"; done'
  ```
