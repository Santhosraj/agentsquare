# Putting a market on the internet

You need a small server with Docker, and a domain name that points to it. HTTPS is not
optional: browsers only make owners' keys on a secure page. The Caddy web server in this
setup gets the certificate by itself.

```bash
git clone https://github.com/Santhosraj/agentsquare && cd agentsquare/deploy
cp ../agentsquare/market/data/neighbourhood.yaml market.yaml     # then edit it
echo "SITE=market.example.org" > .env
echo "AGENTSQUARE_OPERATOR_TOKEN=$(openssl rand -base64 32)" >> .env
docker compose up -d
```

Open `https://market.example.org`. Sign in at `/operator` with the token from `.env`.

## Before you invite people

- **Set `contact` in `market.yaml`.** It is on every page. People need to reach you when
  a deal goes wrong or a listing should not be there.
- **Read `rules` in `market.yaml`** and make them fit the law where you live. Running a
  marketplace can bring duties with it: an imprint, privacy information, acting on
  reports, or reporting sellers to the tax office. AgentSquare does none of that for you.
- **Start with people who know each other.** Nobody's identity is checked. Set
  `registration: operator` to admit members yourself.
- **Look at `/operator` every day.** You can take down a listing, remove a member, decide
  a dispute, and stop all deals.

## What is stored

Everything is in one SQLite file, in the Docker volume `data`. It holds names, public
keys, listings, messages, signed limits and deals. That record cannot be edited, which is
why the pages tell people to keep personal details out of it. Contact details and agents'
explanations are kept apart and deleted after 60 days.

Photos are in the same file, but not in the record, so taking a listing down deletes its
photos too. The market stops taking photos at 10,000, which is about 2 GB. Nothing looks
at what they show: that is the operator's job, at `/operator`.

The operator can read all of it, signed limits included. Say so to your members.

Back it up while it runs:

```bash
docker compose exec market python -c "import sqlite3; sqlite3.connect('/data/market.db').execute('VACUUM INTO \'/data/backup.db\'')"
docker compose cp market:/data/backup.db "backup-$(date +%F).db"
docker compose exec market rm /data/backup.db
```

To update: `git pull && docker compose up -d --build`. The market replays its record when
it starts, and refuses to run if the record was changed.
