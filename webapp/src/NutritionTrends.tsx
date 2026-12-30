import { useEffect, useState } from "react";
import { fetchNutritionTrends, type Nutrients, type NutritionTrends as Trends } from "./api";
import { calendarDate } from "./dates";

const METRICS: { key: keyof Nutrients; label: string; unit: string }[] = [
  { key: "calories", label: "Calories", unit: "kcal" },
  { key: "protein_grams", label: "Protein", unit: "g" },
  { key: "carbohydrates_grams", label: "Carbs", unit: "g" },
  { key: "fat_grams", label: "Fat", unit: "g" },
  { key: "fiber_grams", label: "Fiber", unit: "g" },
];

function amount(value: number) {
  if (value > 0 && value < 0.01) return "<0.01";
  return value.toLocaleString(undefined, { maximumFractionDigits: 2 });
}

function NutritionChart({ trends }: { trends: Trends }) {
  const [metric, setMetric] = useState<keyof Nutrients>("calories");
  const [selectedDate, setSelectedDate] = useState<string>();
  const selected = trends.days.find((day) => day.date === selectedDate)
    ?? trends.days[trends.days.length - 1];
  const currentMetric = METRICS.find((item) => item.key === metric)!;
  const max = trends.days.reduce((largest, day) => Math.max(largest, day.totals[metric] ?? 0), 0);
  const hasRecorded = trends.days.some((day) => day.totals[metric] !== null);

  if (!selected) {
    return <p role="alert">Could not load nutrition trend data.</p>;
  }

  return (
    <>
      <p className="hint">
        Last 7 days, including today · {trends.timezone}.
        {!trends.timezone_configured && " Set your timezone with /timezone in the chat."}
      </p>
      <label htmlFor="nutrition-trend-metric">Show</label>
      <select
        id="nutrition-trend-metric"
        value={metric}
        onChange={(event) => {
          const next = METRICS.find((item) => item.key === event.target.value);
          if (next) setMetric(next.key);
        }}
      >
        {METRICS.map((item) => <option key={item.key} value={item.key}>{item.label}</option>)}
      </select>
      <p className="hint">
        {!hasRecorded
          ? `No estimates for ${currentMetric.label.toLowerCase()} recorded this week.`
          : max === 0
            ? "All recorded values are zero."
            : `${currentMetric.label}: 0–${amount(max)} ${currentMetric.unit}.`}{" "}
        Select a day for details.
      </p>
      <div className="bar-chart" role="group" aria-label={`${currentMetric.label} over the last seven days`}>
        {trends.days.map((day) => {
          const value = day.totals[metric];
          const partial = day.missing[metric] > 0;
          const status = day.meal_count === 0
            ? "no meals logged"
            : value === null
              ? `${currentMetric.label} not recorded`
              : `${amount(value)} ${currentMetric.unit}${partial ? ", incomplete" : ""}`;
          const label = calendarDate(day.date).toLocaleDateString(undefined, {
            weekday: "short", day: "numeric", month: "short", year: "numeric",
          });
          return (
            <button
              key={day.date}
              className="bar-chart-item"
              aria-pressed={selected.date === day.date}
              aria-label={`${label}: ${status}`}
              onClick={() => setSelectedDate(day.date)}
            >
              <span className="bar-chart-area" aria-hidden="true">
                {value === null ? (
                  <span>{day.meal_count === 0 ? "–" : "?"}</span>
                ) : value === 0 ? (
                  <span>0</span>
                ) : (
                  <span
                    className={partial ? "bar-chart-bar incomplete" : "bar-chart-bar"}
                    style={{ height: `${max > 0 ? value / max * 100 : 0}%` }}
                  />
                )}
              </span>
              <span>{calendarDate(day.date).toLocaleDateString(undefined, { weekday: "short" })}{partial ? "*" : ""}</span>
              <span>{calendarDate(day.date).getDate()}</span>
            </button>
          );
        })}
      </div>
      <p className="hint">– No meals logged · ? Estimate not recorded · * Incomplete</p>
      <div className="chart-detail" aria-live="polite">
        <h3>{calendarDate(selected.date).toLocaleDateString(undefined, {
          weekday: "long", day: "numeric", month: "long", year: "numeric",
        })}</h3>
        {selected.meal_count === 0 ? (
          <p>No meals logged on this day.</p>
        ) : (
          <>
            <p className="hint">{selected.meal_count} logged meal{selected.meal_count === 1 ? "" : "s"}</p>
            <dl className="nutrition-day-totals">
              {METRICS.map((item) => {
                const value = selected.totals[item.key];
                const missing = selected.missing[item.key];
                return (
                  <div key={item.key}>
                    <dt>{item.label}</dt>
                    <dd>{value === null ? "Not recorded" : `${amount(value)} ${item.unit}`}{missing > 0 && "*"}</dd>
                  </div>
                );
              })}
            </dl>
            {Object.values(selected.missing).some((count) => count > 0) && (
              <p className="hint">* Incomplete: one or more logged meals lack that estimate.</p>
            )}
          </>
        )}
      </div>
      <p className="hint">Totals cover logged meals only; today may be incomplete.</p>
    </>
  );
}

export function NutritionTrends() {
  const [trends, setTrends] = useState<Trends>();
  const [error, setError] = useState<string>();
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setTrends(undefined);
    setError(undefined);
    fetchNutritionTrends(controller.signal).then(
      (result) => {
        if (!controller.signal.aborted) setTrends(result);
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
    <section className="card" aria-labelledby="nutrition-trends-heading">
      <h2 id="nutrition-trends-heading" className="card-heading">Nutrition trends</h2>
      {error && (
        <div role="alert">
          <p>{error}</p>
          <button onClick={() => setRefresh((value) => value + 1)}>Try again</button>
        </div>
      )}
      {!trends && !error && <p className="hint">Loading trends…</p>}
      {trends && <NutritionChart trends={trends} />}
    </section>
  );
}
