# neo-sync

Copies your [Patchcast](https://github.com/sp3lllz/patchcast-server) **Up Next** queue onto a Fosi DAP Neo's microSD card over USB. Python 3, standard library only, macOS.

    curl -fsSL https://raw.githubusercontent.com/sp3lllz/neo-sync/main/install.sh | bash -s -- https://YOUR.PATCHCAST.SERVER

That installs `neo-sync` to `~/.local/bin` and pairs it with your server (approve the code it shows in a browser). Then, any time:

    neo-sync

Plug the Neo in, choose **USB Data Copy** on its screen, run the command. It downloads new Up Next episodes to `Podcasts/<Show>/`, writes `Podcasts/Up Next.m3u8`, removes episodes you finished elsewhere, and ejects. Refresh the library on the Neo afterwards.

- `neo-sync --dry-run` previews; nothing is written.
- Episodes stay on the card for 7 days, then are marked played on the server and removed (`--played-after-days N`, `0` = never).
- Only files neo-sync created (tracked in `Podcasts/.patchcast-sync.json`) are ever deleted. Your other music is never touched. `DAP Sys` is never written.
- Cover art: each MP3 gets a baseline JPEG cover (max 400 px) embedded, because the Neo only draws embedded art. Order: the episode's own embedded art, else the server's episode image, else the show art. `--no-art` turns it off. Uses macOS `sips` (built in) to shrink or convert big or progressive covers.
- Other options: `--dest PATH`, `--max-episodes N` (default 20), `--include-new-days N`, `--per-show N`, `--no-eject`.

One-way (server to card): the Neo cannot report what you played. Tests: `python3 test_neo_sync.py` (mock server, no network).
