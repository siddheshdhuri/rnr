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

export async function fetchToday(): Promise<NutritionDay> {
  const initData = window.Telegram?.WebApp.initData;
  if (!initData) {
    throw new Error("Open this app from the bot in Telegram.");
  }
  const response = await fetch("/api/nutrition/day", {
    headers: { Authorization: `tma ${initData}` },
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(body?.detail ?? "Could not load your data.");
  }
  return response.json();
}
