# XMR LLARP SNApp server

Hosts a website, or any TCP service, on a `.loki` address of the XMR LLARP network (a SNApp:
LLARP's hidden service). It's made for a VPS: one package, one systemd service, one command.

**It mines only while it has visitors, on at most 50 % of the server's CPU.** The first visitor's
traffic starts the miner; after 10 minutes without any (`idle_minutes`) it pauses. It mines Monero
through a service node's gateway, and the reward goes to the service nodes, not to you.

**The address stays online either way.** Unlike
[xmr-llarp-client](https://github.com/dwarner5522/xmr-llarp-client), the server needs no access
leases. Instead, the operators of one or more snodes let its ID in (`xmr-snapp id`), so you need a
snode of your own or an operator who trusts you.

> **Check your VPS provider's terms before you start.** Many forbid mining, or limit sustained CPU
> use on shared plans, and close accounts for it.

## Requirements

- Debian 12/13 or Ubuntu 22.04/24.04, amd64 or arm64, with `/dev/net/tun` and nftables.
- **At least 4 active snodes on the ledger.** LLARP stores each `.loki` address's descriptor on 4
  relays, so on a smaller network the server runs but nobody can open its address.
- **At least one snode that lets the server in, better two or more**, running an xmr-llarp-snode
  version with `lease-exempt`. If one goes away, the server moves to the next.
- **About 3 GB of free memory while mining** for RandomX's fast mode. With less, the server uses light
  mode, which is about 10x slower.
- No open ports on the public address: the server only makes outgoing connections.

## Install and set up

```sh
wget https://github.com/dwarner5522/xmr-llarp-snapp/releases/download/v0.1.0/xmr-llarp-snapp_0.1.0_amd64.deb   # or _arm64
sudo apt install ./xmr-llarp-snapp_0.1.0_amd64.deb
sudo xmr-snapp setup
sudo xmr-snapp status
```

`setup` explains the mining and asks for your agreement, a ledger node (`host:26667`), a bootstrap
file (from a snode: *Router → Download bootstrap file*, or `xmr-snode router bootstrap`) and the
snodes that let the server in. Nothing is mined before you agree. For scripts:

```sh
sudo xmr-snapp setup --ledger HOST:26667 --bootstrap snode.signed --edge NAME1.snode --edge NAME2.snode \
  --publish 80=127.0.0.1:8080 --agree-to-mine
```

It ends by printing the server's ID. **The server is offline until a snode in `edges` lets that ID
in.** On each of them:

```sh
sudo xmr-snode router exempt ID --note "my site"     # VPS package
xmr-snodectl leases exempt ID "my site"              # from source
```

or on the Umbrel app's page, *Mining gateway → Add a SNApp server*. `unexempt ID` takes it off again,
which drops its connections. An ID on the list gets full access through that snode without mining, so
add only servers you trust. It's the file `/var/lib/xmr-llarp-snapp/identity.key`: keep it private.

## Publish

```sh
sudo xmr-snapp publish 80=127.0.0.1:8080     # a program on this server
sudo xmr-snapp publish 80=/srv/www           # a folder of static files
sudo xmr-snapp publish 22=direct             # a program that already listens on all addresses
sudo xmr-snapp unpublish 22
```

Changes apply within seconds. Without `--publish`, setup serves `/var/lib/xmr-llarp-snapp/www` on
port 80. Folder listings and dotfiles are never served.

**Only published ports are reachable.** Without a filter, everything that listens on `0.0.0.0`
(SSH, databases) would be open to anyone with the address, unseen by the provider's firewall. So the
server puts its own nftables filter on the tunnel, and refuses to start if it can't. Installing the
package also lets the tunnel through ufw, firewalld or saved iptables rules; the filter still applies.

**Hiding where the server is:** make sure your website doesn't tell. A program bound to the public
address as well, its error pages, or links to your domain can. Bind it to `127.0.0.1`.
Forwarded connections reach your program from `127.0.0.1`.

## Mining

- **Starts** when a visitor sends anything to a published port. The first few minutes go to building
  the mining dataset, within the CPU limit too, so a short visit may end before any hashing.
- **Pauses** after `idle_minutes` (default 10) without traffic. The miner exits, which frees its memory.
- **Never affects the site.** If the gateway, the ledger node or the miner fails, `status` shows the
  problem and the site stays up.
- **No minimum hashrate**: that only matters for leases.

```sh
sudo xmr-snapp config idle_minutes 20 && sudo xmr-snapp restart
```

`cpu_percent` (default 50) is a share of all the server's CPU time, and a hard limit. The miner gets
the fewest threads that can use that share, and is paused many times a second whenever it's ahead of
it. So on a 1-CPU server it uses half of that CPU, not one whole thread. Router and website aren't
counted.

```sh
sudo xmr-snapp config cpu_percent 40 && sudo xmr-snapp restart
```

Huge pages make RandomX faster: `echo vm.nr_hugepages=1280 | sudo tee /etc/sysctl.d/60-hugepages.conf
&& sudo sysctl --system` sets 2.5 GB aside for them.

## The address

Its key is `/var/lib/xmr-llarp-snapp/snapp.key`. Lose it and the address is gone, so back it up:

```sh
sudo xmr-snapp key export snapp-backup.key
sudo xmr-snapp key import snapp-backup.key     # on a new server, before starting it
```

`apt purge` deletes the key; `apt remove` keeps it.

## When something fails

`xmr-snapp status` says what's wrong; `xmr-snapp logs [service|router|miner] [-f]` has the details.
The service restarts by itself after any failure of the router, and after 10 minutes without a way
into the network (`reconnect_minutes`).

## Limits

- When the snode it goes through fails, the address is offline until new paths are built through the
  next one. With only one in `edges`, it's offline until that one is back.
- TCP only. HTTPS isn't needed: LLARP encrypts the traffic up to the address itself.
- A visitor who keeps a connection open and talking keeps the miner running. So does a bot.

## Development

- `xmrclient/` is an exact copy of xmr-llarp-client's package (`./sync-client.sh`). The server's own
  code is in `xmrsnapp/`.
- `./build.sh` builds llarpd and the miner from the repositories next to this one; `Dockerfile`
  builds the package from pinned commits.
- `python3 -m unittest discover -s tests`
- `python3 tests/e2e/snapp_network.py [--relays 4]`: a visitor opens a hosted page on a private
  network (no root, about 8 minutes).

GPL-3.0-only, see [LICENSE](LICENSE).
