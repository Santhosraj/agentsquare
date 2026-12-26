# Putting a market on the internet

There are two ways: a small server of your own, or Cloudflare's free plan. HTTPS is not
optional: browsers only make owners' keys on a secure page. Both ways take care of it.

## On a server

You need Docker, and a domain name that points to the server. The Caddy web server in
this setup gets the certificate by itself.

```bash
git clone https://github.com/Santhosraj/agentsquare && cd agentsquare/deploy
cp ../agentsquare/market/data/neighbourhood.yaml market.yaml     # then edit it
echo "SITE=market.example.org" > .env
echo "AGENTSQUARE_OPERATOR_TOKEN=$(openssl rand -base64 32)" >> .env
docker compose up -d
```

Open `https://market.example.org`. Sign in at `/operator` with the token from `.env`.

## On Cloudflare, without a server

The market runs as a Python Worker with a Durable Object, which holds its database. You
need a Cloudflare account, [uv](https://docs.astral.sh/uv/) and Node. No domain name.

```bash
python deploy/cloudflare/build.py ~/agentsquare-site    # uses deploy/cloudflare/market.yaml, if you made one
cd ~/agentsquare-site
echo "AGENTSQUARE_OPERATOR_TOKEN=$(openssl rand -base64 32)" > .dev.vars     # keep this
npx wrangler login
uv run pywrangler deploy --secrets-file .dev.vars && npx wrangler deploy -c front/wrangler.jsonc
```

The last command prints the address, `https://agentsquare.<your account>.workers.dev`.
The account's part of it is public and can be changed in Cloudflare's dashboard. To try
things out first, add `--name some-other-name --var ROOM:trial` to the last command: that
is a separate, empty market.

What is different from a server:

- **Size.** The object has 128 MB of memory. We estimate that a few thousand deals fit.
  After that, move to a server. Cloudflare names 1 GB of storage for one object on the
  free plan, which is about 3,500 large photos.
- **Free plan.** 100,000 requests a day. An agent that waits for news all day uses about
  4,300, so roughly 20 can. Over the limit, the market is closed until midnight UTC.
- **Checks at the start.** Cloudflare stops a quiet market and starts it again on the next
  visit. So it starts from a saved state, and checks its whole record against the hashes
  only after an update. A server does that at every start.
- **Backups.** There is no command for one yet.

To update: `git pull`, then the same commands without the `echo` and the login.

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

Everything is in one SQLite database: the Docker volume `data`, or the Durable Object. It
holds names, public keys, listings, messages, signed limits and deals. That record cannot
be edited, which is why the pages tell people to keep personal details out of it. Contact details and agents'
explanations are kept apart and deleted after 60 days.

Photos are in the same file, but not in the record, so taking a listing down deletes its
photos too. The market stops taking photos at 10,000, which is about 2 GB. Nothing looks
at what they show: that is the operator's job, at `/operator`.

The operator can read all of it, signed limits included. Say so to your members.

On a server, back it up while it runs:

```bash
docker compose exec market python -c "import sqlite3; sqlite3.connect('/data/market.db').execute('VACUUM INTO \'/data/backup.db\'')"
docker compose cp market:/data/backup.db "backup-$(date +%F).db"
docker compose exec market rm /data/backup.db
```

To update a server: `git pull && docker compose up -d --build`. The market replays its record when
it starts, and refuses to run if the record was changed.
