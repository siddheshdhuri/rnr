import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { Today } from "./Today";
import "./styles.css";

window.Telegram?.WebApp.ready();
window.Telegram?.WebApp.expand();

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <Today />
  </StrictMode>,
);
