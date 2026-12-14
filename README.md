# Quackaloger

Quackaloger turns a messy audiobook downloads folder into clean library folders for
**Audiobookshelf** and **Book Orbit**, without touching your downloads and without using
extra disk space.

- **Hard links, not copies.** Every library file is a hard link to the download, so a
  20 GB library costs 0 GB more. Your downloads are never renamed, moved, tagged or
  re-encoded, so seeding keeps working.
- **Many libraries from one folder.** Point an Audiobookshelf library at
  `/data/media/audiobooks_abs` and a Book Orbit library at `/data/media/audiobooks_orbit`,
  both fed from `/data/downloads/audiobooks`, each with its own folder layout and rules.
- **Knows what it's looking at.** Reads tags, folder names, disc folders and multi-book
  folders, then confirms against the Audible catalog (Audnexus as a fallback). Every match
  shows its confidence and why.
- **You stay in charge.** Per library, choose auto (confident matches go straight in) or
  manual approval. The library page shows what's waiting for review with one-click
  Add, Fix and Ignore, plus bulk actions.
- **Writes what the apps read.** A `metadata.opf` and `cover.jpg` per book, picked up by
  both Book Orbit and Audiobookshelf.
- **Built to grow.** Audiobooks are the first "vertical". The database, jobs, linker and UI
  are media agnostic, so movies, TV and ebooks can be added as plugins later.

## Install on Unraid

1. Add the template from `unraid/quackaloger.xml` (or search Community Apps once listed).
2. Map **one** share that holds both your downloads and your libraries to `/data`, for
   example `/mnt/user/data`. Hard links can't cross separate mounts, so don't map
   `/downloads` and `/audiobooks` separately.
3. Check **Settings > Global Share Settings > Tunable (support Hard Links)** is **Yes**.
4. Open the web UI and follow "Create your first library". The setup page tests hard
   links live before you save.
5. In Audiobookshelf or Book Orbit, add the library's output folder (for example
   `/data/media/audiobooks_abs`) as a library folder.

## Docker Compose

```yaml
services:
  quackaloger:
    image: ghcr.io/bigscaryduck/quackaloger:latest
    ports: ["8080:8080"]
    environment: [PUID=99, PGID=100, UMASK=002]
    volumes:
      - ./config:/config
      - /mnt/user/data:/data
```

| Variable | Default | What it does |
| --- | --- | --- |
| `PUID` / `PGID` | `99` / `100` | Owner of created folders and generated files |
| `UMASK` | `002` | Permission mask for created files |
| `QUACK_PORT` | `8080` | Web port |
| `QUACK_BROWSE_ROOTS` | `/data` | Folders the folder picker may browse (colon separated) |
| `QUACK_LOG_LEVEL` | `INFO` | Log level |

There is no login screen. Keep it on your LAN or behind your reverse proxy.

## Try it locally (Windows with Docker Desktop)

Build from source with `docker-compose.local.yml`. Keep the test data inside WSL
(not on `C:\`), because hard links and file watching are unreliable across the
Windows to Linux file share. The library setup page tests links and tells you if
they don't work.

```bash
# in an Ubuntu (WSL) terminal
git clone -b claude/project-thread-j9e0o3 https://github.com/bigscaryduck/quackaloger.git
cd quackaloger
mkdir -p ~/quack-data/downloads/audiobooks ~/quack-data/media
cp -r "/mnt/c/Users/<you>/Audiobooks/Some Book" ~/quack-data/downloads/audiobooks/
QUACK_DATA=~/quack-data docker compose -f docker-compose.local.yml up -d --build
```

Open http://localhost:8080. Use `/data/downloads/audiobooks` as the download folder and
`/data/media/audiobooks_abs` or `/data/media/audiobooks_orbit` as outputs.

## How a book moves through Quackaloger

1. **Watch.** Each download folder is watched (polling, which works on Unraid's FUSE
   shares) and rescanned on a schedule. Folders with partial files (`.part`, `.!qB`) or
   recent changes wait until they settle.
2. **Identify.** Tags and folder names give a first guess. The catalog search scores
   candidates on title, author, narrator, series, book number and length.
3. **Decide per library.** A confident match is added automatically in auto libraries.
   Everything else waits in **To review**.
4. **Link.** The library's folder pattern places the files, for example
   `Brandon Sanderson/Mistborn/Book 1 - The Final Empire {Michael Kramer}/`.
   Quackaloger records every file it creates and only ever removes its own files.
5. **Fix any time.** Change the match or edit fields and the library folders update.

## Folder patterns

Patterns use `{tokens}`, `[optional groups]` that disappear when a token inside is empty,
and `{sequence:02}` for padding. Presets:

- Audiobookshelf: `{author}/[{series}/][Book {sequence} - ]{title}[ {{{narrator}}}]`
- Book Orbit: `{author}/[{series} {sequence:02} - ]{title}`

Tokens: `author`, `authors`, `title`, `subtitle`, `series`, `sequence`, `narrator`,
`year`, `publisher`, `asin`.

## Development

```bash
pip install -e ".[dev]"
QUACK_CONFIG_DIR=./_config QUACK_BROWSE_ROOTS=$PWD/_data quackaloger
pytest -q && ruff check quackaloger tests
```

After changing `quackaloger/models.py`, generate a migration:

```bash
python -c "from alembic import command; from quackaloger.db import alembic_config; \
command.revision(alembic_config(), 'describe change', autogenerate=True)"
```
See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the design and how to add a vertical.
