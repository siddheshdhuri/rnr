import { useEffect, useState } from "react";
import {
  fetchExerciseProgress, fetchExercises, type ExerciseOption, type ExerciseProgress,
} from "./api";
import { formatDate } from "./dates";

const weight = (value: number) => value.toLocaleString(undefined, { maximumFractionDigits: 2 });

function ProgressChart({ progress }: { progress: ExerciseProgress }) {
  const [selectedId, setSelectedId] = useState<string>();
  const { points, timezone } = progress;
  const selected = points.find((point) => point.session_id === selectedId);
  const width = Math.max(300, points.length * 64 + 72);
  const height = 220;
  const left = 52;
  const right = width - 20;
  const top = 14;
  const bottom = height - 38;
  const maxWeight = Math.max(
    1,
    Math.ceil(points.reduce((max, point) => Math.max(max, point.weight_kg), 0) * 1.1 * 10) / 10,
  );
  const x = (index: number) => points.length === 1
    ? (left + right) / 2
    : left + index * (right - left) / (points.length - 1);
  const y = (value: number) => bottom - value * (bottom - top) / maxWeight;

  return (
    <>
      <p className="hint">Heaviest set per session in kg. Tap a point for reps.</p>
      <div className="chart-scroll">
        <svg
          className="chart"
          width={width}
          height={height}
          viewBox={`0 0 ${width} ${height}`}
          role="group"
          aria-label="Heaviest set per session, in kilograms"
        >
          {[0, 0.5, 1].map((fraction) => (
            <g key={fraction}>
              <line x1={left} x2={right} y1={y(maxWeight * fraction)} y2={y(maxWeight * fraction)} className="chart-grid" />
              <text x={left - 7} y={y(maxWeight * fraction) + 4} textAnchor="end">
                {weight(maxWeight * fraction)}
              </text>
            </g>
          ))}
          {points.length > 1 && (
            <polyline
              points={points.map((point, index) => `${x(index)},${y(point.weight_kg)}`).join(" ")}
              className="chart-line"
            />
          )}
          {points.map((point, index) => (
            <g key={point.session_id}>
              <text x={x(index)} y={bottom + 25} textAnchor="middle">
                {new Date(point.logged_at).toLocaleDateString(undefined, {
                  timeZone: timezone, day: "numeric", month: "short",
                })}
              </text>
              <g
                role="button"
                tabIndex={0}
                aria-pressed={selectedId === point.session_id}
                aria-label={`${formatDate(point.logged_at, timezone)}: ${weight(point.weight_kg)} kg, ${point.reps === null ? "reps not recorded" : `${point.reps} reps`}`}
                onClick={() => setSelectedId(point.session_id)}
                onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    setSelectedId(point.session_id);
                  }
                }}
                className="chart-point"
              >
                <circle cx={x(index)} cy={y(point.weight_kg)} r="16" className="chart-hit" />
                <circle cx={x(index)} cy={y(point.weight_kg)} r="5" className="chart-dot" />
              </g>
            </g>
          ))}
        </svg>
      </div>
      <p className="hint">Sessions are evenly spaced, oldest to newest. Scroll to see more.</p>
      <p aria-live="polite">
        {selected
          ? `${selected.used_saved_time ? "Saved " : ""}${formatDate(selected.logged_at, timezone)}: ${weight(selected.weight_kg)} kg · ${selected.reps === null ? "reps not recorded" : `${selected.reps} reps`} · recorded ${weight(selected.original_weight)} ${selected.original_unit}`
          : "Select a point to see its set details."}
      </p>
    </>
  );
}

export function Progression() {
  const [options, setOptions] = useState<ExerciseOption[]>();
  const [exercise, setExercise] = useState("");
  const [progress, setProgress] = useState<ExerciseProgress>();
  const [listError, setListError] = useState<string>();
  const [progressError, setProgressError] = useState<string>();
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setListError(undefined);
    fetchExercises(controller.signal).then(
      (result) => {
        if (!controller.signal.aborted) setOptions(result.exercises);
      },
      (reason: Error) => {
        if (!controller.signal.aborted) setListError(reason.message);
      },
    );
    return () => controller.abort();
  }, [refresh]);

  useEffect(() => {
    setProgress(undefined);
    setProgressError(undefined);
    if (!exercise) return;
    const controller = new AbortController();
    fetchExerciseProgress(exercise, controller.signal).then(
      (result) => {
        if (!controller.signal.aborted) setProgress(result);
      },
      (reason: Error) => {
        if (!controller.signal.aborted) setProgressError(reason.message);
      },
    );
    return () => controller.abort();
  }, [exercise, refresh]);

  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === "visible") setRefresh((value) => value + 1);
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, []);

  return (
    <section aria-labelledby="progression-heading" className="card">
      <h2 id="progression-heading" className="card-heading">Exercise progression</h2>
      {listError && (
        <div role="alert">
          <p>{listError}</p>
          <button onClick={() => setRefresh((value) => value + 1)}>Try again</button>
        </div>
      )}
      {!options && !listError && <p className="hint">Loading exercises…</p>}
      {options && !listError && options.length === 0 && (
        <p className="hint">No saved exercises yet.</p>
      )}
      {options && options.length > 0 && (
        <>
          <label htmlFor="exercise-select">Exercise</label>
          <select id="exercise-select" value={exercise} onChange={(event) => setExercise(event.target.value)}>
            <option value="">Choose an exercise</option>
            {options.map((option) => (
              <option key={option.key} value={option.key}>{option.name}</option>
            ))}
          </select>
          {exercise && !progress && !progressError && <p className="hint">Loading progression…</p>}
          {progressError && (
            <div role="alert">
              <p>{progressError}</p>
              <button onClick={() => setRefresh((value) => value + 1)}>Try again</button>
            </div>
          )}
          {progress && (
            <>
              <p className="hint">
                Times shown in {progress.timezone}.
                {!progress.timezone_configured && " Set your timezone with /timezone in the chat."}
              </p>
              {progress.points.length > 0
                ? <ProgressChart key={exercise} progress={progress} />
                : <p className="hint">No sets with a recorded weight and supported unit for this exercise.</p>}
              <p className="hint">
                Sets with missing, unsupported, or invalid weights or units are excluded.
                {progress.excluded_sets > 0 && (
                  <> Excluded {progress.excluded_sets} set{progress.excluded_sets === 1 ? "" : "s"};{" "}
                  {progress.sessions_without_valid_weight} session{progress.sessions_without_valid_weight === 1 ? "" : "s"} had no usable sets.</>
                )}
              </p>
            </>
          )}
        </>
      )}
    </section>
  );
}
