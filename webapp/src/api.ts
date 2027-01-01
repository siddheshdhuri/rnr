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

export interface NutritionMeal extends Nutrients {
  id: string;
  description: string | null;
}

export interface NutritionDay {
  date: string;
  timezone: string;
  timezone_configured: boolean;
  goal: (Nutrients & { label: string }) | null;
  totals: Nutrients;
  missing: Record<keyof Nutrients, number>;
  meals: (NutritionMeal & { time: string })[];
}

export interface NutritionHistory {
  timezone: string;
  meals: (NutritionMeal & { logged_at: string; used_saved_time: boolean })[];
  has_more: boolean;
  page_size: number;
}

export interface NutritionTrends {
  timezone: string;
  timezone_configured: boolean;
  days: {
    date: string;
    meal_count: number;
    totals: Nutrients;
    missing: Record<keyof Nutrients, number>;
  }[];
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

export interface WorkoutFrequency {
  timezone: string;
  timezone_configured: boolean;
  through_date: string;
  weeks: {
    week_start: string;
    week_end: string;
    sessions: number;
    is_current: boolean;
    total_sets: number;
    exercise_count: number;
    active_days: number;
    sets_per_active_day: number | null;
    exercises: { name: string; sets: number }[];
  }[];
}

export interface FastingHistory {
  timezone: string;
  timezone_configured: boolean;
  server_now: string;
  active: Fast | null;
  fasts: Fast[];
  has_more: boolean;
  page_size: number;
}

export interface CardioHistory {
  timezone: string;
  timezone_configured: boolean;
  activities: {
    id: string;
    activity: string;
    duration_minutes: number;
    distance: number | null;
    distance_unit: string | null;
    logged_at: string;
    used_saved_time: boolean;
  }[];
  has_more: boolean;
  page_size: number;
}

export interface FastingCalendar {
  timezone: string;
  timezone_configured: boolean;
  first_date: string;
  through_date: string;
  invalid_fasts: number;
  days: {
    date: string;
    longest_seconds: number;
    fast_count: number;
  }[];
}

export interface Fast {
  id: string;
  started_at: string;
  ended_at: string | null;
  goal_hours: number | null;
}

export interface ExerciseOption {
  key: string;
  name: string;
}

export interface ExerciseProgress {
  timezone: string;
  timezone_configured: boolean;
  excluded_sets: number;
  sessions_without_valid_weight: number;
  points: {
    session_id: string;
    logged_at: string;
    used_saved_time: boolean;
    weight_kg: number;
    reps: number | null;
    original_weight: number;
    original_unit: string;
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

export function fetchNutritionHistory(offset: number, signal: AbortSignal): Promise<NutritionHistory> {
  return fetchApi<NutritionHistory>(`/api/nutrition/history?offset=${offset}`, signal);
}

export function fetchNutritionTrends(signal: AbortSignal): Promise<NutritionTrends> {
  return fetchApi<NutritionTrends>("/api/nutrition/trends", signal);
}

export function fetchWorkouts(offset: number, signal: AbortSignal): Promise<WorkoutHistory> {
  return fetchApi<WorkoutHistory>(`/api/workouts?offset=${offset}`, signal);
}

export function fetchWorkoutFrequency(signal: AbortSignal): Promise<WorkoutFrequency> {
  return fetchApi<WorkoutFrequency>("/api/workouts/frequency", signal);
}

export function fetchFasting(offset: number, signal: AbortSignal): Promise<FastingHistory> {
  return fetchApi<FastingHistory>(`/api/fasting?offset=${offset}`, signal);
}

export function fetchCardio(offset: number, signal: AbortSignal): Promise<CardioHistory> {
  return fetchApi<CardioHistory>(`/api/cardio?offset=${offset}`, signal);
}

export function fetchFastingCalendar(signal: AbortSignal): Promise<FastingCalendar> {
  return fetchApi<FastingCalendar>("/api/fasting/calendar", signal);
}

export function fetchExercises(signal: AbortSignal): Promise<{ exercises: ExerciseOption[] }> {
  return fetchApi("/api/exercises", signal);
}

export function fetchExerciseProgress(exercise: string, signal: AbortSignal): Promise<ExerciseProgress> {
  const query = new URLSearchParams({ exercise });
  return fetchApi(`/api/exercises/progress?${query}`, signal);
}
