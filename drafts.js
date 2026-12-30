// The server owns the round. Keep only the current tab's unfinished layout,
// never the submission token, voter cookie, clip titles or playback history.
const drafts = (() => {
  const key = "clip-poll:draft:v1";
  const timer = document.getElementById("round-time");
  const notice = document.getElementById("round-notice");
  const restart = document.getElementById("btn-restart");
  let deadline = 0;
  let expiresAt = 0;
  let interval;

  function forget() {
    try {
      sessionStorage.removeItem(key);
    } catch {
      // Voting still works when browser storage is disabled.
    }
  }

  function read() {
    try {
      const draft = JSON.parse(sessionStorage.getItem(key));
      if (Number.isFinite(draft?.deadline) && draft.deadline > Date.now()) return draft;
    } catch {
      // Discard broken or unavailable drafts.
    }
    forget();
    return null;
  }

  function expired() {
    return Date.now() >= deadline;
  }

  function save(placements) {
    if (expired()) return;
    try {
      sessionStorage.setItem(key, JSON.stringify({ deadline, expiresAt, placements }));
    } catch {
      // Quota exceeded. Do not recover a stale layout on refresh.
      forget();
    }
  }

  function clear() {
    forget();
    clearInterval(interval);
    deadline = 0;
    timer.hidden = notice.hidden = true;
    restart.classList.add("hidden");
  }

  function tick() {
    const left = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
    const minutes = String(Math.floor(left / 60)).padStart(2, "0");
    const seconds = String(left % 60).padStart(2, "0");
    timer.textContent = `Czas: ${minutes}:${seconds}`;
    timer.classList.toggle("urgent", left <= 60);
    if (!left) {
      clearInterval(interval);
      forget();
      document.getElementById("btn-submit").disabled = true;
      notice.hidden = false;
      notice.textContent = "Runda wygasła. Tego głosu nie można już zapisać.";
      restart.classList.remove("hidden");
    } else if (left <= 60 && notice.hidden) {
      notice.hidden = false;
      notice.textContent = "Została najwyżej minuta na zapisanie głosu.";
    }
  }

  function begin(data) {
    const draft = read();
    clear();
    expiresAt = data.expires_at;
    // Use the server's remaining duration even if the device clock is skewed.
    deadline = Date.now() + (expiresAt - data.server_time) * 1000;
    timer.hidden = false;
    interval = setInterval(tick, 1000);
    tick();

    const placements = Object.create(null);
    if (draft?.expiresAt !== expiresAt) return placements;
    const available = new Set(data.clips.map(clip => clip.id));
    for (const tier of data.tiers) {
      const ids = draft.placements?.[tier.code];
      if (!Array.isArray(ids)) continue;
      for (const id of ids) {
        if (!available.delete(id)) continue;
        (placements[tier.code] ??= []).push(id);
        if (placements[tier.code].length >= tier.max_clips) break;
      }
    }
    return placements;
  }

  restart.addEventListener("click", () => {
    clear();
    location.reload();
  });

  function message(err) {
    if (err instanceof TypeError || err instanceof SyntaxError) {
      return "Nie udało się połączyć z serwerem. Sprawdź połączenie i spróbuj ponownie.";
    }
    return err.message || "Wystąpił błąd. Spróbuj ponownie.";
  }

  return { begin, save, clear, expired, message, hasDraft: () => Boolean(read()) };
})();
