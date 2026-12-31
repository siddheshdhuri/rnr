import { useEffect, useState } from "react";
import { fetchFasting, type FastingHistory } from "./api";
import { formatDate } from "./dates";
import { FastingCalendar } from "./FastingCalendar";

function duration(start: string, end: number, seconds = false): string {
  const elapsed = Math.floor((end - Date.parse(start)) / 1000);
  if (!Number.isFinite(elapsed) || elapsed < 0) return "Invalid time — correct it in the chat.";
  const hours = Math.floor(elapsed / 3600);
  const minutes = Math.floor((elapsed % 3600) / 60);
  const remaining = elapsed % 60;
  return seconds
    ? `${hours}h ${String(minutes).padStart(2, "0")}m ${String(remaining).padStart(2, "0")}s`
    : `${hours}h ${String(minutes).padStart(2, "0")}m`;
}

export function Fasting() {
  const [offset, setOffset] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [history, setHistory] = useState<FastingHistory>();
  const [error, setError] = useState<string>();
  const [now, setNow] = useState(Date.now);
  const [clockOffset, setClockOffset] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setHistory(undefined);
    setError(undefined);
    fetchFasting(offset, controller.signal).then(
      (result) => {
        if (!controller.signal.aborted) {
          const current = Date.now();
          setClockOffset(Date.parse(result.server_now) - current);
          setNow(current);
          setHistory(result);
        }
      },
      (reason: Error) => {
        if (!controller.signal.aborted) setError(reason.message);
      },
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

  useEffect(() => {
    if (!history?.active) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [history?.active]);

  return (
    <main>
      <header>
        <h1>Fasting</h1>
        <p className="hint">Track your own start and end times. Fasting isn’t appropriate for everyone; consider speaking with a clinician first.</p>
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
        <section className="card">
          <h2 className="card-heading">Current fast</h2>
          {history.active ? (
            <>
              <p className="fast-timer">{duration(history.active.started_at, now + clockOffset, true)}</p>
              <p className="hint">Started {formatDate(history.active.started_at, history.timezone)}</p>
              <p className="hint">Use /endfast in the chat when you finish.</p>
            </>
          ) : <p className="hint">No active fast. Use /startfast in the chat to start one.</p>}
        </section>
      )}
      <FastingCalendar />
      {history && (
        <>
          <h2>Completed fasts</h2>
          {history.fasts.length === 0 && (
            <p className="hint">{offset === 0 ? "No completed fasts yet." : "No more fasts on this page."}</p>
          )}
          {history.fasts.map((fast) => (
            <section className="card" key={fast.id}>
              <strong>{fast.ended_at && duration(fast.started_at, Date.parse(fast.ended_at))}</strong>
              <p className="hint">Started {formatDate(fast.started_at, history.timezone)}</p>
              {fast.ended_at && <p className="hint">Ended {formatDate(fast.ended_at, history.timezone)}</p>}
            </section>
          ))}
          {(offset > 0 || history.has_more) && (
            <div className="pagination">
              <button disabled={offset === 0} onClick={() => setOffset((value) => Math.max(0, value - history.page_size))}>Newer</button>
              <button disabled={!history.has_more} onClick={() => setOffset((value) => value + history.page_size)}>Older</button>
            </div>
          )}
          <p className="hint">Use /fasts in the chat to correct or delete a fast.</p>
        </>
      )}
    </main>
  );
}
