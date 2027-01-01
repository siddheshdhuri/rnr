import { useEffect, useState } from "react";
import { fetchCardio, type CardioHistory } from "./api";
import { formatDate } from "./dates";

export function Cardio() {
  const [offset, setOffset] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [history, setHistory] = useState<CardioHistory>();
  const [error, setError] = useState<string>();

  useEffect(() => {
    const controller = new AbortController();
    setHistory(undefined);
    setError(undefined);
    fetchCardio(offset, controller.signal).then(
      (result) => { if (!controller.signal.aborted) setHistory(result); },
      (reason: Error) => { if (!controller.signal.aborted) setError(reason.message); },
    );
    return () => controller.abort();
  }, [offset, refresh]);

  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === "visible") setRefresh((value) => value + 1);
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, []);

  return (
    <main>
      <header>
        <h1>Cardio</h1>
        <p className="hint">Standalone activities, separate from strength workouts.</p>
        {history && (
          <p className="hint">
            Times shown in {history.timezone}.
            {!history.timezone_configured && " Set your timezone with /timezone in the chat."}
          </p>
        )}
      </header>
      {error && (
        <section className="card" role="alert">
          <p>{error}</p>
          <button onClick={() => setRefresh((value) => value + 1)}>Try again</button>
        </section>
      )}
      {!history && !error && <p className="hint">Loading…</p>}
      {history && (
        <>
          {history.activities.length === 0 && (
            <p className="hint">
              {offset === 0 ? "No cardio saved yet. Use /cardio in the chat to log one." : "No more cardio on this page."}
            </p>
          )}
          {history.activities.map((item) => (
            <section className="card" key={item.id}>
              <strong>{item.activity}</strong>
              <p>{item.duration_minutes} min · {item.distance === null
                ? "Distance not recorded"
                : `${item.distance} ${item.distance_unit ?? "(unit not recorded)"}`}</p>
              <p className="hint">
                {item.used_saved_time ? "Saved (activity time not recorded)" : "Activity time"} ·{" "}
                {formatDate(item.logged_at, history.timezone)}
              </p>
            </section>
          ))}
          {(offset > 0 || history.has_more) && (
            <div className="pagination">
              <button disabled={offset === 0} onClick={() => setOffset((value) => Math.max(0, value - history.page_size))}>Newer</button>
              <button disabled={!history.has_more} onClick={() => setOffset((value) => value + history.page_size)}>Older</button>
            </div>
          )}
          <p className="hint">Use /cardios in the chat to edit or delete entries.</p>
        </>
      )}
    </main>
  );
}
