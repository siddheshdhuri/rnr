declare global {
  interface Window {
    Telegram?: {
      WebApp: { initData: string; ready(): void; expand(): void };
    };
  }
}

export interface Nutrients {
  calories: number | null;
  protein_grams: number | null;
  carbohydrates_grams: number | null;
  fat_grams: number | null;
  fiber_grams: number | null;
}

export interface NutritionDay {
  date: string;
  timezone: string;
  timezone_configured: boolean;
  goal: (Nutrients & { label: string }) | null;
  totals: Nutrients;
  missing: Record<keyof Nutrients, number>;
  meals: (Nutrients & { id: string; time: string; description: string | null })[];
}

export interface WorkoutHistory {
  timezone: string;
  timezone_configured: boolean;
  has_more: boolean;
  page_size: number;
  workouts: {
    id: string;
    logged_at: string;
    used_saved_time: boolean;
    ended_at: string | null;
    exercises: {
      name: string;
      sets: {
        id: string;
        set_number: number;
        reps: number | null;
        weight: number | null;
        weight_unit: string | null;
      }[];
    }[];
  }[];
}

async function fetchApi<T>(path: string, signal?: AbortSignal): Promise<T> {
  const initData = window.Telegram?.WebApp.initData;
  if (!initData) {
    throw new Error("Open this app from the bot in Telegram.");
  }
  const response = await fetch(path, {
    headers: { Authorization: `tma ${initData}` },
    signal,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(body?.detail ?? "Could not load your data.");
  }
  return response.json();
}

export function fetchToday(): Promise<NutritionDay> {
  return fetchApi<NutritionDay>("/api/nutrition/day");
}

export function fetchWorkouts(offset: number, signal: AbortSignal): Promise<WorkoutHistory> {
  return fetchApi<WorkoutHistory>(`/api/workouts?offset=${offset}`, signal);
}
