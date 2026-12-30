import { useEffect, useState } from "react";
import { fetchWorkoutFrequency, type WorkoutFrequency as Frequency } from "./api";
import { calendarDate } from "./dates";

function shortDate(value: string) {
  return calendarDate(value).toLocaleDateString(undefined, {
    day: "numeric", month: "short", year: "numeric",
  });
}

function FrequencyChart({ frequency }: { frequency: Frequency }) {
  const [selectedStart, setSelectedStart] = useState<string>();
  const selected = frequency.weeks.find((week) => week.week_start === selectedStart)
    ?? frequency.weeks[frequency.weeks.length - 1];
  const max = frequency.weeks.reduce((largest, week) => Math.max(largest, week.sessions), 0);

  if (!selected) {
    return <p role="alert">Could not load workout frequency data.</p>;
  }

  return (
    <>
      <p className="hint">
        Last 4 Monday–Sunday weeks · {frequency.timezone}.
        {!frequency.timezone_configured && " Set your timezone with /timezone in the chat."}
      </p>
      <p className="hint">
        Saved sessions per week. Current week is in progress through {shortDate(frequency.through_date)}.
      </p>
      <div className="bar-chart" role="group" aria-label="Saved workout sessions by week">
        {frequency.weeks.map((week) => {
          const label = `${shortDate(week.week_start)} to ${shortDate(week.week_end)}`;
          return (
            <button
              key={week.week_start}
              className="bar-chart-item"
              aria-pressed={selected.week_start === week.week_start}
              aria-label={`${label}: ${week.sessions} saved session${week.sessions === 1 ? "" : "s"}${week.is_current ? `, current week through ${shortDate(frequency.through_date)}` : ""}`}
              onClick={() => setSelectedStart(week.week_start)}
            >
              <span aria-hidden="true">{week.sessions}</span>
              <span className="bar-chart-area" aria-hidden="true">
                {week.sessions > 0 && (
                  <span
                    className="bar-chart-bar"
                    style={{ height: `${max > 0 ? week.sessions / max * 100 : 0}%` }}
                  />
                )}
              </span>
              <span>{calendarDate(week.week_start).toLocaleDateString(undefined, {
                day: "numeric", month: "short",
              })}</span>
              <span className="bar-chart-week-status">{week.is_current ? "Current" : ""}</span>
            </button>
          );
        })}
      </div>
      <div className="chart-detail" aria-live="polite">
        <h3>{shortDate(selected.week_start)} – {shortDate(selected.week_end)}</h3>
        <p>
          {selected.sessions} saved session{selected.sessions === 1 ? "" : "s"}
          {selected.is_current && ` · current week through ${shortDate(frequency.through_date)}`}
        </p>
      </div>
      <p className="hint">Only confirmed, saved sessions are counted; zero means none were saved.</p>
    </>
  );
}

export function WorkoutFrequency() {
  const [frequency, setFrequency] = useState<Frequency>();
  const [error, setError] = useState<string>();
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setFrequency(undefined);
    setError(undefined);
    fetchWorkoutFrequency(controller.signal).then(
      (result) => {
        if (!controller.signal.aborted) setFrequency(result);
      },
      (reason: Error) => {
        if (!controller.signal.aborted) setError(reason.message);
      },
    );
    return () => controller.abort();
  }, [refresh]);

  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === "visible") setRefresh((value) => value + 1);
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, []);

  return (
    <section className="card" aria-labelledby="workout-frequency-heading">
      <h2 id="workout-frequency-heading" className="card-heading">Workout frequency</h2>
      {error && (
        <div role="alert">
          <p>{error}</p>
          <button onClick={() => setRefresh((value) => value + 1)}>Try again</button>
        </div>
      )}
      {!frequency && !error && <p className="hint">Loading frequency…</p>}
      {frequency && <FrequencyChart frequency={frequency} />}
    </section>
  );
}
