import { useEffect, useState } from "react";
import { fetchFasting, type Fast, type FastingHistory } from "./api";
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

function FastTimer({ fast, now }: { fast: Fast; now: number }) {
  const elapsed = (now - Date.parse(fast.started_at)) / 1000;
  const time = duration(fast.started_at, now, true);
  if (!Number.isFinite(elapsed) || elapsed < 0) return <p className="fast-timer">{time}</p>;

  const goal = fast.goal_hours;
  const validGoal = goal !== null && Number.isInteger(goal) && goal > 0;
  const progress = validGoal ? Math.min(100, (elapsed / (goal * 3600)) * 100) : null;
  return (
    <>
      <div
        className="fast-ring"
        role={progress !== null ? "progressbar" : undefined}
        aria-label={progress !== null ? "Fasting goal progress" : undefined}
        aria-valuemin={progress !== null ? 0 : undefined}
        aria-valuemax={progress !== null ? 100 : undefined}
        aria-valuenow={progress !== null ? Math.floor(progress) : undefined}
        aria-valuetext={progress !== null ? `${time} elapsed, ${fast.goal_hours} hour goal` : undefined}
      >
        <svg viewBox="0 0 120 120" aria-hidden="true">
          <circle className="fast-ring-track" cx="60" cy="60" r="52" />
          {progress !== null && progress > 0 && (
            <circle className="fast-ring-fill" cx="60" cy="60" r="52" pathLength="100"
              strokeDasharray="100" strokeDashoffset={100 - progress} />
          )}
        </svg>
        <div className="fast-ring-center">
          <p className="fast-timer">{time}</p>
          <p className="hint">{progress === null ? "Elapsed" : `of ${fast.goal_hours}h goal`}</p>
        </div>
      </div>
      {fast.goal_hours !== null && !validGoal && <p className="hint">Invalid goal. Set or clear it with /fastgoal in the chat.</p>}
      {progress !== null && progress >= 100 && <p className="hint">Goal reached.</p>}
      {fast.goal_hours === null && <p className="hint">Optional: use /fastgoal HOURS in the chat to set a goal.</p>}
      <p className="hint">Elapsed time does not establish a metabolic state.</p>
    </>
  );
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
              <FastTimer fast={history.active} now={now + clockOffset} />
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
