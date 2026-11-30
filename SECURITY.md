# Security

## What this project exposes

- **ssh as root** on the clock, with the key you put in the Alpine image. Keep password login off.
- **An HTTP API on port 8787** (see [docs/API.md](docs/API.md)). It refuses requests from
  non-private addresses and needs a bearer token stored on the clock in
  `/data/strawberry/api_token`. It is plain HTTP, so anyone on your LAN who can sniff traffic can
  read the token and the ask log. Do not forward the port to the internet.
- **An mDNS responder** that answers `strawberry.local` with the clock's address.
- **The ask log and question audio** in `/data/strawberry/asks/`: recordings of a child. Retention
  is set in `config.json` under `api`; `save_clips: false` turns recording off.
- **Your rough location, if you leave it unset.** With `location.lat` and `location.lon` null in
  `config.json`, `weblookup.py` asks free IP geolocation services (ip-api.com over plain HTTP,
  then ipapi.co, then ipwho.is) where the clock is, which sends them your home IP address. The
  answer is cached for a day. Set `lat` and `lon` to stop these requests.
- **API keys** in `/data/strawberry/config.json` on the clock and `clock/config.json` on your
  computer. Both are excluded from git by `.gitignore`. The Cloudflare Workers hold their own
  secrets; the clock only has a URL and a shared secret for each.

The root filesystem image you build during install contains your Wi-Fi password and ssh public
key. Do not publish it.

## Reporting a vulnerability

Please do not open a public issue for a security problem. Use GitHub's private vulnerability
reporting on this repository ("Security" tab, "Report a vulnerability"). Include what you found,
how to reproduce it and what an attacker could do with it. You should get an answer within two
weeks. This is a hobby project with no bounty.

## If you leaked a key

Rotate it at the provider first, then remove it from history. Deleting the file in a new commit
is not enough once it has been pushed.
