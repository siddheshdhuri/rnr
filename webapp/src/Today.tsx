import { useCallback, useEffect, useState } from "react";
import {
  fetchNutritionHistory, fetchToday, type Nutrients, type NutritionDay,
  type NutritionHistory, type NutritionMeal,
} from "./api";
import { formatDate } from "./dates";
import { NutritionTrends } from "./NutritionTrends";

const MACROS: [keyof Nutrients, string][] = [
  ["protein_grams", "Protein"],
  ["carbohydrates_grams", "Carbs"],
  ["fat_grams", "Fat"],
  ["fiber_grams", "Fiber"],
];

const amount = (value: number | null) => (value === null ? "–" : Math.round(value));

function MealCard({ meal, when }: { meal: NutritionMeal; when: string }) {
  return (
    <article className="card">
      <div className="progress-label">
        <span className="hint">{when}</span>
        <strong>{amount(meal.calories)} kcal</strong>
      </div>
      <p>{meal.description ?? "Meal details unavailable"}</p>
      <p className="hint">
        {MACROS.map(([nutrient, label]) => `${label} ${amount(meal[nutrient])} g`).join(" · ")}
      </p>
    </article>
  );
}

function EarlierMeals() {
  const [offset, setOffset] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [history, setHistory] = useState<NutritionHistory>();
  const [error, setError] = useState<string>();

  useEffect(() => {
    const controller = new AbortController();
    setHistory(undefined);
    setError(undefined);
    fetchNutritionHistory(offset, controller.signal).then(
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
    <section aria-labelledby="meal-history-heading">
      <h2 id="meal-history-heading">Earlier meals</h2>
      {error && (
        <div className="card" role="alert">
          <p>{error}</p>
          <button onClick={() => setRefresh((value) => value + 1)}>Try again</button>
        </div>
      )}
      {!history && !error && <p className="hint">Loading…</p>}
      {history && (
        <>
          {history.meals.length === 0 && (
            <p className="hint">
              {offset === 0 ? "No earlier meals saved." : "No more meals on this page."}
            </p>
          )}
          {history.meals.map((meal) => (
            <MealCard
              key={meal.id}
              meal={meal}
              when={`${meal.used_saved_time ? "Saved " : ""}${formatDate(meal.logged_at, history.timezone)}${meal.used_saved_time ? " · time eaten not recorded" : ""}`}
            />
          ))}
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
    </section>
  );
}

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

      <h2>Today's meals</h2>
      {day.meals.length === 0 && (
        <p className="hint">No meals logged today. Use /meal in the chat.</p>
      )}
      {day.meals.map((meal) => (
        <MealCard key={meal.id} meal={meal} when={meal.time} />
      ))}
      <NutritionTrends />
      <EarlierMeals />
    </main>
  );
}
