import { StrictMode, useState } from "react";
import { createRoot } from "react-dom/client";
import { Today } from "./Today";
import { Workouts } from "./Workouts";
import { Fasting } from "./Fasting";
import { Cardio } from "./Cardio";
import "./styles.css";

window.Telegram?.WebApp.ready();
window.Telegram?.WebApp.expand();

function App() {
  const [page, setPage] = useState<"today" | "workouts" | "fasting" | "cardio">("today");

  return (
    <>
      <nav className="navigation" aria-label="Sections">
        <button aria-pressed={page === "today"} onClick={() => setPage("today")}>Nutrition</button>
        <button aria-pressed={page === "workouts"} onClick={() => setPage("workouts")}>
          Workouts
        </button>
        <button aria-pressed={page === "cardio"} onClick={() => setPage("cardio")}>Cardio</button>
        <button aria-pressed={page === "fasting"} onClick={() => setPage("fasting")}>Fasting</button>
      </nav>
      {page === "today" ? <Today /> : page === "workouts" ? <Workouts /> : page === "cardio" ? <Cardio /> : <Fasting />}
    </>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
