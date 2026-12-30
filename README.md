# twitch-clip-poll-26

## Fetch clips

- `fetch_clips.py` - pobiera linki do klipów za rok 2026 (od `2026-01-01 00:00:00` do `2026-12-31 08:00:00`).
```
python fetch_clips.py <channel url> --client-id <CLIENT_ID> --client-secret <CLIENT_SECRET>
```

## Poll configuration

- `poll_single.html` - w każdej kategori może być max jeden klip.
- `poll_double_sf.html` - w kategoriach od S do F po dwa klipy w kategori, reszta po jednym.

- `docker-compose.yml` 
```
# Select poll configuration
- ./poll_single.html:/app/poll.html:ro
# - ./poll_double_sf.html:/app/poll.html:ro
```

```bash
docker compose up -d --build
```