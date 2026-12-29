import { StrictMode, useState } from "react";
import { createRoot } from "react-dom/client";
import { Today } from "./Today";
import { Workouts } from "./Workouts";
import "./styles.css";

window.Telegram?.WebApp.ready();
window.Telegram?.WebApp.expand();

function App() {
  const [page, setPage] = useState<"today" | "workouts">("today");

  return (
    <>
      <nav className="navigation" aria-label="Sections">
        <button aria-pressed={page === "today"} onClick={() => setPage("today")}>Nutrition</button>
        <button aria-pressed={page === "workouts"} onClick={() => setPage("workouts")}>
          Workouts
        </button>
      </nav>
      {page === "today" ? <Today /> : <Workouts />}
    </>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
