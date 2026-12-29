import { useEffect, useState } from "react";
import { fetchWorkouts, type WorkoutHistory } from "./api";

function formatDate(value: string, timezone: string) {
  return new Date(value).toLocaleString(undefined, {
    timeZone: timezone,
    weekday: "short",
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

export function Workouts() {
  const [offset, setOffset] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [history, setHistory] = useState<WorkoutHistory>();
  const [error, setError] = useState<string>();

  useEffect(() => {
    const controller = new AbortController();
    setHistory(undefined);
    setError(undefined);
    fetchWorkouts(offset, controller.signal).then(
      (result) => {
        if (!controller.signal.aborted) setHistory(result);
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

  return (
    <main>
      <header>
        <h1>Workouts</h1>
        <p className="hint">Saved and confirmed sessions</p>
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
          {history.workouts.length === 0 && (
            <p className="hint">
              {offset === 0
                ? "No workouts saved yet. Log a workout and confirm it in the chat."
                : "No more workouts on this page."}
            </p>
          )}
          {history.workouts.map((workout) => {
            const setCount = workout.exercises.reduce((total, exercise) => total + exercise.sets.length, 0);
            return (
              <details className="card workout" key={workout.id}>
                <summary>
                  <strong>{formatDate(workout.logged_at, history.timezone)}</strong>
                  <span className="hint">
                    {workout.used_saved_time ? "Saved" : "Started"} ·{" "}
                    {workout.exercises.length} exercise{workout.exercises.length === 1 ? "" : "s"} ·{" "}
                    {setCount} set{setCount === 1 ? "" : "s"}
                  </span>
                </summary>
                {workout.ended_at && (
                  <p className="hint">Ended {formatDate(workout.ended_at, history.timezone)}</p>
                )}
                {workout.exercises.length === 0 && <p className="hint">No set details saved.</p>}
                {workout.exercises.map((exercise) => (
                  <section className="exercise" key={exercise.name}>
                    <h2>{exercise.name}</h2>
                    <ul>
                      {exercise.sets.map((set) => (
                        <li key={set.id}>
                          Set {set.set_number}:{" "}
                          {set.reps === null ? "reps not recorded" : `${set.reps} reps`} ·{" "}
                          {set.weight === null
                            ? "bodyweight / weight not recorded"
                            : `${set.weight} ${set.weight_unit ?? "(unit not recorded)"}`}
                        </li>
                      ))}
                    </ul>
                  </section>
                ))}
              </details>
            );
          })}
          {(offset > 0 || history.has_more) && (
            <div className="pagination">
              <button disabled={offset === 0} onClick={() => setOffset((value) => Math.max(0, value - history.page_size))}>
                Newer
              </button>
              <button disabled={!history.has_more} onClick={() => setOffset((value) => value + history.page_size)}>
                Older
              </button>
            </div>
          )}
        </>
      )}
    </main>
  );
}
