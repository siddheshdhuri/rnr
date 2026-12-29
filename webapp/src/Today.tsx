import { useCallback, useEffect, useState } from "react";
import { fetchToday, type Nutrients, type NutritionDay } from "./api";

const MACROS: [keyof Nutrients, string][] = [
  ["protein_grams", "Protein"],
  ["carbohydrates_grams", "Carbs"],
  ["fat_grams", "Fat"],
  ["fiber_grams", "Fiber"],
];

const amount = (value: number | null) => (value === null ? "–" : Math.round(value));

function Progress({ day, nutrient, label, unit }: {
  day: NutritionDay;
  nutrient: keyof Nutrients;
  label: string;
  unit: string;
}) {
  const value = day.totals[nutrient];
  const target = day.goal?.[nutrient] ?? null;
  const missing = day.missing[nutrient];
  const over = value !== null && target !== null && value > target;

  return (
    <div className="progress">
      <div className="progress-label">
        <span>{label}</span>
        <span>
          <strong>{amount(value)}</strong>
          {target !== null && ` / ${amount(target)}`} {unit}
          {over && " · over"}
        </span>
      </div>
      {target !== null && target > 0 && (
        <div
          className="track"
          role="progressbar"
          aria-label={label}
          aria-valuemin={0}
          aria-valuemax={target}
          aria-valuenow={value ?? 0}
        >
          <div
            className={over ? "fill over" : "fill"}
            style={{ width: `${Math.min(((value ?? 0) / target) * 100, 100)}%` }}
          />
        </div>
      )}
      {missing > 0 && (
        <p className="hint">
          Incomplete: {missing} meal{missing > 1 ? "s" : ""} without an estimate
        </p>
      )}
    </div>
  );
}

export function Today() {
  const [day, setDay] = useState<NutritionDay>();
  const [error, setError] = useState<string>();

  const load = useCallback(() => {
    fetchToday().then(
      (result) => {
        setDay(result);
        setError(undefined);
      },
      (reason: Error) => setError(reason.message),
    );
  }, []);

  useEffect(() => {
    load();
    // Meals are logged in the chat, so refresh when the user comes back.
    const refresh = () => {
      if (document.visibilityState === "visible") load();
    };
    document.addEventListener("visibilitychange", refresh);
    return () => document.removeEventListener("visibilitychange", refresh);
  }, [load]);

  if (error) {
    return (
      <main>
        <section className="card" role="alert">
          <p>{error}</p>
          <button onClick={load}>Try again</button>
        </section>
      </main>
    );
  }
  if (!day) {
    return (
      <main>
        <p className="hint">Loading…</p>
      </main>
    );
  }

  return (
    <main>
      <header>
        <h1>Today</h1>
        <p className="hint">
          {new Date(`${day.date}T00:00`).toLocaleDateString(undefined, {
            weekday: "long",
            day: "numeric",
            month: "long",
          })}{" "}
          · {day.timezone}
        </p>
        {!day.timezone_configured && (
          <p className="hint">Using UTC. Set your timezone with /timezone in the chat.</p>
        )}
      </header>

      <section className="card">
        <Progress day={day} nutrient="calories" label="Calories" unit="kcal" />
        {MACROS.map(([nutrient, label]) => (
          <Progress key={nutrient} day={day} nutrient={nutrient} label={label} unit="g" />
        ))}
        <p className="hint">
          {day.goal
            ? `Targets: ${day.goal.label}. Estimates cover logged meals only.`
            : "No targets set. Use /setgoals in the chat."}
        </p>
      </section>

      <h2>Meals</h2>
      {day.meals.length === 0 && (
        <p className="hint">No meals logged today. Use /meal in the chat.</p>
      )}
      {day.meals.map((meal) => (
        <article className="card" key={meal.id}>
          <div className="progress-label">
            <span className="hint">{meal.time}</span>
            <strong>{amount(meal.calories)} kcal</strong>
          </div>
          <p>{meal.description ?? "Meal details unavailable"}</p>
          <p className="hint">
            {MACROS.map(([nutrient, label]) => `${label} ${amount(meal[nutrient])} g`).join(" · ")}
          </p>
        </article>
      ))}
    </main>
  );
}
