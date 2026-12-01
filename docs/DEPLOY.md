# Optional: deploy on Oracle Cloud Always Free

The default setup runs on GitHub Actions (docs/SETUP.md, section 0) and needs no server.
Use this instead only if you want Telegram buttons to answer instantly.

About 30 minutes. Cost: £0.

## 1. Server

1. **(you)** Create an Oracle Cloud account (a card is asked for identity checks; Always Free resources are not charged).
   Home region: UK South (London) if available, else any EU region
2. **(you)** Compute > Instances > Create: image Ubuntu 24.04, shape `VM.Standard.A1.Flex` (Ampere),
   1 OCPU and 6 GB memory is plenty. Add your SSH public key
3. No inbound ports are needed besides SSH: the bot polls Telegram, nothing listens

**Idle reclaim.** Oracle may reclaim an Always Free instance that stays under 20% CPU, network
and memory for 7 days. This service is light, so either upgrade the account to Pay As You Go
(Always Free resources stay free; set a budget alert of £1) or accept the risk: backups make a
rebuild a 15-minute job.

## 2. Install

```bash
ssh ubuntu@<server-ip>
sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2 git
sudo usermod -aG docker ubuntu && newgrp docker
git clone https://github.com/obildstein69/flat-hunting-agent.git && cd flat-hunting-agent
cp .env.example .env && nano .env          # secrets from docs/SETUP.md
docker compose build
docker compose run --rm flathunt flathunt init-db
docker compose run --rm flathunt flathunt fetch-geodata   # precise Tube tunnels and main roads (writes config/geodata)
docker compose run --rm flathunt flathunt test-telegram
docker compose up -d
docker compose logs -f
```

`fetch-geodata` writes into `config/`, which the service mounts read-only: run it before
`up`, or with `docker compose run --rm -v ./config:/app/config flathunt flathunt fetch-geodata`.

## 3. Backups

```bash
crontab -e
30 3 * * * cd /home/ubuntu/flat-hunting-agent && ./scripts/backup.sh >> data/backup.log 2>&1
```

Optional off-server copy: create a separate **private** repository for backups, clone it to
`~/flathunt-backups` with a deploy key, and add `BACKUP_GIT_DIR=/home/ubuntu/flathunt-backups`
to the crontab line.

## 4. Updating

```bash
git pull && docker compose build && docker compose up -d
```

## 5. Health

- The 12:00 digest always arrives, even with no new flats; a missing digest means the server is down
- Sources failing 3 times in a row are listed in the digest
- `docker compose exec flathunt flathunt stats`
